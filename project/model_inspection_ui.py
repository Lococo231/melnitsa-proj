"""Просмотр пространственной модели и заводских диаграмм."""
from __future__ import annotations
from concurrent.futures import ThreadPoolExecutor
from threading import Event
from PySide6.QtCore import Qt, QTimer
from PySide6.QtWidgets import (QDialog,QVBoxLayout,QHBoxLayout,QLabel,QComboBox,
    QDoubleSpinBox,QFormLayout,QPushButton,QFileDialog,QMessageBox,QTableWidget,
    QTableWidgetItem,QDialogButtonBox,QAbstractItemView,QTabWidget)
from matplotlib.figure import Figure
from matplotlib.backends.backend_qtagg import FigureCanvasQTAgg
from model import state_at_hour, quality_at
from spatial_model import residue


def _dialog(window,title):
    d=QDialog(window); d.setWindowTitle(title); d.resize(900,650)
    return d,QVBoxLayout(d)


def _payload(window):
    p=getattr(window,'_active_payload',None)
    controller=getattr(window,'_live_controller',None)
    if controller is not None and getattr(window,'_preview_payload_version',-1)!=controller.version:
        raise ValueError('Параметры изменились. Дождитесь актуального расчёта.')
    if p is None or not p[1].get('state_history'):
        raise ValueError('Сначала дождитесь расчёта текущих параметров')
    return p[1]


def _table(t,headers,rows):
    t.clear(); t.setColumnCount(len(headers)); t.setHorizontalHeaderLabels(headers)
    t.setRowCount(len(rows))
    for i,row in enumerate(rows):
        for j,v in enumerate(row):
            t.setItem(i,j,QTableWidgetItem('—' if v is None else f'{v:.3f}' if isinstance(v,float) else str(v)))
    t.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
    t.resizeColumnsToContents()


def _hour(layout,run):
    box=QDoubleSpinBox(); box.setDecimals(3); box.setRange(0,run['rows'][-1]['hours'])
    box.setSuffix(' ч'); box.setValue(box.maximum()); box.setKeyboardTracking(False)
    row=QHBoxLayout(); row.addWidget(QLabel('Наработка (последний расчёт)')); row.addWidget(box)
    layout.addLayout(row)
    return box


def show_spatial(window):
    try: run=_payload(window)
    except ValueError as exc:
        QMessageBox.warning(window,'Пространственная модель',str(exc)); return
    d,l=_dialog(window,'Распределение по длине мельницы')
    hour=_hour(l,run)
    label=QLabel(); label.setWordWrap(True); l.addWidget(label)
    fig=Figure(layout='constrained'); canvas=FigureCanvasQTAgg(fig); l.addWidget(canvas)
    table=QTableWidget(); l.addWidget(table)
    def draw():
        try:
            cfg,cohorts=state_at_hour(run,hour.value())
            q=quality_at(cfg,cohorts,samples=2)
            points=q['spatial_profile']
            fig.clear(); ax=fig.add_subplot(211); bx=fig.add_subplot(212)
            for ch in sorted({p['chamber'] for p in points}):
                pp=[p for p in points if p['chamber']==ch]
                x=[p['position_m'] for p in pp]
                for s in (.63,.08,.045):
                    ax.plot(x,[residue(p['fractions'],s) if p['fractions'] is not None else float('nan') for p in pp],
                            label=f'К{ch} R{s:g}')
                for p in pp:
                    for m in p.get('media',[]):
                        if m['mass_t']>0:
                            bx.scatter(p['position_m'],m['diameter_mm'],s=min(150,8*m['mass_t']),color='tab:blue',alpha=.5)
            ax.set(ylabel='Полный остаток, %',ylim=(0,100)); ax.legend(ncol=3,fontsize=8)
            bx.set(xlabel='Расстояние от входа, м',ylabel='Текущий диаметр тел, мм')
            bx.set_title('Размер маркера пропорционален массе тел в зоне (до ограничения масштаба)')
            canvas.draw_idle()
            label.setText(f"Выпуск {q['product_tph']:.2f} т/ч; засорение {100*q['clog_fraction']:.1f}%; запас {q['material_hold_t']:.2f} т")
            _table(table,['Камера','Метраж, м','J, %','Материал, т','Шары, т'],
                   [[p['chamber'],p['position_m'],100*p['fill_j'],p.get('hold_t'),sum(m['mass_t'] for m in p['media'])]
                    for p in points if 'media' in p])
        except Exception as exc: label.setText(str(exc))
    hour.valueChanged.connect(draw); draw(); d.exec()


