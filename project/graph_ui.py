"""Adaptive Qt layout and asynchronous high-DPI rendering for mill charts."""
from __future__ import annotations

from PySide6.QtCore import Qt, QObject, QEvent, QRectF, QTimer, QRunnable
from PySide6.QtGui import QImage, QPainter, QPen, QColor
from PySide6.QtWidgets import (
    QComboBox, QFormLayout, QHBoxLayout, QLabel, QScrollArea, QSizePolicy,
    QSplitter, QWidget,
)

import multicore_ui
from multicore_render import render_timeline_images

_METRICS = (
    ('diameter', 'Средний диаметр фракций, мм'),
    ('mass', 'Масса фракций, т'),
    ('wear', 'Удельный износ фракций, г/т'),
)


def _fit_rect(widget: QWidget, image: QImage) -> QRectF:
    """Pixel-accurate aspect-fit rectangle, also for portrait-sized panels."""
    rect = widget.contentsRect()
    if image.isNull() or rect.width() <= 0 or rect.height() <= 0:
        return QRectF()
    scale = min(rect.width() / image.width(), rect.height() / image.height())
    width = image.width() * scale
    height = image.height() * scale
    return QRectF(rect.left() + (rect.width()-width)/2.,
                  rect.top() + (rect.height()-height)/2., width, height)


class _ResponsiveHourPlotImage(multicore_ui.HourPlotImage):
    def __init__(self, panel, parent=None):
        super().__init__(panel, parent)
        self._adaptive_image = QImage()
        self.setScaledContents(False)
        self.setMinimumWidth(0)
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Expanding)

    def set_image(self, data, end):
        img = QImage.fromData(data, 'PNG')
        if img.isNull():
            raise ValueError('Невозможно декодировать изображение графика')
        if getattr(self, '_adaptive_source', None) is data:
            self.end = max(.001, float(end))
            self.update()
            return
        self._adaptive_image = img
        self._adaptive_source = data
        self.end = max(.001, float(end))
        # PNG pixel dimensions must not trigger relayout of Qt parent widgets.
        self.update()

    def paintEvent(self, event):
        img = getattr(self, '_adaptive_image', None)
        painter = QPainter(self)
        painter.fillRect(self.rect(), QColor('#162a3d'))
        if img is None or img.isNull():
            painter.end()
            return
        target = _fit_rect(self, img)
        if target.isEmpty():
            painter.end()
            return
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)
        painter.drawImage(target, img)
        left = float(getattr(self, 'left_fraction', .105))
        frac = max(0., min(1., float(getattr(self, 'hour', 0.)) /
                                 max(.001, float(getattr(self, 'end', 1.)))))
        x = target.left() + (left + (.785-left)*frac)*target.width()
        painter.setPen(QPen(QColor(238, 246, 255, 195), 1,
                            Qt.PenStyle.DashLine))
        painter.drawLine(round(x), round(target.top()+.16*target.height()),
                         round(x), round(target.top()+.78*target.height()))
        painter.end()

    def mousePressEvent(self, event):
        img = getattr(self, '_adaptive_image', None)
        if event.button() == Qt.MouseButton.LeftButton and img is not None and not img.isNull():
            target = _fit_rect(self, img)
            if target.width() > 1 and target.left() <= event.position().x() <= target.right():
                left = float(getattr(self, 'left_fraction', .105))
                lo = target.left() + left*target.width()
                hi = target.left() + .785*target.width()
                fraction = max(0., min(1., (event.position().x()-lo)/max(1.,hi-lo)))
                self.panel.hour_spin.setValue(fraction*self.end)
                return
        QWidget.mousePressEvent(self, event)


def _desired_size(panel):
    # Target is Qt logical pixels; the Agg process renders at 2x resolution.
    controls = panel.time_controls.height() if panel.time_controls.isVisible() else 36
    return (max(260, panel.width()-18), max(175, panel.height()-controls-15))


def _size_differs(previous, desired):
    if previous is None:
        return True
    # Re-render only after a meaningful change; dragging the splitter should
    # not saturate the multiprocessing pool with dozens of redundant images.
    return any(abs(a-b) >= max(65, a*.20) for a,b in zip(previous, desired))


