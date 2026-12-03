"""Пространственный баланс популяций; квазистационарный срез по наработке."""
from __future__ import annotations
import math
import numpy as np

# Внутренние классы крупности, мм; публичный формат из 10 классов сохранён.
EDGES = np.array([80,40,20,10,5,2.5,1.25,.63,.2,.08,.045,.032,.02,.01,.005,.001])
MID = np.sqrt(EDGES[:-1]*EDGES[1:])
N = len(MID)
FRAGMENT_RATIO = .55
B = np.zeros((N,N))
for j in range(N-1):
    w = FRAGMENT_RATIO ** np.arange(N-j-1, dtype=float)
    B[j+1:,j] = w/w.sum()


def expand(values):
    a = np.asarray(values, dtype=float)
    if a.shape != (10,) or not np.all(np.isfinite(a)) or np.any(a < 0) or a.sum() <= 0:
        raise ValueError('Некорректный грансостав питания')
    a = a/a.sum()
    f = math.log(.63/.2)/math.log(.63/.08)
    return np.r_[a[:7], a[7]*f, a[7]*(1-f), a[8], a[9]*np.array([.45,.30,.15,.08,.02])]


def collapse(a):
    a = np.asarray(a)
    return (100*np.r_[a[:7], a[7:9].sum(), a[9], a[10:].sum()]).tolist()


def residue(a, sieve):
    if not math.isfinite(sieve) or sieve <= 0:
        raise ValueError('Размер сита должен быть положительным')
    w = np.clip(np.log(EDGES[:-1]/sieve)/np.log(EDGES[:-1]/EDGES[1:]),0,1)
    return float(100*np.dot(a,w))


def parameter(cfg, name, default, lo, hi):
    v = float(cfg.get(name, default))
    if not math.isfinite(v) or not lo <= v <= hi:
        raise ValueError(f'Некорректный параметр модели: {name}')
    return v


def zone_charge(cfg, info, mass_kg, materials):
    length = info['length_m']
    k = max(1, math.ceil(length/.25))
    x = (np.arange(k)+.5)/k
    sub = [c for c in info['cohorts'] if c['n'] > 0 and c['d'] > 0]
    if not sub:
        return x, sub, np.empty((k,0)), np.zeros(k)
    d = np.array([c['d'] for c in sub])
    lag = np.array([c.get('seg_d',c['d']) for c in sub])
    # Опорные диаметры фиксированы: износ не сдвигает шкалу сегрегации.
    coarse = info['chamber'] == 1 and len(cfg['mills'][0]['chambers']) == 2
    low, high = (40.,90.) if coarse else (15.,90. if len(cfg['mills'][0]['chambers']) == 1 else 50.)
    beta = parameter(cfg,'segregation_strength',.65,0,1)
    spread = parameter(cfg,'segregation_width',.22,.03,1)
    mu = np.clip((high-lag)/(high-low),0,1)
    p = np.exp(-.5*((x[:,None]-mu[None,:])/spread)**2)
    p /= p.sum(axis=0)
    p = (1-beta)/k+beta*p
    mass = np.array([mass_kg(c,float(di))*c['n'] for c,di in zip(sub,d)])
    solid = mass/np.array([materials[c['material']]['rho'] for c in sub])
    packing = .62 if sum(m for m,c in zip(mass,sub) if c['type']=='Цильпебс') > mass.sum()/2 else .585
    fill = p@solid/(packing*info['volume_m3']/k)
    mean = float(fill.mean())
    # Смешение ограничивает локальное переполнение, сохраняя каждую партию.
    limit = max(.40,mean)
    if fill.max() > limit:
        mix = (limit-mean)/max(float(fill.max())-mean,1e-12)
        p = 1/k+mix*(p-1/k)
        fill = p@solid/(packing*info['volume_m3']/k)
    return x, sub, p*mass[None,:], fill


