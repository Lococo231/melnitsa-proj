"""Сменный сценарий: ручной/CSV грансостав -> барабан -> цемент и часы -> прогноз.

Применяется поверх production_ui.install() без изменения расчётного ядра.
Планировщик работает в Qt-потоке задач; элементы GUI обновляются только главной
нитью. Затраты тяжелого перебора не блокируют перемещение бегунков.
"""
from __future__ import annotations

from copy import deepcopy
from html import escape as html_escape
from math import fsum

from PySide6.QtCore import Qt, QObject, QRunnable, QThreadPool, Signal, QSignalBlocker
from PySide6.QtWidgets import (QComboBox, QDoubleSpinBox, QFormLayout, QGroupBox,
    QHBoxLayout, QLabel, QPushButton, QSlider, QSpinBox,
    QVBoxLayout, QWidget, QMessageBox, QScrollArea)

from model import CLASSES, DEFAULT_CEMENT_TRANSITION_H, MAX_CEMENT_TRANSITION_H, cement_transition_hours
from production_planning import PROFILES
from shift_simulation import operation_day
from operation_timeline import PLAN_KEYS, continuation_config, simulate_operation_timeline, simulation_cancel_event
from production_ui import _attach_slider, _attach_help, show_help_dialog
from simulation_view import SimulationView
from ui_data import (SIMULATION_DAYS, SIMULATION_HOURS, SIMULATION_HOURS_DECIMALS,
                     is_valid_input, simulation_period)

DESCRIPTION = ('Марка цемента задаёт цели технологической карты. '
               'Блейн и остатки на ситах рассчитываются по модели.')

class SimSignals(QObject):
    completed = Signal(int, object)
    failed = Signal(int, str)
    progress = Signal(int, str, object)
    charts_ready = Signal(int, str, object)
    charts_failed = Signal(int, str, str)


def request_simulation_refresh(window):
    controller = getattr(window, '_live_controller', None)
    if (getattr(window, '_current_views_ready', False) and controller is not None
            and controller.prepared_version == controller.version
            and window.right.tabs.currentIndex() == window.sim_tab_index
            and window._sim_auto_pending and not window._loading):
        window._run_shift_simulation(optimize=False)


def cancel_simulation(window):
    if window._sim_cancel_event is not None:
        window._sim_cancel_event.set()
    window._sim_pool.clear()


class SimJob(QRunnable):
    def __init__(self, number, cfg, signals, cancel_event, optimize):
        super().__init__()
        self.number = number
        self.cfg = cfg
        self.signals = signals
        self.cancel_event = cancel_event
        self.optimize = optimize

    def run(self):
        def progress(stage, info):
            self.signals.progress.emit(self.number, stage, info)

        try:
            result = simulate_operation_timeline(
                self.cfg, optimize=self.optimize, observations=90, parallel=self.optimize,
                max_actions=3, cancel_event=self.cancel_event,
                progress_callback=progress if self.optimize else None)
        except InterruptedError:
            return
        except Exception as exc:
            self.signals.failed.emit(self.number, str(exc))
        else:
            self.signals.completed.emit(self.number, result)


def _clickable_label(form, field, help_text, section):
    label=form.labelForField(field)
    if isinstance(label,QLabel):
        orig=label.text()
        label.setText(f'<a href="help" style="color:#ffdb66;text-decoration:none">{html_escape(orig)} ⓘ</a>')
        label.setTextFormat(Qt.TextFormat.RichText)
        label.setTextInteractionFlags(Qt.TextInteractionFlag.LinksAccessibleByMouse
                                      | Qt.TextInteractionFlag.LinksAccessibleByKeyboard)
        label.linkActivated.connect(lambda _=None,t=orig,msg=help_text:
                                    show_help_dialog(field.window(),t,msg,section))


def _make_slider(spin: QDoubleSpinBox, lower=0., upper=100.) -> QSlider:
    slider = QSlider(Qt.Orientation.Horizontal)
    slider.setRange(0, 1000)
    def from_spin(value):
        with QSignalBlocker(slider):
            slider.setValue(round(1000 * (value-lower) / max(upper-lower,1e-8)))
    def from_slider(value):
        spin.setValue(round(lower + (upper-lower)*value/1000., 2))
    spin.valueChanged.connect(from_spin)
    slider.valueChanged.connect(from_slider)
    from_spin(spin.value())
    return slider