def show_diagrams(window):
    from diagram_data import load_diagrams,compare_diagram,spatial_rates,diagram_notes
    path,_=QFileDialog.getOpenFileName(window,'Заводские диаграммы','','Диаграммы (*.xlsx *.zip)')
    if not path:return
    try:
        data=load_diagrams(path)
        run=_payload(window)
    except Exception as exc:
        QMessageBox.warning(window,'Импорт диаграмм',str(exc)); return
    d,l=_dialog(window,'Заводские пробы: факт и модель')
    combo=QComboBox()
    for item in data:combo.addItem(item['name']+' — '+item['sheet'])
    l.addWidget(combo); hour=_hour(l,run)
    sieve=QComboBox(); l.addWidget(sieve)
    info=QLabel(); info.setWordWrap(True); info.setTextFormat(Qt.TextFormat.PlainText); l.addWidget(info)
    fig=Figure(layout='constrained'); canvas=FigureCanvasQTAgg(fig); l.addWidget(canvas)
    table=QTableWidget(); l.addWidget(table)
    def draw():
        item=data[combo.currentIndex()]
        try:
            cfg,cohorts=state_at_hour(run,hour.value())
            q=quality_at(cfg,cohorts,samples=2)
            comp=compare_diagram(item,q['spatial_profile'])
            s=sieve.currentData()
            lookup={(r['number'],r['position_m'],r['chamber'],r['sieve']):r for r in comp['rows']}
            rows=[]; fig.clear(); ax=fig.add_subplot()
            for ch in sorted({p['chamber'] for p in item['rows']}):
                xx=[]; yy=[]; zz=[]
                for p in sorted(item['rows'],key=lambda r:r['position_m']):
                    if p['chamber']!=ch:continue
                    a=p['residues'].get(s)
                    r=lookup.get((p['number'],p['position_m'],ch,s))
                    b=r['predicted'] if r else None
                    rows.append([p['number'],ch,p['position_m'],a,b,None if b is None or a is None else b-a])
                    xx.append(p['position_m']); yy.append(a if a is not None else float('nan')); zz.append(b if b is not None else float('nan'))
                ax.plot(xx,yy,'o-',label=f'К{ch} факт');ax.plot(xx,zz,'--',label=f'К{ch} модель')
            ax.set(xlabel='Расстояние от входа, м',ylabel='Полный остаток, %',ylim=(0,100));ax.legend()
            canvas.draw_idle()
            _table(table,['Проба','Камера','Метраж','Факт, %','Модель, %','Ошибка, п.п.'],rows)
            rmse=comp['rmse'].get(s)
            rates=spatial_rates(item)
            notes=['; '.join(item['metadata']),f"Проб: {len(item['rows'])}; вне геометрии / нет материала: {len(comp['missing'])}",
                   'RMSE: '+(f'{rmse:.3f} п.п.' if rmse is not None else 'нет сопоставимых проб'),
                   'Локальные оценки (не коэффициенты PBM): '+ '; '.join(f"К{r['chamber']} k₁={r['k1']:.3f}, k₂={r['k2']:.3f} 1/м (R{r['fine_sieve']:g})" for r in rates)]
            info.setText('\n'.join(notes+diagram_notes(item,cfg)+item['warnings'][:5]))
        except Exception as exc:info.setText(str(exc))
    def select():
        item=data[combo.currentIndex()]
        sieve.blockSignals(True); sieve.clear()
        for s in sorted({s for p in item['rows'] for s in p['residues']},reverse=True):sieve.addItem(f'R{s:g}, %',s)
        sieve.blockSignals(False); draw()
    combo.currentIndexChanged.connect(select); sieve.currentIndexChanged.connect(draw);hour.valueChanged.connect(draw)
    fit_button=QPushButton('Условная калибровка скоростей по выбранной диаграмме')
    l.addWidget(fit_button)
    from diagram_data import fit_kinetics
    pool=ThreadPoolExecutor(max_workers=1)
    cancel=Event()
    timer=QTimer(d);timer.setInterval(100)
    future=None
    def calculate(h,index):
        cfg,cohorts=state_at_hour(run,h)
        return fit_kinetics(cfg,cohorts,data[index],validation_diagrams=data,cancelled=cancel.is_set)
    def fit():
        nonlocal future
        for widget in (fit_button,combo,hour,sieve):widget.setEnabled(False)
        info.setText('Калибровка скоростей в фоновом потоке…')
        future=pool.submit(calculate,hour.value(),combo.currentIndex())
        timer.start()
    def poll():
        if future is None or not future.done():return
        timer.stop()
        for widget in (fit_button,combo,hour,sieve):widget.setEnabled(True)
        try:
            result=future.result()
            msg=(f"Интенсивность: {result['selection_rate_h']:.4g} 1/ч; истирание: {result['fines_attrition_rate_h']:.4g} 1/ч.\n"
                 f"RMSE по ситам: {result['rmse_before']:.3f} → {result['rmse']:.3f} п.п.\n"
                 "Оценка условна: приняты текущая загрузка, питание, режим и установившееся состояние. "
                 "Это не подтверждение действительных заводских коэффициентов.\n")
            if result['validation']:
                msg+="Другие диаграммы той же мельницы и марки при тех же принятых условиях:\n"
                for row in result['validation']:
                    if 'reason' in row:
                        msg+=f"{row['name']}: {row['reason']}\n"
                    else:
                        msg+=f"{row['name']}: RMSE {row['rmse_before']:.3f} → {row['rmse_after']:.3f} п.п.\n"
            else:
                msg+="Независимая диаграмма с подтверждённой той же мельницей и маркой отсутствует.\n"
            msg+="Применить только два коэффициента к текущим настройкам?"
            if QMessageBox.question(d,'Условная калибровка',msg)==QMessageBox.StandardButton.Yes:
                window.config_data.update({k:result[k] for k in ('selection_rate_h','fines_attrition_rate_h')})
                window.schedule()
                d.accept()
            else:draw()
        except Exception as exc:QMessageBox.warning(d,'Калибровка',str(exc));draw()
    fit_button.clicked.connect(fit);timer.timeout.connect(poll)
    try:select();d.exec()
    finally:timer.stop();cancel.set();pool.shutdown(wait=False,cancel_futures=True)



