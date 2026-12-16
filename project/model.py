"""Расчётное ядро: помол и износ мелющих тел.

Инженерный прототип: параметры по умолчанию иллюстративные, а не заводская калибровка.
Обозначения и единицы подробно описаны в README.md.
"""
from __future__ import annotations

from copy import deepcopy
import math
import numpy as np
from dataclasses import dataclass
from typing import Any

import spatial_model as spatial
import transient_material as transient

MATERIALS = {
    "Сталь": {"rho": 7850.0, "k": 1.00, "grind": 1.00},
    "Высокохромистый чугун": {"rho": 7600.0, "k": 0.67, "grind": 1.08},
    "Серый чугун": {"rho": 7100.0, "k": 1.33, "grind": 0.90},
}
DEFAULT_DENSITY = 1200.0  # кг/м3, НАСЫПНАЯ плотность сырья — пример
CLASSES = [">40", "20–40", "10–20", "5–10", "2.5–5", "1.25–2.5", "0.63–1.25", "0.08–0.63", "0.045–0.08", "<0.045"]
LO = [40.0,20.0,10.0,5.0,2.5,1.25,0.63,0.08,0.045,0.01]
HI = [80.0,40.0,20.0,10.0,5.0,2.5,1.25,0.63,0.08,0.045]
MID = [60.,28.,14.,7.,3.5,1.8,0.9,0.24,0.06,0.02]
SIEVES = [40.,20.,10.,5.,2.5,1.25,0.63,0.08,0.045]
FEED_PRESET = [0,8.37,21.99,29.08,18.32,14.15,5.48,1.70,0.50,0.45]
DEFAULT_CEMENT_TRANSITION_H = 24.
MAX_CEMENT_TRANSITION_H = 100_000.


def cement_transition_hours(cfg: dict) -> float:
    value = cfg.get('cement_transition_h', DEFAULT_CEMENT_TRANSITION_H)
    if type(value) not in (int, float) or not 0 <= value <= MAX_CEMENT_TRANSITION_H:
        raise ValueError(f'Время смены марки должно быть числом от 0 до {MAX_CEMENT_TRANSITION_H:g} ч')
    return float(value)


def media_row(drum: int, chamber: int, size_mm: float, tons: float,
              kind: str = "Шары", material: str = "Сталь", aspect: float = 1.0) -> dict:
    return dict(drum=drum, chamber=chamber, type=kind, material=material,
                diameter_mm=float(size_mm), initial_t=float(tons), aspect=float(aspect))


def default_config() -> dict:
    """Пример для одного барабана с двумя камерами; свойства клинкера условные."""
    rows = []
    for size, tons in [(90,3.0),(80,20.82),(70,23.0),(60,25.175),(50,18.0),(40,0)]:
        if tons: rows.append(media_row(1,1,size,tons))
    for size, tons in [(50,4),(40,18),(30,30),(25,30),(20,14),(17,9)]:
        rows.append(media_row(1,2,size,tons,"Цильпебс"))
    return dict(
        mills=[dict(name="Мельница №3", diameter_m=4.0, length_m=13.4,
                    rpm=16.0, power_kw=2400.0, diaphragm_m=0.5,
                    chambers=[dict(length_m=6.265,diameter_m=4.0),dict(length_m=6.635,diameter_m=4.0)])],
        media=rows,
        throughput_mode="Измеренная подача, т/ч", fresh_feed_tph=72.0,
        measured_total_t=720.0, measured_hours=10.0,
        specific_energy_kwh_t=32.0, recycle_ratio=0.0,
        material_hold_t=18.0, feed_bulk_density=DEFAULT_DENSITY,
        abrasion_factor=1.0, moisture_pct=0.8, temperature_c=95.,
        work_index_kwh_t=None, bond_test=None,
        grindability=1.0, feed_fraction=list(FEED_PRESET), sieves_mm=[40.,20.,10.,5.,2.5,1.25,.63,.08,.045],
        wear_g_t=90.0, delta=0.0, wear_ref_rpm_fraction=0.76,
        power_exponent=0.45, speed_exponent=0.7, loading_exponent=0.35, feed_coarseness_exponent=0.2, hardness_exponent=0.25,
        retention_mm=7.0, wear_reference_fill=0.30,
        selection_rate_h=30., fines_attrition_rate_h=1.2,
        segregation_strength=.65, segregation_width=.22, segregation_tau_h=12.,
        screen_capacity_tph=100., screen_clog_ratio=1., blaine_calibration=1.,
        horizon_h=1000., step_h=10., reload_threshold_pct=3.0,
        manual_reloads=[]
    )


def canonical_hour(hour: float) -> float:
    """One time resolution for grids and events: nine decimal places in hours."""
    return round(float(hour), 9)


