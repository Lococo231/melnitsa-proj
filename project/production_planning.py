"""Производственные критерии и оценка догрузки поверх существующего ядра.

Точки контроля -- локальная технологическая карта предприятия, а не прямые
критерии ГОСТ/EN. Числа по Блейну являются ПРОКСИ исходной модели.
"""
from __future__ import annotations
from copy import deepcopy
import math

from model import (piece_count, mass_for_count_t, chamber_info, cohort_mass, config_at_time, initial_cohorts,
                   mass_kg, quality_at, throughput_at)

# Подтверждённый в постановке профиль предприятия. Другие профили добавляются
# через конфигурацию/корректировку этих карт ТОЛЬКО по данным техотдела.
# Цели из сохранённого HTML 1233223_fixed_norm.html. Это НАСТРОЙКИ
# технологической карты, а НЕ требования ГОСТ 31108-2020.
PROFILES = {
    'ЦЕМ I 42,5Н': {
        'r008': {'max': 2.0}, 'r0045': {'min': 33., 'max': 36.},
        'blaine_proxy': {'min': 3200., 'max': 3500.}},
    'ЦЕМ I 42,5Б': {
        'r008': {'max': 1.5}, 'r0045': {'min': 30., 'max': 34.},
        'blaine_proxy': {'min': 3500., 'max': 3800.}},
    'ЦЕМ I 52,5Н': {
        'r0045': {'min': 28., 'max': 32.},
        'blaine_proxy': {'min': 3800., 'max': 4200.}},
    'ЦЕМ II/А-Ш 42,5Н': {
        'r008': {'max': 3.0}, 'r0045': {'min': 34., 'max': 38.},
        'blaine_proxy': {'min': 3000., 'max': 3400.}},
    'ЦЕМ II/А-И 42,5Н': {
        'r008': {'max': 3.0}, 'r0045': {'min': 34., 'max': 38.},
        'blaine_proxy': {'min': 3000., 'max': 3500.}},
    'Без технологических ограничений': {},
}
# Поддержка старых JSON-конфигураций.
LEGACY_PROFILES = {'ЦЕМ I 42,5Н · технологическая карта': 'ЦЕМ I 42,5Н'}

DEFAULT_PROFILE = next(iter(PROFILES))
QUALITY_NAMES = {
    'r008': 'R0,08, %',
    'r0045': 'R0,045, %',
    'blaine_proxy': 'Блейн (модельный прокси), см²/г',
}


def profile_name(cfg: dict) -> str:
    name = cfg.get('cement_profile', DEFAULT_PROFILE)
    name = LEGACY_PROFILES.get(name, name)
    return name if name in PROFILES else DEFAULT_PROFILE


def assessments(cfg: dict, quality: dict, q_tph: float | None = None, *, evaluate_grade=True) -> list[dict]:
    """Оценки без округления; округление допустимо лишь в представлении."""
    profile = PROFILES[profile_name(cfg)] if evaluate_grade else {}
    result = []
    for key, rule in profile.items():
        actual = float(quality[key])
        lo, hi = rule.get('min'), rule.get('max')
        ok = (quality.get('quality_available',True) and (lo is None or actual >= lo - 1e-10) and
              (hi is None or actual <= hi + 1e-10))
        result.append(dict(key=key, label=QUALITY_NAMES[key], value=actual,
                           minimum=lo, maximum=hi, ok=ok))
    q_tph = quality.get('product_tph',q_tph)
    if q_tph is None:
        q_tph = throughput_at(cfg, float(cfg.get('horizon_h', 0)))
    target = float(cfg.get('target_product_tph', throughput_at(cfg, 0)))
    result.append(dict(key='throughput', label='Производительность, т/ч',
                       value=float(q_tph), minimum=target, maximum=None,
                       ok=quality.get('quality_available',True) and q_tph >= target - .01))
    return result


def complies(cfg: dict, quality: dict, q_tph: float | None = None) -> bool:
    return all(row['ok'] for row in assessments(cfg, quality, q_tph))


def _shortfall_rows(cfg: dict, run: dict) -> list[dict]:
    """Подбираем догрузку лишь исходных фракций с сохранением их типа/материала."""
    grouped = {}
    for c in run['cohorts']:
        if c.get('batch', 0):
            continue  # ручные догрузки уже есть в текущем состоянии, не дублируем
        key = (int(c['chamber']), c['type'], c['material'], float(c['d0']),
               float(c.get('aspect', 1.0)))
        part = grouped.setdefault(key, {'nominal': 0.0, 'live': 0.0})
        part['nominal'] += float(c['initial_kg']) / 1000
        part['live'] += cohort_mass(c) / 1000
    rows = []
    for (chamber, kind, material, diameter, aspect), value in grouped.items():
        # Минимальная пробная масса при отсутствии износа не должна вноситься
        # автоматически: вмешательство в нормальную загрузку недопустимо.
        deficit = max(0.0, value['nominal'] - value['live'])
        if deficit <= 1e-9:
            continue
        rows.append(dict(drum=1, chamber=chamber, type=kind, material=material,
                         diameter_mm=diameter, aspect=aspect,
                         nominal_t=value['nominal'], live_t=value['live'],
                         shortfall_t=deficit))
    return rows


