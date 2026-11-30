"""Текущие срезы и история завершённых отрезков; без скрытой симуляции."""
from __future__ import annotations
import math
import numpy as np
from PySide6.QtCore import QSignalBlocker, Qt
from PySide6.QtWidgets import (QBoxLayout, QComboBox, QGroupBox, QHBoxLayout, QLabel,
                               QSizePolicy, QTabWidget, QTableWidget, QVBoxLayout, QWidget)
import production_ui
import workspace_ui
import timeline_ui
import workflow_ui
from spatial_model import EDGES, granulometry_rows
from production_planning import PROFILES, profile_name

METRICS=(
    ('throughput','Фактический выпуск','т/ч'),
    ('production_t','Накопленный выпуск','т'),
    ('media_mass_t','Масса мелющих тел','т'),
    ('wear_cumulative_t','Накопленный износ','т'),
    ('piece_count','Количество мелющих тел','шт'),
    ('r008','R0,08','%'),('r0045','R0,045','%'),
    ('blaine_proxy','Блейн (расчётный)','см²/г'),
    ('clog_fraction','Засорение перегородки','доля'),
    ('material_hold_t','Запас материала','т'),
)

def history_rows(result):
    return [{'Наработка, ч':r['hour'],'Марка цемента':r.get('profile'),
             **{f'{name}, {unit}':r.get(key) if r.get('quality_available',True)
                or key not in ('r008','r0045','blaine_proxy') else None
                for key,name,unit in METRICS},
             'Заданная подача, т/ч':r.get('fresh_feed_tph'),
             'Ограничение загрузки, т/ч':r.get('charge_capacity_tph'),
             'Качество определено':r.get('quality_available')}
            for r in (result or {}).get('baseline',[])]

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


def _dashboard(w,cfg,quality):
    panel=w.overview_plot
    _begin(panel)
    axes=panel.figure.subplots(3,2,squeeze=False)
    rules=PROFILES[profile_name(cfg)]
    for i,(key,title,unit) in enumerate((
            ('r008','R0,08','%'),('r0045','R0,045','%'),('blaine_proxy','Блейн','см²/г'))):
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
    _bars(panel,axes[2,1],labels,[100*c['fill_j'] for c in infos],'Заполнение камер','%',colors,limit=100.)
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


SEGMENT_GROUPS=(
    ('quality','Качество'),('throughput','Производительность'),
    ('media','Мелющие тела'),('material','Материал и перегородка'),
)


def _segment_graph(w):
    if not getattr(w,'_current_views_ready',False):
        return
    segments=w._sim_segments
    panel=w._segment_plot
    if not segments:
        w._segment_note.setText('Результатов пока нет. Укажите параметры и нажмите «Пуск».')
        if getattr(w,'_segment_chart_key',None)!='empty':
            w._segment_chart_key='empty'
            _empty(panel,'Здесь появятся графики текущего отрезка.')
        return
    seg=segments[-1]
    result=seg['result']
    rows=result.get('baseline',[])
    if not rows:
        _empty(panel,'Нет расчётных точек отрезка.')
        return
    suffix=(' · предыдущий отрезок, идёт новый расчёт' if w._sim_running else
            ' · предыдущий завершённый расчёт (параметры изменены)' if w._sim_dirty else '')
    w._segment_note.setText(f"Отрезок №{seg['index']} · {seg['cement']} · {result['hours']:g} ч"+suffix+
                           '\nГрафики от 0 до конца этого запуска, без предыдущих отрезков.')
    key=w._segment_kind.currentData()
    cache=(id(result),key)
    if getattr(w,'_segment_chart_key',None)==cache:
        return
    w._segment_chart_key=cache
    _begin(panel)
    x=[float(r['hour']) for r in rows]
    if key=='quality':
        axes=panel.figure.subplots(3,1,squeeze=False).ravel()
        metrics=[('r008','R0,08','%'),('r0045','R0,045','%'),('blaine_proxy','Блейн (расчётный)','см²/г')]
    elif key=='throughput':
        axes=panel.figure.subplots(2,1,squeeze=False).ravel()
        metrics=[('throughput','Производительность','т/ч'),('production_t','Выпуск за отрезок','т')]
    elif key=='media':
        axes=panel.figure.subplots(2,2,squeeze=False).ravel()
        metrics=[('media_mass_t','Масса загрузки','т'),('piece_count','Количество тел','шт'),
                 ('chamber_diameters_mm','Средний диаметр по камерам','мм'),
                 ('wear_cumulative_t','Износ за отрезок','т')]
    else:
        axes=panel.figure.subplots(2,1,squeeze=False).ravel()
        metrics=[('material_hold_t','Запас материала','т'),('clog_fraction','Засорение перегородки','%')]
    for ax,(metric,title,unit) in zip(axes,metrics):
        panel.axis(ax,title,'Часы от начала отрезка',unit)
        if metric=='chamber_diameters_mm':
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
        if len(ax.get_legend_handles_labels()[0])>1:
            ax.legend(fontsize=7,frameon=False,labelcolor=INK,ncol=2)
    panel.set_time_range(result['hours'])
    panel.hour_spin.setValue(result['hours'])
    panel.canvas.draw_idle()