def rates(cfg, info, sub, mass, fill, materials):
    if not sub:
        return np.zeros((len(fill),N))
    d = np.array([c['d'] for c in sub])[:,None]
    alpha = parameter(cfg,'selection_alpha',.65,.05,1.9)
    lam = parameter(cfg,'selection_lambda',2.,alpha+.01,8.)
    mu = parameter(cfg,'selection_mu',.002,1e-6,1.)*d*d
    eta = parameter(cfg,'selection_eta',1.,0,3)
    selection = parameter(cfg,'selection_rate_h',30.,0,6000)*(d/50)**(-eta)*MID**alpha/(1+(MID/mu)**lam)
    shape = np.array([materials[c['material']]['grind']*(1.15 if c['type']=='Цильпебс' else 1.) for c in sub])
    fine = parameter(cfg,'fines_attrition_rate_h',1.2,0,6000)*(50/d)/(1+(MID/.08)**2)
    selection = (selection+fine)*shape[:,None]
    selection[:,-1] = 0
    psi = info['rpm']*math.sqrt(info['diameter_m'])/42.3
    speed = min(1.,max(0.,psi/.76))*math.exp(-((psi-.76)/.21)**2)
    loading = np.minimum(1,fill/.30)*np.exp(-((fill-.30)/.20)**2)
    weights = mass/np.maximum(mass.sum(axis=1,keepdims=True),1e-12)
    return (weights@selection)*(speed*loading*float(cfg['grindability']))[:,None]


def charge_capacity_factor(cfg, infos, mass_kg, materials):
    """Эмпирическая способность загрузки к помолу относительно новой загрузки."""
    def scores(c, d, n):
        if d <= cfg['retention_mm'] or n <= 0:
            return 0., 0.
        grind=materials[c['material']]['grind']
        mass=n*mass_kg(c,d)
        area=n*math.pi*(d/1000)**2
        if c['type']=='Цильпебс':
            area*=float(c.get('aspect',1.))+.5
        return mass*grind*d*d/(d*d+50.**2), area*grind
    ratios=[]
    for info in infos:
        ch=info['chamber']
        actual=[scores(c,c['d'],c['n']) for c in info['cohorts']]
        reference=[]
        for c in cfg['media']:
            if c['chamber']==ch and c['initial_t']>0:
                d=float(c['diameter_mm'])
                n=math.floor(c['initial_t']*1000/mass_kg(c,d)+.5)
                reference.append(scores(c,d,n))
        modes=(0,1) if len(infos)==1 else ((0,) if ch==1 else (1,))
        for mode in modes:
            a=sum(v[mode] for v in actual)
            r=sum(v[mode] for v in reference)
            ratios.append(min(1.,a/r) if r>0 else float(a>0))
    return max(0.,min(ratios,default=0.))


def granulometry_rows(points):
    """Массовые доли внутренних классов, а не полные остатки."""
    labels=[f'{lo:g}–{hi:g} мм, %' for hi,lo in zip(EDGES[:-1],EDGES[1:])]
    rows=[]
    for p in points:
        comp=p['fractions']
        rows.append({'Камера':p['chamber'],'Метраж от входа, м':p['position_m'],
                     **{label:None if comp is None else float(comp[i])*100
                        for i,label in enumerate(labels)},
                     'Сумма, %':None if comp is None else 100*sum(comp)})
    return rows


def cell(inflow, selection, transport):
    """Треугольный стационарный баланс: масса т, потоки т/ч, скорости 1/ч."""
    source = inflow.copy()
    hold = np.zeros(N)
    for i in range(N):
        denom = selection[i]+transport[i]
        if denom <= 0:
            if source[i] > 1e-12:
                return None, None
            continue
        hold[i] = source[i]/denom
        source[i+1:] += B[i+1:,i]*selection[i]*hold[i]
    return transport*hold, hold