def _sync_fraction_generation(window):
    generation = getattr(window, '_sim_generation', None)
    if getattr(window, '_fraction_generation', None) != generation:
        # Cleared queued work emits no completion, and a failed image from an
        # old result must not suppress the new request before it is submitted.
        window._fraction_generation = generation
        window._fraction_working = False
        window._fraction_requested = None
        getattr(window, '_fraction_sizes', {}).clear()
        getattr(window, '_fraction_failures', set()).clear()


def _show_one_fraction(panel, result, group, parts):
    if not group.startswith('fraction_'):
        return None
    window = panel.window()
    _sync_fraction_generation(window)
    stages = getattr(window, '_media_stages', None)
    if stages is not None and stages.currentIndex() != 1:
        # A hidden wear chart must not start a new expensive render.
        return True
    picker = getattr(window, '_fraction_metric', None)
    selected = picker.currentIndex() if picker is not None else 0
    key = f'{group}{selected}'
    images = result.get('_plot_images') or {}
    wanted = _desired_size(panel)
    failures = getattr(window, '_fraction_failures', set())
    if ((key not in images or _size_differs(getattr(window, '_fraction_sizes', {}).get(key),wanted))
            and key not in failures):
        request = getattr(window, '_request_fraction_image', None)
        if callable(request):
            request(key, result, wanted)
    if key not in images:
        # Return True so the old code does not render nine low-res graphs.
        if not hasattr(panel, '_fraction_wait_label'):
            label = QLabel('Подготавливается диаграмма фракций…', panel)
            label.setAlignment(Qt.AlignmentFlag.AlignCenter)
            panel._plot_layers.addWidget(label)
            panel._fraction_wait_label = label
        if key in failures:
            panel._fraction_wait_label.setText('Не удалось подготовить график фракций. Проверьте сообщение в строке состояния.')
        else:
            panel._fraction_wait_label.setText('Подготавливается диаграмма фракций…')
        panel._fraction_wait_label.show()
        panel._plot_layers.setCurrentWidget(panel._fraction_wait_label)
        return True
    if not hasattr(panel, '_fraction_single_image'):
        image = multicore_ui.create_hour_plot_image(panel, panel)
        panel._plot_layers.addWidget(image)
        panel._fraction_single_image = image
        panel.hour_spin.valueChanged.connect(image.set_hour)
    if hasattr(panel, '_fraction_wait_label'):
        panel._fraction_wait_label.hide()
    if hasattr(panel, '_pending_chart_label'):
        panel._pending_chart_label.hide()
    if hasattr(panel, '_multicore_container'):
        panel._multicore_container.hide()
    panel.canvas.hide()
    image = panel._fraction_single_image
    panel._plot_layers.setCurrentWidget(image)
    image.left_fraction = .105
    image.set_image(images[key], result['hours'])
    panel.set_time_range(result['hours'])
    image.set_hour(panel.hour_spin.value())
    return True


class _ResizeListener(QObject):
    def __init__(self, window):
        super().__init__(window)
        self.window = window

    def eventFilter(self, target, event):
        if event.type() == QEvent.Type.Resize:
            window = self.window
            if getattr(window, '_adaptive_ready', False):
                window._adaptive_layout_timer.start()
                if target is window.fraction_plot:
                    if hasattr(window, '_fraction_resize_timer'):
                        window._fraction_resize_timer.start()
        return False