def validate(cfg: dict, *, check_schedule_horizon: bool = True) -> None:
    cement_transition_hours(cfg)
    if len(cfg.get("mills",[])) != 1:
        raise ValueError("В модели предусмотрен один барабан с одной или двумя камерами")
    for d, mill in enumerate(cfg["mills"], 1):
        if not isinstance(mill.get("name", ""), str):
            raise ValueError("Название мельницы должно быть текстом")
        if not 1 <= mill["diameter_m"] <= 10 or not 1 <= mill["length_m"] <= 50:
            raise ValueError(f"Барабан {d}: проверьте диаметр и длину")
        if not 0 < mill["rpm"] <= 40 or not 0 <= mill["power_kw"] <= 30000:
            raise ValueError(f"Барабан {d}: некорректные обороты или мощность")
        if len(mill["chambers"]) not in (1,2):
            raise ValueError("В барабане должна быть одна или две камеры")
        lengths = sum(ch["length_m"] for ch in mill["chambers"])
        diaphragm = (len(mill["chambers"])-1)*mill["diaphragm_m"]
        if any(ch["length_m"] <= 0 for ch in mill["chambers"]):
            raise ValueError(f"Барабан {d}: длина камеры должна быть положительной")
        for ch in mill["chambers"]:
            effective_d = ch.get("diameter_m",mill["diameter_m"])
            if not (0 < effective_d <= mill["diameter_m"]):
                raise ValueError("Внутренний диаметр камеры должен быть > 0 и не больше диаметра барабана")
        if abs(lengths+diaphragm-mill["length_m"]) > 0.011:
            raise ValueError(f"Барабан {d}: сумма длин камер и перегородок должна равняться длине барабана")
    for x in cfg["media"]:
        if x["material"] not in MATERIALS or x["type"] not in ("Шары", "Цильпебс"):
            raise ValueError("Неизвестный материал или тип мелющего тела")
        di, ch = int(x["drum"]), int(x["chamber"])
        if di != 1 or ch < 1 or ch > len(cfg["mills"][0]["chambers"]):
            raise ValueError("Фракция привязана к несуществующей камере")
        if x["diameter_mm"] <= 0 or x["initial_t"] < 0 or x.get("aspect",1) <= 0:
            raise ValueError("Проверьте размер и массу фракций")
    sieves=cfg.get("sieves_mm",SIEVES)
    if not sieves or len(sieves)>20 or any(not isinstance(x,(int,float)) or not math.isfinite(x) or not 0.01<=x<=80 for x in sieves) or len(sieves)!=len(set(sieves)):
        raise ValueError("Выберите от 1 до 20 разных сит в диапазоне 0,01–80 мм")
    for rr in cfg.get("manual_reloads",[]):
        hour = float(rr.get("hour", 0.))
        if not math.isfinite(hour) or hour < 0:
            raise ValueError("Час догрузки должен быть конечным и неотрицательным")
        if check_schedule_horizon and canonical_hour(hour) > canonical_hour(cfg['horizon_h']):
            raise ValueError(f"Догрузка на {hour:g} ч за пределами отрезка 0–{cfg['horizon_h']:g} ч.")
        if int(rr.get("drum", 1))!=1 or int(rr["chamber"])>len(cfg["mills"][0]["chambers"]) or int(rr["chamber"])<1:
            raise ValueError("Догрузка должна относиться к существующей камере одного барабана")
        if rr["tons"]<=0 or rr["diameter_mm"]<=0 or rr["type"] not in ("Шары","Цильпебс") or rr["material"] not in MATERIALS:
            raise ValueError("Неверная масса, диаметр, тип или материал догрузки")
        if not piece_count(rr, rr["tons"]):
            raise ValueError('Масса догрузки меньше массы, требуемой хотя бы для одного тела')
    if not 0.01 <= cfg["step_h"] <= 1000 or not 0 <= cfg["horizon_h"] <= 100000:
        raise ValueError("Неверный шаг или горизонт расчёта")
    if cfg["recycle_ratio"] < 0 or cfg["material_hold_t"] <= 0:
        raise ValueError("Возврат сепаратора и запас материала должны быть корректными")
    if len(cfg["feed_fraction"]) != 10 or sum(cfg["feed_fraction"]) <= 0 or any(x<0 for x in cfg["feed_fraction"]):
        raise ValueError("Некорректный гранулометрический состав входного материала")
    if (not math.isfinite(cfg["wear_g_t"]) or cfg["wear_g_t"] < 0
            or cfg["abrasion_factor"] <= 0 or not -1 <= cfg["delta"] <= 3):
        raise ValueError("Некорректные коэффициенты износа")
    if cfg["retention_mm"] < 0:
        raise ValueError("Диаметр выбраковки должен быть ≥ 0")
    if cfg.get('work_index_kwh_t') is not None:
        wi=cfg['work_index_kwh_t']
        if isinstance(wi,bool) or not isinstance(wi,(int,float)) or not math.isfinite(wi) or wi<=0:
            raise ValueError('Лабораторный индекс Бонда должен быть положительным')
    lab_bond_from_config(cfg)
    _ = throughput(cfg)
    schedule=cfg.get('throughput_schedule',[])
    if not isinstance(schedule,list) or len(schedule)>100:
        raise ValueError('График подачи: максимум 100 строк')
    times=set()
    for row in schedule:
        if not isinstance(row,dict):raise ValueError('График подачи: неверная строка')
        t,q=row.get('hour'),row.get('tph')
        if (isinstance(t,bool) or not isinstance(t,(int,float)) or not math.isfinite(t)
                or t < 0 or (check_schedule_horizon and canonical_hour(t) > canonical_hour(cfg['horizon_h']))):
            raise ValueError('Час изменения подачи должен попадать в период прогноза')
        if t in times:raise ValueError('Часы изменений подачи не должны повторяться')
        times.add(t)
        if isinstance(q,bool) or not isinstance(q,(int,float)) or not math.isfinite(q) or not 0<q<=20000:
            raise ValueError('Подача на временном участке должна быть >0 и ≤20000 т/ч')