def profile(cfg, infos, gross, mass_kg, materials):
    """Стационарные ячейки при номинальной скорости транспорта.

    shortcut: засорённость в равновесии, а не переходный процесс;
    для переходных режимов нужен отдельный переносимый запас материала.
    """
    feed = expand(cfg['feed_fraction'])
    flow = feed*gross
    total_v = sum(z['volume_m3'] for z in infos)
    hold_ref = float(cfg['material_hold_t'])
    x0 = 0.
    points = []
    stocks = []
    retained = 0.
    total_hold = 0.
    blocked = False
    for z in infos:
        x, sub, mass, fill = zone_charge(cfg,z,mass_kg,materials)
        k = len(x)
        s = rates(cfg,z,sub,mass,fill,materials)
        velocity = gross/(hold_ref*z['volume_m3']/total_v/k)
        points.append(dict(position_m=x0,chamber=z['chamber'],fractions=(flow/flow.sum()).tolist() if flow.sum()>0 else None))
        for j in range(k):
            screen = z['chamber']==1 and len(infos)==2 and j==k-1
            passing = np.maximum(0,1-(MID/10)**2) if screen else np.ones(N)
            if blocked:
                out, hold = None,None
            else:
                out, hold = cell(flow,s[j],velocity*passing)
            if hold is None:
                blocked = True
                flow = np.zeros(N)
                comp = None
            else:
                flow = out
                total_hold += float(hold.sum())
                comp = (hold/hold.sum()).tolist() if hold.sum()>0 else None
                if screen:
                    retained = float(np.dot(hold,1-passing))
            stocks.append(np.zeros(N) if hold is None else hold)
            points.append(dict(position_m=x0+(j+1)*z['length_m']/k,chamber=z['chamber'],fractions=comp,
                               fill_j=float(fill[j]),media=[dict(diameter_mm=float(c['d']),mass_t=float(m)/1000) for c,m in zip(sub,mass[j])]))
        x0 += z['length_m']+cfg['mills'][0]['diaphragm_m']
    clean = parameter(cfg,'screen_capacity_tph',100.,.001,1000000.)
    a = parameter(cfg,'screen_clog_ratio',1.,0,100)*retained/max(hold_ref*.1,1e-9)
    # Q <= Qclean/(1+a*Q/Qreq), положительный корень квадратного уравнения.
    ratio = clean/gross
    screen_scale = min(1.,2*ratio/(1+math.sqrt(1+4*a*ratio))) if len(infos)==2 else 1.
    max_hold = hold_ref*parameter(cfg,'hold_limit_factor',2.,1.,20.)
    scale = 0. if blocked else min(screen_scale,max_hold/max(total_hold,1e-12),1.)
    z = a*scale/(1+a*scale) if not blocked else (1. if len(infos)==2 else 0.)
    return dict(points=points,stocks_t=(np.array(stocks)*scale).tolist(),product=(flow/flow.sum()).tolist() if flow.sum()>0 and not blocked else None,
                gross_tph=gross*scale,clog_fraction=z,screen_capacity_tph=clean*(1-z) if len(infos)==2 else None,
                retained_t=retained*scale,material_hold_t=total_hold*scale,blocked=blocked)


def interpolate(points, chamber, position):
    rows = [p for p in points if p['chamber']==chamber]
    if not rows or position < rows[0]['position_m']-1e-8 or position > rows[-1]['position_m']+1e-8:
        raise ValueError('Проба вне границ указанной камеры')
    for left,right in zip(rows,rows[1:]):
        if position <= right['position_m']+1e-8:
            if left['fractions'] is None or right['fractions'] is None:
                return None
            w = min(1.,max(0.,(position-left['position_m'])/(right['position_m']-left['position_m'])))
            return (np.array(left['fractions'])*(1-w)+np.array(right['fractions'])*w).tolist()
    return rows[-1]['fractions']


def blaine(a,cfg):
    rho = parameter(cfg,'cement_density_kg_m3',3150.,1000,5000)
    factor = parameter(cfg,'blaine_calibration',1.,.01,10.)
    return float(60*factor*np.dot(a,1/(rho*MID/1000)))
