"""Текущие срезы и история завершённых отрезков; без скрытой симуляции."""
from __future__ import annotations
import math
import numpy as np
from PySide6.QtCore import QSignalBlocker, Qt, QTimer
from PySide6.QtWidgets import (QComboBox, QFrame, QHBoxLayout,
                               QLabel, QPushButton, QScrollArea, QSizePolicy, QTabWidget,
                               QTableWidget, QTableWidgetItem, QVBoxLayout, QWidget)
import production_ui
import workspace_ui
import timeline_ui
from operator_workflow_ui import journal_result, set_journal_archive
from spatial_model import EDGES, granulometry_rows, residue
from production_planning import PROFILES, profile_name
from shift_simulation import operation_day
from simulation_journal import history_rows, METRICS

def _fill(w,table,rows):
    if not rows:
        rows=[{'Состояние':'Нет данных'}]
    w._populate_result(table,rows,list(rows[0]))

QUALITY_KEYS=('r008','r0045','blaine_proxy')
INK='#dceaf2'
MUTED='#a9bece'
COLORS=('#66cbe1','#e9ad73','#95d6ad','#d4a4ef')
CLASS_LABELS=[f'{lo:g}–{hi:g}' for hi,lo in zip(EDGES[:-1],EDGES[1:])]


def _begin(panel):
    panel.figure.clear()
    panel.figure.set_layout_engine('constrained')
    panel._cursor_artists=[]
    panel._plot_layers.setCurrentWidget(panel.canvas)
    panel.canvas.show()


def _empty(panel,message):
    _begin(panel)
    ax=panel.figure.add_subplot(111)
    ax.text(.5,.5,message,ha='center',va='center',color=INK,transform=ax.transAxes,wrap=True)
    ax.set_axis_off()
    panel.time_controls.hide()
    panel.hour_readout.hide()
    panel.canvas.draw_idle()


def _bars(panel,ax,labels,values,title,unit,colors,precision=1,limit=None):
    panel.axis(ax,title,unit,'')
    y=np.arange(len(labels))
    ax.barh(y,values,color=colors,height=.58)
    ax.set_yticks(y,labels)
    ax.invert_yaxis()
    limit=max(max(values,default=0),1.) if limit is None else max(limit,1.)
    ax.set_xlim(0,limit*1.25)
    for i,value in enumerate(values):
        ax.text(value+limit*.025,i,f'{value:.{precision}f}',va='center',color=INK,fontsize=8)
    ax.grid(axis='y',visible=False)


def _dashboard(w,cement,quality):
    panel=w.overview_plot
    _begin(panel)
    axes=panel.figure.subplots(3,2,squeeze=False)
    rules=PROFILES[cement['profile']] if not cement['remaining_h'] else {}
    for i,(key,title,unit) in enumerate((
            ('r008','R0,08 · расчёт','%'),('r0045','R0,045 · расчёт','%'),
            ('blaine_proxy','Блейн-прокси','см²/г'))):
        ax=axes[i,0]
        rule=rules.get(key,{})
        lo,hi=rule.get('min'),rule.get('max')
        available=quality['quality_available']
        value=quality[key] if available else None
        ok=available and (lo is None or value>=lo) and (hi is None or value<=hi)
        limit=max(value or 0,hi or 0,lo or 0,1.)*1.13
        panel.axis(ax,title+' · '+(f'{value:.2f} {unit}' if available else 'нет выпуска'),unit,'')
        ax.set_yticks([])
        ax.set_xlim(0,limit)
        ax.set_ylim(0,1)
        if rule:
            ax.axvspan(lo if lo is not None else 0.,hi if hi is not None else limit,
                       color='#75c7a6',alpha=.20)
            for target in (lo,hi):
                if target is not None:ax.axvline(target,color='#95d6ad',ls='--',lw=1)
        if available:
            ax.barh(.5,value,height=.33,color=COLORS[0] if ok or not rule else '#ef7784')
        ax.grid(axis='y',visible=False)
    q=[quality['requested_product_tph'],quality['charge_capacity_tph'],quality['product_tph']]
    _bars(panel,axes[0,1],['Задано','Предел загрузки','Выпуск'],q,'Подача и выпуск','т/ч',COLORS[:3],2)
    infos=quality['chambers']
    labels=[f"К{c['chamber']}" for c in infos]
    colors=[COLORS[i%len(COLORS)] for i in range(len(infos))]
    _bars(panel,axes[1,1],labels,[c['mass_t'] for c in infos],'Масса мелющих тел','т',colors)
    _bars(panel,axes[2,1],labels,[100*c['fill_j'] for c in infos],
          'Расчётное заполнение камер','%',colors,limit=100.)
    panel.canvas.draw_idle()