def _render_summary(window, result):
    from workspace_logic import recommendation_rows

    bad = result.get('first_bad')
    msg = (f'{result["profile"]} · {result["hours"]:g} ч наработки '
           f'({result["days"]} × {result["hours_per_day"]:g} ч).\n')
    if bad:
        when = operation_day(bad['hour'], result['hours_per_day'])
        msg += f'Первое отклонение на {bad["hour"]:g} ч ({when}). ' + ', '.join(bad['violations']) + '.\n'
    end = result['final_state']['cement_state']
    if end['remaining_h']:
        msg += f'К концу отрезка до завершения перехода останется {end["remaining_h"]:g} ч.\n'
    msg += result['status']
    actions = result.get('actions') or []
    if result.get('evaluated'):
        msg += f'\nПроверено сценариев {result["evaluated"]} · процессов {result["parallel_workers"]}.'
    if actions:
        msg += '\nЧтобы включить предложенные операции в прогноз, нажмите «Добавить в план».'
        msg += f'\nПериод соответствия после вмешательства {actions[0]["valid_hours"]:g} ч по контрольным точкам.'
    if result.get('parallel_warning'):
        msg += '\n' + str(result['parallel_warning'])
    window.sim_status.setText(msg)
    window.sim_status.setStyleSheet('color:#ff8585' if bad and not actions else 'color:#8ddfc5')
    window.sim_apply.setEnabled(bool(actions))
    window.sim_table.setVisible(bool(actions))
    if actions:
        rows = recommendation_rows(result)
        window._populate_result(window.sim_table, rows, list(rows[0]))