def throughput(cfg:dict) -> dict:
    mode = cfg["throughput_mode"]
    if mode == "Измеренная подача, т/ч":
        q = float(cfg["fresh_feed_tph"])
    elif mode == "Масса / время":
        if cfg["measured_hours"] <= 0: raise ValueError("Время измерения должно быть >0")
        q = cfg["measured_total_t"] / cfg["measured_hours"]

    else:
        raise ValueError("Неизвестный способ определения производительности")
    if not math.isfinite(q) or q <= 0 or q > 20000: raise ValueError("Производительность должна быть >0 и <20000 т/ч")
    return {"product_tph":q,"mill_feed_tph":q*(1+cfg["recycle_ratio"]),
            "operating_specific_energy":sum(m["power_kw"] for m in cfg["mills"])/q}


def throughput_at(cfg:dict, hour:float) -> float:
    """Заданная подача в данный момент; без выдуманной связи с износом."""
    q=throughput(cfg)['product_tph']
    for row in sorted(cfg.get('throughput_schedule',[]),key=lambda r:r['hour']):
        if canonical_hour(row['hour']) > canonical_hour(hour):break
        q=float(row['tph'])
    return q


def config_at_time(cfg:dict, hour:float) -> dict:
    """Для качества продукта используем Q соответствующего периода."""
    out=deepcopy(cfg)
    out['throughput_mode']='Измеренная подача, т/ч'
    out['fresh_feed_tph']=throughput_at(cfg,hour)
    return out


def volume_m3(mill: dict, chamber: int) -> float:
    return math.pi*mill["chambers"][chamber-1].get("diameter_m",mill["diameter_m"])**2/4*mill["chambers"][chamber-1]["length_m"]


def mass_kg(row:dict, diameter:float) -> float:
    d = diameter/1000
    volume = math.pi*d**3/6 if row["type"]=="Шары" else math.pi*d**3/4*row.get("aspect",1.0)
    return volume * MATERIALS[row["material"]]["rho"]


def piece_count(row: dict, tons: float, diameter: float | None = None) -> int:
    """Ближайшее целое число тел для заданной массы; правило half-up.

    Масса возвращается к точному количеству тел, не наоборот.
    """
    each = mass_kg(row, row['diameter_mm'] if diameter is None else diameter)
    if each <= 0:
        raise ValueError('Масса одного мелющего тела должна быть положительной')
    if not math.isfinite(float(tons)) or float(tons) < 0:
        raise ValueError('Масса загрузки должна быть конечной и неотрицательной')
    return max(0, int(math.floor(float(tons) * 1000.0 / each + 0.5)))


def mass_for_count_t(row: dict, count: int, diameter: float | None = None) -> float:
    """Фактическая масса строго целого количества штук, т."""
    if isinstance(count, bool) or not isinstance(count, int) or count < 0:
        raise ValueError('Количество мелющих тел должно быть целым неотрицательным числом')
    return count * mass_kg(row, row['diameter_mm'] if diameter is None else diameter) / 1000.0


def surface_m2(row:dict, diameter:float) -> float:
    d = diameter/1000
    return math.pi*d*d if row["type"]=="Шары" else math.pi*d*d*(row.get("aspect",1.0)+0.5)


def initial_cohorts(cfg:dict) -> list[dict]:
    out=[]
    for i,row in enumerate(cfg["media"]):
        if row["initial_t"] <= 0: continue
        count = piece_count(row, row['initial_t'])
        if count == 0:
            continue
        actual_kg = mass_for_count_t(row, count) * 1000.0
        out.append({**deepcopy(row),"id":i,"batch":0,"n":count,
                    "d":row["diameter_mm"],"d0":row["diameter_mm"],
                    "initial_kg":actual_kg,"cumulative_loss_kg":0.0})
    return out


def cohort_mass(c:dict)->float:
    return c["n"]*mass_kg(c,c["d"])


def chamber_info(cfg:dict, cohorts:list[dict]) -> list[dict]:
    out=[]
    for i,m in enumerate(cfg["mills"],1):
        for j,ch in enumerate(m["chambers"],1):
            sub=[c for c in cohorts if c["drum"]==i and c["chamber"]==j and c["d"]>0]
            mass=sum(cohort_mass(c) for c in sub)
            solid=sum(cohort_mass(c)/MATERIALS[c["material"]]["rho"] for c in sub)
            # Более плотная укладка цильпебса и смешанной загрузки — упрощение
            p = 0.62 if sub and sum(cohort_mass(c) for c in sub if c["type"]=="Цильпебс")/max(mass,1)>0.5 else 0.585
            jfill=solid/p/volume_m3(m,j)
            out.append(dict(drum=i,chamber=j,length_m=ch["length_m"],diameter_m=ch.get("diameter_m",m["diameter_m"]),
                            rpm=m["rpm"],power_kw=m["power_kw"],volume_m3=volume_m3(m,j),
                            fill_j=jfill, mass_t=mass/1000,
                            mean_d_mm=sum(cohort_mass(c)*c["d"] for c in sub)/max(mass,1e-9),
                            cohorts=sub))
    return out