class _ResponsivePair(QWidget):
    """Two columns in a wide viewport; stack them in a narrow one."""
    def __init__(self,left,right):
        super().__init__()
        self.row=QBoxLayout(QBoxLayout.Direction.TopToBottom,self)
        self.row.setContentsMargins(0,0,0,0)
        self.row.addWidget(left,1,Qt.AlignmentFlag.AlignTop)
        self.row.addWidget(right,1,Qt.AlignmentFlag.AlignTop)
    def resizeEvent(self,event):
        super().resizeEvent(event)
        direction=(QBoxLayout.Direction.TopToBottom if self.width()<720
                   else QBoxLayout.Direction.LeftToRight)
        if direction!=self.row.direction():self.row.setDirection(direction)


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
    hour=sum(float(s['result']['hours']) for s in previous) if continuing else 0.
    w._workspace_overview_hint.setText(
        f'Состояние перед следующим пуском · наработка {hour:g} ч. '
        f'Заданная подача {quality["requested_product_tph"]:.2f} т/ч, '
        f'ограничение по загрузке {quality["charge_capacity_tph"]:.2f} т/ч. '
        'Плановые изменения ещё не выполнены.')
    if not quality['quality_available']:
        for label in w.metrics[3:]:label.setText('—')
    page=w._current_tabs.currentIndex()
    if page==0:
        _dashboard(w,cfg,quality)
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
    r=getattr(w,'_session_history_result',None)
    rows=(r or {}).get('baseline',[])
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
    r=getattr(w,'_session_history_result',None)
    panel=w._journal_graph
    rows=(r or {}).get('baseline',[])
    panel.figure.clear()
    if not rows:
        ax=panel.figure.add_subplot(111)
        ax.text(.5,.5,'Запустите симуляцию работы',ha='center',va='center',color='#ebf5fc',transform=ax.transAxes)
        ax.set_axis_off()
        panel.time_controls.hide()
        panel.hour_readout.hide()
        panel.canvas.draw_idle()
        return
    key=w._history_graph_kind.currentData()
    x=[r['hour'] for r in rows]
    if key=='distribution':
        # Вклад каждой партии распределяется линейно между соседними диаметрами.
        # Действительные часы сохраняются; последний снимок на границе — после события.
        unique=list({r['hour']:r for r in rows}.values())
        times=[r['hour'] for r in unique]
        chambers=sorted({ch for r in rows for ch,d,m in r.get('charge_sizes',[])})
        if not chambers:
            ax=panel.figure.add_subplot(111)
            ax.text(.5,.5,'Нет мелющих тел',ha='center',va='center',color='#ebf5fc')
        else:
            axes=panel.figure.subplots(len(chambers),1,squeeze=False)
            maxd=max(d for r in rows for _,d,_ in r.get('charge_sizes',[]))
            step=max(1.,math.ceil(maxd/200))
            grid=np.arange(0.,maxd+2*step,step)
            for i,ch in enumerate(chambers):
                ax=axes[i,0]
                mass=np.zeros((len(grid),len(unique)))
                for j,r in enumerate(unique):
                    for c,d,m in r.get('charge_sizes',[]):
                        if c!=ch:continue
                        k=int(d/step); frac=d/step-k
                        mass[k,j]+=m*(1-frac)
                        mass[k+1,j]+=m*frac
                image=ax.pcolormesh(times,grid,mass,shading='nearest',cmap='viridis')
                panel.axis(ax,f'Камера {ch} — распределение по диаметрам','Наработка, ч','Диаметр, мм')
                cb=panel.figure.colorbar(image,ax=ax,label=f'Масса, т / {step:g} мм')
                cb.ax.tick_params(colors='#aec0ce',labelsize=8)
                cb.ax.yaxis.label.set_color('#aec0ce')
    else:
        ax=panel.figure.add_subplot(111)
        if key in ('media_by_fraction_t','diameter_by_fraction_mm','wear_by_fraction_g_t'):
            names=sorted({k for r in rows for k in r.get(key,{})})
            units={'media_by_fraction_t':'т','diameter_by_fraction_mm':'мм','wear_by_fraction_g_t':'г/т'}
            panel.axis(ax,w._history_graph_kind.currentText(),'Наработка, ч',units[key])
            for i,name in enumerate(names):
                ax.plot(x,[r.get(key,{}).get(name,np.nan) for r in rows],
                        label=name,color=production_ui.PALETTE[i%len(production_ui.PALETTE)],lw=1.5)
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
            ax.legend(fontsize=8,frameon=False,labelcolor='#ebf5fc',ncol=2)
    panel.figure.tight_layout(pad=2)
    if key!='distribution':
        panel.set_time_range(r['hours'])
    else:
        # Курсор PlotPanel не предназначен для осей цветовой шкалы.
        panel.time_controls.hide()
        panel.hour_readout.hide()
        panel._cursor_artists=[]
    panel.canvas.draw_idle()

