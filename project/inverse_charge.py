"""Неоднозначная обратная задача: оценка составов при фиксированном режиме."""
from __future__ import annotations
import math
import numpy as np
from model import initial_cohorts,quality_at,chamber_info,cohort_mass
from spatial_model import residue


def estimate_charge(cfg,measured,*,cancelled=None):
    measured={float(s):float(r) for s,r in measured.items()}
    if len(measured)<2 or any(not math.isfinite(s) or not .001<=s<=80 or
        not math.isfinite(r) or not 0<=r<=100 for s,r in measured.items()):
        raise ValueError('Нужны как минимум два измеренных остатка от 0 до 100%')
    ordered=[measured[s] for s in sorted(measured,reverse=True)]
    if any(b<a for a,b in zip(ordered,ordered[1:])):
        raise ValueError('Полные остатки должны возрастать при уменьшении отверстия сита')
    cfg={k:v for k,v in cfg.items() if k!='_material_state'}
    rows=[dict(r) for r in cfg['media']]
    if len(rows)>36:raise ValueError('Для обратной задачи оставьте не более 36 фракций')
    mass=np.array([r['initial_t'] for r in rows],dtype=float)
    if not np.all(np.isfinite(mass)) or np.any(mass<0):raise ValueError('Некорректная загрузка')
    groups=[np.array([i for i,r in enumerate(rows) if r['chamber']==ch],dtype=int)
            for ch in range(1,len(cfg['mills'][0]['chambers'])+1)]
    if any(not len(g) or mass[g].sum()<=0 for g in groups):
        raise ValueError('Укажите общую массу и допустимые диаметры в каждой камере')
    if not any(len(g)>1 for g in groups):
        raise ValueError('Для подбора нужны разные диаметры в одной камере')
    totals=[float(mass[g].sum()) for g in groups]
    cache={}
    def evaluate(x):
        if cancelled is not None and cancelled():
            raise InterruptedError('Обратный подбор отменён')
        key=tuple(np.round(x,6))
        if key in cache:return cache[key]
        config={**cfg,'media':[{**r,'initial_t':float(m)} for r,m in zip(rows,x)]}
        bodies=initial_cohorts(config)
        fill=chamber_info(config,bodies)
        if any(z['fill_j']>.4 for z in fill):
            cache[key]=None;return None
        q=quality_at(config,bodies,samples=1)
        if not q['quality_available']:
            cache[key]=None;return None
        predicted={s:residue(q['fine_product_fractions'],s) for s in measured}
        rmse=math.sqrt(sum((predicted[s]-r)**2 for s,r in measured.items())/len(measured))
        prior=sum(float(np.sum(((x[g]-mass[g])/total)**2)) for g,total in zip(groups,totals))
        # Display actual rounded piece masses using cohort IDs (one per original row).
        by_id={c['id']:cohort_mass(c)/1000 for c in bodies}
        actual=[{**r,'initial_t':by_id.get(i,0.)} for i,r in enumerate(rows)]
        result=dict(rows=actual,predicted=predicted,rmse=rmse,
                    score=rmse*rmse+prior,product_tph=q['product_tph'],fill=fill)
        cache[key]=result;return result
    # Different deterministic initial distributions expose non-uniqueness.
    starts=[mass.copy()]
    for bias in (-1,1):
        x=mass.copy()
        for g,total in zip(groups,totals):
            d=np.array([rows[i]['diameter_mm'] for i in g])
            w=np.exp(bias*(d-d.mean())/max(1.,float(np.ptp(d))))
            x[g]=total*w/w.sum()
        starts.append(x)
    for x in starts:
        best=evaluate(x)
        for step in (.20,.08,.03):
            candidates=[]
            for g,total in zip(groups,totals):
                for i in g:
                    for j in g:
                        if i==j:continue
                        moved=min(float(x[i]),total*step)
                        if moved<=1e-8:continue
                        y=x.copy();y[i]-=moved;y[j]+=moved
                        candidates.append(y)
            # Bound the number of model calls even with many permitted sizes.
            if len(candidates)>48:
                ids=np.linspace(0,len(candidates)-1,48,dtype=int)
                candidates=[candidates[i] for i in ids]
            next_x=x
            for y in candidates:
                result=evaluate(y)
                if result is not None and (best is None or result['score']<best['score']):
                    best=result;next_x=y
            x=next_x
    ranked=sorted((r for r in cache.values() if r is not None),key=lambda r:r['score'])
    variants=[]
    for r in ranked:
        if any(sum(abs(a['initial_t']-b['initial_t']) for a,b in zip(r['rows'],v['rows']))<
               .03*sum(totals) for v in variants):continue
        variants.append(r)
        if len(variants)==3:break
    if not variants:raise ValueError('Нет допустимых составов с ненулевым выпуском и J ≤ 40%')
    return dict(variants=variants,measured=measured,evaluated=len(cache))