def check_capacity(chambers):
    """Физическая вместимость отличается от рекомендуемого диапазона заполнения."""
    for ch in chambers:
        if ch['fill_j'] > 1. + 1e-10:
            raise ValueError(f"Камера {ch['chamber']} переполнена ({100*ch['fill_j']:.2f}%). "
                             'Проверьте внутренний диаметр, длину и массу мелющих тел.')


def factors(cfg:dict, cohort:dict, chambers:list[dict]) -> float:
    """Эмпирические множители: обязательно подгоняются по заводским данным."""
    mill=cfg["mills"][cohort["drum"]-1]
    ch=next(x for x in chambers if x["drum"]==cohort["drum"] and x["chamber"]==cohort["chamber"])
    crit=42.3/math.sqrt(ch["diameter_m"])
    frac=mill["rpm"]/crit
    speed=(max(frac,.01)/cfg["wear_ref_rpm_fraction"])**cfg["speed_exponent"]
    fill=(max(ch["fill_j"],0.01)/cfg["wear_reference_fill"])**cfg["loading_exponent"]
    # Мощность на единицу суммарной массы шаровой загрузки, кВт/т
    power_ratio=(max(mill["power_kw"],1)/(max(1,ch["mass_t"])*len(mill["chambers"]))) / 13.0
    power=max(0.1,power_ratio)**cfg["power_exponent"]
    wet=1.0 + 0.08*min(max(cfg["moisture_pct"],0),10)/2.0
    heat=1+0.001*max(0,cfg["temperature_c"]-95)
    chamber_factor=1.10 if cohort["chamber"]==1 else 0.92
    def geo_mean(sizes, fractions):
        return math.exp(sum(p*math.log(max(d,.02)) for d,p in zip(sizes,fractions))/max(sum(fractions),1e-12))
    dfeed=geo_mean(MID,cfg["feed_fraction"])
    dref=geo_mean(MID,FEED_PRESET)
    feed=max(.5,min(2.0,dfeed/dref))**cfg.get("feed_coarseness_exponent",0.0)
    hard=(1.0/max(cfg["grindability"],.1))**cfg.get("hardness_exponent",0.0)
    return (cfg["abrasion_factor"]*speed*fill*power*wet*heat*chamber_factor*feed*hard*
            MATERIALS[cohort["material"]]["k"]*
            (1.08 if cohort["type"]=="Цильпебс" else 1.0))


def make_weights(cfg:dict, cohorts:list[dict], chambers:list[dict], use_factors=True) -> list[float]:
    ref_d=50.0
    out=[]
    for c in cohorts:
        if c["d"] <= cfg["retention_mm"]:out.append(0.0);continue
        w=c["n"]*surface_m2(c,c["d"])*(c["d"]/ref_d)**cfg["delta"]
        if use_factors: w*=factors(cfg,c,chambers)
        out.append(w)
    return out


def fractions_at(cohorts:list[dict], hours:float)->tuple[dict,dict]:
    """Агрегированный актуальный диаметр/масса каждой номинальной фракции."""
    grouped={}
    for c in cohorts:
        key=f"Б{c['drum']}К{c['chamber']} · {c['type']} · {c['material']} · Ø{c['d0']:g}"
        r=grouped.setdefault(key,{"mass":0.0,"d_times_mass":0.0})
        m=cohort_mass(c)
        r["mass"]+=m
        r["d_times_mass"]+=c["d"]*m
    diam={"Наработка, ч":hours}
    mass={"Наработка, ч":hours}
    for key,v in grouped.items():
        diam[key]=v["d_times_mass"]/v["mass"] if v["mass"]>0 else 0.
        mass[key]=v["mass"]/1000
    return diam,mass


def wear_rates(cfg, cohorts, infos, reference_weight, product_tph, state=None):
    """Контактный и абразивный износ каждой партии, кг/ч.

    Запас материала в ячейках взвешивается по фактическому распределению
    массы данной партии; равномерный опорный запас даёт множитель 1.
    """
    if reference_weight <= 0:
        raise ValueError('Опорный вес износа должен быть положительным')
    weights = np.asarray(make_weights(cfg, cohorts, infos), dtype=float)
    exposure = np.ones(len(cohorts))
    if state is not None:
        stocks = transient._stocks(state, infos)
        total_v = sum(z['volume_m3'] for z in infos)
        hold_ref = float(cfg['material_hold_t'])
        indices = {id(c): i for i,c in enumerate(cohorts)}
        offset = 0
        for info in infos:
            x, sub, mass, _ = spatial.zone_charge(cfg, info, mass_kg, MATERIALS)
            k = len(x)
            target = hold_ref * info['volume_m3'] / total_v / k
            relative = stocks[offset:offset+k].sum(axis=1) / target
            if sub:
                averages = relative @ mass / np.maximum(mass.sum(axis=0), 1e-12)
                for c, value in zip(sub, averages):
                    exposure[indices[id(c)]] = value
            offset += k
    contact = spatial.parameter(cfg,'wear_contact_fraction',.1,0,1)
    reference_q = spatial.parameter(cfg,'wear_contact_reference_tph',72.,0,20000)
    return (cfg['wear_g_t']/1000 * weights/reference_weight *
            ((1-contact)*max(0.,product_tph)*exposure + contact*reference_q))


