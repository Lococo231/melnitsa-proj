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


FORMULAS = """
<h2>Пространственная модель помола</h2>
<p>Обратная оценка: минимум RMSE² + ΣᶜΣᵢ[(mᵢ−mᵢ₀)/Mᶜ]², RMSE — ошибка измеренных полных остатков в п.п.; массы неотрицательны, Σmᵢ=Mᶜ по каждой камере до округления в штуки. J≤0,40. Перебор переносов массы между допустимыми диаметрами, несколько начальных распределений; не доказан глобальный минимум или единственность.</p>
<p>Локальная оценка диаграммы: dA/dx = −k₁A; dB/dx = k₁A − k₂B, A = R0,63; B = Rтонк − A; k₁,k₂, 1/м. Минимизируется сумма квадратов отклонений A и A+B. Условная калибровка полной модели: минимум среднего RMSE² по измеренным ситам с фиксированной загрузкой и режимом.</p>
<p><b>Статус:</b> инженерная модель с предварительными коэффициентами.
Не подтверждена заводской калибровкой. Для замкнутого цикла рассчитывается выход
барабана, а не классификация продукта сепаратором.</p>
<h3>Геометрия и сегрегация</h3>
<p>V = πD²L/4; K = ceil(L/0,25); xₖ = (k+0,5)L/K.
L, D — длина и внутренний диаметр камеры, м.</p>
<p>μ = clip((Dmax − Dseg)/(Dmax − Dmin), 0, 1);
pₖ = (1−β)/K + β exp(−(xₖ/L−μ)²/(2σ²))/Σexp(−(xⱼ/L−μ)²/(2σ²)).
β — сила сегрегации (0,65); σ — ширина (0,22 длины).
Dseg — эффективный диаметр для распределения. Опорные интервалы 40–90 и 15–50 мм
(одна камера: 15–90 мм). Если локальный J превышает max(0,40, Jср),
распределение смешивается с равномерным с сохранением массы каждой партии.</p>
<p>Jₖ = Σ(pₖNm/ρ)/(φV/K); φ = 0,585 (шары) или 0,62 (преобладают цильпебсы).
N — число тел, m — масса одного тела, ρ — плотность, кг/м³.</p>
<h3>Износ</h3>
<p>m = ρπD³/6 (шар), ρπλD³/4 (цильпебс); A = πD² или πD²(λ+0,5).
D здесь в метрах, λ — L/D. Вес износа W = NA(D/50 мм)^δ × F.
F — прежние эмпирические поправки на материал, обороты, заполнение, мощность,
влажность, температуру, камеру, крупность, абразивность и размолоспособность.</p>
<p>E = Σₖ pₖ Hₖ/Hопор,ₖ — относительное воздействие материала на партию;
Hₖ — фактический запас в зоне, Hопор,ₖ — опорный запас по объёму зоны.
Δm = [(1−f)Q E + fQref] Δt GMCR W/(1000 Wref), кг;
f = 0,1 — контактная доля, Qref = 72 т/ч, Q — средний расчётный выпуск за шаг.
Запас берётся на конце шага транспорта. Удельный расход = 1000 × скорость износа (кг/ч)/Q;
при Q = 0 он не определён. Это эмпирическая аппроксимация, требующая калибровки.
Dnew = Dold (mnew/mold)^(1/3). При выбраковке ниже порога остаточная масса учитывается отдельно.
dDseg/dt = (D−Dseg)/τ; τ = 12 ч. Это приближение запаздывания сегрегации.</p>
<h3>Скорость разрушения</h3>
<p>S(d,D) = a(D/50)^(-η) d^α/[1+(d/(κD²))^Λ] + b(50/D)/[1+(d/0,08)²].
d,D в мм; a = 30 ч⁻¹, b = 1,2 ч⁻¹, α = 0,65, Λ = 2, η = 1, κ = 0,002 мм⁻¹.
Скорости усредняются по локальной массе шаров с поправками на материал и форму.
nкр = 42,3/√Dбарабана, ψ = n/nкр;
fₙ = min(1, ψ/0,76) exp(−((ψ−0,76)/0,21)²);
fJ = min(1,J/0,30) exp(−((J−0,30)/0,20)²).
Локальная S = Σ(wS) fₙ fJ × размолоспособность.</p>
<h3>Баланс материала</h3>
<p>dMᵢ/dt = Fвхᵢ − vᵢ Mᵢ − Sᵢ Mᵢ + Σⱼ&lt;ᵢ BᵢⱼSⱼMⱼ.
Bᵢⱼ ∝ 0,55^(i−j−1), нормировка по дочерним классам. Последний класс не дробится.
Неявный шаг h: Mᵢⁿ⁺¹ = (Mᵢⁿ/h + Fвхᵢ + ΣBᵢⱼSⱼMⱼⁿ⁺¹)/(1/h+vᵢ+Sᵢ);
Fвыхᵢ = vᵢMᵢ. v = Qзад/Нₖ (1/ч), Hₖ — доля опорного запаса по объёму зоны.
В следующую зону передаётся выходной поток предыдущей.</p>
<h3>Производительность и состояние мелющих тел</h3>
<p>Qзаг = Qзад × min(1, C₁/C₁₀, C₂/C₂₀).
C₁ = Σ N m g D²/(D²+50²) — эффективная масса для ударного дробления, кг.
C₂ = Σ N A g — активная поверхность тонкого помола, м².
N — количество тел, m — масса тела, A — поверхность, D — текущий диаметр в мм,
g — коэффициент размалывающей способности материала. Опора C₀ — исходная невработанная загрузка.
В однокамерной мельнице учитываются обе составляющие. При нулевой опорной загрузке
используется 0 для пустой камеры и 1 для непустой. Это предварительная эмпирическая связь,
не измеренная заводская характеристика. Qвх ограничивается Qзаг, запасом и перегородкой;
фактический выход определяется балансом материала, а не напрямую Qзаг.
Допуск сравнения производительности с заданным минимумом — 0,01 т/ч.</p>
<h3>Перегородка и выпуск</h3>
<p>P(d) = max(0, 1−(d/10)²); vᵢ = vP(dᵢ) у перегородки.
Классы ≥10 мм не проходят. Hзадерж = Σ(1−Pᵢ)Mᵢ.
a = k Hзадерж/(0,1Hопор); z = a u/(1+a u), u = Qфакт/Qзад;
Qфакт ≤ Qчист(1−z). Qчист = 100 т/ч, k = 1 — предварительные параметры.
Равновесный корень u(1+a u) = Qчист/Qзад используется только для начального состояния.
Далее dz/dt = kс k Hзадерж/(0,1Hопор)(1−z) − kс z, kс = 0,5 ч⁻¹.
При фиксированном запасе на подшаге znew = zeq+(zold−zeq)exp(−(kз+kс)h).
Сумма потоков через сито ограничивается численно (28 итераций при ограничении сита, 24 при ограничении подачи). Переполнение ячеек вытесняет материал назад
в пределах той же камеры, вход ограничивается при достижении предела запаса 2Hопор.
Баланс: ΣMnew−ΣMold = (Qвх−Qвых)h. До восьми неявных подшагов на шаг износа;
при длительном шаге разрешение быстрых переходов ограничено.</p>
<h3>Качество и удельная поверхность</h3>
<p>R(s) = 100 Σ cᵢwᵢ(s); внутри класса w = clip(log(dверх/s)/log(dверх/dниз),0,1).
Sгеом = 6 Σ cᵢ/(ρdᵢ), м²/кг, dᵢ в м; Блейн ≈ 10 kB Sгеом, см²/г.
ρ = 3150 кг/м³, kB = 1. Мелкие классы питания &lt;0,045 мм предварительно
разделены в долях 0,45/0,30/0,15/0,08/0,02. Блейн требует лабораторной калибровки.
Отсутствие выпуска не означает соответствие нормам.</p>
<h3>Источники и ограничения</h3>
<p>Population balance и классифицирующая футеровка:
<a href="https://digitalcommons.njit.edu/fac_pubs/2540/">Muanpaopong et al., 2022</a>.
Классификация на перегородке:
<a href="https://www.sciencedirect.com/science/article/pii/S0301751606000202">Genç et al., 2006</a>.
Функция селекции: <a href="https://www.sciencedirect.com/science/article/pii/0032591076800095">Austin et al., 1976</a>.
Приведённые численные коэффициенты являются допущениями нашей реализации, не результатами этих публикаций.</p>
"""

