"""GUI-free current snapshot in a persistent spawn process."""
from __future__ import annotations

from concurrent.futures import ProcessPoolExecutor
from copy import deepcopy
import atexit
import multiprocessing as mp
import os
import threading

_LOCK = threading.Lock()
_POOL = None


def workers_available() -> int:
    return min(2, max(1, (os.cpu_count() or 1) // 4))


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


def calculate_preview(cfg: dict, parallel: bool = True) -> dict:
    """Только текущий срез, без исполнения плана и интегрирования по времени."""
    cfg=deepcopy(cfg)
    state=cfg.pop('_preview_state',None)
    shadow={**cfg,'horizon_h':0.,'manual_reloads':[],'throughput_schedule':[]}
    failure=None
    if parallel:
        try:
            run,quality=_pool().submit(_current_slice,shadow,state).result()
        except ValueError:
            raise
        except Exception as exc:
            shutdown()
            failure=str(exc)
            parallel=False
            run,quality=_current_slice(shadow,state)
    else:
        run,quality=_current_slice(shadow,state)
    if state is not None and 'cement_state' in state:
        quality['cement_state'] = state['cement_state']
    return {'cfg':cfg,'run':run,'quality':quality,'reco':[],
            'feed_quality':quality,'parallel':parallel,'workers':1,'warning':failure}


def _current_slice(cfg,state):
    from model import simulate_wear,quality_at
    run=simulate_wear(cfg,initial_state=state)
    return run,quality_at(cfg,run['cohorts'],samples=14,state=run['material_state'])
