"""Multi-core, GUI-free preview calculations for all mill input plots.

ProcessPoolExecutor(spawn) prevents Python GIL from bottlenecking model work.
Qt widgets/Matplotlib QtAgg must be updated only by the GUI thread.
"""
from __future__ import annotations

from concurrent.futures import ProcessPoolExecutor
from copy import deepcopy
from math import ceil
import atexit
import multiprocessing as mp
import os
import threading

_LOCK = threading.Lock()
_POOL = None


def workers_available() -> int:
    return min(4,max(2, (os.cpu_count() or 2)-1))


def _pool():
    global _POOL
    with _LOCK:
        if _POOL is None:
            _POOL=ProcessPoolExecutor(max_workers=workers_available(),
                                      mp_context=mp.get_context('spawn'))
        return _POOL


def shutdown():
    global _POOL
    with _LOCK:
        pool,_POOL=_POOL,None
    if pool is not None:
        pool.shutdown(wait=False,cancel_futures=True)


atexit.register(shutdown)


def _execute(part, cfg, run=None):
    # These imports intentionally happen in child processes.
    from model import (initial_cohorts, simulate_wear, quality_at,
                       config_at_time, recommends)
    if part=='wear':
        return simulate_wear(cfg)
    if part=='input_quality':
        return quality_at(cfg,initial_cohorts(cfg),samples=14)
    if part=='final_quality':
        return quality_at(config_at_time(cfg,cfg['horizon_h']),run['cohorts'],samples=14,state=run.get('material_state'))
    if part=='recommendations':
        return recommends(cfg,run)
    raise ValueError(part)


def calculate_preview(cfg: dict, parallel: bool = True) -> dict:
    """Только текущий срез, без исполнения плана и интегрирования по времени."""
    cfg=deepcopy(cfg)
    state=cfg.pop('_preview_state',None)
    shadow={**cfg,'horizon_h':0.,'manual_reloads':[],'throughput_schedule':[]}
    failure=None
    if parallel:
        try:
            run,quality=_pool().submit(_current_slice,shadow,state).result()
        except Exception as exc:
            shutdown()
            failure=str(exc)
            parallel=False
            run,quality=_current_slice(shadow,state)
    else:
        run,quality=_current_slice(shadow,state)
    return {'cfg':cfg,'run':run,'quality':quality,'reco':[],
            'feed_quality':quality,'parallel':parallel,'workers':1,'warning':failure}


def _current_slice(cfg,state):
    from model import simulate_wear,quality_at
    run=simulate_wear(cfg,initial_state=state)
    return run,quality_at(cfg,run['cohorts'],samples=14,state=run['material_state'])


def overview_config(cfg:dict, hours:float) -> dict:
    """Dedicated overview horizon, independent from the simulation's run length."""
    hours=max(.5,float(hours))
    days=max(1,ceil(hours/24.))
    working=hours/days
    out=deepcopy(cfg)
    out['simulation_days']=days
    out['simulation_hours_per_day']=working
    out['horizon_h']=hours
    for name in ('cement_events','media_events','parameter_events','manual_reloads'):
        if name in out:
            out[name]=[e for e in out[name] if 0.<=float(e.get('hour',0))<=hours]
    return out


def calculate_overview(cfg:dict, hours:float, parallel:bool=True) -> dict:
    from operation_timeline import simulate_operation_timeline
    prepared=overview_config(cfg,hours)
    if parallel:
        try:
            r=_pool().submit(simulate_operation_timeline,prepared,
                             optimize=False,observations=65,parallel=False)
            return r.result()
        except Exception:
            shutdown()
    return simulate_operation_timeline(prepared,optimize=False,
                                       observations=65,parallel=False)
