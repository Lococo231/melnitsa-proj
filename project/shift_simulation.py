"""Общие часы, износ и операции с загрузкой для рабочего таймлайна."""
from __future__ import annotations

import math
from math import ceil, isfinite

from model import (MATERIALS, chamber_info, cohort_mass, initial_cohorts,
                   make_weights, mass_kg,
                   piece_count, mass_for_count_t, canonical_hour, advance_wear)

METRIC_KEYS = ('r008', 'r0045', 'blaine_proxy')
MAX_FILL = 0.40  # предварительный верхний технологический предел J
MIN_FILL = 0.18  # предупреждение о слишком малой загрузке


def hours_of_operation(cfg: dict) -> float:
    days = int(cfg.get('simulation_days', 5))
    hours = float(cfg.get('simulation_hours_per_day', 8))
    if not (1 <= days <= 365 and 0 < hours <= 24 and isfinite(hours)):
        raise ValueError('Период симуляции: 1–365 дней, 0–24 ч работы в день')
    return canonical_hour(days * hours)


def operation_day(hour: float, hours_per_day: float) -> str:
    """0 ч -> первый день, 8 ч при смене 8 ч -> второй день, 0 ч."""
    day = int(max(0, hour) // hours_per_day) + 1
    within = max(0, hour) % hours_per_day
    if hour > 0 and abs(within) < 1e-8:
        day -= 1
        within = hours_per_day
    return f'день {day}, час {within:g} из {hours_per_day:g}'


def _clock_grid(cfg: dict, observations: int = 130) -> tuple[list[float], set[float]]:
    end = hours_of_operation(cfg)
    # Не более 400 шагов модельного износа, как и в simulate_wear().
    original_steps = max(1, ceil(end / max(float(cfg['step_h']), end / 400)))
    # При небольшом периоде используем почасовую сетку даже если базовый
    # шаг износа по умолчанию равен 10 ч: иначе потеряем границу смены.
    steps = max(original_steps, min(400, ceil(end)))
    obs_steps = min(steps, max(2, observations))
    observable = {canonical_hour(end * i / obs_steps) for i in range(obs_steps+1)}
    ticks = set(canonical_hour(end * i / steps) for i in range(steps+1)) | observable
    # Границы рабочих дней учитываем отдельно от равномерной сетки.
    for day in range(1, int(cfg.get('simulation_days', 5))+1):
        t = canonical_hour(day*float(cfg.get('simulation_hours_per_day',8.)))
        ticks.add(t)
        observable.add(t)
    # Точные моменты Q и заранее внесённых догрузок, иначе ошибка в интеграле.
    for row in cfg.get('manual_reloads', []):
        if 0 <= canonical_hour(row['hour']) <= end:
            ticks.add(canonical_hour(row['hour']))
            observable.add(canonical_hour(row['hour']))
    for row in cfg.get('throughput_schedule', []):
        if 0 <= canonical_hour(row['hour']) <= end:
            ticks.add(canonical_hour(row['hour']))
            observable.add(canonical_hour(row['hour']))
    return sorted(ticks), observable


def _install_manual(cfg: dict, cohorts: list[dict], when: float) -> None:
    for idx, r in enumerate(cfg.get('manual_reloads', [])):
        if canonical_hour(r['hour']) != canonical_hour(when):
            continue
        item = {**r, 'initial_t': float(r['tons']), 'drum': 1}
        pieces = piece_count(item, item['initial_t'])
        if not pieces:
            continue
        actual_t = mass_for_count_t(item, pieces)
        identifier=max((c.get('id',0) for c in cohorts),default=-1)+1
        cohorts.append({**item, 'initial_t': actual_t, 'id': identifier,
                        'batch': 100000+identifier,
                        'd0': item['diameter_mm'], 'd': item['diameter_mm'],
                        'n': pieces, 'initial_kg': actual_t*1000,
                        'cumulative_loss_kg': 0.})


def _wear_step(cfg: dict, cohorts: list[dict], ref_w: float, start: float, end: float):
    return advance_wear(cfg,cohorts,ref_w,start,end)


def _group_key(c: dict) -> tuple:
    return (int(c['chamber']), c['type'], c['material'],
            float(c['d0']), float(c.get('aspect', 1.)))


def _removal_distribution(group: list[dict], pieces: int) -> list[int]:
    """Снимаем ЦЕЛЫЕ тела с отдельных партий методом наибольших остатков."""
    numbers = [int(c['n']) for c in group]
    total = sum(numbers)
    if not 0 <= pieces <= total:
        raise ValueError('Выгрузка больше доступного количества мелющих тел')
    if total == 0:
        return [0 for _ in group]
    shares = [pieces * n / total for n in numbers]
    taken = [min(n, int(math.floor(s))) for n, s in zip(numbers, shares)]
    missing = pieces - sum(taken)
    order = sorted(range(len(group)), key=lambda i:(shares[i]-taken[i], numbers[i]), reverse=True)
    for index in order:
        if missing <= 0:
            break
        if taken[index] < numbers[index]:
            taken[index] += 1
            missing -= 1
    assert sum(taken) == pieces
    return taken


def _change_media(cfg: dict, cohorts: list[dict], action: dict) -> None:
    direction = action['direction']
    target = action['target']
    key = (int(target['chamber']), target['type'], target['material'],
           float(target['diameter_mm']), float(target.get('aspect',1.)))
    row = {k: v for k, v in zip(('chamber','type','material','diameter_mm','aspect'), key)}
    row['drum'] = 1
    if direction == 'add':
        pieces = int(action.get('pieces', piece_count(row, action.get('tons', 0.))))
        if pieces <= 0:
            return
        real_t = mass_for_count_t(row, pieces)
        new = initial_cohorts({**cfg, 'media': [{**row, 'initial_t': real_t}]})[0]
        new['id'] = max((c.get('id', 0) for c in cohorts), default=0) + 1
        new['batch'] = 200000 + new['id']
        cohorts.append(new)
        return
    if direction != 'remove':
        raise ValueError('Операция должна быть add или remove')
    group = [c for c in cohorts if _group_key(c) == key and c['n'] > 0]
    available_pieces = sum(int(c['n']) for c in group)
    if not group:
        raise ValueError(f"В камере {key[0]} нет фракции {key[1]} {key[2]} Ø{key[3]:g} мм для выгрузки.")
    avg_kg = sum(cohort_mass(c) for c in group) / available_pieces
    pieces = int(action.get('pieces', math.floor(action.get('tons',0.)*1000/avg_kg + 0.5)))
    if pieces <= 0:
        raise ValueError('Для выгрузки требуется хотя бы одно целое мелющее тело.')
    allocation = _removal_distribution(group, pieces)
    for c, n_removed in zip(group, allocation):
        if not n_removed:
            continue
        original_count = int(c['n'])
        remaining_count = original_count - n_removed
        fraction = remaining_count / original_count
        c['n'] = remaining_count
        c['initial_kg'] *= fraction
        c['cumulative_loss_kg'] *= fraction
        if 'removed_kg' in c:
            c['removed_kg'] *= fraction
    # Физический диаметр оставшихся тел при выгрузке не изменяется.


def _reference_weight(cfg: dict) -> float:
    c = initial_cohorts(cfg)
    value = sum(make_weights(cfg, c, chamber_info(cfg,c), use_factors=False))
    if value <= 0:
        raise ValueError('Для расчёта износа нужны действующие мелющие тела')
    return value


def _candidates(cfg: dict, cohorts: list[dict], hour: float, limit: int = 160):
    """Предлагаем не проценты тел, а точное целое число штук; масса производная."""
    seen = set()
    seen_actions = set()
    infos = chamber_info(cfg, cohorts)
    fill_by_ch = {x['chamber']: x['fill_j'] for x in infos}
    templates=list(cohorts)+[{**r,'d0':r['diameter_mm']} for r in cfg['media']]
    for info in infos:
        ch=info['chamber']
        base=next((r for r in cfg['media'] if r['chamber']==ch),None)
        if base is None: continue
        sizes=(90,80,70,60,50,40) if len(infos)==2 and ch==1 else (50,40,30,25,20,17)
        if len(infos)==1: sizes=(90,80,70,60,50,40,30,25,20,17)
        templates.extend({**base,'d0':float(d)} for d in sizes if d>cfg['retention_mm'])
    for c in templates:
        key = _group_key(c)
        if key in seen:
            continue
        seen.add(key)
        group = [p for p in cohorts if _group_key(p) == key and p['n'] > 0]
        total_pieces = sum(int(p['n']) for p in group)
        live_t = sum(cohort_mass(p) for p in group) / 1000.
        nominal_t = sum(float(r['initial_t']) for r in cfg['media'] if
                        (int(r['chamber']), r['type'], r['material'],
                         float(r['diameter_mm']), float(r.get('aspect',1.))) == key)
        row = dict(zip(('chamber','type','material','diameter_mm','aspect'), key))
        row['drum'] = 1
        for direction in ('add','remove'):
            amounts=sorted({max(nominal_t,live_t)*f for f in (.05,.10,.20,.35)}|{.5,1.,2.,4.})
            for desired_t in amounts:
                if direction == 'add':
                    pieces = piece_count(row, desired_t)
                    real_t = mass_for_count_t(row, pieces)
                else:
                    if not total_pieces:
                        continue
                    pieces = int(math.floor(desired_t * 1000. / (live_t * 1000. / total_pieces) + 0.5))
                    if pieces >= total_pieces:
                        continue
                    allocation = _removal_distribution(group, pieces)
                    real_t = sum(n * mass_kg(p, p['d']) for p,n in zip(group,allocation)) / 1000.
                if pieces <= 0 or real_t <= 0:
                    continue
                token = (key, direction, pieces)
                if token in seen_actions:
                    continue
                seen_actions.add(token)
                action = {'hour':hour, 'direction':direction, 'pieces':pieces,
                          'tons':real_t, 'target':{k:row[k] for k in
                          ('chamber','type','material','diameter_mm','aspect')}}
                # Предварительная оценка изменения заполнения камер.
                density = MATERIALS[key[2]]['rho']
                chamber = infos[key[0]-1]
                delta_j = (real_t*1000. / density) / (.585*chamber['volume_m3'])
                fill_new = fill_by_ch[key[0]] + (delta_j if direction=='add' else -delta_j)
                if MIN_FILL <= fill_new <= MAX_FILL:
                    yield action
