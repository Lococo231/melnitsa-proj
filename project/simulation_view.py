"""Компоновка трёх подвкладок симуляции; виджетами владеет этот компонент."""
from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QCheckBox, QComboBox, QFormLayout, QFrame, QHBoxLayout, QLabel,
    QGroupBox, QPushButton, QScrollArea, QSizePolicy, QTableWidget, QTabWidget,
    QVBoxLayout, QWidget,
)


def _scroll_page(name):
    scroll = QScrollArea()
    scroll.setObjectName(name)
    scroll.setWidgetResizable(True)
    scroll.setFrameShape(QFrame.Shape.NoFrame)
    body = QWidget()
    body.setObjectName(name + '-content')
    layout = QVBoxLayout(body)
    layout.setContentsMargins(8, 8, 8, 8)
    scroll.setWidget(body)
    return scroll, layout


class _StatusLabel(QLabel):
    textChanged = Signal(str)

    def setText(self, text):
        super().setText(text)
        self.textChanged.emit(text)


class SimulationView(QWidget):
    chart_layout_changed = Signal()

    def __init__(self, plot_class):
        super().__init__()
        self.setObjectName('simulation-page')
        self.compact_charts = False
        outer = QVBoxLayout(self)
        outer.setContentsMargins(4, 4, 4, 4)

        self.record_button = QPushButton('Записать в журнал')
        self.record_button.setObjectName('accent')
        self.record_button.setMinimumHeight(38)
        self.record_button.setEnabled(False)
        outer.addWidget(self.record_button)
        self.record_feedback = QLabel()
        self.record_feedback.setWordWrap(True)
        self.record_feedback.hide()
        outer.addWidget(self.record_feedback)

        actions = QHBoxLayout()
        outer.addLayout(actions)
        self.run_button = QPushButton('Подобрать план')
        self.run_button.setEnabled(False)
        actions.addWidget(self.run_button, 1)
        self.apply_button = QPushButton('Добавить в план')
        self.apply_button.setToolTip('Перенести предложенные операции догрузки и выгрузки в план')
        self.apply_button.setEnabled(False)
        actions.addWidget(self.apply_button, 1)

        self.tabs = QTabWidget()
        outer.addWidget(self.tabs, 1)

        inputs, input_layout = _scroll_page('simulation-inputs')
        self.continue_box = QCheckBox('Продолжать предыдущую серию')
        self.continue_box.setToolTip('Начать расчёт с конечного состояния предыдущего отрезка.')
        self.continue_box.setChecked(True)
        input_layout.addWidget(self.continue_box)
        self.input_status = QLabel('Измените параметры, чтобы построить прогноз.')
        self.input_status.setWordWrap(True)
        input_layout.addWidget(self.input_status)
        self.open_graphs_button = QPushButton('Открыть графики')
        self.open_graphs_button.clicked.connect(lambda: self.tabs.setCurrentIndex(2))
        self.open_graphs_button.hide()
        input_layout.addWidget(self.open_graphs_button, 0, Qt.AlignmentFlag.AlignLeft)
        options = QGroupBox('Режим и целевой цемент')
        options.setObjectName('simulation-options')
        self.form = QFormLayout(options)
        self.form.setRowWrapPolicy(QFormLayout.RowWrapPolicy.WrapLongRows)
        input_layout.addWidget(options)
        input_layout.addStretch(1)
        self.tabs.addTab(inputs, 'Вводные данные')

        plan = QWidget()
        plan.setObjectName('simulation-plan')
        plan_layout = QVBoxLayout(plan)
        plan_layout.setContentsMargins(8, 8, 8, 8)
        self.planner = QScrollArea()
        self.planner.setObjectName('simulation-plan-editor')
        self.planner.setFrameShape(QFrame.Shape.StyledPanel)
        self.planner.setWidgetResizable(True)
        self.planner.setMinimumHeight(190)
        self.planner.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        editor = QGroupBox('Изменения по часам')
        editor_layout = QVBoxLayout(editor)
        editor_layout.addWidget(self.planner)
        plan_layout.addWidget(editor, 1)
        result = QGroupBox('Результат прогноза и предложенные операции')
        result.setObjectName('simulation-result')
        result_layout = QVBoxLayout(result)
        self.status = _StatusLabel('Прогноз появится после расчёта параметров.')
        self.status.setTextFormat(Qt.TextFormat.PlainText)
        self.status.setWordWrap(True)
        self.status.textChanged.connect(self._sync_input_status)
        result_layout.addWidget(self.status)
        self.table = QTableWidget()
        self.table.setMinimumHeight(90)
        self.table.setMaximumHeight(155)
        result_layout.addWidget(self.table)
        self.reload_heading = QLabel('Плановые догрузки')
        self.reload_heading.setStyleSheet('font-weight:600; color:#f2e39a; padding-top:4px;')
        result_layout.addWidget(self.reload_heading)
        self.reload_table = QTableWidget(0, 5)
        self.reload_table.setHorizontalHeaderLabels(
            ['Час наработки', 'День / час', 'Камера', 'Фракция', 'Догрузка, т'])
        self.reload_table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.reload_table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        self.reload_table.verticalHeader().hide()
        self.reload_table.setMaximumHeight(125)
        self.reload_table.setMinimumHeight(55)
        result_layout.addWidget(self.reload_table)
        plan_layout.addWidget(result)
        self.tabs.addTab(plan, 'План изменений')

        graphs, graph_layout = _scroll_page('simulation-graphs')
        self.note = QLabel()
        self.note.setWordWrap(True)
        graph_layout.addWidget(self.note)
        selection = QHBoxLayout()
        graph_layout.addLayout(selection)
        chart_label = QLabel('График отрезка')
        self.chart = QComboBox()
        chart_label.setBuddy(self.chart)
        selection.addWidget(chart_label)
        for title, key in (('Качество', 'quality'), ('Переход между марками', 'cement'),
                           ('Производительность', 'throughput'),
                           ('Мелющие тела', 'media'), ('Материал и перегородка', 'material')):
            self.chart.addItem(title, key)
        selection.addWidget(self.chart, 1)
        self.plot = plot_class()
        self.plot.setMinimumHeight(440)
        self.plot.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Expanding)
        graph_layout.addWidget(self.plot, 1)
        self.tabs.addTab(graphs, 'Графики')

    def _sync_input_status(self, text):
        self.input_status.setText(text.splitlines()[0] if text else '')
        window = self.window()
        ready = (getattr(window, '_sim_result', None) is not None
                 and not getattr(window, '_sim_dirty', True))
        self.open_graphs_button.setVisible(ready)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        compact = event.size().width() < 460
        if compact != self.compact_charts:
            self.compact_charts = compact
            self.chart_layout_changed.emit()
