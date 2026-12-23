"""Цементная мельница — самостоятельное оконное приложение PySide6.

Запуск: python main.py. Ни Tkinter, ни веб-сервер не нужны.
Формулы, валидация, имитационный расчёт и Excel находятся в отдельных модулях.
"""
from __future__ import annotations

import math
import sys
from copy import deepcopy
from pathlib import Path

from PySide6.QtCore import QObject, QRunnable, QSize, Qt, QThreadPool, QTimer, QSignalBlocker, Signal, Slot
from PySide6.QtGui import QColor, QFont, QStandardItemModel
from PySide6.QtWidgets import (
    QApplication, QMainWindow, QWidget, QSplitter, QVBoxLayout, QHBoxLayout,
    QFormLayout, QGridLayout, QGroupBox, QScrollArea, QLabel, QPushButton,
    QComboBox, QTabWidget, QDoubleSpinBox, QSpinBox, QSlider, QLineEdit, QCheckBox,
    QTableWidget, QTableWidgetItem, QHeaderView, QAbstractItemView,
    QStyledItemDelegate, QFileDialog, QMessageBox, QMenu, QFrame, QSizePolicy,
    QStackedWidget,
)
from matplotlib.figure import Figure
from matplotlib.backends.backend_qtagg import FigureCanvasQTAgg

from model import (
    CLASSES, MATERIALS, SIEVES, default_config, throughput, simulate_wear,
    quality_at, config_at_time, recommends, size_at_pass_percent,
    lab_bond_from_config,
)
from excel_export import export_excel, export_forecast
from operation_timeline import continue_segment, simulation_cancel_event
from operator_export import atomic_output
from calibration import MAX_HISTORY_FILE_BYTES, parse_history_csv, summarize_history
from preset_files import read_json_document, read_preset, validate_preset, write_preset
from ui_data import (
    FIELDS, MODES, MEDIA_FIELDS, RELOAD_FIELDS, THROUGHPUT_FIELDS,
    TABLE_NUMERIC_MAX, TABLE_NUMERIC_DECIMALS,
    is_valid_input, numeric, row_from_cells, default_table_row,
    MAX_CLINKER_CSV_BYTES, clinker_from_csv, merge_lab_parameters, simulation_period,
)

MAX_HISTORY_PREVIEW_ROWS = 2000

ROOT = Path(getattr(sys, '_MEIPASS', Path(__file__).resolve().parent.parent))
DEMO_PRESET = ROOT / 'database' / 'demo-cem-i-42-5n.json'
PALETTE = ['#66cbe1', '#e9ad73', '#95d6ad', '#d4a4ef', '#e5d46f',
           '#9bbbef', '#e2a2b8', '#8de0d6', '#a5cad9']
BG = '#0e1b29'
PANEL = '#162a3d'
FG = '#ebf5fc'
MUTED = '#aec0ce'
ACCENT = '#59c5d7'

OVERVIEW_METRIC_HELP = {
    'product_tph': (
        'Расчётный выпуск, т/ч',
        'Модельная оценка выпуска готового продукта на конечном срезе. Сначала учитываются '
        'ограничение подачи состоянием загрузки, пропускной способностью и запасом материала; '
        'из валового выхода исключается заданная циркуляционная нагрузка: Qпр = Qвал/(1 + r). '
        'Это прогноз, а не показание расходомера.',
        'capacity'),
    'wear_t': (
        'Накопленный износ, т',
        'Сумма массы, потерянной мелющими телами к рассчитанному часу. Модель интегрирует '
        'скорость износа по времени и выпуску с учётом размера и материала партий. Масса тел, '
        'отдельно снятых при достижении порога выбраковки, в этот показатель не входит.',
        'wear'),
    'media_mass_t': (
        'Масса загрузки, т',
        'Суммарная текущая масса мелющих тел во всех камерах на конечном срезе. Для каждой '
        'партии учитываются износ, догрузки и выбраковка; масса и диаметр тел связаны моделью '
        'износа.',
        'wear'),
    'r008': (
        'R0,08 на выходе, %',
        'Расчётный полный остаток готового продукта на сите 0,08 мм (80 мкм): массовая доля '
        'частиц, остающихся на сите. Для размерных классов доля прохода через сито определяется '
        'логарифмической интерполяцией. Это результат модели, а не лабораторный замер.',
        'quality'),
    'blaine_proxy': (
        'Блейн-прокси, см²/г',
        'Приближённая оценка удельной геометрической поверхности расчётного продукта: '
        'S = 6·Σ(cᵢ/(ρ·dᵢ)), затем перевод в см²/г с коэффициентом kB. Она не воспроизводит '
        'испытание воздухопроницаемостью по Блейну; для сравнения с лабораторией нужна калибровка.',
        'quality'),
    'r0045': (
        'R0,045 на выходе, %',
        'Расчётный полный остаток готового продукта на сите 0,045 мм (45 мкм): массовая доля '
        'частиц, остающихся на сите. Для размерных классов доля прохода через сито определяется '
        'логарифмической интерполяцией. Это результат модели, а не лабораторный замер.',
        'quality'),
    'f80_um': (
        'F80 клинкера, мкм',
        'Размер исходного клинкера, мельче которого находится 80% массы питания. Вычисляется '
        'из введённого десятиклассового грансостава с логарифмической интерполяцией внутри '
        'классов. Это оценка по грансоставу и границам классов, не отдельное измерение размера.',
        'quality'),
    'p80_um': (
        'P80 продукта, мкм',
        'Размер готового продукта, мельче которого находится 80% его расчётной массы. '
        'Ищется по модельному грансоставу продукта двоичным поиском. При отсутствии выпуска '
        'не определяется. P80 — отдельная характеристика, не то же самое, что R0,08 или R0,045.',
        'quality'),
    'operating_wi': (
        'Wi эксплуатационный, кВт·ч/т',
        'Операционная оценка индекса Бонда: удельная энергия P/Q делится на '
        '10·(1/√P80 − 1/√F80), где P — мощность, Q — расчётный выпуск, F80 и P80 — размеры '
        'питания и продукта в мкм. Это не лабораторный Work Index; при отсутствии выпуска '
        'или если P80 ≥ F80 значение не определяется.',
        'selection'),
}


def _help_heading(layout, title, explanation, section='quality'):
    label = QLabel(f'<a href="help" style="color:#ffdb66; text-decoration:none">{title} ⓘ</a>')
    label.setTextFormat(Qt.TextFormat.RichText)
    label.setTextInteractionFlags(Qt.TextInteractionFlag.LinksAccessibleByMouse |
                                  Qt.TextInteractionFlag.LinksAccessibleByKeyboard)
    label.setToolTip('Нажмите для пояснения')
    def show_help(*_):
        from production_ui import show_help_dialog
        show_help_dialog(label.window(), title, explanation, section)
    label.linkActivated.connect(show_help)
    layout.addWidget(label)

STYLE = """
QMainWindow, QWidget { background:#0e1b29; color:#eaf4fb; font-size:12px; }
QGroupBox { border:1px solid #335267; border-radius:8px; margin-top:12px;
            padding:16px 10px 10px 10px; font-weight:600; color:#82d9e6; }
QGroupBox::title { subcontrol-origin:margin; left:12px; padding:0 5px; }
QLabel { background:transparent; }
QLineEdit, QDoubleSpinBox, QSpinBox, QComboBox {
    color:#eef8fd; background:#1f3a51; border:1px solid #44657c;
    padding:5px; border-radius:5px; min-height:23px; }
QLineEdit:focus, QDoubleSpinBox:focus, QComboBox:focus { border:1px solid #65d1e3; }
QComboBox QAbstractItemView { background:#1b344a; color:#f4fcff; selection-background-color:#317e9b; }
QPushButton { background:#294a60; color:#f4fbff; border:1px solid #3d6480;
              padding:8px 12px; border-radius:6px; font-weight:600; }
QPushButton:hover { background:#386783; }
QPushButton:pressed { background:#21718d; }
QPushButton#accent { background:#1685a0; border-color:#30bad1; }
QPushButton#accent:hover { background:#1a9dba; }
QPushButton:disabled, QPushButton#accent:disabled {
    color:#91a5b4; background:#1b3042; border-color:#314658; }
QTabWidget::pane { border:1px solid #2b4960; border-radius:6px; }
QTabBar::tab { background:#1f384e; color:#c8dae5; padding:10px 10px;
                margin-right:2px; border-radius:4px; }
QTabBar::tab:selected { background:#32627c; color:#fff; }
QTableWidget { background:#14293b; color:#f0f9ff; gridline-color:#355168;
               alternate-background-color:#1c3447; border:1px solid #37556c;
               selection-background-color:#276d8d; }
QHeaderView::section { background:#2a4b61; color:#f4fcff; padding:6px;
                       border:1px solid #35586c; font-weight:600; }
QScrollArea, QScrollArea > QWidget > QWidget { border:0; }
QScrollBar { background:#182c3d; width:12px; height:12px; }
QScrollBar::handle { background:#4b7185; border-radius:4px; min-height:24px; }
QSplitter::handle { background:#2a4b61; width:5px; }
QMenu, QMenuBar { background:#1d3448; color:#f1f8ff; }
QMenu::item:selected { background:#2a6986; }
QStatusBar { background:#203b50; color:#aecad9; }
QCheckBox { spacing:8px; }
"""


