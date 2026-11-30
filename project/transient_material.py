"""Нестационарный баланс материала: неявный поток по ячейкам и состояние сита."""
from __future__ import annotations
import math
import numpy as np
import spatial_model as sp


def geometry(infos):
    return tuple((z['chamber'],max(1,math.ceil(z['length_m']/.25))) for z in infos)


def grid(cfg,infos,gross,mass_kg,materials):
    total_v=sum(z['volume_m3'] for z in infos)
    hold_ref=float(cfg['material_hold_t'])
    selection=[]; transport=[]; points=[]; first=[]
    offset=0.; screen=None
    for z in infos:
        x,sub,mass,fill=sp.zone_charge(cfg,z,mass_kg,materials)
        k=len(x)
        s=sp.rates(cfg,z,sub,mass,fill,materials)
        v=gross/(hold_ref*z['volume_m3']/total_v/k)
        first.append((len(points),offset,z['chamber']))
        for j in range(k):
            passing=np.ones(sp.N)
            if len(infos)==2 and z['chamber']==1 and j==k-1:
                screen=len(points)
                passing=np.maximum(0,1-(sp.MID/10)**2)
            transport.append(v*passing)
            selection.append(s[j])
            points.append(dict(position_m=offset+(j+1)*z['length_m']/k,chamber=z['chamber'],
                               hold_ref_t=hold_ref*z['volume_m3']/total_v/k,fill_j=float(fill[j]),
                               media=[dict(diameter_mm=float(c['d']),mass_t=float(m)/1000) for c,m in zip(sub,mass[j])]))
        offset+=z['length_m']+cfg['mills'][0]['diaphragm_m']
    return np.asarray(selection),np.asarray(transport),points,first,screen


def initial_state(cfg,infos,gross,mass_kg,materials):
    r=sp.profile(cfg,infos,gross,mass_kg,materials)
    stocks=np.asarray(r['stocks_t'],dtype=float)
    _,v,meta,first,_=grid(cfg,infos,gross,mass_kg,materials)
    caps=np.array([p['hold_ref_t'] for p in meta])*sp.parameter(cfg,'hold_limit_factor',2.,1.,20.)
    starts=[j for j,_,_ in first]
    charge_limit=gross*sp.charge_capacity_factor(cfg,infos,mass_kg,materials)
    scale=min([1.,charge_limit/max(r['gross_tph'],1e-12)]+
              [caps[j:k].sum()/max(stocks[j:k].sum(),1e-12) for j,k in zip(starts,starts[1:]+[len(stocks)])])
    stocks*=scale
    _spread(stocks,caps,starts)
    scale2=min(1.,float(np.min(caps/np.maximum(stocks.sum(axis=1),1e-12))))
    stocks*=scale2
    total=float(stocks.sum())
    z=r['clog_fraction'] if not r['blocked'] else 0.
    return dict(geometry=geometry(infos),stocks_t=stocks.tolist(),clog_fraction=z,
                initial_stock_t=total,cumulative_feed_t=0.,cumulative_out_t=0.,
                last_feed_tph=r['gross_tph']*scale*scale2,last_out_tph=float(np.dot(v[-1],stocks[-1])))


def _stocks(state,infos):
    shape=geometry(infos)
    old_shape=tuple(tuple(row) for row in state['geometry'])
    a=np.asarray(state['stocks_t'],dtype=float)
    if old_shape!=shape or a.shape!=(sum(k for _,k in shape),sp.N):
        raise ValueError('Изменение сетки требует новой симуляции материала')
    if not np.all(np.isfinite(a)) or np.any(a<0):
        raise ValueError('Некорректный запас материала')
    return a


def _spread(a,caps,starts):
    # Переполнение зоны вытесняет материал назад только внутри той же камеры.
    for start,end in zip(starts,starts[1:]+[len(a)]):
        for j in range(end-1,start,-1):
            total=float(a[j].sum())
            if total>caps[j]:
                excess=a[j]*(1-caps[j]/total)
                a[j]-=excess
                a[j-1]+=excess


def _inverse(s,v,dt):
    # Прямой ход для всех ячеек одновременно: нижнетреугольная M-матрица.
    den=1/dt+s+v
    result=np.zeros((len(s),sp.N,sp.N))
    for i in range(sp.N):
        result[:,i,i]=1/den[:,i]
        if i:
            result[:,i,:i]=np.sum((s[:,:i]*sp.B[i,:i])[...,None]*result[:,:i,:i],axis=1)/den[:,i,None]
    return result


def _screen(source,s,v,dt,capacity):
    # Неявное решение с ограничением пропускной способности по сумме фракций.
    src=source.tolist()
    base=(1/dt+s).tolist()
    velocity=v.tolist()
    daughter=(s[:-1]*np.diag(sp.B,k=-1)).tolist()+[0.]
    decay=sp.FRAGMENT_RATIO
    def solve(factor):
        vv=[x*factor for x in velocity]
        mass=[]
        transfer=0.
        for rhs,den,flow,weight in zip(src,base,vv,daughter):
            value=(rhs+transfer)/(den+flow)
            mass.append(value)
            # Геометрическая матрица B: вклад старших классов переносится рекуррентно.
            transfer=decay*transfer+weight*value
        m=np.asarray(mass)
        return m,np.asarray(vv)*m
    m,out=solve(1.)
    if out.sum()<=capacity: return m,out
    lo=0.; hi=1.
    for _ in range(28):
        mid=(lo+hi)/2
        _,ff=solve(mid)
        if ff.sum()>capacity: hi=mid
        else: lo=mid
    return solve(lo)