def _charge(w,rows,cfg):
    panel=w.start_plot
    _begin(panel)
    chambers=range(1,len(cfg['mills'][0]['chambers'])+1)
    axes=panel.figure.subplots(1,len(chambers),squeeze=False)
    grouped=[]
    for ch in chambers:
        masses={}
        for row in rows:
            if row['Камера']==ch and row['Текущая масса, т']>0:
                d=round(row['Ø текущ., мм'],2)
                masses[d]=masses.get(d,0.)+row['Текущая масса, т']
        grouped.append(masses)
    maxmass=max((m for group in grouped for m in group.values()),default=1.)
    for i,(ch,masses) in enumerate(zip(chambers,grouped)):
        ds=sorted(masses,reverse=True)
        ax=axes[0,i]
        _bars(panel,ax,[f'{d:g}' for d in ds],[masses[d] for d in ds],
              f'Камера {ch} · {sum(masses.values()):.2f} т','Масса, т',COLORS[i],2,limit=maxmass)
        ax.set_ylabel('Текущий диаметр, мм',color=MUTED,fontsize=8)
        if not ds:ax.text(.5,.5,'Нет мелющих тел',transform=ax.transAxes,ha='center',color=INK)
    panel.canvas.draw_idle()


def _psd(w,quality):
    mode=w._psd_mode.currentData()
    w._psd_fraction.setVisible(mode=='line')
    w._current_psd.setVisible(mode=='table')
    panel=w._psd_plot
    panel.setVisible(mode!='table')
    points=quality['spatial_profile']
    if mode=='table':
        _fill(w,w._current_psd,granulometry_rows(points))
        return
    _begin(panel)
    ax=panel.figure.add_subplot(111)
    groups={}
    for p in points:groups.setdefault(p['chamber'],[]).append(p)
    image=None
    for ch,items in sorted(groups.items()):
        items=sorted(items,key=lambda p:p['position_m'])
        x=np.array([p['position_m'] for p in items])
        data=np.array([p['fractions'] if p['fractions'] is not None
                       else [np.nan]*len(CLASS_LABELS) for p in items],dtype=float)*100
        if mode=='heatmap' and len(x)>1:
            # Do not interpolate through a diaphragm.
            edges=np.r_[x[0],(x[1:]+x[:-1])/2,x[-1]]
            image=ax.pcolormesh(edges,np.arange(len(CLASS_LABELS)+1),data.T,
                                shading='flat',cmap='viridis',vmin=0,vmax=100)
        elif mode=='line':
            idx=w._psd_fraction.currentIndex()
            ax.plot(x,data[:,idx],label=f'Камера {ch}',color=COLORS[(ch-1)%len(COLORS)],lw=1.8)
        if len(x):
            ax.axvline(x[0],color=MUTED,lw=.6,ls=':')
            ax.axvline(x[-1],color=MUTED,lw=.6,ls=':')
    if mode=='heatmap':
        panel.axis(ax,'Гранулометрический состав вдоль барабана','Расстояние от входа, м','Размер частиц, мм')
        ax.set_yticks(np.arange(len(CLASS_LABELS))+.5,CLASS_LABELS)
        ax.set_ylim(len(CLASS_LABELS),0)
        ax.grid(False)
        if image is not None:
            cb=panel.figure.colorbar(image,ax=ax,label='Массовая доля, %')
            cb.ax.tick_params(colors=MUTED,labelsize=8)
            cb.ax.yaxis.label.set_color(MUTED)
    else:
        panel.axis(ax,'Доля фракции '+w._psd_fraction.currentText(),'Расстояние от входа, м','Массовая доля, %')
        ax.set_ylim(0,100)
        if ax.get_legend_handles_labels()[0]:ax.legend(frameon=False,labelcolor=INK)
    panel.canvas.draw_idle()


