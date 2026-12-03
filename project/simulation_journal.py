"""Общая шкала завершённых отрезков для журнала и архива."""
from __future__ import annotations

from copy import deepcopy


def _offset_table_rows(rows: list[dict], offset: float, key='Час наработки',
                       day_offset: float = 0.0,
                       hours_per_day: float | None = None) -> list[dict]:
    out = []
    for row in rows or []:
        nr = deepcopy(row)
        if key in nr:
            try:
                local_hour = float(nr[key])
                nr[key] = local_hour + offset
                if 'День / час' in nr and hours_per_day and hours_per_day > 0:
                    day = int(max(0.0, local_hour) // hours_per_day) + 1
                    within = max(0.0, local_hour) % hours_per_day
                    if local_hour > 0 and abs(within) < 1e-8:
                        day -= 1
                        within = hours_per_day
                    nr['День / час'] = (
                        f'день {int(day_offset) + day}, '
                        f'час {within:g} из {hours_per_day:g}')
            except Exception:
                pass
        out.append(nr)
    return out


def combine_segments(segments: list[dict]) -> dict | None:
    if not segments:
        return None
    total = {
        'baseline': [],
        'optimized': [],
        'cement_changes': [],
        'media_changes': [],
        'parameter_changes': [],
        'actions': [],
        'hours': 0.0,
        'days': 0.0,
        'hours_per_day': 0.0,
    }
    offset = 0.0
    days = 0.0
    for index, segment in enumerate(segments, 1):
        result = segment['result']
        baseline = result.get('baseline') or []
        for row in baseline:
            nr = deepcopy(row)
            nr['hour'] = float(nr.get('hour', 0.0)) + offset
            nr['_segment_index'] = index
            total['baseline'].append(nr)
        for row in result.get('optimized') or []:
            nr = deepcopy(row)
            nr['hour'] = float(nr.get('hour', 0.0)) + offset
            total['optimized'].append(nr)
        for journal in ('cement_changes', 'media_changes', 'parameter_changes'):
            total[journal].extend(_offset_table_rows(
                result.get(journal) or [], offset, day_offset=days,
                hours_per_day=float(result.get('hours_per_day', 0) or 0)))
        actions = result.get('actions') or ([] if result.get('action') is None else [result['action']])
        for action in actions:
            na = deepcopy(action)
            try:
                na['hour'] = float(na.get('hour', 0.0)) + offset
            except Exception:
                pass
            total['actions'].append(na)
        hours = float(result.get('hours', 0.0) or 0.0)
        offset += hours
        days += float(result.get('days', 0.0) or 0.0)
    last = segments[-1]['result']
    for key in ('samples', 'sample_rows', 'summary', 'recommendation', 'action', 'warnings'):
        if key in last:
            total[key] = deepcopy(last[key])
    total['hours'] = offset
    total['days'] = days
    total['hours_per_day'] = segments[-1]['result'].get('hours_per_day', 0)
    total['media_mass_t'] = total['baseline'][-1].get('media_mass_t') if total['baseline'] else None
    return total