def show_parameters(window):
    specs=[
        ('selection_rate_h','Интенсивность разрушения, 1/ч',30.,0.,6000.),
        ('fines_attrition_rate_h','Истирание мелочи, 1/ч',1.2,0.,6000.),
        ('segregation_strength','Сила сегрегации',.65,0.,1.),
        ('segregation_width','Ширина распределения',.22,.03,1.),
        ('segregation_tau_h','Время перераспределения, ч',12.,.01,10000.),
        ('screen_capacity_tph','Пропускная способность чистого сита, т/ч',100.,.001,1000000.),
        ('screen_clog_ratio','Коэффициент засорения',1.,0.,100.),
        ('blaine_calibration','Коэффициент Блейна',1.,.01,10.)]
    d,l=_dialog(window,'Коэффициенты пространственной модели')
    l.addWidget(QLabel('Предварительные параметры. Требуют заводской калибровки.'))
    f=QFormLayout(); l.addLayout(f); fields={}
    try: cfg=window.collect_config(check_schedule_horizon=False)
    except Exception as exc:
        QMessageBox.warning(window,'Коэффициенты',str(exc));return
    for key,name,default,lo,hi in specs:
        box=QDoubleSpinBox();box.setDecimals(4);box.setRange(lo,hi);box.setValue(float(cfg.get(key,default)))
        f.addRow(name,box);fields[key]=box
    buttons=QDialogButtonBox(QDialogButtonBox.StandardButton.Ok|QDialogButtonBox.StandardButton.Cancel)
    buttons.accepted.connect(d.accept);buttons.rejected.connect(d.reject);l.addWidget(buttons)
    if d.exec():
        window.config_data.update({k:v.value() for k,v in fields.items()})
        window.schedule()


def install_menu(window):
    window.model_menu.addAction('Распределение по длине и наработке…',lambda:show_spatial(window))
    window.model_menu.addAction('Импорт и сравнение заводских диаграмм…',lambda:show_diagrams(window))
    window.model_menu.addAction('Коэффициенты пространственной модели…',lambda:show_parameters(window))
    window.model_menu.addAction('Прогноз догрузки на выбранном часу…',lambda:show_forecast(window))
    window.model_menu.addAction('Обратная оценка состава загрузки…',lambda:show_inverse(window))