def _segment_graph(w):
    if not getattr(w,'_current_views_ready',False):
        return
    segments=w._sim_segments
    panel=w._segment_plot
    if not w._sim_dirty and w._sim_result is not None:
        result = w._sim_result
        shown_plan = getattr(w, '_segment_pending_plan', {}) or {}
        index = len(segments) + 1 if w._segment_pending_continuing else 1
        caption = f'Незаписанный прогноз №{index} · {result["profile"]}'
    elif segments:
        seg = segments[-1]
        result = seg['result']
        shown_plan = seg.get('plan', {}) or {}
        caption = f'Последняя запись №{seg["index"]} · {seg["cement"]}'
    else:
        w._spatial_draw_timer.stop()
        w._spatial_result=None
        w._segment_note.setText('Графики обновятся после расчёта параметров.')
        w._simulation_view.reload_table.setRowCount(0)
        w._simulation_view.reload_table.hide()
        w._simulation_view.reload_heading.hide()
        if getattr(w,'_segment_chart_key',None)!='empty':
            w._segment_chart_key='empty'
            _empty(panel,'Здесь появятся графики текущего отрезка.')
        return
    rows=result.get('baseline',[])
    if not rows:
        w._spatial_draw_timer.stop()
        w._spatial_result=None
        _empty(panel,'Нет расчётных точек отрезка.')
        return
    plan = shown_plan
    reloads = []
    for event in plan.get('manual_reloads', []):
        reloads.append((float(event['hour']), int(event['chamber']), event,
                        float(event['tons'])))
    for event in plan.get('media_events', []):
        if event.get('direction') == 'add':
            reloads.append((float(event['hour']), int(event['target']['chamber']),
                            event['target'], float(event.get('tons', 0.))))
    reloads.sort(key=lambda item: item[0])
    table = w._simulation_view.reload_table
    table.setRowCount(len(reloads))
    day_hours = float(result.get('hours_per_day', 8.))
    for index, (hour, chamber, target, tons) in enumerate(reloads):
        values = (f'{hour:g}', operation_day(hour, day_hours), str(chamber),
                  f"{target.get('type', '')} · {target.get('material', '')} Ø{float(target.get('diameter_mm', 0)):g} мм",
                  f'{tons:g}')
        for column, value in enumerate(values):
            table.setItem(index, column, QTableWidgetItem(str(value)))
    w._simulation_view.reload_heading.setVisible(bool(reloads))
    table.setVisible(bool(reloads))
    if reloads:
        table.resizeColumnsToContents()
    w._segment_note.setText(f'{caption} · {result["hours"]:g} ч')
    key=w._segment_kind.currentData()
    compact=w._simulation_view.compact_charts
    cache=(id(result),key,compact)
    previous=getattr(w,'_segment_chart_key',None)
    if previous==cache:
        return
    hour=panel.hour_spin.value() if isinstance(previous,tuple) and previous[0]==id(result) else result['hours']
    w._segment_chart_key=cache
    if key=='spatial':
        panel.setMinimumHeight(520)
        panel._suppress_time_cursor=True
        panel.set_time_range(result['hours'])
        panel.hour_spin.setValue(min(hour,result['hours']))
        panel.hour_readout.hide()
        w._spatial_result=result
        w._spatial_draw_timer.stop()
        _draw_spatial(w,panel.hour_spin.value())
        return
    if key=='diameter_distribution':
        panel._suppress_time_cursor=True
        _diameter_distribution(panel,rows,'hour',reloads)
        w._simulation_view.note.setText(
            'Тепловая карта использует фактический текущий диаметр партий. '
            'При износе их масса перемещается к меньшим диаметрам; горизонтальные метки — плановые догрузки.')
        return
    w._spatial_draw_timer.stop()
    panel._suppress_time_cursor=False
    stacked=key=='media' and compact
    panel.setMinimumHeight(720 if stacked else 440)
    _begin(panel)
    x=[float(r['hour']) for r in rows]
    if key=='quality':
        axes=panel.figure.subplots(3,1,squeeze=False).ravel()
        metrics=[('r008','R0,08 · расчёт','%'),('r0045','R0,045 · расчёт','%'),
                 ('blaine_proxy','Блейн-прокси','см²/г')]
    elif key=='cement':
        axes = [panel.figure.add_subplot(111)]
        metrics = [('cement_shares', 'Расчётные доли марок', '%')]
    elif key=='throughput':
        axes=panel.figure.subplots(2,1,squeeze=False).ravel()
        metrics=[('throughput','Производительность','т/ч'),('production_t','Выпуск за отрезок','т')]
    elif key=='media':
        rows_count, columns_count = (4, 1) if stacked else (2, 2)
        axes=panel.figure.subplots(rows_count,columns_count,squeeze=False).ravel()
        diameter_title='Средний текущий Ø' if compact else 'Средний текущий Ø по камерам'
        metrics=[('media_mass_t','Масса загрузки','т'),('piece_count','Количество тел','шт'),
                 ('chamber_diameters_mm',diameter_title,'мм'),
                 ('wear_cumulative_t','Износ за отрезок','т')]
    else:
        metrics=[('material_hold_t','Запас материала','т')]
        if len(rows[-1].get('chamber_diameters_mm',{})) > 1:
            metrics.append(('clog_fraction','Расчётное засорение перегородки','%'))
        axes=panel.figure.subplots(len(metrics),1,squeeze=False).ravel()
    for ax,(metric,title,unit) in zip(axes,metrics):
        panel.axis(ax,title,'Часы от начала отрезка',unit)
        if metric=='cement_shares':
            _plot_cement_shares(ax, rows, x)
        elif metric=='chamber_diameters_mm':
            names=sorted({n for r in rows for n in r.get(metric,{})})
            for i,name in enumerate(names):
                ax.plot(x,[r.get(metric,{}).get(name,np.nan) for r in rows],label=name,color=COLORS[i%len(COLORS)])
        else:
            values=np.array([r.get(metric,np.nan) if metric not in QUALITY_KEYS or r.get('quality_available',True)
                             else np.nan for r in rows],dtype=float)
            if metric in ('production_t','wear_cumulative_t'):values-=values[0]
            if metric=='clog_fraction':values*=100
            ax.plot(x,values,lw=1.8,color=COLORS[0],label='Расчёт')
            if metric=='throughput':
                for i,(k,name) in enumerate((('fresh_feed_tph','Задано'),('charge_capacity_tph','Предел загрузки'))):
                    ax.plot(x,[r.get(k,np.nan) for r in rows],ls='--',color=COLORS[i+1],label=name)
                ax.set_ylim(bottom=0)
            for bound,label in (('minimum','Мин.'),('maximum','Макс.')):
                target=[r.get(metric+'_'+bound) for r in rows]
                if any(v is not None for v in target):
                    ax.plot(x,target,ls='--',lw=1,color='#ef7784',label=label)
        ax.set_xlim(0,max(float(result['hours']),.01))
        for reload_index, (reload_hour, *_rest) in enumerate(reloads):
            ax.axvline(reload_hour, color='#e9ad73', lw=1.1, alpha=.72,
                       linestyle=':', label='Плановая догрузка' if reload_index == 0 else '_nolegend_')
        if len(ax.get_legend_handles_labels()[0]) > (0 if key == 'cement' else 1):
            ax.legend(fontsize=7,frameon=False,labelcolor=INK,ncol=1 if compact else 2)
    panel.set_time_range(result['hours'])
    panel.hour_spin.setValue(hour)
    panel.canvas.draw_idle()