def coefficient_at(cfg:dict, cohorts:list[dict], W_ref:float, hours:float)->dict:
    """Расчётный удельный расход (г/т выпуска); при нулевом выпуске не определён."""
    state=cfg.get('_material_state')
    q=(state['last_out_tph']/(1+cfg['recycle_ratio']) if state is not None
       else throughput_at(cfg,hours))
    rates=wear_rates(cfg,cohorts,chamber_info(cfg,cohorts),W_ref,q,state)
    out={"Наработка, ч":hours}
    for c,w in zip(cohorts,rates):
        key=f"Б{c['drum']}К{c['chamber']} · {c['type']} · {c['material']} · Ø{c['d0']:g}"
        out[key]=out.get(key,0)+float(w)*1000/q if q>1e-12 else float('nan')
    out["Вся загрузка, г/т"]=float(rates.sum())*1000/q if q>1e-12 else float('nan')
    return out


def snapshot(cohorts:list[dict], cfg:dict, t:float, cumulative_prod:float, cumulative_wear:float, q:float) -> dict:
    cinfo=chamber_info(cfg,cohorts)
    d={"hours":float(t),"production_t":float(cumulative_prod),
       "Производительность, т/ч":float(q),
       "loss_t":float(cumulative_wear/1000),"total_media_t":sum(cohort_mass(c) for c in cohorts)/1000}
    for info in cinfo:
        key=f"Б{info['drum']}К{info['chamber']}"
        d[key+" масса, т"]=info["mass_t"]
        d[key+" J, %"]=info["fill_j"]*100
        d[key+" Dср, мм"]=info["mean_d_mm"]
    return d


def advance_wear(cfg, cohorts, ref_w, start, end):
    """Продвинуть запас материала, сито и износ. Возвращает (износ, кг; выпуск, т)."""
    dt=end-start
    if dt<=0 or cfg['mills'][0]['rpm']<=0:
        return 0.,0.
    operating={**cfg,'throughput_mode':'Измеренная подача, т/ч','fresh_feed_tph':throughput_at(cfg,start)}
    infos=chamber_info(cfg,cohorts)
    state,gross_produced=transient.advance(operating,infos,throughput(operating)['mill_feed_tph'],mass_kg,MATERIALS,cfg.get('_material_state'),dt)
    cfg['_material_state']=state
    produced=gross_produced/(1+cfg['recycle_ratio'])
    q=produced/dt
    tau=spatial.parameter(cfg,'segregation_tau_h',12.,.01,10000)
    rates=wear_rates(cfg,cohorts,infos,ref_w,q,state)
    wear=0.
    for c,w in zip(cohorts,rates):
        if w<=0 or c['n']<=0:
            continue
        old=cohort_mass(c)
        if old<=0:
            continue
        old_d=c['d']
        loss=min(old,float(w)*dt)
        c['cumulative_loss_kg']+=loss
        wear+=loss
        c['d']=old_d*(max(0.,old-loss)/old)**(1/3)
        # Точное решение релаксации при линейном изменении D за интервал.
        delta_d=old_d-c['d']
        decay=math.exp(-dt/tau)
        c['seg_d']=c['d']+delta_d*tau/dt*(-math.expm1(-dt/tau))+(c.get('seg_d',old_d)-old_d)*decay
        if c['d']<=cfg['retention_mm']:
            c['removed_kg']=c.get('removed_kg',0.)+cohort_mass(c)
            c['n']=0
    return wear,produced


