"""Текущие срезы и история завершённых отрезков; без скрытой симуляции."""
from __future__ import annotations
import math
import numpy as np
from PySide6.QtCore import QSignalBlocker
from PySide6.QtWidgets import (QComboBox, QHBoxLayout, QLabel, QTabWidget,
                               QTableWidget, QVBoxLayout, QWidget)
import production_ui
import workspace_ui
import timeline_ui
import workflow_ui
from spatial_model import granulometry_rows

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
    if page==1:
        w._refresh_grinding_stages()
    elif page==2:
        rows=run['cohort_results']
        _fill(w,w.start_table,rows)
        panel=w.start_plot
        panel.figure.clear()
        ax=panel.figure.add_subplot(111)
        groups={}
        for c in rows:
            if c['Текущая масса, т']>0:
                groups.setdefault(c['Камера'],[]).append(c)
        for i,(ch,items) in enumerate(sorted(groups.items())):
            ax.scatter([r['Ø текущ., мм'] for r in items],
                       [r['Текущая масса, т'] for r in items],
                       label=f'Камера {ch}',color=production_ui.PALETTE[i])
        panel.axis(ax,'Фактический состав загрузки','Диаметр, мм','Масса партии, т')
        if groups:ax.legend(labelcolor='#ebf5fc')
        panel.figure.tight_layout(pad=2)
        panel.canvas.draw_idle()
    elif page==3:
        _fill(w,w._current_psd,granulometry_rows(quality['spatial_profile']))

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
            w.overview_plot.hide()
            w.overview_hours.parentWidget().hide()
            # Группа с прежними дублирующими уставками скрыта; статус нужен в обзоре.
            overview.layout().addWidget(w.quality_status)
            w.quality_status.show()
            current.addTab(overview,'На данный момент')
            current.addTab(w._grind_stages,'Контроль помола')
            media=w._media_stages.widget(0)
            with QSignalBlocker(w._media_stages):
                w._media_stages.removeTab(0)
            current.addTab(media,'Мелющие тела')
            psd=QWidget(); pl=QVBoxLayout(psd)
            pl.addWidget(QLabel('Массовые доли размерных классов по метражам барабана, %'))
            w._current_psd=QTableWidget();w._read_only_table(w._current_psd)
            pl.addWidget(w._current_psd,1)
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
            # Закреплённая панель вне прокручиваемого содержимого симуляции.
            header=QWidget(); header.setObjectName('simulation-run-header')
            hl=QVBoxLayout(header); hl.setContentsMargins(2,2,2,2)
            line=QHBoxLayout();hl.addLayout(line)
            w.sim_run_btn.setText('Пуск')
            w.sim_run_btn.setMinimumHeight(42)
            w.sim_apply.setToolTip('Перенести предложенные операции догрузки/выгрузки в план')
            line.addWidget(w.sim_run_btn,1);line.addWidget(w.sim_apply,1)
            hl.addWidget(w._segment_continue)
            w.right.layout().insertWidget(w.right.layout().indexOf(tabs),header)
            w.sim_plot.hide()
            w._workspace_chart_picker.hide()
            w._workspace_chart_hint.hide()
            sim_layout=w.sim_plot.parentWidget().layout()
            for i in range(sim_layout.count()):
                sub=sim_layout.itemAt(i).layout()
                if sub is not None and sub.indexOf(w._workspace_chart_picker)>=0:
                    for j in range(sub.count()):
                        widget=sub.itemAt(j).widget()
                        if widget is not None:widget.hide()
            w._current_tabs=current;w._journal_tabs=history
            tabs.setCurrentIndex(0);w.right.picker.setCurrentIndex(0)
        w._workspace_panels=[p for p in w._workspace_panels if p is not w.overview_plot]
        w._current_views_ready=True
        header.setVisible(tabs.currentIndex()==w.sim_tab_index)
        tabs.currentChanged.connect(lambda i:header.setVisible(i==w.sim_tab_index))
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
        return old_render(w)

    def done(w,n,result):
        old_done(w,n,result)
        if n==w._sim_generation and getattr(w,'_current_views_ready',False):
            if w.right.tabs.currentIndex()==w.timeline_editor_index:_journal(w)

    MillWindow._build=build
    MillWindow._render_active=render
    MillWindow._sim_done=done