def _draw_spatial(w,hour):
    panel=w._segment_plot
    result=getattr(w,'_spatial_result',None)
    snapshots=(result or {}).get('spatial_history',[])
    if not snapshots:
        panel.figure.clear()
        ax=panel.figure.add_subplot(111)
        ax.text(.5,.5,'Для этого расчёта нет пространственных снимков. Пересчитайте симуляцию.',
                ha='center',va='center',color=INK,transform=ax.transAxes,wrap=True)
        ax.set_axis_off()
        panel.canvas.draw_idle()
        return
    snapshot=min(snapshots,key=lambda item:abs(item['hour']-hour))
    actual_hour=float(snapshot['hour'])
    points=snapshot['profile']
    _begin(panel)
    ax=panel.figure.add_subplot(211)
    bx=panel.figure.add_subplot(212)
    for chamber in sorted({p['chamber'] for p in points}):
        group=sorted((p for p in points if p['chamber']==chamber),
                     key=lambda p:p['position_m'])
        x=[p['position_m'] for p in group]
        for sieve in (.63,.08,.045):
            ax.plot(x,[residue(p['fractions'],sieve)
                       if p['fractions'] is not None else np.nan for p in group],
                    label=f'К{chamber} R{sieve:g}')
        xx=[];yy=[];mass=[]
        for point in group:
            for item in point.get('media',[]):
                if item['mass_t']>0:
                    xx.append(point['position_m']);yy.append(item['diameter_mm'])
                    mass.append(item['mass_t'])
        if xx:
            bx.scatter(xx,yy,s=[18.+140.*m/max(mass) for m in mass],alpha=.55,
                       color=COLORS[(chamber-1)%len(COLORS)],label=f'Камера {chamber}')
    panel.axis(ax,'Остатки материала по длине','Расстояние от входа, м','Полный остаток, %')
    ax.set_ylim(0,100)
    ax.legend(ncol=3,fontsize=8,frameon=False,labelcolor=INK)
    panel.axis(bx,'Мелющие тела по длине','Расстояние от входа, м','Текущий диаметр тел, мм')
    if bx.get_legend_handles_labels()[0]:
        bx.legend(frameon=False,labelcolor=INK)
    bx.text(.01,.01,'Y — текущий Ø; X учитывает запаздывание сегрегации; размер маркера — масса.',
            transform=bx.transAxes,color=MUTED,fontsize=8)
    panel.figure.set_layout_engine('constrained')
    panel.canvas.draw_idle()
    w._simulation_view.note.setText(
        f'Пространственный срез на {actual_hour:g} ч '
        f'(ближайшая расчётная точка к {hour:g} ч). Диаметр на графике текущий; положение по длине учитывает запаздывание сегрегации.')


def _schedule_spatial_draw(w):
    if w._simulation_view.chart.currentData()=='spatial':
        w._spatial_draw_timer.start()


def _plot_cement_shares(ax, rows, x):
    names = sorted({name for row in rows for name, share in row.get('cement_shares', {}).items() if share})
    for i, name in enumerate(names):
        ax.plot(x, [100 * row['cement_shares'].get(name, 0.) if 'cement_shares' in row else np.nan
                    for row in rows], label=name, color=COLORS[i % len(COLORS)], lw=1.8)
    if not names:
        ax.text(.5, .5, 'В записи нет долей марок', color=INK, ha='center', transform=ax.transAxes)
    ax.set_ylim(0, 100)