# Формула на отдельном контрастном блоке, пояснения ниже.
import re as _re

def _readable_formula(match):
    lines=match.group(1).strip().splitlines()
    if not lines:
        return ''
    equations=[]
    explanation=[]
    for line in lines:
        # A separate row for each formula, not a single dense paragraph.
        if any(symbol in line for symbol in (' = ', ' ≈ ', ' ≤ ')) and not explanation:
            equations.append(line)
        else:
            explanation.append(line)
    if not equations:
        return '<p style="font-size:13pt; margin:9px 0">'+match.group(1)+'</p>'
    rows=''.join('<tr><td bgcolor="#253b4b" style="font-size:15pt;color:#ffe39a">'+line+'</td></tr>' for line in equations)
    return ('<table width="100%" cellspacing="0" cellpadding="9">'+rows+'</table>'
            + ('<p style="font-size:12pt; margin:7px 0 15px">'+' '.join(explanation)+'</p>' if explanation else ''))

FORMULAS = ('<html><head><style>body{font-family: sans-serif; font-size:12pt;} '
            'h2{font-size:20pt;color:#79d5e5;} h3{font-size:15pt;color:#79d5e5;margin-top:20px;}</style></head><body>'
            + _re.sub(r'<p>(.*?)</p>',_readable_formula,FORMULAS,flags=_re.S)+'</body></html>')