def _extra_cohorts(cfg: dict, rows: list[dict], scale: float) -> tuple[list[dict], list[dict]]:
    media = []
    for row in rows:
        candidate = {k: row[k] for k in ('drum', 'chamber', 'type', 'material', 'diameter_mm', 'aspect')}
        count = piece_count(candidate, row['shortfall_t'] * scale)
        if count:
            media.append({**candidate, 'initial_t': mass_for_count_t(candidate, count)})
    shadow = deepcopy(cfg)
    shadow['media'] = media
    return initial_cohorts(shadow), media


def _distance(report: list[dict]) -> float:
    """Нормированная ошибка: только для сравнения кандидатов, не гарантия."""
    total = 0.0
    for x in report:
        value = x['value']
        if x['minimum'] is not None:
            total += max(0.0, x['minimum'] - value) / max(abs(x['minimum']), 1.)
        if x['maximum'] is not None:
            total += max(0.0, value - x['maximum']) / max(abs(x['maximum']), 1.)
    return total


def plan_reload(cfg:dict,run:dict,max_fill:float=.40,*,hour=None,forecast_h=24.,cancelled=None) -> dict:
    """Подбор догрузки из текущего состояния при неизменном режиме, с проверкой будущего."""
    from model import state_at_hour,advance_wear,ensure_material_state
    from shift_simulation import _candidates,_change_media
    hour=float(run['rows'][-1]['hours'] if hour is None else hour)
    forecast_h=float(forecast_h)
    if not math.isfinite(forecast_h) or not .25<=forecast_h<=168:
        raise ValueError('Горизонт прогноза: 0,25–168 ч')
    operating,cohorts=state_at_hour(run,hour)
    operating['throughput_schedule']=[]
    operating['manual_reloads']=[]
    ensure_material_state(operating,cohorts,hour)
    ref=run['reference_weight']
    recovery=min(4.,forecast_h/2)
    times=sorted({0.,recovery,forecast_h}|{forecast_h*i/8 for i in range(1,8)})
    def trial(actions):
        conf=deepcopy(operating); bodies=deepcopy(cohorts)
        for a in actions:_change_media(conf,bodies,a)
        fills=chamber_info(conf,bodies)
        if any(z['fill_j']>max_fill for z in fills):return None
        checks=[]; quality=None; worst=0.; valid=True
        for i,t in enumerate(times):
            if cancelled is not None and cancelled():
                raise InterruptedError('Подбор догрузки отменён')
            if i:advance_wear(conf,bodies,ref,hour+times[i-1],hour+t)
            if t+1e-9<recovery:continue
            quality=quality_at(conf,bodies,samples=1)
            checks=assessments(conf,quality)
            valid=valid and all(x['ok'] for x in checks)
            worst=max(worst,_distance(checks)+(0 if quality['quality_available'] else 100))
        mass=sum(a['tons'] for a in actions)
        return dict(actions=actions,rows=[{**a['target'],'drum':1,'initial_t':a['tons']} for a in actions],
                    total_t=mass,quality=quality,checks=checks,fill=fills,feasible=valid,penalty=worst,scale=0.)
    base=trial([])
    if base is None:
        return dict(status='Начальное заполнение выше допустимого. Нужна выгрузка.',feasible=False,
                    rows=[],total_t=0.,quality=quality_at(operating,cohorts),checks=[],fill=chamber_info(operating,cohorts),evaluated=0,scale=0.)
    best=base; evaluated=1
    if not base['feasible']:
        raw=[a for a in _candidates(operating,cohorts,hour) if a['direction']=='add']
        groups={}
        for a in raw:
            k=tuple(a['target'].values());groups.setdefault(k,[]).append(a)
        candidates=[g[i] for i in range(4) for g in groups.values() if i<len(g)][:64]
        def rank(r):
            return (not r['feasible'],r['total_t'] if r['feasible'] else r['penalty'],r['total_t'])
        scored=[]
        for a in candidates:
            r=trial([a]);evaluated+=1
            if r is not None:scored.append(r)
        scored.sort(key=rank)
        if scored and rank(scored[0])<rank(best):best=scored[0]
        if not best['feasible']:
            for i,left in enumerate(scored[:6]):
                for right in scored[i+1:10]:
                    a,b=left['actions'][0],right['actions'][0]
                    if a['target']==b['target']:continue
                    r=trial([a,b]);evaluated+=1
                    if r is not None and rank(r)<rank(best):best=r
    best['evaluated']=evaluated
    best['valid_from']=hour+recovery
    best['valid_to']=hour+forecast_h
    best['status']=(f"Нормы выполняются на контрольных точках с {hour+recovery:g} по {hour+forecast_h:g} ч; "
        "режим постоянный, требуется заводская проверка." if best['feasible'] else
        "Допустимая догрузка среди проверенных вариантов не найдена. Проверьте режим и возможность выгрузки.")
    if not best['feasible']:best['rows']=[];best['total_t']=0.
    return best


def starting_media(cfg: dict) -> list[dict]:
    result = []
    for source in cfg['media']:
        row = dict(source)
        piece = mass_kg(row, float(row['diameter_mm']))
        result.append({
            'Камера': int(row['chamber']), 'Тип': row['type'],
            'Материал': row['material'], 'Ø, мм': float(row['diameter_mm']),
            'L/D': float(row.get('aspect', 1.)),
            'Задано, т': float(row['initial_t']),
            'Начальная масса, т': mass_for_count_t(row, piece_count(row, row['initial_t'])),
            'Количество, шт': piece_count(row, row['initial_t']),
        })
    return result