def _diameter_distribution(panel,rows,hour_key,reloads=()):
    unique=list({row[hour_key]:row for row in rows}.values())
    times=[row[hour_key] for row in unique]
    chambers=sorted({ch for row in unique for ch,diameter,mass in row.get('charge_sizes',[])})
    _begin(panel)
    if not chambers or not any(row.get('charge_sizes') for row in unique):
        ax=panel.figure.add_subplot(111)
        ax.text(.5,.5,'Нет записей о фактических диаметрах партий.',
                ha='center',va='center',color=INK,transform=ax.transAxes)
        ax.set_axis_off()
        panel.time_controls.hide();panel.hour_readout.hide()
        panel.canvas.draw_idle()
        return
    axes=panel.figure.subplots(len(chambers),1,squeeze=False).ravel()
    diameters=[diameter for row in unique for _,diameter,_ in row.get('charge_sizes',[])]
    step=.25
    grid=np.arange(max(0.,math.floor(min(diameters)/step)*step-step),
                   math.ceil(max(diameters)/step)*step+2*step,step)
    for ax,chamber in zip(axes,chambers):
        mass=np.zeros((len(grid),len(unique)))
        for column,row in enumerate(unique):
            for ch,diameter,tons in row.get('charge_sizes',[]):
                if ch!=chamber:continue
                position=(diameter-grid[0])/step
                index=min(len(grid)-2,max(0,int(position)))
                fraction=position-index
                mass[index,column]+=tons*(1-fraction)
                mass[index+1,column]+=tons*fraction
        image=ax.pcolormesh(times,grid,mass,shading='nearest',cmap='viridis')
        panel.axis(ax,f'Камера {chamber} — масса по текущему диаметру тел',
                   'Наработка, ч','Текущий диаметр тел, мм')
        for hour,*_ in reloads:
            ax.axvline(hour,color='#e9ad73',lw=1,alpha=.7,linestyle=':',label='_nolegend_')
        cb=panel.figure.colorbar(image,ax=ax,label=f'Масса, т / {step:g} мм')
        cb.ax.tick_params(colors='#aec0ce',labelsize=8)
        cb.ax.yaxis.label.set_color('#aec0ce')
    panel.time_controls.hide();panel.hour_readout.hide();panel._cursor_artists=[]
    panel.canvas.draw_idle()


def _scroll_view(widget):
    scroll = QScrollArea()
    scroll.setFrameShape(QFrame.Shape.NoFrame)
    scroll.setWidgetResizable(True)
    scroll.setWidget(widget)
    return scroll


def _current(w):
    if not getattr(w,'_current_views_ready',False):
        return
    p=getattr(w,'_active_payload',None)
    controller=getattr(w,'_live_controller',None)
    if p is None or (controller is not None and
                     getattr(w,'_preview_payload_version',-1)!=controller.version):
        return
    cfg,run,quality,_=p
    previous=getattr(w,'_sim_segments',[])
    continuing=bool(previous and w._segment_continue.isChecked())
    hour = w._session_history_result['hours'] if continuing else 0.
    cement = quality.get('cement_state') or {'profile': profile_name(cfg), 'remaining_h': 0.}
    grade = cement['profile']
    if cement['remaining_h']:
        grade += f' · переход ещё {cement["remaining_h"]:g} ч'
    w._workspace_overview_hint.setText(
        f'Начало следующего отрезка · {hour:g} ч наработки · {grade}. '
        f'Заданная подача {quality["requested_product_tph"]:.2f} т/ч, '
        f'ограничение по загрузке {quality["charge_capacity_tph"]:.2f} т/ч.'
        + ('\n' + w._history_notice if w._history_notice else ''))
    if not quality['quality_available']:
        for label in w.metrics[3:]:label.setText('—')
    page=w._current_tabs.currentIndex()
    if page==0:
        _dashboard(w,cement,quality)
    elif page==1:
        w._refresh_grinding_stages()
    elif page==2:
        rows=run['cohort_results']
        _fill(w,w.start_table,rows)
        _charge(w,rows,cfg)
    elif page==3:
        _psd(w,quality)


def _selected_row(w,rows):
    i=w._history_hour.currentIndex()
    return rows[i] if 0<=i<len(rows) else rows[-1]

def _table_view(w):
    r=journal_result(w)
    rows=(r or {}).get('baseline',[])
    w._history_data_heading.setText(w._history_table_kind.currentText())
    if not rows:
        w._history_hour.setEnabled(False)
        _fill(w,w._history_data,[])
        return
    kind=w._history_table_kind.currentData()
    row=_selected_row(w,rows)
    if kind=='metrics':
        data=history_rows(r)
    elif kind=='psd':
        data=granulometry_rows(row.get('spatial_fractions',[]))
    elif kind=='media':
        data=[{'Камера':ch,'Текущий диаметр, мм':d,'Масса партии, т':m}
              for ch,d,m in row.get('charge_sizes',[])]
    else:
        data=[{'Фракция':key,'Масса, т':value,
               'Диаметр, мм':row.get('diameter_by_fraction_mm',{}).get(key),
               'Удельный износ, г/т':row.get('wear_by_fraction_g_t',{}).get(key)}
              for key,value in row.get('media_by_fraction_t',{}).items()]
    w._history_hour.setEnabled(kind!='metrics')
    _fill(w,w._history_data,data)