def show_number(value, digits=3):
    if value is None:
        return '—'
    if isinstance(value, float):
        if not math.isfinite(value):
            return '—'
        return f'{value:.{digits}f}'.rstrip('0').rstrip('.')
    return str(value)


def scroll_page():
    area = QScrollArea()
    area.setWidgetResizable(True)
    area.setFrameShape(QFrame.Shape.NoFrame)
    content = QWidget()
    layout = QVBoxLayout(content)
    layout.setContentsMargins(12, 12, 12, 12)
    layout.setSpacing(12)
    area.setWidget(content)
    return area, content, layout


class AdaptiveTabs(QWidget):
    """Полные названия вкладок сохраняются при любом размере окна.

    Если ширины недостаточно, вместо обрезанных заголовков используется
    выпадающий список с полными именами разделов.
    """
    def __init__(self, parent=None):
        super().__init__(parent)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(5)
        self.picker = QComboBox()
        self.tabs = QTabWidget()
        layout.addWidget(self.picker)
        layout.addWidget(self.tabs, 1)
        self.picker.hide()
        self.picker.currentIndexChanged.connect(self._from_picker)
        self.tabs.currentChanged.connect(self._from_tabs)

    def addTab(self, page, title):
        self.tabs.addTab(page, title)
        self.picker.addItem(title)

    def _from_picker(self, index):
        if index < 0:
            return
        if not self.tabs.isTabVisible(index):
            current = self.tabs.currentIndex()
            if current < 0 or not self.tabs.isTabVisible(current):
                current = next((i for i in range(self.tabs.count())
                                if self.tabs.isTabVisible(i)), -1)
                if current >= 0:
                    self.tabs.setCurrentIndex(current)
            self._from_tabs(current)
            return
        if self.tabs.currentIndex() != index:
            self.tabs.setCurrentIndex(index)

    def _from_tabs(self, index):
        if index >= 0 and self.picker.currentIndex() != index:
            with QSignalBlocker(self.picker):
                self.picker.setCurrentIndex(index)

    def setCurrentIndex(self, index):
        self.tabs.setCurrentIndex(index)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        bar = self.tabs.tabBar()
        required = sum(bar.tabSizeHint(i).width() for i in range(bar.count()) if self.tabs.isTabVisible(i)) + 25
        compact = self.width() < required
        bar.setVisible(not compact)
        self.picker.setVisible(compact)


class CellDelegate(QStyledItemDelegate):
    """Выпадающие варианты редактируются внутри ячейки, без диалогов."""
    def __init__(self, owner, kind):
        super().__init__(owner)
        self.owner = owner
        self.kind = kind

    def createEditor(self, parent, option, index):
        key = self.owner.fields[self.kind][index.column()][0]
        if key in ('type', 'material', 'chamber'):
            combo = QComboBox(parent)
            if key == 'type':
                combo.addItems(['Шары', 'Цильпебс'])
            elif key == 'material':
                combo.addItems(list(MATERIALS))
            else:
                combo.addItems([str(i) for i in range(1, self.owner.chamber_count() + 1)])
            return combo
        box = QDoubleSpinBox(parent)
        box.setDecimals(TABLE_NUMERIC_DECIMALS)
        box.setRange(0., TABLE_NUMERIC_MAX)
        box.setSingleStep(0.5)
        return box

    def setEditorData(self, editor, index):
        value = index.model().data(index, Qt.ItemDataRole.EditRole)
        if isinstance(editor, QComboBox):
            pos = editor.findText(str(value))
            editor.setCurrentIndex(pos if pos >= 0 else 0)
        else:
            try:
                editor.setValue(numeric(value))
            except ValueError:
                editor.setValue(0.)

    def setModelData(self, editor, model, index):
        if isinstance(editor, QComboBox):
            model.setData(index, editor.currentText(), Qt.ItemDataRole.EditRole)
        else:
            model.setData(index, show_number(editor.value()), Qt.ItemDataRole.EditRole)


class StablePlotStack(QStackedWidget):
    """Размер области не зависит от разрешения отображаемого PNG."""

    def sizeHint(self):
        return QSize(420, 270)

    def minimumSizeHint(self):
        return QSize(160, 115)


class PlotPanel(QWidget):
    def __init__(self, parent=None):
        super().__init__(parent)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(4, 6, 4, 6)
        self.figure = Figure(facecolor=PANEL, dpi=100, figsize=(9, 6))
        self.canvas = FigureCanvasQTAgg(self.figure)
        self.canvas.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        # Вместо панели Matplotlib: курсор наработки и поле времени.
        self.toolbar = None
        self._plot_layers = StablePlotStack(self)
        self._plot_layers.setObjectName('stable-plot-viewport')
        self._plot_layers.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Expanding)
        self._plot_layers.setFrameShape(QFrame.Shape.NoFrame)
        self._plot_layers.addWidget(self.canvas)
        self._resize_overlay = QLabel('График обновится после изменения размера',
                                      self._plot_layers)
        self._resize_overlay.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._resize_overlay.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        self._resize_overlay.setStyleSheet(
            'background:rgba(14,27,41,185); color:#d5e7f0; padding:8px;')
        self._resize_overlay.hide()
        self.canvas.mpl_connect('draw_event', lambda _event: self._resize_overlay.hide())
        self._plot_placeholder = QLabel('Ожидание данных графика…', self._plot_layers)
        self._plot_placeholder.setObjectName('plot-waiting-layer')
        self._plot_placeholder.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._plot_placeholder.setWordWrap(True)
        self._plot_placeholder.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Expanding)
        self._plot_placeholder.setStyleSheet('background:#162a3d; color:#a9c3d2;')
        self._plot_layers.addWidget(self._plot_placeholder)
        layout.addWidget(self._plot_layers, 1)
        self.time_controls = QWidget(self)
        line = QHBoxLayout(self.time_controls)
        line.setContentsMargins(4, 1, 4, 1)
        self.hour_label = QLabel('Час работы:')
        line.addWidget(self.hour_label)
        self.hour_slider = QSlider(Qt.Orientation.Horizontal)
        self.hour_slider.setRange(0, 1000)
        line.addWidget(self.hour_slider, 1)
        self.hour_spin = QDoubleSpinBox()
        self.hour_spin.setDecimals(2)
        self.hour_spin.setRange(0., 100000.)
        self.hour_spin.setSuffix(' ч')
        self.hour_spin.setMaximumWidth(125)
        line.addWidget(self.hour_spin)
        layout.addWidget(self.time_controls)
        self.hour_readout = QLabel('')
        self.hour_readout.setWordWrap(True)
        self.hour_readout.setStyleSheet('color: #aec0ce')
        layout.addWidget(self.hour_readout)
        self.time_controls.hide()
        self.hour_readout.hide()
        self._hour_max = 0.
        self._hour_started = False
        self._cursor_artists = []
        self._cursor_backgrounds = {}
        self.canvas.mpl_connect('draw_event', self._cache_cursor_backgrounds)
        self.canvas.mpl_connect('resize_event', self._invalidate_cursor_backgrounds)
        self.hour_slider.valueChanged.connect(self._hour_from_slider)
        self.hour_spin.valueChanged.connect(self._hour_from_spin)

    def _invalidate_cursor_backgrounds(self, _event):
        self._cursor_backgrounds.clear()

    def _cache_cursor_backgrounds(self, _event):
        self._cursor_backgrounds = {
            ax: self.canvas.copy_from_bbox(ax.bbox)
            for ax in self.figure.axes
        }
        QTimer.singleShot(0, self.canvas, self._blit_hour_cursor)

    def _blit_hour_cursor(self):
        if not self.canvas.isVisible() or not self._cursor_artists:
            return False
        if any(ax not in self._cursor_backgrounds for ax in self.figure.axes):
            return False
        for ax, artist in zip(self.figure.axes, self._cursor_artists):
            self.canvas.restore_region(self._cursor_backgrounds[ax])
            ax.draw_artist(artist)
            self.canvas.blit(ax.bbox)
        return True

    def _hour_from_slider(self, value: int):
        hour = self._hour_max * value / 1000.
        # The spin's signal also moves PNG cursors and synchronizes other views.
        # _hour_from_spin blocks the return signal to the slider.
        self.hour_spin.setValue(hour)

    def _hour_from_spin(self, value: float):
        fraction = value / self._hour_max if self._hour_max else 0.
        with QSignalBlocker(self.hour_slider):
            self.hour_slider.setValue(round(1000 * max(0., min(1., fraction))))
        self._update_hour_cursor()

    def set_time_range(self, max_hours: float):
        """Подключить управление часом к уже построенным временным осям."""
        hours = max(0., float(max_hours))
        if not self._hour_started:
            requested = hours
        else:
            requested = min(hours, self.hour_spin.value())
        self._hour_max = hours
        self._hour_started = True
        with QSignalBlocker(self.hour_spin), QSignalBlocker(self.hour_slider):
            self.hour_spin.setRange(0., max(hours, .01))
            self.hour_spin.setValue(requested)
            self.hour_slider.setValue(round(1000*requested/hours) if hours else 0)
        self.time_controls.show()
        self.hour_readout.show()
        self._update_hour_cursor()

    def _update_hour_cursor(self):
        if getattr(self, '_suppress_time_cursor', False):
            for artist in self._cursor_artists:
                try:
                    artist.remove()
                except (ValueError, AttributeError, RuntimeError, NotImplementedError):
                    pass
            self._cursor_artists = []
            self._cursor_backgrounds.clear()
            return
        hour = self.hour_spin.value()
        descriptions = []
        current_axes = list(self.figure.axes)
        if len(self._cursor_artists) != len(current_axes) or any(
                artist.axes is not ax for artist, ax in zip(self._cursor_artists, current_axes)):
            for artist in self._cursor_artists:
                try:
                    artist.remove()
                except (ValueError, AttributeError, RuntimeError, NotImplementedError):
                    pass
            self._cursor_artists = [ax.axvline(hour, color='#eaf5ff', lw=1.0,
                                                alpha=.85, linestyle=':',
                                                label='_nolegend_', zorder=6)
                                    for ax in current_axes]
            for artist in self._cursor_artists:
                artist.set_animated(True)
        for ax in current_axes:
            for line in ax.get_lines():
                label = line.get_label()
                if not label or label.startswith('_'):
                    continue
                xs = line.get_xdata()
                ys = line.get_ydata()
                if len(xs) < 2 or len(xs) != len(ys):
                    continue
                try:
                    if abs(float(xs[-1]) - float(xs[0])) < 1e-8:
                        continue
                    index = min(range(len(xs)), key=lambda i: abs(float(xs[i])-hour))
                    reading = float(ys[index])
                except (ValueError, TypeError, IndexError, OverflowError):
                    continue
                if math.isfinite(reading):
                    descriptions.append(f'{ax.get_title() or label}: {reading:.3f}')
                break
        for artist in self._cursor_artists:
            artist.set_xdata((hour, hour))
        preview = '  |  '.join(descriptions[:3])
        self.hour_readout.setText(f'Выбранный час: {hour:.2f}  ·  {preview}' if preview
                                  else f'Выбранный час: {hour:.2f}')
        if self.canvas.isVisible() and not self._blit_hour_cursor():
            self.canvas.draw_idle()

    def axis(self, ax, heading, xlabel='Наработка, ч', ylabel=''):
        ax.set_facecolor(PANEL)
        ax.set_title(heading, color=FG, fontsize=10, pad=10)
        ax.set_xlabel(xlabel, color=MUTED, fontsize=8)
        ax.set_ylabel(ylabel, color=MUTED, fontsize=8)
        ax.tick_params(colors=MUTED, labelsize=8)
        ax.grid(True, color='#345164', alpha=.65)
        for spine in ax.spines.values():
            spine.set_color('#45697d')


