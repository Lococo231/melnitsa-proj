"""Импорт заводских диаграмм; пропуски не заменяются нулями."""
from __future__ import annotations
import io
import math
import re
from pathlib import Path
from zipfile import ZipFile
from datetime import date, datetime
from openpyxl import load_workbook

KEY = re.compile(r'^\s*(\d+)\s*;\s*(\d+(?:[.,]\d+)?)\s*;\s*[кk]\s*([12])\s*$',re.I)
SIEVE = re.compile(r'полны[йе]\s+остат\w*\s+на\s+сит\w*\s*(?:№\s*)?(\d+(?:[.,]\d+)?)',re.I)
LIMIT = 50*1024*1024


def _checked_zip(data):
    with ZipFile(io.BytesIO(data)) as z:
        if sum(f.file_size for f in z.infolist()) > LIMIT:
            raise ValueError('Слишком большой архив диаграмм')


def parse_xlsx(data, name='Диаграмма.xlsx'):
    _checked_zip(data)
    book = load_workbook(io.BytesIO(data),read_only=True,data_only=True)
    result = []
    try:
        for sheet in book:
            if (sheet.max_row or 0)>10000 or (sheet.max_column or 0)>200:
                raise ValueError('Таблица превышает допустимый размер')
            key_col = None
            columns = {}
            rows = []
            warnings = []
            seen = set()
            metadata = []
            for lineno,values in enumerate(sheet.iter_rows(values_only=True,max_row=sheet.max_row or 10000,max_col=sheet.max_column or 200),1):
                if key_col is None:
                    key_col = next((j for j,v in enumerate(values) if str(v).strip().lower()=='ключ разреза'),None)
                    if key_col is None:
                        if lineno>=30: break
                        continue
                    for j,value in enumerate(values):
                        match = SIEVE.search(str(value))
                        if match:
                            sieve = float(match[1].replace(',','.'))
                            if sieve<=0 or sieve in columns.values():
                                raise ValueError(f'{name}: неверная или повторная колонка сита')
                            columns[j] = sieve
                    if not columns:
                        raise ValueError(f'{name}: отсутствуют колонки полных остатков')
                    continue
                key = values[key_col]
                if key is None: continue
                match = KEY.fullmatch(str(key))
                if not match:
                    if isinstance(key,(datetime,date)):
                        metadata.append(key.isoformat()[:10])
                    elif isinstance(key,str) and ';' not in key:
                        metadata.append(key.strip())
                    else:
                        warnings.append(f'Строка {lineno}: не распознан ключ разреза {key!r}')
                    continue
                number,position,chamber = int(match[1]),float(match[2].replace(',','.')),int(match[3])
                ident = number,position,chamber
                if ident in seen: raise ValueError(f'{name}: повторная проба {key}')
                seen.add(ident)
                residues = {}
                for j,sieve in columns.items():
                    v = values[j]
                    if v is None or str(v).strip()=='': continue
                    try: v = float(str(v).replace(',','.'))
                    except (ValueError,TypeError):
                        warnings.append(f'Строка {lineno}, R{sieve:g}: нечисловое значение')
                        continue
                    if not math.isfinite(v) or not 0<=v<=100:
                        warnings.append(f'Строка {lineno}, R{sieve:g}: значение вне 0–100%')
                        continue
                    residues[sieve] = v
                ordered = [residues[s] for s in sorted(residues,reverse=True)]
                if any(b<a-.05 for a,b in zip(ordered,ordered[1:])):
                    warnings.append(f'Проба {number}: нарушен порядок полных остатков')
                rows.append(dict(number=number,position_m=position,chamber=chamber,residues=residues))
            if rows:
                result.append(dict(name=name, sheet=sheet.title, rows=rows, metadata=metadata, warnings=warnings))
    finally:
        book.close()
    if not result: raise ValueError(f'{name}: не найдены диаграммы с ключом разреза')
    return result


def load_diagrams(path):
    path=Path(path)
    if path.stat().st_size>LIMIT: raise ValueError('Слишком большой файл диаграмм')
    data=path.read_bytes()
    if path.suffix.lower()=='.xlsx': return parse_xlsx(data,path.name)
    if path.suffix.lower()!='.zip': raise ValueError('Выберите XLSX или ZIP с диаграммами')
    _checked_zip(data)
    with ZipFile(io.BytesIO(data)) as z:
        names=[f for f in z.infolist() if not f.is_dir() and f.filename.lower().endswith('.xlsx')]
        if not 1<=len(names)<=25: raise ValueError('В ZIP должно быть от 1 до 25 файлов XLSX')
        return [d for f in names for d in parse_xlsx(z.read(f),Path(f.filename).name)]