def simulate_wear(cfg:dict, *, initial_state=None, cancelled=None) -> dict:
    validate(cfg)
    cfg=deepcopy(cfg)
    cfg.pop('_material_state',None)
    base_q=throughput(cfg)["product_tph"]
    if initial_state is not None and cfg['horizon_h']!=0:
        raise ValueError('Перенос состояния в обзор допустим только для текущего среза')
    cohorts=initial_cohorts(cfg) if initial_state is None else deepcopy(initial_state['cohorts'])
    if initial_state is not None:
        cfg['_material_state']=deepcopy(initial_state['material_state'])
    if not cohorts:raise ValueError("Нужно добавить хотя бы одну фракцию мелющих тел")
    baseline=chamber_info(cfg,cohorts)
    check_capacity(baseline)
    # Поверхность ЗДОРОВОЙ стартовой загрузки — опорная для GMCR (г/т).
    ref_weights=make_weights(cfg,cohorts,baseline,use_factors=False)
    w_ref=sum(ref_weights) if initial_state is None else float(initial_state['reference_weight'])
    if w_ref<=0: raise ValueError("Нет мелющих тел выше диаметра выбраковки")
    initial_mass=sum(cohort_mass(c) for c in cohorts)
    hist=[]
    state_history=[]
    diam_history=[]
    fraction_mass_history=[]
    coefficient_history=[]
    events=[]
    scheduled=sorted(cfg.get("manual_reloads",[]),key=lambda v:canonical_hour(v.get("hour",0)))
    scheduled_index=0
    loss_sum=0.0 if initial_state is None else 1000*float(initial_state['wear_cumulative_t'])
    horizon=float(cfg["horizon_h"])
    steps=max(1,math.ceil(horizon/max(cfg["step_h"],horizon/400 if horizon else .01)))
    grid={0.,canonical_hour(horizon)}
    grid.update(canonical_hour(horizon*k/steps) for k in range(1,steps))
    grid.update(canonical_hour(r['hour']) for r in scheduled if 0<r['hour']<horizon)
    grid.update(canonical_hour(r['hour']) for r in cfg.get('throughput_schedule',[]) if 0<r['hour']<horizon)
    times=sorted(grid)
    production_sum=0. if initial_state is None else float(initial_state['production_t'])
    for index,t0 in enumerate(times):
        if cancelled is not None and cancelled():
            raise InterruptedError('Расчёт износа отменён')
        # Добавленные тела — новая партия с НАЧАЛЬНЫМ диаметром
        group_start = scheduled_index
        while scheduled_index<len(scheduled) and canonical_hour(scheduled[scheduled_index].get("hour",0))<=t0:
            rr=scheduled[scheduled_index];scheduled_index+=1
            if rr.get("tons",0)<=0:continue
            row=media_row(int(rr.get("drum", 1)),int(rr["chamber"]),float(rr["diameter_mm"]),float(rr["tons"]),rr["type"],rr["material"],float(rr.get("aspect",1)))
            number = piece_count(row, row['initial_t'])
            if number == 0:
                continue
            actual_t = mass_for_count_t(row, number)
            cohorts.append({**row,"initial_t":actual_t,"id":len(cohorts),"batch":scheduled_index,"n":number,"d":row["diameter_mm"],"d0":row["diameter_mm"],"initial_kg":actual_t*1000,"cumulative_loss_kg":0})
            events.append({"hour":t0,**row,"tons":actual_t,"count":number})
        if scheduled_index != group_start:
            check_capacity(chamber_info(cfg, cohorts))
        # Every boundary snapshot is post-event, including 0 and the horizon.
        ensure_material_state(cfg,cohorts,t0)
        quality=quality_at(config_at_time(cfg,t0),cohorts,samples=1)
        Q=quality['product_tph']
        row=snapshot(cohorts,cfg,t0,production_sum,loss_sum,Q)
        row.update(clog_fraction=quality['clog_fraction'],requested_product_tph=quality['requested_product_tph'],
                   material_hold_t=quality['material_hold_t'],retained_t=quality['retained_t'],
                   actual_feed_tph=quality['mill_feed_tph'],quality_available=quality['quality_available'])
        hist.append(row)
        state_history.append(dict(hour=t0,cohorts=deepcopy(cohorts),material_state=deepcopy(cfg.get('_material_state'))))
        dh,mh=fractions_at(cohorts,t0)
        diam_history.append(dh)
        fraction_mass_history.append(mh)
        coefficient_history.append(coefficient_at(cfg,cohorts,w_ref,t0))
        if index == len(times)-1:
            break
        t1=times[index+1]
        dt=t1-t0
        worn,produced=advance_wear(cfg,cohorts,w_ref,t0,t1)
        loss_sum+=worn
        production_sum+=produced
    # строка на каждую исходную фракцию: накопленные массы, а не только первый cohort
    result=[]
    for c in cohorts:
        initial=c["initial_kg"];final=cohort_mass(c)
        result.append({"Барабан":c["drum"],"Камера":c["chamber"],"Тип":c["type"],
                       "Материал":c["material"],"Ø ном., мм":c["d0"],"Ø текущ., мм":c["d"],
                       "Начальная масса, т":initial/1000,"Текущая масса, т":final/1000,
                       "Истирание, т":c["cumulative_loss_kg"]/1000,"Выбраковано, т":c.get("removed_kg",0)/1000,
                       "Износ, %":(1-final/max(initial,1e-9))*100,
                       "Партия":c.get("batch",0),"Количество, шт":c["n"]})
    return {"config":{k:v for k,v in cfg.items() if k!='_material_state'},"material_state":cfg.get('_material_state'),"rows":hist,"cohorts":cohorts,"cohort_results":result,
            "initial_media_t":initial_mass/1000,"total_wear_t":loss_sum/1000,"reload_events":events,
            "state_history":state_history,"reference_weight":w_ref,
            "diameter_history":diam_history,"fraction_mass_history":fraction_mass_history,
            "coefficient_history":coefficient_history,
            "throughput":{**throughput(cfg),"requested_product_tph":base_q,"product_tph":hist[-1]['Производительность, т/ч'],
                          "mill_feed_tph":hist[-1]['actual_feed_tph'],
                          "average_product_tph":(production_sum/horizon if horizon>0 else hist[-1]['Производительность, т/ч']),
                          "total_production_t":production_sum}}


def state_at_hour(run, hour):
    """Точное состояние на границе или частичный шаг от последнего снимка."""
    hour=float(hour)
    if not math.isfinite(hour) or not 0<=hour<=run['rows'][-1]['hours']:
        raise ValueError('Наработка вне рассчитанного периода')
    start=next(s for s in reversed(run['state_history']) if s['hour']<=hour)
    cfg=deepcopy(run['config'])
    cohorts=deepcopy(start['cohorts'])
    cfg['_material_state']=deepcopy(start['material_state'])
    if hour>start['hour']:
        advance_wear(cfg,cohorts,run['reference_weight'],start['hour'],hour)
    return config_at_time(cfg,hour),cohorts