def _prepare_responsive_widgets(window):
    left, right = window.left, window.right
    splitter = window._master_splitter
    if isinstance(splitter, QSplitter):
        splitter.setStretchFactor(0, 1)
        splitter.setStretchFactor(1, 2)
        # Wait until the handle is released before laying out both full panels.
        splitter.setOpaqueResize(False)
    # Remove the 345-px hard minimum set by the previous staged-tab update.
    for page in (left,right,left.tabs,right.tabs,left.picker,right.picker):
        page.setMinimumWidth(0)
        page.setSizePolicy(QSizePolicy.Policy.Ignored,
                           QSizePolicy.Policy.Expanding)
    for adaptive in (left,right):
        for i in range(adaptive.tabs.count()):
            page = adaptive.tabs.widget(i)
            if page is not None:
                page.setMinimumWidth(0)
                page.setSizePolicy(QSizePolicy.Policy.Ignored,
                                   QSizePolicy.Policy.Expanding)
                if isinstance(page,QScrollArea):
                    page.setWidgetResizable(True)
                    page.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
                    if page.widget() is not None:
                        page.widget().setMinimumWidth(0)
                        page.widget().setSizePolicy(
                            QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
    for panel in (window._segment_plot,window.overview_plot,
                  window.fraction_plot,window.history_plot):
        panel.setMinimumWidth(0)
        panel.setSizePolicy(QSizePolicy.Policy.Ignored,
                            QSizePolicy.Policy.Expanding)
    # The sections contain the ORIGINAL forms; keep them and their callbacks.
    root = left.tabs.widget(0)
    if isinstance(root,QScrollArea):
        body = root.widget()
        if body is not None:
            body.setMinimumWidth(0)
            for child in body.findChildren(QWidget):
                child.setMinimumWidth(0)
                if isinstance(child,QComboBox):
                    child.setMinimumContentsLength(6)
                    child.setSizeAdjustPolicy(
                        QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
                    child.setSizePolicy(QSizePolicy.Policy.Ignored,
                                        QSizePolicy.Policy.Fixed)
                if isinstance(child,QScrollArea):
                    child.setWidgetResizable(True)
                if isinstance(child,QLabel) and not child.textFormat()==Qt.TextFormat.RichText:
                    if len(child.text()) > 35:
                        child.setWordWrap(True)


def _reflow_forms(window):
    if not getattr(window, '_adaptive_ready', False):
        return
    root = window.left.tabs.widget(0)
    if not isinstance(root,QScrollArea) or root.widget() is None:
        return
    viewport_width = max(1,root.viewport().width())
    # Use a stacked label + field in narrow panels so an item's natural width
    # cannot pin the left panel at its original 500px width.
    policy = (QFormLayout.RowWrapPolicy.WrapAllRows if viewport_width < 570 else
              QFormLayout.RowWrapPolicy.WrapLongRows)
    for field in root.widget().findChildren(QWidget):
        form = field.layout()
        if isinstance(form,QFormLayout):
            if form.rowWrapPolicy() != policy:
                form.setRowWrapPolicy(policy)
            form.setFieldGrowthPolicy(
                QFormLayout.FieldGrowthPolicy.AllNonFixedFieldsGrow)
            form.setLabelAlignment(Qt.AlignmentFlag.AlignLeft)
            form.invalidate()
    body = root.widget()
    body.updateGeometry()
    if body.layout():
        body.layout().invalidate()
        body.layout().activate()
    root.updateGeometry()
    # Tables may overflow *inside their own scroll viewport*, not push the
    # entire right-hand tab to the old wide size.
    for table in (window.sample_table, window.start_table,
                  window.fraction_plot):
        table.setMinimumWidth(0)


def _install_responsive(MillWindow):
    multicore_ui.register_hour_plot_image_class(_ResponsiveHourPlotImage)
    multicore_ui.register_png_set_override(_show_one_fraction)

    def setup(window):
        window._fraction_sizes = {}
        window._fraction_failures = set()
        window._fraction_working = False
        window._fraction_generation = None
        window._fraction_requested = None
        window._adaptive_layout_timer = QTimer(window)
        window._adaptive_layout_timer.setSingleShot(True)
        window._adaptive_layout_timer.setInterval(140)
        window._adaptive_layout_timer.timeout.connect(lambda:_reflow_forms(window))
        window._fraction_resize_timer = QTimer(window)
        window._fraction_resize_timer.setSingleShot(True)
        window._fraction_resize_timer.setInterval(450)
        window._fraction_resize_timer.timeout.connect(lambda:_request_on_resize(window))
        window._adaptive_resize_listener = _ResizeListener(window)
        for widget in (window.left, window.right, window.fraction_plot,
                       window._master_splitter):
            if widget is not None:
                widget.installEventFilter(window._adaptive_resize_listener)
        _prepare_responsive_widgets(window)
        # Show a single fraction chart at sufficient height, instead of 3
        # squeezed images that become unreadable on narrow splitters.
        row = window.fraction_plot.parentWidget().layout().itemAt(0).layout()
        if not isinstance(row,QHBoxLayout):
            raise RuntimeError('Не найден блок выбора камеры графиков износа')
        window._fraction_metric = QComboBox(window.fraction_plot.parentWidget())
        window._fraction_metric.addItems([label for _,label in _METRICS])
        window._fraction_metric.setMinimumContentsLength(8)
        window._fraction_metric.setSizeAdjustPolicy(
            QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        window._fraction_metric.setSizePolicy(QSizePolicy.Policy.Ignored,
                                              QSizePolicy.Policy.Fixed)
        metric_label = QLabel('Показатель:')
        metric_label.setBuddy(window._fraction_metric)
        row.insertWidget(max(0,row.count()-1),metric_label)
        row.insertWidget(max(0,row.count()-1),window._fraction_metric,1)
        window._fraction_metric.currentIndexChanged.connect(
            lambda _:window._draw_fractions())
        window._sim_signals.charts_ready.connect(
            lambda n,g,_: _finished_fraction(window,n,g,False))
        window._sim_signals.charts_failed.connect(
            lambda n,g,error: _finished_fraction(window,n,g,True,error))
        window._adaptive_ready = True
        _reflow_forms(window)

    def request_fraction(window,key,result,size):
        _sync_fraction_generation(window)
        if getattr(window,'_fraction_working',False):
            return
        if not hasattr(window,'_chart_pool'):
            return
        window._fraction_working=True
        window._fraction_requested=(key,size)
        window._fraction_sizes[key]=size
        window._charts_loading['fraction']=window._sim_generation
        window._chart_pool.start(RenderJob(
            window._sim_generation, 'fraction', key, result, size,
            window._sim_signals))

    def _finished_fraction(window,n,g,failed,error=''):
        if g != 'fraction' or n != getattr(window, '_fraction_generation', None):
            return
        window._fraction_working=False
        if n != getattr(window, '_sim_generation', -1):
            return
        if failed:
            key = window._fraction_requested[0] if window._fraction_requested else None
            if key:
                window._fraction_failures.add(key)
            window.statusBar().showMessage('Не удалось построить график фракций: '+error, 20000)
            return
        QTimer.singleShot(0, lambda: _request_on_resize(window))

    def _request_on_resize(window):
        if not getattr(window,'_adaptive_ready',False):
            return
        if window.right.tabs.currentIndex()!=2:
            return
        stages=getattr(window,'_media_stages',None)
        if stages is not None and stages.currentIndex()!=1:
            return
        result=getattr(window,'_timeline_outcome',None)
        if result is None or getattr(window,'_sim_dirty',True):
            return
        window._draw_fractions()

    def invalidate(window):
        if getattr(window,'_adaptive_ready',False):
            window._fraction_working=False
            window._fraction_generation=None
            window._fraction_sizes.clear()
            window._fraction_failures.clear()
    MillWindow._setup_responsive_graphs = setup
    MillWindow._invalidate_responsive_graphs = invalidate
    MillWindow._request_fraction_image = request_fraction

MIN_CHANGE_PX = 44
MIN_CHANGE_RATIO = 0.09
RESIZE_DELAY_MS = 360


def display_size(panel, images: int = 1) -> tuple[int, int]:
    """Return logical viewport size of one plot, excluding hours toolbar."""
    controls = panel.time_controls.height() if panel.time_controls.isVisible() else 38
    readout = panel.hour_readout.height() if panel.hour_readout.isVisible() else 0
    content = panel.contentsRect()
    width = max(290, content.width() - 14)
    height = max(155, (content.height() - controls - readout - 12) // max(1, images))
    # Renderer creates 2 pixels per logical pixel for crisp HiDPI display.
    return width, height


def changed_size(previous, wanted):
    if previous is None:
        return True
    return any(abs(old - new) >= max(MIN_CHANGE_PX, old * MIN_CHANGE_RATIO)
               for old, new in zip(previous, wanted))


class RenderJob(QRunnable):
    """Compute bytes outside Qt; emit tagged result using existing signals."""
    def __init__(self, generation, tag, group, result, size, signals):
        super().__init__()
        self.generation = generation
        self.tag = tag
        self.group = group
        # Drop already-rendered PNGs before pickling a possibly large result.
        self.result = {k: v for k, v in result.items() if k != '_plot_images'}
        self.size = size
        self.signals = signals

    def run(self):
        try:
            images, workers, warning = render_timeline_images(
                self.result, groups=(self.group,), target_size=self.size)
            self.signals.charts_ready.emit(
                self.generation, self.tag, (images, workers, warning))
        except Exception as exc:
            self.signals.charts_failed.emit(
                self.generation, self.tag, str(exc))


class ResizeObserver(QObject):
    def __init__(self, window):
        super().__init__(window)
        self.owner = window

    def eventFilter(self, widget, event):
        if event.type() in (QEvent.Type.Resize, QEvent.Type.Show):
            owner = self.owner
            if getattr(owner, '_all_graphs_ready', False):
                if event.type() == QEvent.Type.Resize and hasattr(widget, 'canvas'):
                    canvas = widget.canvas
                    if canvas.isVisible():
                        if canvas.updatesEnabled():
                            canvas.setUpdatesEnabled(False)
                            owner._resize_paused_canvases.append(canvas)
                        overlay = getattr(widget, '_resize_overlay', None)
                        if overlay is not None:
                            overlay.setGeometry(widget._plot_layers.rect())
                            overlay.show()
                            overlay.raise_()
                    owner._canvas_resume_timer.start()
                owner._all_graphs_resize_timer.start()
        return False


def _result(window, group=None):
    result = getattr(window, '_timeline_outcome', None)
    if group == 'history':
        result = getattr(window, '_session_history_result', None) or result
    if (result is None or getattr(window, '_sim_dirty', True)
            or not getattr(window, '_workspace_ui_built', False)):
        return None
    return result


def install(MillWindow):
    if getattr(MillWindow, '_all_graphs_responsive_installed', False):
        return
    _install_responsive(MillWindow)
    MillWindow._all_graphs_responsive_installed = True
    previous_build = MillWindow._build
    previous_schedule = MillWindow.schedule

    def request(window, group: str, panel, count: int, result):
        """Render one visible group only, at the current display dimensions."""
        if not getattr(window, '_all_graphs_ready', False) or not panel.isVisible():
            return
        size = display_size(panel, count)
        token = 'adaptive:' + group
        generation = window._sim_generation
        if window._all_graphs_cache_generation != generation:
            # A new explicit simulation run can start without schedule().
            # Never reuse PNG-size metadata from the previous result.
            window._all_graphs_sizes.clear()
            window._all_graphs_pending.clear()
            window._all_graphs_cache_generation = generation
        request_key = (generation, size)
        pending = window._all_graphs_pending.get(group)
        if pending is not None:
            # A newer size will be dispatched when the existing job completes.
            return
        if not changed_size(window._all_graphs_sizes.get(group), size):
            return
        window._all_graphs_pending[group] = request_key
        window._chart_pool.start(RenderJob(
            generation, token, group, result, size, window._sim_signals))

    def png_set_displayed(panel, result, group, parts):
        if group in ('history', 'forecast'):
            owner = panel.window()
            if getattr(owner, '_all_graphs_ready', False):
                request(owner, group, panel, parts, result)

    multicore_ui.register_png_set_displayed_callback(png_set_displayed)

    def resized(window):
        result = _result(window)
        if result is None:
            return
        outer = window.right.tabs.currentIndex()
        if outer == window.history_index and window.history_plot.isVisible():
            multicore_ui.show_png_set(window.history_plot, _result(window, 'history'), 'history', 3)
        elif outer == 2 and window.fraction_plot.isVisible():
            stages = getattr(window, '_media_stages', None)
            if stages is None or stages.currentIndex() == 1:
                # The responsive layout above already renders one
                # chosen fraction metric at the current real panel dimensions.
                window._draw_fractions()
        elif outer == 6 and window.forecast_plot.isVisible():
            multicore_ui.show_png_set(window.forecast_plot, result, 'forecast', 2)

    def native_draw(window):
        """QtAgg already scales by devicePixelRatioF; refresh the vector canvas."""
        panels = (window.overview_plot, window.quality_plot,
                  window.start_plot, window.fraction_plot,
                  window.history_plot, window._segment_plot)
        for panel in panels:
            canvas = panel.canvas
            if canvas.isVisible() and canvas.width() > 10 and canvas.height() > 10:
                canvas.draw_idle()

    def resume_canvases(window):
        canvases, window._resize_paused_canvases = window._resize_paused_canvases, []
        for canvas in canvases:
            try:
                canvas.setUpdatesEnabled(True)
                if canvas.isVisible():
                    canvas.draw_idle()
            except RuntimeError:
                # The plot may have been destroyed while a nested dialog closed.
                continue

    def on_ready(window, generation, tag, data):
        if not tag.startswith('adaptive:'):
            return
        group = tag[len('adaptive:'):]
        queued = window._all_graphs_pending.get(group)
        if (queued is None or queued[0] != generation
                or generation != window._sim_generation):
            return
        window._all_graphs_pending.pop(group)
        images, _workers, warning = data
        result = _result(window, group)
        if result is None:
            return
        if not images:
            return
        # multicore_ui handler already merged the PNGs into the result.
        # Keep the tag's requested size so the next draw will not loop.
        window._all_graphs_sizes[group] = queued[1]
        if warning:
            window.statusBar().showMessage(
                'Графики подготовлены последовательно: ' + str(warning), 10000)
        # Existing result cache is already updated by multicore_ui.
        # Show it once, without another full-window resize cycle.
        def show_ready():
            if generation != window._sim_generation:
                return
            if group == 'history' and window.right.tabs.currentIndex() == window.history_index:
                window._render_active()
            elif group == 'forecast' and window.right.tabs.currentIndex() == 6:
                window._render_active()
            # If the latest panel dimensions changed while the background task
            # ran, schedule only one follow-up render after layout settles.
            panel = window.history_plot if group == 'history' else window.forecast_plot
            if panel is not None and panel.isVisible() and changed_size(
                    queued[1], display_size(panel, 3 if group == 'history' else 2)):
                window._all_graphs_resize_timer.start()
        QTimer.singleShot(0, show_ready)

    def on_failed(window, generation, tag, error):
        if not tag.startswith('adaptive:'):
            return
        group = tag[len('adaptive:'):]
        queued = window._all_graphs_pending.get(group)
        if queued is None or queued[0] != generation:
            return
        window._all_graphs_pending.pop(group)
        if generation == window._sim_generation:
            window.statusBar().showMessage(
                'Невозможно обновить разрешение графика: ' + error, 12000)

    def build(window):
        window._adaptive_ready = False
        window._all_graphs_ready = False
        previous_build(window)
        window._setup_responsive_graphs()
        window._all_graphs_pending = {}
        window._all_graphs_sizes = {}
        window._all_graphs_cache_generation = -1
        window._resize_paused_canvases = []
        window._canvas_resume_timer = QTimer(window)
        window._canvas_resume_timer.setSingleShot(True)
        window._canvas_resume_timer.setInterval(180)
        window._canvas_resume_timer.timeout.connect(lambda: resume_canvases(window))
        window._all_graphs_resize_timer = QTimer(window)
        window._all_graphs_resize_timer.setSingleShot(True)
        window._all_graphs_resize_timer.setInterval(RESIZE_DELAY_MS)
        window._all_graphs_resize_timer.timeout.connect(lambda: resized(window))
        window._native_graphs_resize_timer = QTimer(window)
        window._native_graphs_resize_timer.setSingleShot(True)
        window._native_graphs_resize_timer.setInterval(100)
        window._native_graphs_resize_timer.timeout.connect(lambda: native_draw(window))
        window._all_graphs_observer = ResizeObserver(window)
        panels = (window._segment_plot, window.overview_plot, window.quality_plot,
                  window.start_plot, window.fraction_plot, window.history_plot,
                  window._master_splitter, window.left, window.right)
        for panel in panels:
            panel.installEventFilter(window._all_graphs_observer)
        window._sim_signals.charts_ready.connect(
            lambda n, group, data: on_ready(window, n, group, data))
        window._sim_signals.charts_failed.connect(
            lambda n, group, error: on_failed(window, n, group, error))
        window._all_graphs_ready = True
        window._native_graphs_resize_timer.start()
        window._all_graphs_resize_timer.start()

    def schedule(window, *args):
        window._invalidate_responsive_graphs()
        if getattr(window, '_all_graphs_ready', False):
            window._all_graphs_sizes.clear()
            window._all_graphs_pending.clear()
            window._all_graphs_cache_generation = -1
        return previous_schedule(window, *args)

    MillWindow._build = build
    MillWindow.schedule = schedule