class _ReportSignals(QObject):
    saved = Signal(str)
    failed = Signal(str)


class _ReportJob(QRunnable):
    def __init__(self, cfg, path, signals, cancel_event, forecast=None):
        super().__init__()
        self.cfg = cfg
        self.forecast = forecast
        self.path = path
        self.signals = signals
        self.cancel_event = cancel_event

    def run(self):
        try:
            if self.forecast is not None:
                report = export_forecast(self.cfg, self.forecast)
            else:
                run = simulate_wear(self.cfg, cancelled=self.cancel_event.is_set)
                report = export_excel(self.cfg, run, cancel_event=self.cancel_event)
            if self.cancel_event.is_set():
                return
            with atomic_output(self.path) as output:
                output.write_bytes(report)
        except InterruptedError:
            return
        except Exception as exc:
            self.signals.failed.emit(str(exc))
        else:
            self.signals.saved.emit(str(self.path))


class MillWindow(QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle('Цементная мельница')
        self.resize(1450, 900)
        self.setMinimumSize(QSize(790, 580))
        self.setStyleSheet(STYLE)
        try:
            self.config_data = read_preset(DEMO_PRESET)
            self._startup_notice = 'Демонстрационные данные ЦЕМ I 42,5Н · домол.'
        except (OSError, ValueError):
            self.config_data = default_config()
            self._startup_notice = 'Демопресет недоступен. Загружены базовые параметры мельницы.'
        self.config_data.setdefault('throughput_schedule', [])
        self.run_data = None
        self.quality_data = None
        self.history_rows = []
        self._report_pool = QThreadPool(self)
        self._report_pool.setMaxThreadCount(1)
        self._report_path = None
        self._report_cancel_event = None
        self._report_signals = _ReportSignals(self)
        self._report_signals.saved.connect(self._report_saved, Qt.ConnectionType.QueuedConnection)
        self._report_signals.failed.connect(self._report_failed, Qt.ConnectionType.QueuedConnection)
        self.inputs = {}
        self.geometry_fields = {}
        self.lab_labels = {}
        self.sieve_checks = {}
        self.tables = {}
        self._chamber_draft = {}
        self.fields = {
            'media': MEDIA_FIELDS, 'manual_reloads': RELOAD_FIELDS,
            'throughput_schedule': THROUGHPUT_FIELDS,
        }
        self._loading = True
        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.setInterval(650)
        self._timer.timeout.connect(lambda: self.calculate(quiet=True))
        self._build()
        from database_ui import DatabaseUi
        self.database = DatabaseUi(self)
        self._organize_top_menus()
        self.load_config(self.config_data, calculate=True)
        self._startup_version = self._live_controller.version
        self._loading = False

    def _organize_top_menus(self):
        """Собрать команды в группах «Файл», «Инструменты» и «Справка»."""
        bar = self.menuBar()
        self.file_menu.setTitle('Файл')
        self.model_menu.setTitle('Инструменты')

        # Пересчёт уже доступен заметной кнопкой в шапке.
        for action in list(self.model_menu.actions()):
            if action.text().replace('&', '') == 'Рассчитать':
                self.model_menu.removeAction(action)

        export_menu = getattr(self, '_export_menu', None)
        if export_menu is not None:
            bar.removeAction(export_menu.menuAction())
            self.file_menu.addMenu(export_menu)

        database_action = next((action for action in bar.actions()
                                if action.text().replace('&', '') == 'База данных…'), None)
        if database_action is not None:
            bar.removeAction(database_action)

        file_actions = list(self.file_menu.actions())
        report_action = next((action for action in file_actions
                              if 'Экспорт отчёта Excel' in action.text()), None)
        clinker_action = next((action for action in file_actions
                               if 'Импорт грансостава клинкера' in action.text()), None)
        exit_action = next((action for action in file_actions
                            if action.text().replace('&', '') == 'Выход'), None)
        known_actions = (self.preset_menu.menuAction(), self.journal_menu.menuAction(),
                         export_menu.menuAction() if export_menu is not None else None,
                         report_action, clinker_action, exit_action)
        known_texts = {action.text() for action in known_actions if action is not None}
        extra_actions = [action for action in file_actions
                         if action.text() and action.text() not in known_texts]
        for action in file_actions:
            self.file_menu.removeAction(action)
        if report_action is not None and export_menu is not None:
            report_action.setText('Текущий прогноз отрезка в Excel…')
            export_menu.addAction(report_action)
            export_menu.addAction('Отдельный расчёт от начальной загрузки с подбором в Excel…',
                                  lambda: self.save_excel(standalone=True))
        self.file_menu.addMenu(self.preset_menu)
        self.file_menu.addMenu(self.journal_menu)
        if clinker_action is not None:
            self.file_menu.addAction(clinker_action)
        if export_menu is not None:
            self.file_menu.addMenu(export_menu)
        if database_action is not None:
            self.file_menu.addAction(database_action)
            self.file_menu.addAction(self.database.auto_start)
        for action in extra_actions:
            self.file_menu.addAction(action)
        self.file_menu.addSeparator()
        if exit_action is not None:
            self.file_menu.addAction(exit_action)

        how_menu = getattr(self, '_how_menu', None)
        if how_menu is not None:
            how_menu.setTitle('Справка')

    def _build(self):
        # Держим Python-ссылку на QMenu на протяжении жизни окна (важно для PySide6).
        self.file_menu = QMenu('Файл', self)
        self.menuBar().addMenu(self.file_menu)
        menu = self.file_menu
        self.preset_menu = QMenu('Пресеты', self)
        self.journal_menu = QMenu('Журналы PostgreSQL', self)
        menu.addMenu(self.preset_menu)
        self.preset_menu.addAction('Открыть демопример ЦЕМ I 42,5Н', lambda: self._load_preset_file(DEMO_PRESET))
        self.preset_menu.addAction('Загрузить параметры из JSON…', self.open_json)
        self.preset_menu.addAction('Сохранить текущие параметры в JSON…', self.save_json)
        for title, action in [
            ('Импорт грансостава клинкера CSV…', self.open_clinker),
            ('Импорт протокола Бонда JSON…', self.open_lab),
            ('Экспорт отчёта Excel…', self.save_excel),
        ]:
            menu.addAction(title, action)
        self.model_menu = QMenu('Модель', self)
        self.menuBar().addMenu(self.model_menu)
        model_menu = self.model_menu
        model_menu.addAction('Рассчитать', lambda: self.calculate(quiet=False))
        base = QWidget()
        self.setCentralWidget(base)
        outer = QVBoxLayout(base)
        outer.setContentsMargins(12, 12, 12, 9)
        top = QHBoxLayout()
        # В PySide6 добавляем вложенную компоновку до виджетов, чтобы ими сразу владел Qt.
        outer.addLayout(top)
        title = QLabel('Цементная мельница')
        font = QFont()
        font.setPointSize(18)
        font.setBold(True)
        title.setFont(font)
        top.addWidget(title)
        top.addStretch(1)
        b = QPushButton('Пересчитать')
        b.setObjectName('accent')
        b.clicked.connect(lambda: self.calculate(quiet=False))
        top.addWidget(b)

        splitter = QSplitter(Qt.Orientation.Horizontal)
        outer.addWidget(splitter, 1)
        self.left = AdaptiveTabs()
        self.right = AdaptiveTabs()
        splitter.addWidget(self.left)
        splitter.addWidget(self.right)
        splitter.setChildrenCollapsible(False)
        splitter.setSizes([500, 930])

        geo, _, geo_layout = scroll_page()
        self.left.addTab(geo, 'Барабан и камеры')
        self._build_geometry(geo_layout)

        feed, _, feed_layout = scroll_page()
        self.left.addTab(feed, 'Подача и клинкер')
        self._build_fields(feed_layout, 'Подача и клинкер')
        self._build_feed(feed_layout)

        wear, _, wear_layout = scroll_page()
        self.left.addTab(wear, 'Прогноз износа')
        self._build_fields(wear_layout, 'Прогноз износа')
        self._build_wear_info(wear_layout)

        sieves, _, sieve_layout = scroll_page()
        self.left.addTab(sieves, 'Сита')
        self._build_sieves(sieve_layout)

        media = QWidget()
        self.left.addTab(media, 'Мелющие тела')
        self._build_editor(media, 'media', 'Состав загрузки по камерам')

        reloads = QWidget()
        self.left.addTab(reloads, 'Догрузки')
        self._build_editor(reloads, 'manual_reloads', 'Догрузки по времени')

        overview = QWidget()
        self.right.addTab(overview, 'Обзор')
        self._build_overview(overview)
        quality = PlotPanel()
        self.quality_plot = quality
        self.right.addTab(quality, 'Диаграмма помола')

        fraction = QWidget()
        self.right.addTab(fraction, 'Износ фракций')
        fl = QVBoxLayout(fraction)
        choose = QHBoxLayout()
        fl.addLayout(choose)
        choose.addWidget(QLabel('Камеры:'))
        self.fraction_combo = QComboBox()
        self.fraction_combo.currentIndexChanged.connect(self._draw_fractions)
        choose.addWidget(self.fraction_combo)
        choose.addStretch(1)
        self.fraction_plot = PlotPanel()
        fl.addWidget(self.fraction_plot, 1)

        reco_page = QWidget()
        self.right.addTab(reco_page, 'Рекомендации')
        self.reco_table = self._result_table(reco_page)
        sample_page = QWidget()
        self.right.addTab(sample_page, 'Таблица проб')
        self.sample_table = self._result_table(sample_page)
        history_page = QWidget()
        self.right.addTab(history_page, 'Заводская история')
        history_layout = QVBoxLayout(history_page)
        self.history_note = QLabel('Импортируйте CSV с журналом работы для оценки удельного износа.')
        self.history_note.setWordWrap(True)
        history_layout.addWidget(self.history_note)
        self.history_table = QTableWidget()
        history_layout.addWidget(self.history_table, 1)
        self._read_only_table(self.history_table)
        self.statusBar().showMessage('Демонстрационный расчёт. Требуется калибровка по данным предприятия.')

    def _build_geometry(self, layout):
        _help_heading(layout, 'Геометрия и режим барабана',
                      'Один барабан с одной или двумя камерами. Длины камер и их внутренние диаметры задаются отдельно; полная длина вычисляется автоматически. Внутренний диаметр камеры не может превышать диаметр барабана.', 'geometry')
        group = QGroupBox('Геометрия и режим барабана')
        form = QFormLayout(group)
        labels = [
            ('name', 'Название', None),
            ('diameter_m', 'Диаметр барабана, м', (0.1, 10., 3)),
            ('rpm', 'Обороты, об/мин', (0.01, 40., 3)),
            ('power_kw', 'Измеренная мощность, кВт', (0., 30000., 3)),
            ('diaphragm_m', 'Перегородка, м', (0., 10., 3)),
            ('ch1', 'Длина камеры I, м', (0.01, 50., 3)),
            ('ch1d', 'Внутренний диаметр I, м', (0.01, 10., 3)),
            ('ch2', 'Длина камеры II, м', (0.01, 50., 3)),
            ('ch2d', 'Внутренний диаметр II, м', (0.01, 10., 3)),
        ]
        for key, name, bounds in labels:
            if bounds is None:
                field = QLineEdit()
                field.textChanged.connect(self.schedule)
            else:
                field = self._spin(*bounds)
            form.addRow(name, field)
            self.geometry_fields[key] = field
        self.geometry_fields['chcount'] = QComboBox()
        self.geometry_fields['chcount'].addItems(['1', '2'])
        self.geometry_fields['chcount'].currentIndexChanged.connect(self._on_chamber_count)
        form.addRow('Количество камер', self.geometry_fields['chcount'])
        self.total_length = QLabel('—')
        form.addRow('Полная длина барабана, м', self.total_length)
        for key in ('ch1','ch2','diaphragm_m'):
            self.geometry_fields[key].valueChanged.connect(self._update_total_length)
        layout.addWidget(group)
        layout.addStretch(1)

    def _spin(self, minimum=0., maximum=100000., decimals=3, value=0.):
        spin = QDoubleSpinBox()
        spin.setDecimals(decimals)
        spin.setRange(minimum, maximum)
        spin.setValue(value)
        spin.setSingleStep(0.5 if decimals else 1)
        spin.valueChanged.connect(self.schedule)
        return spin

    def _build_fields(self, layout, group):
        title = 'Параметры режима' if group == 'Подача и клинкер' else 'Период и критерии'
        _help_heading(layout, title,
                      'Введите измеренные исходные данные и параметры расчёта. Нажмите на жёлтое название любого поля, чтобы увидеть его смысл, единицы и влияние на расчёт.', 'capacity')
        frame = QGroupBox(title)
        form = QFormLayout(frame)
        for key, label, kind in FIELDS[group]:
            if kind == 'mode':
                widget = QComboBox()
                widget.addItems(MODES)
                widget.currentIndexChanged.connect(self.schedule)
            else:
                widget = self._spin(0., 200000., 3)
                if key == 'temperature_c':
                    widget.setMinimum(-100.)
                if key == 'step_h':
                    widget.setMinimum(0.01)
                if key == 'material_hold_t':
                    widget.setMinimum(0.001)
            form.addRow(label, widget)
            self.inputs[key] = widget
        layout.addWidget(frame)

    def _build_feed(self, layout):
        _help_heading(layout, 'Лабораторные свойства клинкера',
                      'Wi по Бонду определяется лабораторным испытанием до работы мельницы; F80 относится к исходному клинкеру. Эти входные свойства не являются регуляторами. R0,08, R0,045 и Блейн рассчитываются моделью отдельно.', 'quality')
        info = QGroupBox('Лабораторные свойства клинкера')
        form = QFormLayout(info)
        specs = [
            ('lab_wi', 'Wi по Бонду, кВт·ч/т'),
            ('lab_origin', 'Способ определения Wi'),
            ('f80', 'F80 на входе, мкм'),
            ('grind', 'Размолоспособность'),
            ('abrasion', 'Абразивность'),
            ('density', 'Насыпная плотность, кг/м³'),
        ]
        for key, label in specs:
            w = QLabel('Нет данных')
            w.setWordWrap(True)
            w.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
            self.lab_labels[key] = w
            form.addRow(label, w)
        lab_btn = QPushButton('Импорт протокола Бонда JSON')
        lab_btn.clicked.connect(self.open_lab)
        form.addRow(lab_btn)
        layout.addWidget(info)

        incoming = QGroupBox('Гранулометрический состав клинкера, %')
        incoming_layout = QVBoxLayout(incoming)
        _help_heading(incoming_layout, 'Гранулометрический состав клинкера',
                      'Таблица содержит измеренное распределение размеров частиц исходного клинкера. Доступен импорт лабораторного CSV с колонками class,percent и десятью классами. Эти данные формируют входной грансостав модели; отсутствующие измерения следует оставить пустыми, а не заменять нулями.', 'quality')
        self.feed_table = QTableWidget(0, 2)
        self.feed_table.setHorizontalHeaderLabels(['Класс, мм', 'Массовая доля, %'])
        self._read_only_table(self.feed_table)
        self.feed_table.setMinimumHeight(260)
        incoming_layout.addWidget(self.feed_table)
        b = QPushButton('Импорт грансостава CSV')
        b.clicked.connect(self.open_clinker)
        incoming_layout.addWidget(b)
        layout.addWidget(incoming)

        schedule = QGroupBox('Подача во времени Q(t)')
        _help_heading(QVBoxLayout(schedule), 'Подача во времени Q(t)',
                      'При отсутствии интервалов используется постоянная заданная подача. Добавьте измеренные расходы с указанием интервалов, если производительность менялась во времени.', 'capacity')
        layout.addWidget(schedule)
        self._build_editor(schedule, 'throughput_schedule',
                           'Без интервалов подача постоянна; добавьте измеренные Q, т/ч.')

    def _build_wear_info(self, layout):
        _help_heading(layout, 'Калибровка коэффициента износа',
                      'Коэффициенты износа оцениваются по производственным наблюдениям и не являются операторскими уставками. Импортируйте журнал CSV, чтобы сравнить расчёт с измеренными данными и оценить фактический расход мелющих тел.', 'wear')
        box = QGroupBox('Калибровка коэффициента износа')
        v = QVBoxLayout(box)
        self.calibration_label = QLabel('Калибровочные данные не загружены')
        self.calibration_label.setWordWrap(True)
        v.addWidget(self.calibration_label)
        b = QPushButton('Импорт журнала CSV')
        b.clicked.connect(self.open_history)
        v.addWidget(b)
        layout.addWidget(box)
        layout.addStretch(1)

    def _build_sieves(self, layout):
        _help_heading(layout, 'Набор лабораторных сит',
                      'Выберите сита для графика помола и таблицы проб. R0,08 и R0,045 вычисляются всегда. Размер отверстий задаётся в миллиметрах; можно выбрать от 1 до 20 сит.', 'quality')
        box = QGroupBox('Набор лабораторных сит')
        self.sieves_grid = QGridLayout(box)
        layout.addWidget(box)
        row = QHBoxLayout()
        layout.addLayout(row)
        self.new_sieve = QDoubleSpinBox()
        self.new_sieve.setRange(0.01, 80.)
        self.new_sieve.setDecimals(3)
        self.new_sieve.setValue(0.1)
        self.new_sieve.setSuffix(' мм')
        row.addWidget(self.new_sieve)
        b = QPushButton('Добавить сито')
        b.clicked.connect(self.add_sieve)
        row.addWidget(b)
        layout.addStretch(1)

    def _set_sieves(self, selected):
        for chk in self.sieve_checks.values():
            self.sieves_grid.removeWidget(chk)
            chk.deleteLater()
        self.sieve_checks.clear()
        choices = sorted(set(SIEVES).union(selected), reverse=True)
        for i, size in enumerate(choices):
            chk = QCheckBox(f'№ {size:g} мм')
            chk.setChecked(size in selected)
            chk.toggled.connect(self.schedule)
            self.sieves_grid.addWidget(chk, i // 3, i % 3)
            self.sieve_checks[size] = chk

    def add_sieve(self):
        size = self.new_sieve.value()
        selected = [d for d, w in self.sieve_checks.items() if w.isChecked()]
        if size not in selected:
            selected.append(size)
        if len(selected) > 20:
            self._error('Выбрано больше 20 сит')
            return
        self._loading = True
        self._set_sieves(selected)
        self._loading = False
        self.schedule()

    def _build_editor(self, parent, kind, hint):
        layout = QVBoxLayout(parent) if parent.layout() is None else parent.layout()
        heading = {'media': 'Состав загрузки по камерам',
                   'manual_reloads': 'План догрузок',
                   'throughput_schedule': 'Интервалы подачи'}.get(kind, 'Параметры таблицы')
        _help_heading(layout, heading, hint,
                      'wear' if kind in ('media', 'manual_reloads') else 'capacity')
        if kind == 'media':
            self.media_preset_button = QPushButton('Установить загрузку из базы…')
            self.media_preset_button.clicked.connect(lambda: self.database.open_component('media'))
            layout.addWidget(self.media_preset_button, alignment=Qt.AlignmentFlag.AlignLeft)
        buttons = QHBoxLayout()
        layout.addLayout(buttons)
        b = QPushButton('Добавить строку')
        b.clicked.connect(lambda: self.add_row(kind))
        buttons.addWidget(b)
        b = QPushButton('Удалить выбранную')
        b.clicked.connect(lambda: self.delete_row(kind))
        buttons.addWidget(b)
        buttons.addStretch(1)
        fields = self.fields[kind]
        table = QTableWidget(0, len(fields))
        table.setHorizontalHeaderLabels([label for _, label in fields])
        table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Interactive)
        table.horizontalHeader().setStretchLastSection(True)
        table.verticalHeader().setVisible(False)
        table.setAlternatingRowColors(True)
        table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        table.setEditTriggers(QAbstractItemView.EditTrigger.DoubleClicked |
                              QAbstractItemView.EditTrigger.EditKeyPressed |
                              QAbstractItemView.EditTrigger.SelectedClicked)
        table.setItemDelegate(CellDelegate(self, kind))
        table.itemChanged.connect(self.schedule)
        table.setMinimumHeight(180 if kind == 'throughput_schedule' else 320)
        layout.addWidget(table, 1)
        self.tables[kind] = table

    @staticmethod
    def _read_only_table(table):
        table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        table.setAlternatingRowColors(True)
        table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        table.horizontalHeader().setStretchLastSection(True)
        table.verticalHeader().setVisible(False)

    def _fill_table(self, kind, rows):
        table = self.tables[kind]
        with QSignalBlocker(table):
            table.setRowCount(len(rows))
            for i, data in enumerate(rows):
                for col, (key, _) in enumerate(self.fields[kind]):
                    value = data.get(key, 1.0 if key == 'aspect' else '')
                    table.setItem(i, col, QTableWidgetItem(str(value)))

    def _table_rows(self, kind, *, exclude_chambers=()):
        table = self.tables[kind]
        rows = []
        for index in range(table.rowCount()):
            values = {}
            for j, (key, label) in enumerate(self.fields[kind]):
                item = table.item(index, j)
                values[key] = item.text() if item else ''
            if exclude_chambers and int(numeric(values['chamber'], 'Камера')) in exclude_chambers:
                continue
            rows.append(row_from_cells(kind, values))
        return rows

    def add_row(self, kind):
        try:
            cfg = self.collect_standalone_config()
            row = default_table_row(kind, cfg)
            trial = deepcopy(cfg)
            trial[kind].append(row)
            is_valid_input(trial)
            table = self.tables[kind]
            with QSignalBlocker(table):
                index = table.rowCount()
                table.insertRow(index)
                for j, (key, _) in enumerate(self.fields[kind]):
                    table.setItem(index, j, QTableWidgetItem(show_number(row[key])))
            table.selectRow(index)
            table.scrollToItem(table.item(index, 0))
            self.schedule()
        except Exception as exc:
            self._error(str(exc))

    def delete_row(self, kind):
        table = self.tables[kind]
        index = table.currentRow()
        if index < 0:
            return
        with QSignalBlocker(table):
            table.removeRow(index)
        self.schedule()

    def _on_chamber_count(self):
        if not self.geometry_fields:
            return
        count = self.chamber_count()
        for key in ('ch2', 'ch2d'):
            field = self.geometry_fields[key]
            field.setEnabled(count == 2)
            # Production UI wraps each numeric field with its slider. Hide
            # the entire form row, including that wrapper and the help label.
            row_field = field
            parent = field.parentWidget()
            while parent is not None:
                form = parent.layout()
                if isinstance(form, QFormLayout) and form.getWidgetPosition(row_field)[0] >= 0:
                    form.setRowVisible(row_field, count == 2)
                    break
                row_field, parent = parent, parent.parentWidget()
        if not self._loading:
            self._toggle_chamber_rows(count)
        self._update_total_length()
        self.schedule()

    def _toggle_chamber_rows(self, count):
        # Черновик хранит и ещё невалидный ввод, порядок строк и календарные операции.
        for kind, column in (('media', 0), ('manual_reloads', 1)):
            table = self.tables[kind]
            with QSignalBlocker(table):
                if count == 1:
                    saved = []
                    for i in reversed(range(table.rowCount())):
                        if table.item(i, column).text().strip() == '2':
                            saved.append((i, [table.item(i, j).text() for j in range(table.columnCount())]))
                            table.removeRow(i)
                    self._chamber_draft[kind] = saved
                else:
                    for index, values in reversed(self._chamber_draft.pop(kind, [])):
                        index = min(index, table.rowCount())
                        table.insertRow(index)
                        for j, text in enumerate(values):
                            table.setItem(index, j, QTableWidgetItem(text))
        if count == 1:
            self._chamber_draft['geometry'] = {key: self.geometry_fields[key].value()
                                                for key in ('ch2', 'ch2d')}
            self._chamber_draft['events'] = [(i, e) for i, e in enumerate(self._media_events)
                                              if e['target']['chamber'] == 2]
            self._media_events = [e for e in self._media_events if e['target']['chamber'] != 2]
        else:
            for key, value in self._chamber_draft.pop('geometry', {}).items():
                self.geometry_fields[key].setValue(value)
            for index, event in self._chamber_draft.pop('events', []):
                self._media_events.insert(index, event)
        self._refresh_timeline()
        self._workspace_show_removals()

    def chamber_count(self):
        return int(self.geometry_fields['chcount'].currentText() or '2')

    def _update_total_length(self):
        if not self.geometry_fields:
            return
        length = self.geometry_fields['ch1'].value()
        if self.chamber_count() == 2:
            length += self.geometry_fields['ch2'].value() + self.geometry_fields['diaphragm_m'].value()
        self.total_length.setText(show_number(length, 3))

    def _metric_card(self, key):
        title, explanation, section = OVERVIEW_METRIC_HELP[key]
        box = QGroupBox()
        row = QVBoxLayout(box)
        row.setContentsMargins(2, 0, 2, 0)
        row.setSpacing(0)
        _help_heading(row, title, explanation, section)
        label = QLabel('—')
        font = QFont()
        font.setBold(True)
        font.setPointSize(15)
        label.setFont(font)
        label.setStyleSheet('color:#79d5e5')
        row.addWidget(label)
        return box, label

    def _build_overview(self, page):
        layout = QVBoxLayout(page)
        cards = QGridLayout()
        layout.addLayout(cards)
        metric_keys = ('product_tph', 'wear_t', 'media_mass_t', 'r008', 'blaine_proxy')
        self.metrics = []
        for i, key in enumerate(metric_keys):
            box, label = self._metric_card(key)
            cards.addWidget(box, i // 3, i % 3)
            self.metrics.append(label)
        self.overview_plot = PlotPanel()
        layout.addWidget(self.overview_plot, 1)
        self.derived_metrics = {}
        for i, key in enumerate(('f80_um', 'p80_um', 'operating_wi')):
            box, label = self._metric_card(key)
            cards.addWidget(box, 2, i)
            self.derived_metrics[key] = label
        self.derived_label = QLabel('F80: —   ·   P80: —   ·   Wi эксплуатации: —', page)
        self.derived_label.setWordWrap(True)
        self.derived_label.hide()
        info = QLabel('Средний Ø — диаметр МЕЛЮЩИХ ТЕЛ, а не камеры. Внутренний диаметр камеры остаётся постоянным. Фактический выпуск зависит от состояния загрузки, материала и перегородки.')
        info.setWordWrap(True)
        layout.addWidget(info)

    def _result_table(self, page):
        layout = QVBoxLayout(page)
        table = QTableWidget()
        self._read_only_table(table)
        layout.addWidget(table)
        return table

    def schedule(self, *_):
        if not self._loading:
            self._timer.start()
            self.statusBar().showMessage('Параметры изменены — автоматический перерасчёт…')

    def _collect_mill(self):
        def v(key):
            return self.geometry_fields[key].value()
        chambers = [dict(length_m=v('ch1'), diameter_m=v('ch1d'))]
        if self.chamber_count() == 2:
            chambers.append(dict(length_m=v('ch2'), diameter_m=v('ch2d')))
        diaphragm = v('diaphragm_m')
        return dict(name=self.geometry_fields['name'].text(), diameter_m=v('diameter_m'),
                    length_m=sum(ch['length_m'] for ch in chambers) + (len(chambers)-1)*diaphragm,
                    diaphragm_m=diaphragm, chambers=chambers,
                    rpm=v('rpm'), power_kw=v('power_kw'))

    def collect_config(self, *, check_schedule_horizon=True):
        cfg = deepcopy(self.config_data)
        cfg['mills'] = [self._collect_mill()]
        for key, widget in self.inputs.items():
            cfg[key] = widget.currentText() if isinstance(widget, QComboBox) else widget.value()
        cfg['sieves_mm'] = sorted((d for d, chk in self.sieve_checks.items() if chk.isChecked()), reverse=True)
        for kind in self.tables:
            cfg[kind] = self._table_rows(kind)
        is_valid_input(cfg, check_schedule_horizon=check_schedule_horizon)
        return cfg

    def collect_standalone_config(self):
        return self.collect_config()

    def load_config(self, cfg, calculate=False):
        cfg = deepcopy(cfg)
        cfg.setdefault('throughput_schedule', [])
        is_valid_input(cfg)
        self._loading = True
        self._timer.stop()
        self.config_data = cfg
        m = cfg['mills'][0]
        vals = dict(name=m.get('name','Мельница'), diameter_m=m['diameter_m'],
                    rpm=m['rpm'],power_kw=m['power_kw'],diaphragm_m=m['diaphragm_m'],
                    ch1=m['chambers'][0]['length_m'],
                    ch1d=m['chambers'][0].get('diameter_m',m['diameter_m']),
                    ch2=m['chambers'][1]['length_m'] if len(m['chambers']) == 2 else 5.,
                    ch2d=m['chambers'][1].get('diameter_m',m['diameter_m'])
                    if len(m['chambers']) == 2 else m['diameter_m'])
        for key, value in vals.items():
            if key == 'name':
                self.geometry_fields[key].setText(value)
            else:
                self.geometry_fields[key].setValue(float(value))
        self.geometry_fields['chcount'].setCurrentText(str(len(m['chambers'])))
        self._on_chamber_count()
        for key, widget in self.inputs.items():
            if isinstance(widget, QComboBox):
                widget.setCurrentText(str(cfg.get(key, MODES[0])))
            else:
                widget.setValue(float(cfg.get(key, 0.)))
        self._set_sieves(cfg.get('sieves_mm', SIEVES))
        self.feed_table.setRowCount(len(CLASSES))
        for i, (name, value) in enumerate(zip(CLASSES, cfg['feed_fraction'])):
            self.feed_table.setItem(i, 0, QTableWidgetItem(name))
            self.feed_table.setItem(i, 1, QTableWidgetItem(show_number(value)))
        for kind in self.tables:
            self._fill_table(kind, cfg.get(kind, []))
        self._set_lab(cfg)
        self._loading = False
        self._update_total_length()
        if calculate:
            self.calculate(quiet=False)

    def _set_lab(self, cfg):
        wi, origin = lab_bond_from_config(cfg)
        values = dict(
            lab_wi='Нет протокола' if wi is None else f'{wi:.2f}',
            lab_origin=origin,
            f80=f'{size_at_pass_percent(cfg["feed_fraction"]):.0f}',
            grind=f'{cfg["grindability"]:g}',
            abrasion=f'{cfg["abrasion_factor"]:g}',
            density=f'{cfg["feed_bulk_density"]:,.0f}'.replace(',',' '),
        )
        for key, value in values.items():
            self.lab_labels[key].setText(value)
        origin = 'по заводской истории (предварительно)' if cfg.get('wear_calibrated') else 'демонстрационное значение'
        self.calibration_label.setText(
            f"Базовый расход: {cfg['wear_g_t']:.2f} г/т ({origin}).\n"
            f"Показатель закона размера Δ: {cfg['delta']:.2f}.\n"
            f"Диаметр выбраковки: {cfg['retention_mm']:.1f} мм."
        )

    def calculate(self, quiet=False):
        self._timer.stop()
        try:
            cfg = self.collect_config()
            run = simulate_wear(cfg)
            quality = quality_at(config_at_time(cfg, cfg['horizon_h']), run['cohorts'], state=run.get('material_state'))
            reco = recommends(cfg, run)
            self.config_data = deepcopy(cfg)
            self.run_data = run
            self.quality_data = quality
            self._set_lab(cfg)
            self._draw_results(cfg, run, quality, reco)
            self.statusBar().showMessage(
                f"Обновлено: {len(run['rows'])} временных точек; событий догрузки: {len(run['reload_events'])}."
            )
        except Exception as exc:
            self.statusBar().showMessage(f'Исправьте данные: {exc}')
            if not quiet:
                QMessageBox.warning(self, 'Ошибка параметров', str(exc))

    @staticmethod
    def _populate_result(table, rows, columns):
        table.setColumnCount(len(columns))
        table.setHorizontalHeaderLabels(columns)
        table.setRowCount(len(rows))
        for i, data in enumerate(rows):
            for j, key in enumerate(columns):
                item = QTableWidgetItem(show_number(data.get(key, '')))
                table.setItem(i, j, item)
        table.resizeColumnsToContents()

    def _draw_results(self, cfg, run, quality, recommendation):
        end = run['rows'][-1]
        values = [run['throughput']['product_tph'], run['total_wear_t'],
                  end['total_media_t'], quality['r008'], quality['blaine_proxy']]
        for label, value in zip(self.metrics, values):
            label.setText(show_number(value, 2))
        reco_cols = ['Камера','Тип','Материал','Ø, мм','Потеря массы, т','Износ, %','Догрузить, шт','Догрузить, т']
        self._populate_result(self.reco_table, recommendation, reco_cols)
        sample_cols = ['Точка','Расстояние по камерам, м','Камера'] + [f'R{x:g}, %' for x in cfg['sieves_mm']]
        self._populate_result(self.sample_table, quality['samples'], sample_cols)
        x = [r['hours'] for r in run['rows']]
        panel = self.overview_plot
        panel.figure.clear()
        axes = panel.figure.subplots(2, 3)
        plots = [
            ('Накопленный износ', 'т', [r['loss_t'] for r in run['rows']], PALETTE[0]),
            ('Масса загрузки', 'т', [r['total_media_t'] for r in run['rows']], PALETTE[1]),
            ('Удельный износ', 'г/т', [r['Вся загрузка, г/т'] for r in run['coefficient_history']], PALETTE[2]),
            ('Средний Ø мелющих тел', 'мм', None, PALETTE[3]),
            ('Производительность Q(t)', 'т/ч', [r['Производительность, т/ч'] for r in run['rows']], PALETTE[4]),
            ('Накопленный выпуск', 'т', [r['production_t'] for r in run['rows']], PALETTE[5]),
        ]
        for i, (name, unit, y, color) in enumerate(plots):
            ax = axes[i // 3, i % 3]
            panel.axis(ax, name, ylabel=unit)
            if i == 3:
                for chamber, clr in ((1, PALETTE[3]), (2, PALETTE[6])):
                    key = f'Б1К{chamber} Dср, мм'
                    if key in run['rows'][0]:
                        ax.plot(x, [r[key] for r in run['rows']], lw=1.8, label=f'Камера {chamber}', color=clr)
                ax.legend(fontsize=7, frameon=False, labelcolor=FG)
            elif i == 4:
                ax.step(x, y, where='post', color=color, linewidth=1.8)
            else:
                ax.plot(x, y, color=color, linewidth=1.8)
        panel.figure.subplots_adjust(hspace=.7, wspace=.45, left=.09, right=.98, top=.92, bottom=.12)
        panel.canvas.draw_idle()
        panel = self.quality_plot
        panel.figure.clear()
        ax = panel.figure.add_subplot(111)
        panel.axis(ax, 'Грансостав по длине камеры', 'Расстояние от входа, м', 'Полный остаток, %')
        points = quality['samples']
        for i, size in enumerate(cfg['sieves_mm']):
            key = f'R{size:g}, %'
            ax.plot([p['Расстояние по камерам, м'] for p in points],
                    [p[key] for p in points], lw=1.7, marker='o', markersize=3,
                    label=key, color=PALETTE[i % len(PALETTE)])
        ax.legend(fontsize=7, ncol=2, frameon=False, labelcolor=FG)
        panel.figure.tight_layout(pad=2.)
        panel.canvas.draw_idle()
        self.fraction_combo.blockSignals(True)
        old_choice = self.fraction_combo.currentText()
        self.fraction_combo.clear()
        self.fraction_combo.addItem('Все камеры')
        for n in range(1, len(cfg['mills'][0]['chambers'])+1):
            self.fraction_combo.addItem(f'Б1К{n}')
        if old_choice:
            self.fraction_combo.setCurrentText(old_choice)
        self.fraction_combo.blockSignals(False)
        op_wi = quality.get('operating_wi_kwh_t')
        op_label = 'не определён' if op_wi is None else f'{op_wi:.2f} кВт·ч/т'
        self.derived_label.setText(
            f"F80 входа: {quality['f80_um']:.0f} мкм  ·  P80 выхода: {quality['p80_um']:.0f} мкм  ·  "
            f"Wi эксплуатации: {op_label} (НЕ лабораторный Wi Бонда)"
        )
        self._draw_fractions()

    def _draw_fractions(self, *_):
        if self.run_data is None:
            return
        run = self.run_data
        selected = self.fraction_combo.currentText()
        panel = self.fraction_plot
        panel.figure.clear()
        axes = panel.figure.subplots(3, 1)
        specs = [
            ('diameter_history','Диаметры мелющих тел, мм','мм'),
            ('fraction_mass_history','Масса фракций, т','т'),
            ('coefficient_history','Удельный износ фракций, г/т','г/т'),
        ]
        for ax, (key, name, unit) in zip(axes, specs):
            panel.axis(ax, name, ylabel=unit)
            hist = run[key]
            names = [n for n in hist[0] if n not in ('Наработка, ч','Вся загрузка, г/т')
                     and (selected == 'Все камеры' or n.startswith(selected+' '))]
            for i, label in enumerate(names):
                ax.plot([r['Наработка, ч'] for r in hist],
                        [r.get(label, math.nan) for r in hist],
                        lw=1.4, label=label.replace(' · ',' '),
                        color=PALETTE[i % len(PALETTE)])
            if ax is axes[0] and names:
                ax.legend(fontsize=6, frameon=False, labelcolor=FG, ncol=2)
        panel.figure.subplots_adjust(hspace=.7, left=.12, right=.97, top=.94, bottom=.10)
        panel.canvas.draw_idle()

    @staticmethod
    def _choose_open(parent, caption, pattern):
        return QFileDialog.getOpenFileName(parent, caption, str(Path.home()), pattern)[0]

    def open_json(self):
        path = self._choose_open(self, 'Загрузка пресета из JSON', 'JSON (*.json)')
        if path:
            self._load_preset_file(Path(path))

    def _load_preset_file(self, path):
        try:
            self.apply_preset(read_preset(path), path.name)
        except Exception as exc:
            self._error(str(exc))

    def apply_preset(self, config, name=''):
        validate_preset(config)
        config = deepcopy(config)
        probe = QDoubleSpinBox()

        def editor_value(spin, value):
            probe.setDecimals(spin.decimals())
            probe.setRange(spin.minimum(), spin.maximum())
            probe.setValue(float(value))
            return probe.value()

        for key, widget in self.inputs.items():
            if isinstance(widget, QDoubleSpinBox) and key != 'horizon_h':
                config[key] = editor_value(widget, config.get(key, 0.))
        config['feed_fraction'] = [editor_value(spin, value)
                                   for spin, value in zip(self.feed_spins, config['feed_fraction'])]
        if not 99 <= sum(config['feed_fraction']) <= 101:
            raise ValueError('После округления долей в полях сумма грансостава выходит за 99–101%.')
        mill = config['mills'][0]
        mill.setdefault('name', 'Мельница')
        diameter = mill['diameter_m']
        for key in ('diameter_m', 'diaphragm_m', 'rpm', 'power_kw'):
            mill[key] = editor_value(self.geometry_fields[key], mill[key])
        for number, chamber in enumerate(mill['chambers'], 1):
            chamber['length_m'] = editor_value(self.geometry_fields[f'ch{number}'], chamber['length_m'])
            chamber['diameter_m'] = editor_value(self.geometry_fields[f'ch{number}d'], chamber.get('diameter_m', diameter))
        mill['length_m'] = sum(chamber['length_m'] for chamber in mill['chambers']) + (
            len(mill['chambers']) - 1) * mill['diaphragm_m']
        days, hours = simulation_period(config)
        config['horizon_h'] = days * hours
        for key in ('media', 'manual_reloads'):
            for row in config.get(key, []):
                row.setdefault('aspect', 1.)
        is_valid_input(config)
        self._loading = True
        try:
            self.load_config(config, calculate=False)
            self._chamber_draft.clear()
        finally:
            self._loading = False
        outcome = f'Загружен пресет «{name}»' if name else 'Пресет загружен'
        self._profile_explicit_mill = config['mills'][0]['name']
        if (self._sim_segments and self._segment_continue.isChecked()
                and self._sim_segments[-1]['snapshot']['mills'][0]['name'] == config['mills'][0]['name']):
            last = self._sim_segments[-1]
            try:
                current = self.collect_config(check_schedule_horizon=False)
                continue_segment(current, last)
            except ValueError:
                with QSignalBlocker(self._segment_continue):
                    self._segment_continue.setChecked(False)
                outcome += ' · Первая запись откроет новую серию'
        self.schedule()
        self.statusBar().showMessage(outcome, 8000)

    def open_lab(self):
        path = self._choose_open(self, 'Импорт лабораторного протокола Бонда', 'JSON (*.json)')
        if not path:
            return
        try:
            params = read_json_document(Path(path))
            cfg = merge_lab_parameters(self.collect_config(), params)
            self.load_config(cfg, calculate=True)
            self.statusBar().showMessage(f'Импорт протокола Бонда: {Path(path).name}')
        except Exception as exc:
            self._error(str(exc))

    def open_clinker(self):
        path = self._choose_open(self, 'Импорт лабораторного грансостава', 'CSV (*.csv)')
        if not path:
            return
        try:
            source = Path(path)
            with source.open('rb') as csv_file:
                content = csv_file.read(MAX_CLINKER_CSV_BYTES + 1)
            cfg = self.collect_config()
            cfg['feed_fraction'] = clinker_from_csv(content)
            self.load_config(cfg, calculate=True)
            self.statusBar().showMessage(f'Импорт грансостава: {Path(path).name}')
        except Exception as exc:
            self._error(str(exc))

    def open_history(self):
        path = self._choose_open(self, 'Импорт истории производства', 'CSV (*.csv)')
        if not path:
            return
        if (self.database.busy or self.database.archive_preparing
                or self.database.archive_process is not None):
            QMessageBox.information(self, 'Импорт истории производства',
                                    'Дождитесь завершения текущей операции PostgreSQL.')
            return
        source = Path(path)

        def read_history():
            with source.open('rb') as csv_file:
                content = csv_file.read(MAX_HISTORY_FILE_BYTES + 1)
            rows = parse_history_csv(content)
            data = summarize_history(rows)
            return rows, data

        mill_name = self.geometry_fields['name'].text().strip()
        self.history_rows = []
        self.history_table.clearContents()
        self.history_table.setRowCount(0)
        self.history_note.setText('Читается выбранный CSV…')

        def loaded(parsed):
            rows, data = parsed
            self.history_rows = rows
            cols = ['period','production_t','start_media_t','reload_t',
                    'end_media_t','removed_media_t','gmcr_g_t']
            preview = rows[-MAX_HISTORY_PREVIEW_ROWS:]
            self._populate_result(self.history_table, preview, cols)
            preview_note = (f' · на экране последние {len(preview):,}'.replace(',', ' ')
                            if len(preview) < len(rows) else '')
            self.history_note.setText(
                f"Периодов: {data['periods']}{preview_note} · Износ: {data['wear_t']:.3f} т · "
                f"Фактический расход: {data['gmcr_g_t']:.2f} г/т"
            )
            self.database.record_production(mill_name, Path(path).name, rows)
            answer = QMessageBox.question(
                self, 'Калибровка',
                f"Использовать средний расход {data['gmcr_g_t']:.2f} г/т как базовый коэффициент?\n"
                'Это оценка по массовому балансу, не полная калибровка всех факторов.',
            )
            if answer == QMessageBox.StandardButton.Yes:
                if self.geometry_fields['name'].text().strip() != mill_name:
                    QMessageBox.information(
                        self, 'Калибровка',
                        f'История сохранена для мельницы «{mill_name}». '
                        'Выбранная мельница изменилась во время импорта, поэтому коэффициент не применён.')
                    return
                cfg = self.collect_config()
                cfg['wear_g_t'] = data['gmcr_g_t']
                cfg['wear_calibrated'] = True
                self.load_config(cfg, calculate=True)
            else:
                self.statusBar().showMessage('История импортирована; коэффициенты не изменены')

        self.database.busy = True
        self.statusBar().showMessage('Чтение CSV истории производства…')

        def finished(parsed, error):
            self.database.busy = False
            if error is not None:
                self.history_note.setText('Импорт CSV не выполнен.')
                self.statusBar().clearMessage()
                self._error(str(error))
                return
            self.statusBar().clearMessage()
            loaded(parsed)

        if not self.database._start(read_history, finished):
            self.database.busy = False

    def preset_destination(self):
        dialog = QFileDialog(self, 'Сохранить пресет JSON', str(Path.home() / 'mill_config.json'), 'JSON (*.json)')
        dialog.setAcceptMode(QFileDialog.AcceptMode.AcceptSave)
        dialog.setDefaultSuffix('json')
        if dialog.exec():
            path = Path(dialog.selectedFiles()[0])
            if path.suffix.lower() != '.json':
                raise ValueError('Укажите расширение .json.')
            self.check_export_path(path)
            return path
        return None

    def save_json(self):
        try:
            cfg = self.collect_standalone_config()
            path = self.preset_destination()
            if path is not None:
                write_preset(path, cfg)
                self.statusBar().showMessage(f'Пресет сохранён в {path}', 8000)
        except Exception as exc:
            self._error(str(exc))

    def save_excel(self, *, standalone=False):
        if self._report_pool.activeThreadCount():
            self.statusBar().showMessage('Формирование предыдущего отчёта ещё продолжается')
            return
        try:
            if standalone:
                cfg = self.collect_standalone_config()
                forecast = None
                filename = 'cement_wear_report.xlsx'
            else:
                if self._sim_dirty or self._sim_running or self._sim_result is None:
                    raise ValueError('Откройте «Симуляция работы» и дождитесь актуального прогноза.')
                cfg = self._segment_pending_snapshot
                index = len(self._sim_segments) + 1 if self._segment_pending_continuing else 1
                forecast = {**self._sim_result, 'segment_index': index}
                filename = 'cement_forecast.xlsx'
            path = QFileDialog.getSaveFileName(self, 'Экспорт Excel',
                                               str(Path.home() / filename),
                                               'Excel (*.xlsx)')[0]
            if path:
                self._report_path = Path(path).resolve()
                self._report_cancel_event = simulation_cancel_event()
                self._report_pool.start(_ReportJob(cfg, self._report_path, self._report_signals,
                                                  self._report_cancel_event, forecast))
                self.statusBar().showMessage('Формируется отчёт Excel…')
        except Exception as exc:
            self._error(str(exc))

    def check_export_path(self, path):
        if self._report_pool.activeThreadCount() and path.resolve() == self._report_path:
            raise ValueError('По этому пути уже формируется полный отчёт Excel')

    @Slot(str)
    def _report_saved(self, path):
        if not getattr(self, '_shutting_down', False):
            self.statusBar().showMessage(f'Отчёт Excel сохранён: {path}')

    @Slot(str)
    def _report_failed(self, error):
        if not getattr(self, '_shutting_down', False):
            self._error(error)

    def _error(self, text):
        self.statusBar().showMessage(text)
        dialog = QMessageBox(QMessageBox.Icon.Warning, 'Цементная мельница', text,
                             QMessageBox.StandardButton.Ok, self)
        dialog.setTextFormat(Qt.TextFormat.PlainText)
        dialog.exec()


from production_ui import install as install_production_ui
install_production_ui(MillWindow)
from workflow_ui import install as install_workflow_ui
install_workflow_ui(MillWindow)
from timeline_ui import install as install_timeline_ui
install_timeline_ui(MillWindow)
from multicore_ui import install as install_multicore_ui
install_multicore_ui(MillWindow)
from workspace_ui import install as install_workspace_ui
install_workspace_ui(MillWindow)
from staged_results_ui import install as install_staged_results_ui
install_staged_results_ui(MillWindow)
from graph_ui import install as install_graph_ui
install_graph_ui(MillWindow)
from operator_workflow_ui import install as install_operator_workflow_ui
install_operator_workflow_ui(MillWindow)
from live_multicore_ui import install as install_live_multicore_ui
install_live_multicore_ui(MillWindow)
from current_results_ui import install as install_current_results
install_current_results(MillWindow, PlotPanel)

def main():
    app = QApplication.instance() or QApplication(sys.argv)
    app.setStyle('Fusion')
    window = MillWindow()
    window.show()
    return app.exec()


if __name__ == '__main__':
    sys.exit(main())