def recommends(cfg:dict, run:dict) -> list[dict]:
    by_group={}
    for c in run["cohorts"]:
        key=(c["drum"],c["chamber"],c["type"],c["material"],c["d0"],c.get("aspect",1))
        agg=by_group.setdefault(key,{"nominal_kg":0,"live_kg":0})
        agg["nominal_kg"]+=c["initial_kg"]
        agg["live_kg"]+=cohort_mass(c)
    out=[]
    for key, d in by_group.items():
        deficit=d["nominal_kg"]-d["live_kg"]
        pct=100*deficit/max(d["nominal_kg"],1e-9)
        if pct < cfg["reload_threshold_pct"] or deficit<=0:continue
        dr,ch,typ,mat,diam,asp=key
        piece_kg=mass_kg(dict(type=typ,material=mat,aspect=asp),diam)
        num=math.ceil(deficit/piece_kg)
        out.append({"Барабан":dr,"Камера":ch,"Тип":typ,"Материал":mat,
                    "Ø, мм":diam,"Потеря массы, т":deficit/1000,"Износ, %":pct,
                    "Догрузить, шт":num,"Догрузить, т":num*piece_kg/1000,
                    "Рекомендация":"Массовый дефицит, не технологический план; используйте прогноз догрузки"})
    return sorted(out,key=lambda x:(x["Барабан"],x["Камера"],-x["Ø, мм"]))


def cumulative_residue(comp:list[float], sieve:float) -> float:
    ret=0
    for i,c in enumerate(comp):
        if sieve<=LO[i]:ret+=c
        elif sieve<HI[i]:
            ret+=c*(math.log(HI[i])-math.log(sieve))/(math.log(HI[i])-math.log(LO[i]))
    return ret


def fragmentation(i:int)->list[float]:
    b=[0.] * 10
    for j in range(i+1,10): b[j]=0.55**(j-i-1)+(0.05 if j==9 else 0.0)
    s=sum(b)
    return [v/s if s else 0 for v in b]


def gauss(x:float,y:float,sd:float)->float:
    return math.exp(-((x-y)/max(sd,1e-9))**2)


def media_impact(cohorts:list[dict], grain_mm:float)->float:
    total=sum(cohort_mass(c) for c in cohorts)
    if total<=0:return 0.0
    dopt=min(26*math.sqrt(grain_mm),100)
    s=0.0
    for c in cohorts:
        if c["d"]<=0:continue
        sig=(.9 if c["d"]>dopt else .35)*dopt
        s+=cohort_mass(c)*MATERIALS[c["material"]]["grind"]*gauss(c["d"],dopt,sig)
    return s/total


def size_at_pass_percent(comp:list[float], passing_pct:float=80.0) -> float:
    """Размер в мкм из модельных интервальных фракций, с лог-интерполяцией."""
    if not 0 < passing_pct < 100: raise ValueError("Доля прохода должна быть от 0 до 100%")
    total=sum(comp)
    if total<=0: raise ValueError("Пустой гранулометрический состав")
    threshold=100.0-passing_pct
    lo,hi=0.01,80.0
    for _ in range(80):
        mid=math.sqrt(lo*hi)
        ret=100*cumulative_residue(comp,mid)/total
        if ret>threshold:lo=mid
        else:hi=mid
    return math.sqrt(lo*hi)*1000.0


def laboratory_bond_index(test:dict) -> float:
    """Wi лаборатории (кВт·ч/метрическую тонну) по стандартному тесту Бонда.

    P1 -- замыкающее сито, мкм; Gpr -- вновь образованный проход, г/оборот;
    F80/P80 -- характеристики *лабораторной* пробы, не мельничной диаграммы.
    Исходная формула 44.5 даёт кВт·ч на короткую тонну (2000 lb):
    перевод в кВт·ч/метрическую тонну = × 1.10231131.
    """
    if not isinstance(test,dict):
        raise ValueError('Результат лабораторного теста Бонда должен быть объектом JSON')
    keys=('closing_sieve_um','gpr_g_rev','f80_um','p80_um')
    try:
        p1,gpr,f80,p80=(float(test[k]) for k in keys)
    except (KeyError,TypeError,ValueError) as exc:
        raise ValueError('Для теста Бонда нужны closing_sieve_um, gpr_g_rev, f80_um, p80_um') from exc
    if not all(math.isfinite(x) and x>0 for x in (p1,gpr,f80,p80)) or p80>=f80:
        raise ValueError('Неверные лабораторные данные Бонда: значения > 0, F80 > P80')
    term=10/math.sqrt(p80)-10/math.sqrt(f80)
    return 44.5 / (p1**0.23 * gpr**0.82 * term) * 1.10231131


def lab_bond_from_config(cfg:dict) -> tuple[float|None,str]:
    """Измеренный до помола Wi, либо расчёт по импортированному протоколу.

    Не использовать операционный Wi или грансостав мельницы для подмены теста.
    """
    test=cfg.get('bond_test')
    if test is not None:
        return laboratory_bond_index(test),'рассчитан по протоколу испытания'
    value=cfg.get('work_index_kwh_t')
    if value is not None:
        return float(value),'импортирован лабораторный результат'
    return None,'лабораторный протокол не загружен'