def compare_diagram(diagram, profile):
    from spatial_model import interpolate, residue
    rows=[]
    errors={}
    missing=[]
    for sample in diagram['rows']:
        try: comp=interpolate(profile,sample['chamber'],sample['position_m'])
        except ValueError:
            missing.append(sample['number'])
            continue
        if comp is None:
            missing.append(sample['number'])
            continue
        for sieve,actual in sorted(sample['residues'].items(),reverse=True):
            predicted=residue(comp,sieve)
            error=predicted-actual
            errors.setdefault(sieve,[]).append(error*error)
            rows.append(dict(number=sample['number'],position_m=sample['position_m'],chamber=sample['chamber'],sieve=sieve,actual=actual,predicted=predicted,error=error))
    return dict(rows=rows,missing=missing,rmse={s:math.sqrt(sum(v)/len(v)) for s,v in errors.items()},
                counts={s:len(v) for s,v in errors.items()})


def spatial_rates(diagram):
    """Локальная двухскоростная оценка по измеренным остаткам, не калибровка PBM."""
    import numpy as np
    result=[]
    for chamber in sorted({p['chamber'] for p in diagram['rows']}):
        points=sorted((p for p in diagram['rows'] if p['chamber']==chamber),key=lambda p:p['position_m'])
        fine=max((.08,.045),key=lambda d:sum(.63 in p['residues'] and d in p['residues'] for p in points))
        valid=[p for p in points if .63 in p['residues'] and fine in p['residues'] and p['residues'][fine]>=p['residues'][.63]]
        if len(valid)<3: continue
        x=np.array([p['position_m']-valid[0]['position_m'] for p in valid])
        a=np.array([p['residues'][.63] for p in valid]); r=np.array([p['residues'][fine] for p in valid])
        b0=r[0]-a[0]
        lo=np.array([0.,0.]); hi=np.array([3.,3.]); best=None
        for _ in range(5):
            k1,k2=np.meshgrid(np.linspace(lo[0],hi[0],45),np.linspace(lo[1],hi[1],45),indexing='ij')
            k1=k1[...,None]; k2=k2[...,None]
            ea=np.exp(-k1*x); eb=np.exp(-k2*x)
            diff=k2-k1
            transfer=np.divide(ea-eb,diff,out=np.zeros_like(ea),where=np.abs(diff)>1e-9)
            transfer=np.where(np.abs(diff)>1e-9,transfer,x*ea)
            pa=a[0]*ea; pr=pa+b0*eb+k1*a[0]*transfer
            mse=((pa-a)**2+(pr-r)**2).mean(axis=-1)
            i,j=np.unravel_index(mse.argmin(),mse.shape)
            best=np.array([k1[i,j,0],k2[i,j,0]])
            width=(hi-lo)/22
            lo=np.maximum(0,best-width); hi=np.minimum(3,best+width)
        result.append(dict(chamber=chamber,fine_sieve=fine,k1=float(best[0]),k2=float(best[1]),
                           points=len(valid),rmse_coarse=float(np.sqrt(np.mean((pa[i,j]-a)**2))),
                           rmse_fine=float(np.sqrt(np.mean((pr[i,j]-r)**2)))))
    return result


def fit_kinetics(cfg,cohorts,diagram,*,cancelled=None):
    """Условная калибровка двух скоростей при заданных питании, геометрии и телах."""
    from model import quality_at
    cfg={k:v for k,v in cfg.items() if k!='_material_state'}
    measured=sum(len(p['residues']) for p in diagram['rows'])
    if measured<6:raise ValueError('Недостаточно измерений для оценки двух параметров')
    def evaluate(a,b):
        if cancelled is not None and cancelled():
            raise InterruptedError('Калибровка отменена')
        q=quality_at({**cfg,'selection_rate_h':a,'fines_attrition_rate_h':b},cohorts,samples=1)
        comp=compare_diagram(diagram,q['spatial_profile'])
        if comp['missing'] or len(comp['rows'])!=measured or not q['quality_available']:
            return float('inf'),comp
        # Каждое измеренное сито имеет одинаковый суммарный вес.
        return sum(v*v for v in comp['rmse'].values())/len(comp['rmse']),comp
    a=float(cfg.get('selection_rate_h',30.));b=float(cfg.get('fines_attrition_rate_h',1.2))
    initial,_=evaluate(a,b)
    best=(initial,a,b)
    tested=1
    for step in (4.,2.,1.4,1.15):
        _,a,b=best
        aa=sorted({max(.01,min(6000.,x)) for x in (a/step,a,a*step,30.)})
        bb=sorted({max(0.,min(6000.,x)) for x in (b/step,b,b*step,1.2)})
        for x in aa:
            for y in bb:
                score,_=evaluate(x,y);tested+=1
                if score<best[0]:best=(score,x,y)
    score,a,b=best
    if not math.isfinite(score):
        raise ValueError('Нет полного сопоставления проб с геометрией и состоянием материала. Проверьте метражи и питание.')
    _,comp=evaluate(a,b)
    return dict(selection_rate_h=a,fines_attrition_rate_h=b,rmse_before=math.sqrt(initial),
                rmse=math.sqrt(score),per_sieve=comp['rmse'],evaluated=tested)
