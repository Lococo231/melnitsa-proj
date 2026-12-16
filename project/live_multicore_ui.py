"""Фоновый расчёт текущего среза с задержкой ввода и проверкой актуальности."""
from __future__ import annotations

from copy import deepcopy
import threading
from PySide6.QtCore import QObject, QEvent, QTimer, QThreadPool, QRunnable, Signal, Slot, Qt
from PySide6.QtWidgets import QApplication, QAbstractScrollArea, QAbstractSpinBox, QComboBox, QLabel, QSlider

import live_preview_core
import mill_visual_ui
import workspace_ui
from workflow_ui import cancel_simulation, request_simulation_refresh


class _Signals(QObject):
    ready = Signal(int, object)
    failed = Signal(int, str)


class _SignalGate:
    """Mute worker emissions before QApplication can destroy Qt signal owners."""
    def __init__(self, signal, closed):
        self.signal = signal
        self.closed = closed

    def connect(self, *args, **kwargs):
        return self.signal.connect(*args, **kwargs)

    def emit(self, *args):
        if self.closed.is_set():
            return
        try:
            self.signal.emit(*args)
        except RuntimeError:
            # aboutToQuit may race a worker which passed the first check.
            if not self.closed.is_set():
                raise


class _WorkerSignals:
    def __init__(self, source, names):
        self.source = source
        self.closed = threading.Event()
        for name in names:
            setattr(self, name, _SignalGate(getattr(source, name), self.closed))

    def close(self):
        self.closed.set()


class _Task(QRunnable):
    def __init__(self, signals, version, cfg):
        super().__init__()
        self.signals = signals
        self.version = version
        self.cfg = cfg

    def run(self):
        if self.signals.closed.is_set():
            return
        try:
            value = live_preview_core.calculate_preview(self.cfg)
        except Exception as exc:
            self.signals.failed.emit(self.version, str(exc))
        else:
            self.signals.ready.emit(self.version, value)


class WheelGuard(QObject):
    """Колесо прокручивает страницу над полями и закрытыми списками."""
    def eventFilter(self,obj,event):
        if event.type() != QEvent.Type.Wheel or not isinstance(obj, (QComboBox, QAbstractSpinBox, QSlider)):
            return False
        # Mouse wheel can still be used to scroll an explicitly opened popup.
        if isinstance(obj, QComboBox) and obj.view().isVisible():
            return False
        parent=obj.parentWidget()
        while parent is not None:
            if isinstance(parent,QAbstractScrollArea):
                bar=parent.verticalScrollBar()
                if bar.maximum()>0:
                    bar.setValue(bar.value()-int(event.angleDelta().y()*0.7))
                    break
            parent=parent.parentWidget()
        event.accept()
        return True