def operating_bond_index(power_kw:float,product_tph:float,f80_um:float,p80_um:float) -> float|None:
    """Эксплуатационный Wi, НЕ лабораторный Bond Ball Mill Work Index."""
    if min(power_kw,product_tph,f80_um,p80_um)<=0 or p80_um>=f80_um:return None
    denom=10*(1/math.sqrt(p80_um)-1/math.sqrt(f80_um))
    return (power_kw/product_tph)/denom if denom>0 else None

def ensure_material_state(cfg,cohorts,hour):
    if cfg.get('_material_state') is None:
        operating=config_at_time(cfg,hour)
        cfg['_material_state']=transient.initial_state(operating,chamber_info(cfg,cohorts),
            throughput(operating)['mill_feed_tph'],mass_kg,MATERIALS)


def quality_at(cfg:dict, cohorts:list[dict], samples:int=14, *, state=None) -> dict:
    """Единый пространственный расчёт для графиков, симуляций и оптимизации."""
    if isinstance(samples,bool) or not isinstance(samples,int) or samples < 1:
        raise ValueError('Количество проб должно быть положительным целым числом')
    infos=chamber_info(cfg,cohorts)
    request=throughput(cfg)
    state=state if state is not None else cfg.get('_material_state')
    if state is None:
        state=transient.initial_state(cfg,infos,request['mill_feed_tph'],mass_kg,MATERIALS)
    result=transient.snapshot(cfg,infos,request['mill_feed_tph'],mass_kg,MATERIALS,state)
    points=result['points']
    product=result['product']
    available=product is not None and result['gross_tph']>1e-9
    effective=result['gross_tph']/(1+cfg['recycle_ratio'])
    active_length=sum(z['length_m'] for z in infos)
    sample_pts=[]
    for i in range(samples):
        x=active_length*(i+.5)/samples
        offset=0.
        for z in infos:
            if x<=z['length_m'] or z is infos[-1]:
                pos=offset+min(x,z['length_m'])
                chamber=z['chamber']
                break
            x-=z['length_m']
            offset+=z['length_m']+cfg['mills'][0]['diaphragm_m']
        comp=spatial.interpolate(points,chamber,pos)
        sample_pts.append({"Точка":i+1,"Расстояние по камерам, м":round(pos,3),
                           "Барабан":1,"Камера":chamber,
                           **{f"R{s:g}, %":round(spatial.residue(comp,s),3) if comp is not None else None
                              for s in sorted(cfg.get("sieves_mm",SIEVES),reverse=True)}})
    f80=size_at_pass_percent(cfg['feed_fraction'])
    final=spatial.collapse(product) if available else [0.]*len(CLASSES)
    p80=0.
    if available:
        lo,hi=float(spatial.EDGES[-1]),float(spatial.EDGES[0])
        for _ in range(45):
            mid=math.sqrt(lo*hi)
            if spatial.residue(product,mid)>20: lo=mid
            else: hi=mid
        p80=1000*math.sqrt(lo*hi)
    op_wi=operating_bond_index(cfg['mills'][0]['power_kw'],effective,f80,p80)
    # Конечные штрафные показатели сохраняют совместимость старых таблиц и поиска.
    # При отсутствии выпуска quality_available=False, это НЕ измерения цемента.
    return dict(samples=sample_pts,product_fractions=final,fine_product_fractions=product if available else None,f80_um=f80,p80_um=p80,
                operating_wi_kwh_t=op_wi,r008=spatial.residue(product,.08) if available else 100.,
                r0045=spatial.residue(product,.045) if available else 100.,
                blaine_proxy=spatial.blaine(product,cfg) if available else 0.,
                quality_available=available,product_tph=effective,
                requested_product_tph=request['product_tph'],
                charge_capacity_tph=result['charge_capacity_tph']/(1+cfg['recycle_ratio']),
                mill_feed_tph=result['feed_tph'],mill_out_tph=result['gross_tph'],clog_fraction=result['clog_fraction'],
                screen_capacity_tph=result['screen_capacity_tph'],screen_flow_tph=result['screen_flow_tph'],
                retained_t=result['retained_t'],material_hold_t=result['material_hold_t'],chamber_hold_t=result['chamber_hold_t'],
                residence_min=60*result['material_hold_t']/result['gross_tph'] if available else 0.,
                spatial_profile=points,chambers=infos)


def quality_over_time(cfg:dict, run:dict, max_points:int=16)->list[dict]:
    """Состояние между начал./кон. моделируем без догрузок в промежуточных точках.

    Для точек с догрузками требуется прогон симуляции до нужного часа — в demo по умолчанию
    используются только начальный и конечный составы, чтобы избежать ложной точности.
    """
    data=[]
    q=quality_at(cfg,initial_cohorts(cfg))
    data.append({"Наработка, ч":0.,"R0.08, %":q["r008"],"R0.045, %":q["r0045"],
                 "Блейн-прокси, см²/г":q["blaine_proxy"]})
    h=run["rows"][-1]["hours"]
    q=quality_at(config_at_time(cfg,h),run["cohorts"],state=run.get('material_state'))
    data.append({"Наработка, ч":h,"R0.08, %":q["r008"],"R0.045, %":q["r0045"],
                 "Блейн-прокси, см²/г":q["blaine_proxy"]})
    return data