def _journal(w):
    r=getattr(w,'_session_history_result',None)
    rows=(r or {}).get('baseline',[])
    if getattr(w,'_journal_result_id',None)!=id(r):
        if r is not None:workspace_ui._journal_view(w,r)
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
        tabs=w.right.tabs
        overview=tabs.widget(0)
        journal=tabs.widget(w.timeline_editor_index)
        current=QTabWidget()
        current_root=QWidget()
        current_layout=QVBoxLayout(current_root)
        current_layout.setContentsMargins(2,2,2,2)
        current_layout.addWidget(w._workspace_overview_hint)
        w._workspace_overview_hint.show()
        current_layout.addWidget(current,1)
        history=QTabWidget()
        with QSignalBlocker(tabs),QSignalBlocker(w.right.picker):
            tabs.removeTab(0);tabs.insertTab(0,current_root,'Обзор')
            tabs.removeTab(w.timeline_editor_index)
            tabs.insertTab(w.timeline_editor_index,history,'Журнал')
            w.right.picker.setItemText(w.timeline_editor_index,'Журнал')
            for i in range(tabs.count()):
                if i not in (0,3,w.sim_tab_index,w.timeline_editor_index):
                    workspace_ui._visible_page(w.right,i,False)
            w.overview_hours.parentWidget().hide()
            ol=overview.layout()
            # Leave KPI cards compact, reserve remaining space for real charts.
            for i in range(ol.count()):
                item=ol.itemAt(i)
                widget=item.widget()
                if widget is not None and widget not in (w.overview_plot,w.derived_label,w.quality_status):
                    widget.hide()
                ol.setStretch(i,0)
            for metric in w.metrics:
                card=metric.parentWidget()
                card.setSizePolicy(QSizePolicy.Policy.Preferred,QSizePolicy.Policy.Fixed)
                card.setFixedHeight(72)
            w.metrics[0].parentWidget().setTitle('Расчётный выпуск, т/ч')
            w.metrics[1].parentWidget().setTitle('Накопленный износ, т')
            for label in (w.derived_label,w.quality_status):
                label.setSizePolicy(QSizePolicy.Policy.Preferred,QSizePolicy.Policy.Maximum)
                label.setWordWrap(True)
                ol.removeWidget(label)
                ol.insertWidget(ol.indexOf(w.overview_plot),label)
                label.show()
            w.overview_plot.setMinimumHeight(340)
            w.overview_plot.setMaximumHeight(16777215)
            w.overview_plot.time_controls.hide()
            w.overview_plot.hour_readout.hide()
            w.overview_plot.show()
            ol.setStretch(ol.indexOf(w.overview_plot),1)
            current.addTab(overview,'На данный момент')
            current.addTab(w._grind_stages,'Контроль помола')
            media=w._media_stages.widget(0)
            with QSignalBlocker(w._media_stages):
                w._media_stages.removeTab(0)
            current.addTab(media,'Мелющие тела')
            w.start_plot.setMinimumHeight(260)
            w.start_table.setMinimumHeight(150)
            psd=QWidget(); pl=QVBoxLayout(psd)
            choices=QHBoxLayout()
            w._psd_mode=QComboBox()
            for title,key in (('Тепловая карта','heatmap'),('Таблица','table'),('График фракции','line')):
                w._psd_mode.addItem(title,key)
            w._psd_fraction=QComboBox();w._psd_fraction.addItems(CLASS_LABELS)
            choices.addWidget(QLabel('Представление:'));choices.addWidget(w._psd_mode,1)
            choices.addWidget(w._psd_fraction,1)
            pl.addLayout(choices)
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
            for label,key in (('Распределение шаров по диаметрам','distribution'),
                              ('Масса фракций','media_by_fraction_t'),
                              ('Диаметры фракций','diameter_by_fraction_mm'),
                              ('Удельный износ фракций','wear_by_fraction_g_t')):
                w._history_graph_kind.addItem(label,key)
            gl.addWidget(w._history_graph_kind)
            w._journal_graph=PlotPanel()
            gl.addWidget(w._journal_graph,1)
            history.addTab(graphs,'Графики')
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
            row.addWidget(w._history_table_kind,1);row.addWidget(w._history_hour)
            w._history_data=QTableWidget();w._read_only_table(w._history_data)
            w._history_data.setMinimumHeight(300)
            jl.insertWidget(2,controls);jl.insertWidget(3,w._history_data)
            # Keep controls inside the simulation tab, above its scrolling body.
            sim_scroll=tabs.widget(w.sim_tab_index)
            sim_content=sim_scroll.widget()
            sim_layout=sim_content.layout()
            options=sim_layout.itemAt(0).widget()
            if not isinstance(options,QGroupBox):
                raise RuntimeError('Не найдены параметры отрезка')
            root=QWidget()
            rl=QVBoxLayout(root);rl.setContentsMargins(4,4,4,4);rl.setSpacing(6)
            line=QHBoxLayout()
            w.sim_run_btn.setText('Пуск')
            w.sim_run_btn.setMinimumHeight(38)
            w.sim_apply.setToolTip('Перенести предложенные операции догрузки/выгрузки в план')
            line.addWidget(w.sim_run_btn,1);line.addWidget(w.sim_apply,1)
            rl.addLayout(line)
            rl.addWidget(w._segment_continue)
            tabs.removeTab(w.sim_tab_index)
            tabs.insertTab(w.sim_tab_index,root,'Симуляция работы')
            rl.addWidget(sim_scroll,1)
            sim_scroll.show()
            sim_content.show()
            # Retain original parameter widgets, status and table with callbacks.
            while sim_layout.count():
                item=sim_layout.takeAt(0)
                widget=item.widget()
                if widget is not None and widget not in (options,w.sim_status,w.sim_table):
                    widget.hide()
            result_box=QGroupBox('Результат расчёта и предложенные операции')
            result_layout=QVBoxLayout(result_box)
            w.sim_status.setSizePolicy(QSizePolicy.Policy.Preferred,QSizePolicy.Policy.Maximum)
            w.sim_status.setAlignment(Qt.AlignmentFlag.AlignTop|Qt.AlignmentFlag.AlignLeft)
            result_layout.addWidget(w.sim_status)
            w.sim_table.setMinimumHeight(90);w.sim_table.setMaximumHeight(155)
            result_layout.addWidget(w.sim_table)
            result_layout.addStretch(1)
            options.setMinimumWidth(0)
            options.setSizePolicy(QSizePolicy.Policy.Ignored,QSizePolicy.Policy.Maximum)
            result_box.setMinimumWidth(0)
            result_box.setSizePolicy(QSizePolicy.Policy.Ignored,QSizePolicy.Policy.Maximum)
            sim_layout.addWidget(_ResponsivePair(options,result_box))
            options.show();w.sim_status.show();w.sim_table.show()
            w._segment_note=QLabel('')
            w._segment_note.setWordWrap(True)
            w._segment_note.setSizePolicy(QSizePolicy.Policy.Preferred,QSizePolicy.Policy.Maximum)
            sim_layout.addWidget(w._segment_note)
            choice=QHBoxLayout()
            w._segment_kind=QComboBox()
            for key,title in SEGMENT_GROUPS:w._segment_kind.addItem(title,key)
            choice.addWidget(QLabel('Графики отрезка:'));choice.addWidget(w._segment_kind,1)
            sim_layout.addLayout(choice)
            # Independent local time cursor, not synchronized with cumulative journal.
            w._segment_plot=PlotPanel()
            w._segment_plot.setMinimumHeight(440)
            w._segment_plot.setSizePolicy(QSizePolicy.Policy.Ignored,QSizePolicy.Policy.Expanding)
            sim_layout.addWidget(w._segment_plot,1)
            w._segment_plot.show()
            w.sim_plot.hide()
            w._current_tabs=current;w._journal_tabs=history
            tabs.setCurrentIndex(0);w.right.picker.setCurrentIndex(0)
        w._workspace_panels=[p for p in w._workspace_panels if p is not w.overview_plot]
        w._current_views_ready=True
        w._psd_mode.currentIndexChanged.connect(lambda *_:_current(w))
        w._psd_fraction.currentIndexChanged.connect(lambda *_:_current(w))
        w._segment_kind.currentIndexChanged.connect(lambda *_:_segment_graph(w))
        w.sim_run_btn.clicked.connect(lambda *_:_segment_graph(w))
        _segment_graph(w)
        current.currentChanged.connect(lambda *_:_current(w))
        history.currentChanged.connect(lambda *_:_journal(w))
        w._history_table_kind.currentIndexChanged.connect(lambda *_:_table_view(w))
        w._history_hour.currentIndexChanged.connect(lambda *_:_table_view(w))
        w._history_graph_kind.currentIndexChanged.connect(lambda *_:_history_graph(w))
        # Перехват старых функций после сборки всех расширений.
        workspace_ui._one_sim_chart=lambda *_:None
        workflow_ui._sim_plot=lambda *_:None
        timeline_ui._timeline_sim_plot=lambda *_:None

    def render(w):
        if not getattr(w,'_current_views_ready',False):
            return old_render(w)
        i=w.right.tabs.currentIndex()
        if i==0:return _current(w)
        if i==w.timeline_editor_index:return _journal(w)
        if i==w.sim_tab_index:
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
            w.sim_status.setText('Параметры изменены. Нажмите «Пуск» для нового расчёта.')
            w.sim_status.setStyleSheet('color:#a9bece')
            w.sim_table.setRowCount(0)
            if w.right.tabs.currentIndex()==w.sim_tab_index:_segment_graph(w)

    MillWindow._build=build
    MillWindow.schedule=schedule
    MillWindow._render_active=render
    MillWindow._sim_done=done