def install(MillWindow):
    if getattr(MillWindow, '_workflow_installed', False):
        return
    MillWindow._workflow_installed = True
    previous_build = MillWindow._build
    previous_collect = MillWindow.collect_config
    previous_load = MillWindow.load_config
    previous_draw = MillWindow._draw_results
    previous_render = MillWindow._render_active
    previous_schedule = MillWindow.schedule

    def build(self):
        previous_build(self)
        self._sim_generation = 0
        self._sim_result = None
        self._sim_running = False
        self._sim_dirty = True
        self._sim_auto_pending = True
        self._profile_explicit_mill = None
        self._sim_pool = QThreadPool(self)
        self._sim_pool.setMaxThreadCount(1)
        self._sim_signals = SimSignals(self)
        self._sim_signals.completed.connect(self._sim_done, Qt.ConnectionType.QueuedConnection)
        self._sim_signals.failed.connect(self._sim_fail, Qt.ConnectionType.QueuedConnection)
        self._sim_cancel_event = None

        # 1) Оператор видит ввод грансостава, затем ввод геометрии.
        feedpage = QScrollArea()
        feedpage.setWidgetResizable(True)
        body = QWidget()
        feed_layout = QVBoxLayout(body)
        feedpage.setWidget(body)
        self.left.tabs.insertTab(0, feedpage, 'Грансостав клинкера')
        self.left.picker.insertItem(0,'Грансостав клинкера')
        self.left.tabs.setTabText(1,'Барабан и камеры')
        self.left.tabs.setTabText(2,'Подача и режим')
        self.left.picker.setItemText(1,'Барабан и камеры')
        self.left.picker.setItemText(2,'Подача и режим')
        explain = QLabel('<a href="help" style="color:#ffdb66; text-decoration:none">Фракционный состав ⓘ</a>')
        explain.setTextFormat(Qt.TextFormat.RichText)
        explain.setTextInteractionFlags(Qt.TextInteractionFlag.LinksAccessibleByMouse
                                        | Qt.TextInteractionFlag.LinksAccessibleByKeyboard)
        explain.setToolTip('Нажмите для пояснения')
        explain.linkActivated.connect(lambda *_: show_help_dialog(
            self, 'Фракционный состав',
            'Введите заводской гранулометрический состав по десяти размерным классам; сумма долей — 100%. '
            'Можно загрузить CSV через меню «Файл». Точные фракции нужны для расчёта R0,08 и R0,045. '
            'Каждая доля показывает массовую часть клинкера в указанном диапазоне размеров.', 'quality'))
        feed_layout.addWidget(explain)
        self.feed_preset_button = QPushButton('Установить грансостав из базы…')
        self.feed_preset_button.clicked.connect(lambda: self.database.open_component('clinker'))
        feed_layout.addWidget(self.feed_preset_button, alignment=Qt.AlignmentFlag.AlignLeft)
        group = QGroupBox('Размерные классы, масс. %')
        form = QFormLayout(group)
        self.feed_spins = []
        self._setting_feed = False
        for size in CLASSES:
            spin = QDoubleSpinBox()
            spin.setDecimals(2)
            spin.setRange(0.,100.)
            spin.setSingleStep(.1)
            box = QWidget()
            v=QVBoxLayout(box)
            v.setContentsMargins(0,0,0,0)
            v.setSpacing(2)
            v.addWidget(spin)
            v.addWidget(_make_slider(spin))
            form.addRow(f'{size} мм', box)
            _clickable_label(form,box,f'Доля материала класса {size} мм в исходном клинкере, масс. %. Сумма десяти классов должна составлять около 100%. Графики остатков на ситах рассчитываются из этих долей.', 'quality')
            self.feed_spins.append(spin)
            spin.valueChanged.connect(self._feed_changed)
        feed_layout.addWidget(group)
        self.feed_total = QLabel('Сумма: 100%')
        feed_layout.addWidget(self.feed_total)
        row=QHBoxLayout()
        b=QPushButton('Нормировать до 100%')
        b.clicked.connect(self._normalize_feed)
        row.addWidget(b)
        row.addStretch(1)
        feed_layout.addLayout(row)
        feed_layout.addStretch(1)
        # Восстановить импорт CSV из предыдущего меню.
        file_menu = next((action.menu() for action in self.menuBar().actions()
                          if action.text().replace('&','')=='Файл'),None)
        if file_menu and not any('грансостава клинкера' in a.text() for a in file_menu.actions()):
            file_menu.addAction('Импорт грансостава клинкера CSV…',self.open_clinker)

        # 3) Выбор цемента и времени находятся именно на вкладке симуляции.
        overview = self.right.tabs.widget(0)
        old_group = overview.layout().itemAt(0).widget()
        if isinstance(old_group, QGroupBox) and old_group.title()=='Контроль качества и производительности':
            old_group.hide()
        view = self._simulation_view = SimulationView(type(self.overview_plot))
        self.sim_run_btn, self.sim_apply = view.run_button, view.apply_button
        self.sim_record = view.record_button
        self.sim_record_feedback = view.record_feedback
        self.sim_status, self.sim_table = view.status, view.table
        self._segment_continue = view.continue_box
        self._segment_kind, self._segment_plot, self._segment_note = view.chart, view.plot, view.note
        self._read_only_table(self.sim_table)
        self.sim_run_btn.clicked.connect(lambda: self._run_shift_simulation(optimize=True))
        self.sim_record.clicked.connect(lambda: self._record_simulation())
        self.sim_apply.clicked.connect(self._apply_shift_action)
        form = view.form
        self.cement_profile=QComboBox()
        self.cement_profile.addItems(list(PROFILES))
        form.addRow('Вид цемента',self.cement_profile)
        _clickable_label(form,self.cement_profile,'Выбор технологических целей R0,08, R0,045 и Блейна из технологической карты.', 'quality')
        self.cement_transition = QDoubleSpinBox()
        self.cement_transition.setRange(0., MAX_CEMENT_TRANSITION_H)
        self.cement_transition.setDecimals(2)
        self.cement_transition.setValue(DEFAULT_CEMENT_TRANSITION_H)
        form.addRow('Время перехода, ч', self.cement_transition)
        _clickable_label(form, self.cement_transition,
                         'Наработка от смены марки до полного выхода прежней марки из расчётной смеси.',
                         'quality')
        self.sim_days=QSpinBox()
        self.sim_days.setRange(*SIMULATION_DAYS)
        self.sim_days.setValue(5)
        day_box = QWidget()
        day_stack = QVBoxLayout(day_box)
        day_stack.setContentsMargins(0,0,0,0)
        day_stack.addWidget(self.sim_days)
        day_slider = QSlider(Qt.Orientation.Horizontal)
        day_slider.setRange(*SIMULATION_DAYS)
        day_slider.setValue(5)
        self.sim_days.valueChanged.connect(lambda v: day_slider.setValue(v))
        day_slider.valueChanged.connect(self.sim_days.setValue)
        day_stack.addWidget(day_slider)
        form.addRow('Дней работы',day_box)
        _clickable_label(form,day_box,'Количество рабочих дней в прогнозе. Наработка учитывает только часы работы мельницы.', 'geometry')
        self.sim_hours=QDoubleSpinBox()
        self.sim_hours.setRange(*SIMULATION_HOURS)
        self.sim_hours.setDecimals(SIMULATION_HOURS_DECIMALS)
        self.sim_hours.setSingleStep(.5)
        self.sim_hours.setValue(8.)
        form.addRow('Часов в день',self.sim_hours)
        _attach_slider(form,self.sim_hours,'simulation_hours_per_day')
        _clickable_label(form,form.itemAt(form.rowCount()-1,QFormLayout.ItemRole.FieldRole).widget(),'Продолжительность работы за одни сутки без перерывов и остановок.', 'geometry')
        self.target_product=QDoubleSpinBox()
        self.target_product.setRange(0.,20000.)
        self.target_product.setDecimals(2)
        self.target_product.setValue(72.)
        form.addRow('Минимум выпуска, т/ч',self.target_product)
        _attach_help(form,self.target_product,'target_product_tph')
        _attach_slider(form,self.target_product,'target_product_tph')
        note = QLabel(DESCRIPTION)
        note.setWordWrap(True)
        form.addRow(note)
        def profile_changed():
            if not self._loading:
                self._profile_explicit_mill = self.geometry_fields['name'].text()
            self.schedule()
        self.cement_profile.currentIndexChanged.connect(profile_changed)
        for widget in (self.sim_days, self.sim_hours, self.target_product, self.cement_transition):
            widget.valueChanged.connect(self.schedule)
        # Часы прогнозного горизонта получают из дней * часов/день.
        # Не оставляем второй независимый регулятор того же периода слева.
        horizon=self.inputs['horizon_h']
        horizon.setReadOnly(True)
        horizon.setToolTip('Автоматически: дни × часы в день на вкладке Симуляция смен')
        for slider in horizon.parentWidget().findChildren(QSlider):
            slider.setEnabled(False)
        def sync_horizon(*_):
            with QSignalBlocker(horizon):
                horizon.setValue(self.sim_days.value()*self.sim_hours.value())
        self.sim_days.valueChanged.connect(sync_horizon)
        self.sim_hours.valueChanged.connect(sync_horizon)
        sync_horizon()
        self.sim_tab_index = self.right.tabs.count()
        self.right.addTab(view, 'Симуляция работы')
        self.right.tabs.setCurrentIndex(self.sim_tab_index)
        self.left.tabs.setCurrentIndex(0)

    def set_feed_fractions(self, fractions):
        self._setting_feed = True
        try:
            for spin, value in zip(self.feed_spins, fractions):
                spin.setValue(float(value))
        finally:
            self._setting_feed = False
        self._feed_changed()

    def feed_changed(self,*_):
        if self._setting_feed:
            return
        total=fsum(spin.value() for spin in self.feed_spins)
        valid=abs(total-100) <= 1.
        self.feed_total.setText(f'Сумма: {total:.2f}%  ' + ('✓' if valid else '✕ Нужно около 100%'))
        self.feed_total.setStyleSheet('color:#8adbb4' if valid else 'color:#ff727c')
        self.schedule()

    def normalize_feed(self):
        total=fsum(w.value() for w in self.feed_spins)
        if total <= 0:
            QMessageBox.warning(self,'Грансостав','Сумма всех фракций должна быть больше нуля')
            return
        remaining=100.
        fractions = []
        for i, spin in enumerate(self.feed_spins):
            part = spin.value() * 100. / total if i < len(self.feed_spins) - 1 else remaining
            value = max(0., round(part, spin.decimals()))
            fractions.append(value)
            remaining -= value
        self._set_feed_fractions(fractions)

    def collect(self, **kwargs):
        cfg=previous_collect(self, **kwargs)
        cfg['feed_fraction']=[spin.value() for spin in self.feed_spins]
        total=fsum(cfg['feed_fraction'])
        if not 99. <= total <= 101.:
            raise ValueError('Сумма долей грансостава должна быть около 100%')
        cfg['simulation_days']=self.sim_days.value()
        cfg['simulation_hours_per_day']=self.sim_hours.value()
        cfg['horizon_h']=self.sim_days.value()*self.sim_hours.value()
        cfg['cement_transition_h'] = self.cement_transition.value()
        return cfg

    def load(self,cfg,calculate=False):
        cfg=deepcopy(cfg)
        days,hours=simulation_period(cfg)
        cfg['horizon_h'] = days * hours
        is_valid_input(cfg)
        with QSignalBlocker(self.sim_days),QSignalBlocker(self.sim_hours),QSignalBlocker(self.cement_transition):
            self.sim_days.setValue(days)
            self.sim_hours.setValue(hours)
            self.cement_transition.setValue(cement_transition_hours(cfg))
        self._set_feed_fractions(cfg['feed_fraction'])
        # Должно совпадать с горизонтом, иначе calculate/collect разойдутся.
        cfg['horizon_h']=self.sim_days.value()*self.sim_hours.value()
        self._sim_dirty=True
        self._sim_auto_pending=True
        self._sim_result=None
        self.sim_apply.setEnabled(False)
        self.sim_record.setEnabled(False)
        try:
            previous_load(self,cfg,calculate=calculate)
        finally:
            self._loading = False

    def draw_results(self,cfg,run,quality,recommendation):
        previous_draw(self,cfg,run,quality,recommendation)
        if getattr(self, '_live_controller', None) is not None:
            # schedule()/load/run own invalidation. A late preview for the same
            # inputs must not invalidate an already completed explicit run.
            return
        self._sim_dirty=True
        if self.right.tabs.currentIndex()==self.sim_tab_index and not self._loading:
            request_simulation_refresh(self)

    def render_active(self):
        if self.right.tabs.currentIndex()==self.sim_tab_index:
            if self._sim_result is not None and not self._sim_dirty:
                _render_summary(self,self._sim_result)
            elif not self._loading:
                request_simulation_refresh(self)
            return
        previous_render(self)

    def schedule(self,*args):
        if hasattr(self,'_sim_generation') and not self._loading:
            self._sim_generation += 1
            self._sim_dirty = True
            if hasattr(self,'sim_apply'):
                self.sim_apply.setEnabled(False)
        return previous_schedule(self,*args)

    def run_simulation(self, *, optimize=True):
        self._sim_auto_pending = False
        try:
            segments=getattr(self,'_sim_segments',[])
            continuing=bool(segments and self._segment_continue.isChecked())
            cfg=self.collect_config(check_schedule_horizon=not continuing)
            snapshot=deepcopy(cfg)
            if continuing:
                last=segments[-1]
                cfg=continuation_config(cfg,last['result'],last['snapshot'])
        except Exception as exc:
            self.sim_status.setStyleSheet('color:#ff8585')
            self.sim_status.setText('Проверьте ввод. '+str(exc))
            return
        self._sim_generation += 1
        n=self._sim_generation
        self._sim_dirty=True
        self._sim_running=True
        self.sim_apply.setEnabled(False)
        self.sim_record.setEnabled(False)
        self.sim_run_btn.setEnabled(False)
        cancel_simulation(self)
        self._sim_cancel_event = simulation_cancel_event()
        self.sim_status.setStyleSheet('color:#aec0ce')
        self.sim_status.setText('Подбирается план изменений…' if optimize else 'Рассчитывается прогноз…')
        self._segment_pending_snapshot = snapshot
        self._segment_pending_continuing = continuing
        self._segment_pending_plan = {key: deepcopy(cfg.get(key, [])) for key in PLAN_KEYS}
        self._sim_pool.start(SimJob(n, cfg, self._sim_signals, self._sim_cancel_event, optimize))

    def sim_done(self,n,result):
        if n != self._sim_generation:
            return  # после изменения параметров старый ответ не отображаем
        self._sim_running=False
        self._sim_dirty=False
        self._sim_result=result
        self.database.refresh_record_action()
        self.sim_run_btn.setEnabled(True)
        if self.right.tabs.currentIndex()==self.sim_tab_index:
            _render_summary(self,result)

    def sim_fail(self,n,error):
        if n!=self._sim_generation:
            return
        self._sim_running=False
        self.sim_run_btn.setEnabled(True)
        self.sim_status.setText('Ошибка симуляции: '+error)
        self.sim_status.setStyleSheet('color:#ff8585')

    def apply_action(self):
        result=self._sim_result
        if not result or not result.get('action'):
            return
        act=result['action']
        if act['direction']!='add':
            QMessageBox.information(self,'Выгрузка','Базовый журнал допускает только догрузки. '
                'Выгрузку нельзя внести как отрицательную догрузку; используйте план как рекомендацию технологу.')
            return
        response=QMessageBox.question(self,'Внести догрузку в план?',
            f'Добавить событие {act["tons"]:.3f} т на {act["hour"]:g}-м часе? '
            'Это изменит модельный журнал, но не выполнит действие на производстве.')
        if response!=QMessageBox.StandardButton.Yes:
            return
        row={**act['target'], 'hour':act['hour'],'tons':act['tons'],'drum':1}
        rows=self._table_rows('manual_reloads')
        rows.append(row)
        self._fill_table('manual_reloads',rows)
        self.schedule()

    MillWindow._build=build
    MillWindow.schedule=schedule
    MillWindow.collect_config=collect
    MillWindow.load_config=load
    MillWindow._draw_results=draw_results
    MillWindow._render_active=render_active
    MillWindow._set_feed_fractions=set_feed_fractions
    MillWindow._feed_changed=feed_changed
    MillWindow._normalize_feed=normalize_feed
    MillWindow._run_shift_simulation=run_simulation
    MillWindow._sim_done=sim_done
    MillWindow._sim_fail=sim_fail
    MillWindow._apply_shift_action=apply_action