class PreviewController(QObject):
    def __init__(self, window):
        super().__init__(window)
        self.window = window
        self.signal = _WorkerSignals(_Signals(self), ('ready', 'failed'))
        self.signal.ready.connect(self._ready, Qt.ConnectionType.QueuedConnection)
        self.signal.failed.connect(self._failed, Qt.ConnectionType.QueuedConnection)
        self.pool = QThreadPool(window)
        self.pool.setMaxThreadCount(2)
        self.closed = self.running = False
        self.version = 0
        self.prepared_version = -1
        self.latest = None
        self.timer = QTimer(self)
        self.timer.setSingleShot(True)
        self.timer.setTimerType(Qt.TimerType.PreciseTimer)
        self.timer.setInterval(1000)
        self.timer.timeout.connect(self.submit)

    def mark(self):
        if self.closed:
            return
        self.version += 1
        self.latest = None
        self.timer.start()
        self.window._workspace_overview_hint.setText('Параметры изменились — ожидается текущий расчёт.')

    def submit(self):
        w = self.window
        if self.closed or w._loading:
            return
        try:
            from model import validate
            from operation_timeline import continue_segment
            cfg = w.collect_config(check_schedule_horizon=False)
            if not w.database.restore_history(cfg):
                return
            continuing = bool(w._sim_segments and w._segment_continue.isChecked())
            if continuing:
                last = w._sim_segments[-1]
                prepared = continue_segment(cfg, last)
                validate(prepared)
                cfg['_preview_state'] = prepared['_continuation']
            else:
                validate(cfg)
        except Exception as exc:
            w.statusBar().showMessage('Проверьте ввод: ' + str(exc))
            self._show_error(str(exc))
            w.sim_status.setText(str(exc))
            return
        self.prepared_version = self.version
        w.sim_run_btn.setEnabled(not w._sim_running)
        w.database.refresh_record_action()
        self.latest = (self.version, cfg)
        self._dispatch()
        request_simulation_refresh(w)

    def _dispatch(self):
        if self.closed or self.running or self.latest is None:
            return
        version, cfg = self.latest
        self.latest = None
        self.running = True
        self.pool.start(_Task(self.signal, version, cfg))

    @Slot(int, object)
    def _ready(self, version, value):
        if self.closed:
            return
        self.running = False
        if version == self.version:
            w = self.window
            cfg, run, quality, reco = (value[k] for k in ('cfg', 'run', 'quality', 'reco'))
            w.config_data = deepcopy(cfg)
            w.run_data = run
            w.quality_data = quality
            w._set_lab(cfg)
            w._preview_payload_version = version
            w._current_tabs.setEnabled(True)
            w._draw_results(cfg, run, quality, reco)
            w.statusBar().showMessage(
                'Текущее состояние рассчитано в фоновом процессе' if value['parallel']
                else 'Текущее состояние рассчитано')
        self._dispatch()

    def _show_error(self, message):
        self.window._workspace_overview_hint.setText(message + ' Показатели неактуальны.')
        self.window._current_tabs.setEnabled(False)

    @Slot(int, str)
    def _failed(self, version, error):
        if self.closed:
            return
        self.running = False
        if version == self.version:
            self._show_error(error)
            self.window.statusBar().showMessage('Ошибка текущего расчёта: ' + error, 12000)
        self._dispatch()

    def shutdown(self):
        self.closed = True
        self.timer.stop()
        self.latest = None
        self.signal.close()
        self.pool.clear()


class _ShutdownController(QObject):
    """Drain active workers asynchronously while their window/signal owners live.

    Running model/optimizer calls have no force-cancellation contract. Closing
    therefore waits for those calls without blocking Qt's event loop.
    """
    def __init__(self, window):
        super().__init__(window)
        self.window=window
        self.started=False
        self.drained=False
        self.timer=QTimer(self)
        self.timer.setInterval(100)
        self.timer.timeout.connect(self._poll)
        app=QApplication.instance()
        if app is not None:
            app.aboutToQuit.connect(self._about_to_quit)

    def _begin(self):
        if self.started:
            return
        self.started=True
        w=self.window
        w._shutting_down=True
        w._sim_generation+=1  # Ignore already-queued results from this session.
        for timer in w.findChildren(QTimer):
            timer.stop()
        w._live_controller.shutdown()
        cancel_simulation(w)
        w._sim_signals.close()
        if w._report_cancel_event is not None:
            w._report_cancel_event.set()
        w._report_signals.close()
        database = getattr(w, 'database', None)
        if database is not None:
            database.shutdown()
        for pool in self._pools():
            if database is None or pool is not database.stage_pool:
                pool.clear()
        for animation in w.findChildren(mill_visual_ui.MillCutWidget):
            animation.shutdown()
        if w.centralWidget() is not None:
            w.centralWidget().setEnabled(False)
        w.menuBar().setEnabled(False)
        w.statusBar().showMessage('Завершение фоновых задач перед закрытием…')

    def _pools(self):
        w=self.window
        database=getattr(w,'database',None)
        return [pool for pool in (w._live_controller.pool, w._report_pool,
                getattr(w,'_sim_pool',None), getattr(w,'_chart_pool',None),
                database.pool if database is not None else None,
                database.stage_pool if database is not None else None)
                if pool is not None]

    def _idle(self):
        return (all(pool.activeThreadCount()==0 for pool in self._pools()) and
                all(not widget._worker.is_alive() for widget in
                    self.window.findChildren(mill_visual_ui.MillCutWidget)))

    def request_close(self):
        if self.drained:
            return True
        self._begin()
        if self._idle():
            self._finish()
            return True
        self.timer.start()
        return False

    def _finish(self):
        self.drained=True
        self.timer.stop()
        # No live preview task can submit to the shared process pool now.
        live_preview_core.shutdown()

    def _poll(self):
        if self._idle():
            self._finish()
            self.window.close()

    def _about_to_quit(self):
        # Direct QApplication.quit() bypasses QWidget.closeEvent. Muting all
        # worker signal gates also makes that teardown path safe.
        self._begin()
        self.timer.stop()
        live_preview_core.shutdown()