def show_forecast(window):
    from production_planning import plan_reload
    try:run=_payload(window)
    except ValueError as exc:
        QMessageBox.warning(window,'Прогноз догрузки',str(exc));return
    d,l=_dialog(window,'Прогноз догрузки в текущем состоянии')
    hour=_hour(l,run)
    form=QFormLayout();l.addLayout(form)
    horizon=QDoubleSpinBox();horizon.setRange(.25,168);horizon.setValue(24);horizon.setSuffix(' ч')
    form.addRow('Прогноз при постоянном режиме',horizon)
    note=QLabel('Проверяются варианты догрузки и переходный процесс. Никакие операции автоматически не применяются.')
    note.setWordWrap(True);l.addWidget(note)
    button=QPushButton('Подобрать');l.addWidget(button)
    table=QTableWidget();l.addWidget(table)
    pool=ThreadPoolExecutor(max_workers=1);cancel=Event();timer=QTimer(d);timer.setInterval(100)
    future=None
    def start():
        nonlocal future
        button.setEnabled(False);hour.setEnabled(False);horizon.setEnabled(False)
        table.setRowCount(0);note.setText('Расчёт вариантов…')
        future=pool.submit(plan_reload,run['config'],run,hour=hour.value(),forecast_h=horizon.value(),cancelled=cancel.is_set)
        timer.start()
    def poll():
        if future is None or not future.done():return
        timer.stop();button.setEnabled(True);hour.setEnabled(True);horizon.setEnabled(True)
        try:
            result=future.result()
            note.setText(result['status']+f" Проверено вариантов: {result['evaluated']}.")
            _table(table,['Камера','Тип','Материал','Диаметр, мм','Догрузка, т'],
                [[r['chamber'],r['type'],r['material'],r['diameter_mm'],r['initial_t']] for r in result['rows']])
        except Exception as exc:note.setText(str(exc))
    button.clicked.connect(start);timer.timeout.connect(poll)
    try:d.exec()
    finally:timer.stop();cancel.set();pool.shutdown(wait=False,cancel_futures=True)


def show_inverse(window):
    from PySide6.QtWidgets import QLineEdit
    from inverse_charge import estimate_charge
    try:cfg=window.collect_config(check_schedule_horizon=False)
    except Exception as exc:
        QMessageBox.warning(window,'Обратная задача',str(exc));return
    d,l=_dialog(window,'Оценка состава по фактическим остаткам')
    note=QLabel('Введите измеренные полные остатки на выходе мельницы (не после сепаратора). '
                'Допустимые размеры и суммарная масса по камерам берутся из текущей загрузки. '
                'Пропуски оставьте пустыми. Результат неоднозначен и не применяется автоматически.')
    note.setWordWrap(True);l.addWidget(note)
    f=QFormLayout();l.addLayout(f);fields={}
    for s in (.63,.2,.08,.045,.032,.02,.01):
        box=QLineEdit();f.addRow(f'R{s:g}, %',box);fields[s]=box
    button=QPushButton('Оценить составы');l.addWidget(button)
    variants=QComboBox();l.addWidget(variants)
    table=QTableWidget();l.addWidget(table)
    pool=ThreadPoolExecutor(max_workers=1);cancel=Event();timer=QTimer(d);timer.setInterval(100)
    future=None;result=None
    def start():
        nonlocal future,result
        try:measured={s:float(b.text().strip().replace(',','.')) for s,b in fields.items() if b.text().strip()}
        except ValueError:
            note.setText('Введите числовые остатки, в процентах.');return
        result=None;variants.clear();table.setRowCount(0)
        button.setEnabled(False)
        for b in fields.values():b.setEnabled(False)
        note.setText('Подбор вариантов загрузки…')
        future=pool.submit(estimate_charge,cfg,measured,cancelled=cancel.is_set);timer.start()
    def show():
        if result is None or variants.currentIndex()<0:return
        r=result['variants'][variants.currentIndex()]
        note.setText(f"RMSE: {r['rmse']:.3f} п.п.; выпуск: {r['product_tph']:.2f} т/ч. "
                     f"Проверено составов: {result['evaluated']}. "
                     +" | ".join(f"R{s:g}: факт {a:.2f}%, расчёт {r['predicted'][s]:.2f}%" for s,a in result['measured'].items())
                     +" | Условная оценка, не восстановленный однозначно фактический состав.")
        _table(table,['Камера','Тип','Материал','Диаметр, мм','Оценка массы, т'],
               [[x['chamber'],x['type'],x['material'],x['diameter_mm'],x['initial_t']] for x in r['rows']])
    def poll():
        nonlocal result
        if future is None or not future.done():return
        timer.stop();button.setEnabled(True)
        for b in fields.values():b.setEnabled(True)
        try:
            result=future.result()
            for i,r in enumerate(result['variants'],1):variants.addItem(f"Вариант {i}: RMSE {r['rmse']:.3f} п.п.")
            show()
        except Exception as exc:note.setText(str(exc))
    button.clicked.connect(start);timer.timeout.connect(poll);variants.currentIndexChanged.connect(show)
    try:d.exec()
    finally:timer.stop();cancel.set();pool.shutdown(wait=False,cancel_futures=True)