def advance(cfg,infos,gross,mass_kg,materials,state,dt):
    """Массы сохраняются при каждом шаге, включая ограничение входа при переполнении."""
    if dt<=0: return state,0.
    state=initial_state(cfg,infos,gross,mass_kg,materials) if state is None else state
    a=_stocks(state,infos).copy()
    s,v,meta,first,screen=grid(cfg,infos,gross,mass_kg,materials)
    starts=[j for j,_,_ in first]
    caps=np.array([p['hold_ref_t'] for p in meta])*sp.parameter(cfg,'hold_limit_factor',2.,1.,20.)
    feed=sp.expand(cfg['feed_fraction'])
    clean=sp.parameter(cfg,'screen_capacity_tph',100.,.001,1000000.)
    ratio=sp.parameter(cfg,'screen_clog_ratio',1.,0,100)
    clear=sp.parameter(cfg,'screen_clear_h',.5,.001,100)
    max_hold=float(caps.sum())
    charge_limit=gross*sp.charge_capacity_factor(cfg,infos,mass_kg,materials)
    ref=max(float(cfg['material_hold_t'])*.1,1e-9)
    z=sp.parameter(state,'clog_fraction',0.,0,1) if screen is not None else 0.
    last_out=float(state['last_out_tph'])
    cin=cout=0.
    # Неявные шаги устойчивы при долгом прогнозе; максимум 8 подшагов.
    steps=max(1,min(8,math.ceil(dt/.5)))
    h=dt/steps
    inv=_inverse(s,v,h)
    passing=np.maximum(0,1-(sp.MID/10)**2)
    for _ in range(steps):
        if screen is not None:
            retained=float(np.dot(a[screen],1-passing))
            block=clear*ratio*retained/ref
            eq=block/(block+clear)
            z=eq+(z-eq)*math.exp(-(block+clear)*h)
            cap=clean*(1-z)
        else: cap=math.inf
        old_total=float(a.sum())
        source=a/h
        def solve(q):
            current=feed*q
            nxt=np.empty_like(a)
            for j in range(len(a)):
                rhs=source[j]+current
                if j==screen:
                    nxt[j],current=_screen(rhs,s[j],v[j],h,cap)
                else:
                    nxt[j]=inv[j]@rhs
                    current=v[j]*nxt[j]
            _spread(nxt,caps,starts)
            return nxt,float(current.sum())
        q=min(charge_limit,max(0.,(max_hold-old_total)/h+last_out))
        nxt,out=solve(q)
        if np.any(nxt.sum(axis=1)>caps+1e-8) and q>0:
            lo=0.; hi=q
            best,best_out=solve(0.)
            for _ in range(24):
                mid=(lo+hi)/2
                trial,trial_out=solve(mid)
                if np.any(trial.sum(axis=1)>caps+1e-8): hi=mid
                else: lo=mid; best,best_out=trial,trial_out
            q=lo; nxt,out=best,best_out
        drift=float(nxt.sum())-old_total-(q-out)*h
        if abs(drift)>1e-7*max(1.,old_total,q*h,out*h) or np.any(nxt<0) or not np.all(np.isfinite(nxt)):
            raise ArithmeticError('Нарушен массовый баланс материала')
        a=nxt; last_out=out
        cin+=q*h; cout+=out*h
    return dict(geometry=geometry(infos),stocks_t=a.tolist(),clog_fraction=z,
                initial_stock_t=state['initial_stock_t'],
                cumulative_feed_t=state['cumulative_feed_t']+cin,
                cumulative_out_t=state['cumulative_out_t']+cout,
                last_feed_tph=q,last_out_tph=last_out),cout


def snapshot(cfg,infos,gross,mass_kg,materials,state):
    a=_stocks(state,infos)
    _,v,meta,first,screen=grid(cfg,infos,gross,mass_kg,materials)
    z=sp.parameter(state,'clog_fraction',0.,0,1) if screen is not None else 0.
    clean=sp.parameter(cfg,'screen_capacity_tph',100.,.001,1000000.)
    capacity=clean*(1-z) if screen is not None else None
    out=v*a
    if screen is not None and out[screen].sum()>capacity:
        out[screen]*=capacity/float(out[screen].sum())
    def normalized(v):
        return (v/v.sum()).tolist() if v.sum()>1e-12 else None
    starts={j:(pos,ch) for j,pos,ch in first}
    points=[]
    for j,p in enumerate(meta):
        if j in starts:
            pos,ch=starts[j]
            points.append(dict(position_m=pos,chamber=ch,fractions=sp.expand(cfg['feed_fraction']).tolist() if j==0 else normalized(out[j-1])))
        points.append(dict(p,fractions=normalized(a[j]),hold_t=float(a[j].sum())))
    retained=float(np.dot(a[screen],1-np.maximum(0,1-(sp.MID/10)**2))) if screen is not None else 0.
    return dict(points=points,product=normalized(out[-1]),gross_tph=float(out[-1].sum()),
                charge_capacity_tph=gross*sp.charge_capacity_factor(cfg,infos,mass_kg,materials),
                feed_tph=float(state['last_feed_tph']),clog_fraction=z,screen_capacity_tph=capacity,
                screen_flow_tph=float(out[screen].sum()) if screen is not None else None,
                retained_t=retained,material_hold_t=float(a.sum()),blocked=not bool(out[-1].sum()>1e-12),
                chamber_hold_t={str(ch):float(a[j:k].sum()) for (j,_,ch),k in zip(first,[i for i,_,_ in first[1:]]+[len(a)])})