def install(MillWindow):
    if getattr(MillWindow,'_live_multicore_installed',False):
        return
    MillWindow._live_multicore_installed=True
    original_build=MillWindow._build
    original_schedule=MillWindow.schedule
    previous_calculate=MillWindow.calculate
    previous_close=MillWindow.closeEvent

    def build(window):
        original_build(window)
        mill_visual_ui.set_source(window)
        # Blank planned-unloading sidebar duplicates the actual journal.
        remove=getattr(window,'_workspace_removal_table',None)
        if remove is not None:
            remove.hide()
            parent=remove.parentWidget()
            if parent is not None:
                for label in parent.findChildren(QLabel):
                    if 'Плановые выгрузки (из симуляции)' in label.text():
                        label.hide()
        window._wheel_guard=WheelGuard(window)
        window.installEventFilter(window._wheel_guard)
        app=QApplication.instance()
        if app:
            app.installEventFilter(window._wheel_guard)
        window._live_controller=PreviewController(window)
        window._sim_signals=_WorkerSignals(window._sim_signals,
            ('completed','failed','progress','charts_ready','charts_failed'))
        window._report_signals = _WorkerSignals(window._report_signals, ('saved', 'failed'))
        window._shutting_down=False
        window._shutdown_controller=_ShutdownController(window)
        window._segment_continue.toggled.connect(window.schedule)
        # Old auto timer may have been set to 130ms. New calculate()
        # uses background processes, and the debounce prevents flooding.
        window._timer.setInterval(1000)
        window._live_controller.mark()

    def schedule(window,*args):
        if getattr(window,'_shutting_down',False):
            return
        if not getattr(window,'_live_controller',None):
            return original_schedule(window,*args)
        if getattr(window,'_loading',False):
            return
        cancel_simulation(window)
        if hasattr(window,'_chart_pool'):
            window._chart_pool.clear()
        if hasattr(window,'_sim_generation'):
            window._sim_generation+=1
            window._sim_dirty=True
            window._sim_running=False
            window._sim_auto_pending=True
            window.sim_record.setEnabled(False)
            window.sim_run_btn.setEnabled(False)
            if hasattr(window,'sim_apply'):
                window.sim_apply.setEnabled(False)
        if hasattr(window,'_workspace_ready'):
            window._workspace_ready=False
        if hasattr(window,'_all_graphs_sizes'):
            window._all_graphs_sizes.clear()
        if hasattr(window,'_all_graphs_pending'):
            window._all_graphs_pending.clear()
        if hasattr(window,'_workspace_recommendation_apply'):
            window._workspace_recommendation_apply.setEnabled(False)
        workspace_ui.invalidate_recommendations(window)
        window._live_controller.mark()
        window.statusBar().showMessage('Изменены параметры. Ожидается текущий расчёт.')

    def calculate(window,quiet=False):
        if getattr(window,'_shutting_down',False):
            return
        if not getattr(window,'_live_controller',None):
            return previous_calculate(window,quiet)
        if window._loading:
            return
        window._timer.stop()
        window._live_controller.timer.stop()
        window._live_controller.submit()

    def close(window,event):
        database=getattr(window,'database',None)
        if database is not None and not database.ready_to_close():
            event.ignore()
            return
        controller=getattr(window,'_shutdown_controller',None)
        if controller is not None and not controller.request_close():
            event.ignore()
            return
        previous_close(window,event)

    MillWindow._build=build
    MillWindow.schedule=schedule
    MillWindow.calculate=calculate
    MillWindow.closeEvent=close