def _history_graph(w):
    r=journal_result(w)
    panel=w._journal_graph
    rows=(r or {}).get('baseline',[])
    if not rows:
        _empty(panel,'Запишите отрезок на вкладке «Симуляция работы»')
        return
    key=w._history_graph_kind.currentData()
    x=[r['hour'] for r in rows]
    if key=='distribution':
        _diameter_distribution(panel, rows, 'hour')
    else:
        _begin(panel)
        ax=panel.figure.add_subplot(111)
        if key == 'clog_fraction' and len(rows[-1].get('chamber_diameters_mm',{})) == 1:
            ax.text(.5,.5,'Засорение перегородки не применяется: выбрана одна камера.',
                    ha='center',va='center',color=INK,transform=ax.transAxes,wrap=True)
            ax.set_axis_off()
        elif key == 'cement_shares':
            panel.axis(ax, 'Расчётные доли марок', 'Наработка, ч', '%')
            _plot_cement_shares(ax, rows, x)
        elif key in ('media_by_fraction_t','diameter_by_fraction_mm','wear_by_fraction_g_t'):
            names=sorted({k for r in rows for k in r.get(key,{})})
            units={'media_by_fraction_t':'т','diameter_by_fraction_mm':'мм','wear_by_fraction_g_t':'г/т'}
            titles={'media_by_fraction_t':'Масса партий по начальному диаметру',
                    'diameter_by_fraction_mm':'Текущий средний диаметр по партиям',
                    'wear_by_fraction_g_t':'Удельный износ партий'}
            panel.axis(ax,titles[key],'Наработка, ч',units[key])
            for i,name in enumerate(names):
                ax.plot(x,[r.get(key,{}).get(name,np.nan) for r in rows],
                        label=name.replace(' · Ø',' · Øнач. '),
                        color=production_ui.PALETTE[i%len(production_ui.PALETTE)],lw=1.5)
        else:
            _,name,unit=next(v for v in METRICS if v[0]==key)
            panel.axis(ax,name,'Наработка, ч',unit)
            ax.plot(x,[r.get(key,np.nan) if r.get('quality_available',True)
                       or key not in ('r008','r0045','blaine_proxy') else np.nan for r in rows],
                    label=name,color='#66cbe1',lw=1.8)
            if key=='throughput':
                ax.plot(x,[r.get('fresh_feed_tph',np.nan) for r in rows],label='Заданная подача',ls='--',color='#e9ad73')
                ax.plot(x,[r.get('charge_capacity_tph',np.nan) for r in rows],label='Ограничение загрузки',ls=':',color='#95d6ad')
                ax.set_ylim(bottom=0)
            for suffix,label in (('_minimum','Мин.'),('_maximum','Макс.')):
                values=[r.get(key+suffix) for r in rows]
                if any(v is not None for v in values):
                    ax.plot(x,values,ls='--',label=label,color='#ff7878')
        if ax.get_legend_handles_labels()[0]:
            ax.legend(fontsize=8,frameon=False,labelcolor='#ebf5fc',ncol=1 if panel.width()<550 else 2)
        panel.set_time_range(r['hours'])
        panel.canvas.draw_idle()

def _journal(w):
    r=journal_result(w)
    rows=(r or {}).get('baseline',[])
    if getattr(w,'_journal_result_id',None)!=id(r):
        workspace_ui._journal_view(w,r)
        w._journal_result_id=id(r)
        with QSignalBlocker(w._history_hour):
            w._history_hour.clear()
            for row in rows:
                w._history_hour.addItem(f'{row["hour"]:g} ч · отрезок {row.get("_segment_index",1)}')
            w._history_hour.setCurrentIndex(len(rows)-1)
    if w._journal_tabs.currentIndex()==0:
        _table_view(w)
    else:
        _history_graph(w)

def install(MillWindow,PlotPanel):
    old_build=MillWindow._build
    old_render=MillWindow._render_active
    old_done=MillWindow._sim_done
    old_schedule=MillWindow.schedule
    # Старые графики остаются скрытыми, чтобы старые фоновые сигналы
    # не обращались к уничтоженным виджетам.
    workspace_ui._overview_plot=lambda w,r:_current(w)
    timeline_ui._timeline_history_plot=lambda w,r:None

    def build(w):
        w._current_views_ready=False
        old_build(w)
        # Резервируем место под курсоры до показа старых панелей с PNG.
        for panel in (w.fraction_plot, w.history_plot, w.forecast_plot):
            for control, height in ((panel.time_controls, 35), (panel.hour_readout, 32)):
                policy = control.sizePolicy()
                policy.setRetainSizeWhenHidden(True)
                control.setSizePolicy(policy)
                control.setFixedHeight(height)
        tabs=w.right.tabs
        overview=tabs.widget(0)
        journal=tabs.widget(w.timeline_editor_index)
        current=QTabWidget()
        current_root=QWidget()
        current_layout=QVBoxLayout(current_root)
        current_layout.setContentsMargins(2,2,2,2)
        w._workspace_overview_hint.setTextFormat(Qt.TextFormat.PlainText)
        current_layout.addWidget(w._workspace_overview_hint)
        w._workspace_overview_hint.show()
        current_layout.addWidget(current,1)
        history=QTabWidget()
        history.tabBar().setStyleSheet('QTabBar::tab {min-width:70px;}')
        history_root=QWidget()
        history_layout=QVBoxLayout(history_root)
        history_layout.setContentsMargins(2,2,2,2)
        archive_layout=QHBoxLayout()
        history_layout.addLayout(archive_layout)
        archive_button=QPushButton('Архив…')
        archive_button.clicked.connect(lambda: w.database.open_series())
        archive_layout.addWidget(archive_button)
        w._journal_current=QPushButton('К текущей серии')
        w._journal_current.clicked.connect(lambda: set_journal_archive(w))
        archive_layout.addWidget(w._journal_current)
        w._journal_current.hide()
        archive_layout.addStretch(1)
        w._journal_heading=QLabel('Текущая серия')
        w._journal_heading.setTextFormat(Qt.TextFormat.PlainText)
        w._journal_heading.setWordWrap(True)
        history_layout.addWidget(w._journal_heading)
        history_layout.addWidget(history,1)
        with QSignalBlocker(tabs),QSignalBlocker(w.right.picker):
            tabs.removeTab(0);tabs.insertTab(0,current_root,'Обзор')
            tabs.removeTab(w.timeline_editor_index)
            tabs.insertTab(w.timeline_editor_index,history_root,'Журнал')
            w.right.picker.setItemText(w.timeline_editor_index,'Журнал')
            for i in range(tabs.count()):
                if i not in (0,3,w.sim_tab_index,w.timeline_editor_index):
                    workspace_ui._visible_page(w.right,i,False)
            ol=overview.layout()
            # Leave KPI cards compact, reserve remaining space for real charts.
            for i in range(ol.count()):
                item=ol.itemAt(i)
                widget=item.widget()
                if widget is not None and widget not in (w.overview_plot,w.derived_label):
                    widget.hide()
                ol.setStretch(i,0)
            for metric in w.metrics:
                card=metric.parentWidget()
                card.setSizePolicy(QSizePolicy.Policy.Preferred,QSizePolicy.Policy.Fixed)
                card.setFixedHeight(72)
            w.quality_status.hide()
            w.derived_label.hide()
            w.overview_plot.setMinimumHeight(420)
            w.overview_plot.setMaximumHeight(16777215)
            w.overview_plot.time_controls.hide()
            w.overview_plot.hour_readout.hide()
            w.overview_plot.show()
            ol.setStretch(ol.indexOf(w.overview_plot),1)
            current.addTab(_scroll_view(overview),'На данный момент')
            current.addTab(w._grind_stages,'Контроль помола')
            media=w._media_stages.widget(0)
            with QSignalBlocker(w._media_stages):
                w._media_stages.removeTab(0)
            w.start_plot.setMinimumHeight(260)
            w.start_table.setMinimumHeight(150)
            current.addTab(_scroll_view(media),'Мелющие тела')
            psd=QWidget(); pl=QVBoxLayout(psd)
            choices=QHBoxLayout()
            pl.addLayout(choices)
            w._psd_mode=QComboBox()
            for title,key in (('Тепловая карта','heatmap'),('Таблица','table'),
                              ('График фракции','line')):
                w._psd_mode.addItem(title,key)
            w._psd_fraction=QComboBox();w._psd_fraction.addItems(CLASS_LABELS)
            choices.addWidget(QLabel('Представление:'));choices.addWidget(w._psd_mode,1)
            choices.addWidget(w._psd_fraction,1)
            w._psd_fraction.hide()
            w._psd_plot=PlotPanel()
            pl.addWidget(w._psd_plot,1)
            w._current_psd=QTableWidget();w._read_only_table(w._current_psd)
            pl.addWidget(w._current_psd,1)
            w._current_psd.hide()
            current.addTab(psd,'Грансостав по метражам')
            history.addTab(journal,'Таблицы')
            graphs=QWidget(); gl=QVBoxLayout(graphs)
            w._history_graph_kind=QComboBox()
            for key,name,unit in METRICS:w._history_graph_kind.addItem(name,key)
            w._history_graph_kind.addItem('Переход между марками', 'cement_shares')
            for label,key in (('Фактические диаметры мелющих тел во времени','distribution'),
                              ('Масса партий по начальному Ø','media_by_fraction_t'),
                              ('Текущий диаметр по партиям','diameter_by_fraction_mm'),
                              ('Удельный износ фракций','wear_by_fraction_g_t')):
                w._history_graph_kind.addItem(label,key)
            gl.addWidget(w._history_graph_kind)
            w._journal_graph=PlotPanel()
            w._journal_graph.setMinimumHeight(350)
            gl.addWidget(w._journal_graph,1)
            history.addTab(_scroll_view(graphs),'Графики')
            content=journal.widget()
            jl=content.layout()
            w.history_plot.hide()
            jl.insertWidget(1,w._segment_log_frame)
            controls=QWidget(); row=QHBoxLayout(controls)
            w._history_table_kind=QComboBox()
            for label,key in (('Показатели за всё время','metrics'),('Фракции на выбранном часу','fractions'),
                              ('Текущие диаметры партий на часу','media'),('Грансостав по метражам на часу','psd')):
                w._history_table_kind.addItem(label,key)
            w._history_hour=QComboBox()
            w._history_hour.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
            w._history_hour.setMinimumContentsLength(23)
            row.addWidget(w._history_table_kind,1);row.addWidget(w._history_hour)
            w._history_data=QTableWidget();w._read_only_table(w._history_data)
            w._history_data.setMinimumHeight(300)
            w._history_data_heading=QLabel(w._history_table_kind.currentText())
            w._history_data_heading.setStyleSheet('font-weight:600; color:#f2e39a; padding-top:4px;')
            jl.insertWidget(2,controls);jl.insertWidget(3,w._history_data_heading);jl.insertWidget(4,w._history_data)
            w._current_tabs=current;w._journal_tabs=history
            tabs.setCurrentIndex(0);w.right.picker.setCurrentIndex(0)
        w._workspace_panels=[p for p in w._workspace_panels if p is not w.overview_plot]
        w._current_views_ready=True
        w._psd_mode.currentIndexChanged.connect(lambda *_:_current(w))
        w._psd_fraction.currentIndexChanged.connect(lambda *_:_current(w))
        w._segment_kind.currentIndexChanged.connect(lambda *_:_segment_graph(w))
        w._simulation_view.chart.addItem('Распределение по длине','spatial')
        w._simulation_view.chart.addItem('Текущие диаметры мелющих тел во времени','diameter_distribution')
        w._spatial_draw_timer=QTimer(w);w._spatial_draw_timer.setSingleShot(True)
        w._spatial_draw_timer.setInterval(150)
        w._spatial_draw_timer.timeout.connect(
            lambda:(_draw_spatial(w,w._segment_plot.hour_spin.value())
                    if w._simulation_view.chart.currentData()=='spatial' else None))
        w._segment_plot.hour_spin.valueChanged.connect(
            lambda *_:_schedule_spatial_draw(w))
        w._simulation_view.chart_layout_changed.connect(lambda: _segment_graph(w))
        w.sim_run_btn.clicked.connect(lambda *_:_segment_graph(w))
        _segment_graph(w)
        current.currentChanged.connect(lambda *_:_current(w))
        history.currentChanged.connect(lambda *_:_journal(w))
        w._history_table_kind.currentIndexChanged.connect(lambda *_:_table_view(w))
        w._history_hour.currentIndexChanged.connect(lambda *_:_table_view(w))
        w._history_graph_kind.currentIndexChanged.connect(lambda *_:_history_graph(w))

    def render(w):
        if not getattr(w,'_current_views_ready',False):
            return old_render(w)
        i=w.right.tabs.currentIndex()
        if i==0:return _current(w)
        if i==w.timeline_editor_index:return _journal(w)
        if i==w.sim_tab_index:
            from workflow_ui import request_simulation_refresh
            request_simulation_refresh(w)
            old_render(w)
            return _segment_graph(w)
        return old_render(w)

    def done(w,n,result):
        old_done(w,n,result)
        if n==w._sim_generation and getattr(w,'_current_views_ready',False):
            if w.right.tabs.currentIndex()==w.timeline_editor_index:_journal(w)
            if w.right.tabs.currentIndex()==w.sim_tab_index:_segment_graph(w)

    def schedule(w,*args):
        old_schedule(w,*args)
        if getattr(w,'_current_views_ready',False) and not w._loading and w._sim_dirty:
            if w._sim_segments and not w._segment_continue.isChecked():
                w.sim_status.setText('Готовится прогноз. Первая запись откроет новую серию.')
            else:
                w.sim_status.setText('Готовится прогноз по текущим параметрам.')
            w.sim_status.setStyleSheet('color:#a9bece')
            w.sim_table.setRowCount(0)
            w.sim_table.hide()
            if w.right.tabs.currentIndex()==w.sim_tab_index:_segment_graph(w)

    MillWindow._build=build
    MillWindow.schedule=schedule
    MillWindow._render_active=render
    MillWindow._sim_done=done
