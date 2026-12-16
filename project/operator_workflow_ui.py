"""Справка, экспорт и подтверждённые отрезки работы мельницы."""
from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path
from uuid import uuid4

from PySide6.QtCore import QSignalBlocker, Qt
from PySide6.QtGui import QAction
from PySide6.QtWidgets import (
    QAbstractItemView, QCheckBox, QComboBox, QDialog, QDialogButtonBox,
    QFileDialog, QFormLayout, QFrame, QHeaderView, QLabel, QMainWindow, QMessageBox,
    QPlainTextEdit, QPushButton, QSplitter, QTableWidget, QTabWidget,
    QTableWidgetItem, QTextBrowser, QVBoxLayout, QWidget,
)

import workspace_ui
import timeline_ui
from mill_visual_ui import HelpAnimationWidget
from operator_export import save_selected_export
from formula_view import FormulaPanel
from operation_timeline import next_segment_config
from simulation_journal import combine_segments, history_rows
from workspace_logic import initial_conditions, journal_tables



HTML_HELP = """
<h2>Как работает программа</h2>
<ol>
<li><b>Задайте исходные данные мельницы.</b> Введите параметры слева либо откройте пресет из файла или базы.</li>
<li><b>Проверьте «Обзор».</b> При продолжении серии начальное состояние берётся из последнего сохранённого отрезка.</li>
<li><b>Откройте «Симуляцию работы».</b> Выберите марку, время перехода и длительность отрезка.
После изменения полей и плана автоматически обновятся графики.</li>
<li><b>Нажмите «Записать в журнал».</b> Программа сохранит показанный отрезок, исходные данные и его план изменений.
Следующий прогноз при продолжении начнётся с сохранённого конечного состояния. Записи доступны и в PostgreSQL.</li>
<li><b>Экспорт.</b> Через меню «Экспорт» можно выбрать, какие таблицы и журналы выгружать в файл.</li>
</ol>
<p><b>Примечание.</b> R0,08 и R0,045 рассчитываются модельно по технологической карте; Блейн — расчётный прокси.
При выходе показателей за нормативы используются рекомендации по корректировке загрузки.</p>
"""

HTML_HELP += '''<h3>Движение загрузки по данным веб-прототипа</h3>
    <p>Первая камера работает преимущественно за счёт ударного дробления падающими шарами
    (катарктирование), вторая — за счёт каскадного перекатывания и истирания.
    Межкамерная перегородка удерживает мелющие тела, но пропускает материал;
    на выходе находится более тонкая фракция. Визуализация контактов 2D не заменяет
    инженерную калибровку кинетики помола и промышленный расчёт DEM.</p>'''


def _find_main_window(widget: QWidget | None) -> QMainWindow | None:
    while widget is not None:
        if isinstance(widget, QMainWindow):
            return widget
        widget = widget.parentWidget()
    return None


def _table_to_rows(table: QTableWidget) -> list[dict]:
    headers = []
    for c in range(table.columnCount()):
        item = table.horizontalHeaderItem(c)
        headers.append(item.text() if item else f'Колонка {c+1}')
    rows = []
    for r in range(table.rowCount()):
        row = {}
        empty = True
        for c, h in enumerate(headers):
            item = table.item(r, c)
            text = item.text().strip() if item else ''
            if text:
                empty = False
            row[h] = text
        if not empty:
            rows.append(row)
    return rows


def _config_summary(cfg: dict) -> list[tuple[str, str]]:
    items = []
    for key in sorted(cfg):
        value = cfg[key]
        if isinstance(value, (str, int, float, bool)) or value is None:
            items.append((str(key), '' if value is None else str(value)))
    return items


def _infer_duration_text(result: dict) -> str:
    days = result.get('days')
    hpd = result.get('hours_per_day')
    hours = result.get('hours')
    if days is not None and hpd is not None:
        try:
            return f'{float(hours):g} ч · {float(days):g} × {float(hpd):g} ч'
        except Exception:
            pass
    if hours is not None:
        try:
            return f'{float(hours):g} ч'
        except Exception:
            return str(hours)
    return '—'


def journal_segments(window):
    archive = window._journal_archive
    return archive[1] if archive is not None else window._sim_segments


def journal_result(window):
    archive = window._journal_archive
    return archive[2] if archive is not None else window._session_history_result


def _refresh_segment_log(window):
    table = window._segment_table
    data = journal_segments(window)
    table.setRowCount(len(data))
    for r, segment in enumerate(data):
        for c, key in enumerate(('index', 'cement', 'duration', 'timestamp')):
            value = str(segment[key])
            item = QTableWidgetItem(value)
            item.setToolTip(value)
            table.setItem(r, c, item)
    table.resizeColumnsToContents()
    for column, width in enumerate((48, 190, 195, 175)):
        text = table.horizontalHeaderItem(column).text()
        header_width = table.horizontalHeader().fontMetrics().horizontalAdvance(text) + 32
        table.setColumnWidth(column, max(table.columnWidth(column), width, header_width))


def set_journal_archive(window, archive=None, *, select_tab=True):
    window._journal_archive = archive
    window._journal_heading.setText('Текущая серия' if archive is None else 'Архив · ' + archive[0])
    window._journal_current.setVisible(archive is not None)
    window._journal_note.setVisible(archive is None)
    _refresh_segment_log(window)
    if select_tab:
        window.right.setCurrentIndex(window.timeline_editor_index)
    if window.right.tabs.currentIndex() == window.timeline_editor_index:
        window._render_active()


def set_current_series(window, series_id, segments, combined, *, continuing=True):
    window._series_id = series_id
    window._sim_segments = segments
    window._session_history_result = combined
    with QSignalBlocker(window._segment_continue):
        window._segment_continue.setChecked(continuing)
    if window._journal_archive is None:
        _refresh_segment_log(window)


def resume_series(window, series_id, segments, combined):
    # Сохраняем более свежие подтверждённые отрезки этого окна, пока они отправляются.
    if (str(window._series_id) == str(series_id) and len(window._sim_segments) > len(segments)
            and not window.database.has_journal_conflict()):
        segments, combined = window._sim_segments, window._session_history_result
    window.load_config(next_segment_config(segments[-1]), calculate=False)
    window._chamber_draft.clear()
    set_current_series(window, series_id, segments, combined)
    set_journal_archive(window, select_tab=False)
    window._history_notice = ''
    window._profile_explicit_mill = None
    window.schedule()
    window.right.setCurrentIndex(0)


class SimulationDetailDialog(QDialog):
    def __init__(self, segment: dict, parent=None):
        super().__init__(parent)
        self.setWindowTitle(f'Симуляция №{segment["index"]}')
        self.resize(760, 680)
        layout = QVBoxLayout(self)
        info = QLabel(f'{segment["cement"]} · {segment["duration"]}\n{segment["timestamp"]}')
        info.setTextFormat(Qt.TextFormat.PlainText)
        info.setWordWrap(True)
        layout.addWidget(info)
        tabs = QTabWidget()
        # snapshot
        snap = QTableWidget()
        snap.setColumnCount(2)
        snap.setHorizontalHeaderLabels(['Параметр', 'Значение'])
        rows = _config_summary(segment['snapshot'])
        snap.setRowCount(len(rows))
        for r, (k, v) in enumerate(rows):
            snap.setItem(r, 0, QTableWidgetItem(k))
            snap.setItem(r, 1, QTableWidgetItem(v))
        snap.resizeColumnsToContents()
        tabs.addTab(snap, 'Снимок входных данных')
        for key, title in (('cement_changes', 'Смена марки'), ('media_changes', 'Мелющие тела'),
                           ('parameter_changes', 'Уставки')):
            changes = segment['result'].get(key) or []
            if changes and parent is not None:
                sheet = QTableWidget()
                parent._read_only_table(sheet)
                parent._populate_result(sheet, changes, list(changes[0]))
                tabs.addTab(sheet, title)
        raw = QPlainTextEdit(json.dumps(segment['snapshot'], ensure_ascii=False, indent=2))
        raw.setReadOnly(True)
        tabs.addTab(raw, 'JSON')
        layout.addWidget(tabs, 1)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        buttons.rejected.connect(self.reject)
        buttons.accepted.connect(self.accept)
        layout.addWidget(buttons)


class ExportDialog(QDialog):
    def __init__(self, window, parent=None):
        super().__init__(parent or window)
        self.window = window
        archive = window._journal_archive
        self.setWindowTitle('Экспорт данных' if archive is None else 'Экспорт архивной серии')
        self.resize(520, 420)
        layout = QVBoxLayout(self)
        source = QLabel('Выберите данные для файла' if archive is None else archive[0])
        source.setTextFormat(Qt.TextFormat.PlainText)
        source.setWordWrap(True)
        layout.addWidget(source)
        self.checks = {}
        for key, text, checked in [
            ('segments', 'Журнал симуляций', True),
            ('segment_details', 'Снимки входных данных по симуляциям', True),
            ('sim_status', 'Результат проверки режима', True),
            ('recommendations', 'Рекомендации', True),
            ('sample_table', 'Таблица проб', False),
            ('start_table', 'Начальная загрузка', False),
            ('journal_tables', 'Автоматический журнал и история', True),
            ('current_config', 'Текущая конфигурация', True),
        ]:
            if archive is not None and key not in ('segments', 'segment_details', 'journal_tables'):
                continue
            cb = QCheckBox(text)
            cb.setChecked(checked)
            self.checks[key] = cb
            layout.addWidget(cb)
        form = QFormLayout()
        self.format_combo = QComboBox()
        self.format_combo.addItems(['Excel (*.xlsx)', 'JSON (*.json)'])
        form.addRow('Формат файла:', self.format_combo)
        layout.addLayout(form)
        self.info = QLabel('')
        self.info.setWordWrap(True)
        layout.addWidget(self.info)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        buttons.accepted.connect(self._accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

    def _accept(self):
        selected = [k for k, cb in self.checks.items() if cb.isChecked()]
        if not selected:
            self.info.setText('Выберите хотя бы один набор данных для выгрузки.')
            return
        suffix = '.xlsx' if self.format_combo.currentIndex() == 0 else '.json'
        file_filter = 'Excel (*.xlsx)' if suffix == '.xlsx' else 'JSON (*.json)'
        dialog = QFileDialog(
            self, 'Сохранить экспорт',
            str(Path.home() / f'melnitsa_export{suffix}'), file_filter)
        dialog.setAcceptMode(QFileDialog.AcceptMode.AcceptSave)
        dialog.setDefaultSuffix(suffix[1:])
        if not dialog.exec():
            return
        path = Path(dialog.selectedFiles()[0])
        if path.suffix.lower() != suffix:
            self.info.setText(f'Для выбранного формата укажите расширение {suffix}.')
            return
        try:
            export_selected(self.window, selected, path)
        except Exception as exc:
            QMessageBox.warning(self, 'Ошибка экспорта', str(exc))
            return
        self.info.setText(f'Файл сформирован: {path}')
        QMessageBox.information(self, 'Экспорт завершён', f'Файл сохранён:\n{path}')
        self.accept()


def export_selected(window, selected: list[str], path: Path):
    window.check_export_path(path)
    payload = {
        'created_at': datetime.now().isoformat(timespec='seconds'),
        'selected': selected,
    }
    if window._journal_archive is not None:
        payload['journal_title'] = window._journal_archive[0]
    if 'segments' in selected:
        payload['segments'] = [
            {'index': s['index'], 'cement': s['cement'], 'duration': s['duration'], 'timestamp': s['timestamp']}
            for s in journal_segments(window)
        ]
    if 'segment_details' in selected:
        payload['segment_details'] = [
            {'index': s['index'], 'cement': s['cement'], 'duration': s['duration'],
             'snapshot': s['snapshot'], 'plan': s.get('plan')}
            for s in journal_segments(window)
        ]
    if 'sim_status' in selected:
        # This is a QLabel, not a QTableWidget.
        payload['sim_status'] = [{'Результат проверки': window.sim_status.text()}]
    if 'recommendations' in selected:
        payload['recommendations'] = _table_to_rows(window.reco_table)
    if 'sample_table' in selected or 'start_table' in selected:
        # These views are populated lazily. Export the last calculated model
        # even if the operator has never opened the corresponding tabs.
        from production_planning import starting_media
        from production_ui import _fmt
        active = getattr(window, '_active_payload', None)
        controller = getattr(window, '_live_controller', None)
        if controller is not None and (
                active is None or getattr(window, '_preview_payload_version', -1) != controller.version):
            raise ValueError('Дождитесь расчёта текущих параметров перед экспортом среза.')
        cfg = active[0] if active is not None else window.config_data
        quality = (active[2] if active is not None else
                   getattr(window, 'quality_data', None)) or {}
        if 'sample_table' in selected:
            from spatial_model import granulometry_rows
            payload['granulometry']=granulometry_rows(quality.get('spatial_profile',[]))
            columns = (['Точка', 'Расстояние по камерам, м', 'Камера'] +
                       [f'R{s:g}, %' for s in cfg['sieves_mm']])
            payload['sample_table'] = [
                {column.replace('.', ','): _fmt(row.get(column, ''))
                 for column in columns}
                for row in quality.get('samples', [])
            ]
        if 'start_table' in selected:
            payload['start_table'] = [
                {column: _fmt(value) for column, value in row.items()}
                for row in (active[1]['cohort_results'] if active is not None else starting_media(cfg))
            ]
    if 'journal_tables' in selected:
        journal = journal_result(window) or {}
        payload['journal_initial'] = initial_conditions(journal)
        payload['journal_tables'] = {**journal_tables(journal), 'Показатели': history_rows(journal)}
    if 'current_config' in selected:
        payload['current_config'] = window.collect_standalone_config()

    save_selected_export(payload, path)


def install(MillWindow):
    if getattr(MillWindow, '_operator_workflow_installed', False):
        return
    MillWindow._operator_workflow_installed = True
    old_build = MillWindow._build
    old_journal_view = workspace_ui._journal_view
    old_history_plot = timeline_ui._timeline_history_plot

    def journal_view(window, result):
        # Journal tables and their exports describe all recorded runs. Keep
        # the latest segment result separate for recommendations/application.
        return old_journal_view(window, journal_result(window) or {})

    def history_plot(window, result):
        history = journal_result(window)
        if history:
            return old_history_plot(window, history)

    def _hide_helper_headings(window):
        texts = {
            'Исходные параметры мельницы',
            'Контроль помола',
            'Мелющие тела',
            'Автоматический журнал работы',
        }
        for label in window.findChildren(QLabel):
            t = (label.text() or '').replace('<b>', '').replace('</b>', '')
            if any(text in t for text in texts):
                parent = label.parentWidget()
                # hide only banner-like labels, not tab names or content captions.
                if parent is not None and label.minimumHeight() >= 0 and label.sizeHint().height() > 36:
                    label.hide()
        # also remove the explanatory section label on grouped tabs
        for group in (getattr(window, '_grind_stages', None), getattr(window, '_media_stages', None)):
            if group is None:
                continue
            page = group.parentWidget()
            if page and page.layout() and page.layout().count() > 0:
                first = page.layout().itemAt(0).widget()
                if isinstance(first, QLabel):
                    first.hide()
        if hasattr(window, '_grind_stages'):
            window._grind_stages.setTabText(0, 'Диаграмма помола')
            window._grind_stages.setTabText(1, 'Таблица проб')
        if hasattr(window, '_media_stages'):
            window._media_stages.setTabText(0, 'Начальная загрузка')
            window._media_stages.setTabText(1, 'Износ фракций')

    def _add_help_menu(window):
        bar = window.menuBar()
        if getattr(window, '_how_menu', None) is not None:
            return
        how = bar.addMenu('Как работает?')
        window._how_menu = how
        act = QAction('Открыть справку и анимацию', window)
        how.addAction(act)

        def show_help():
            dlg = QDialog(window)
            dlg.setWindowTitle('Как работает программа')
            dlg.resize(880, 700)
            lay = QVBoxLayout(dlg)
            tabs = QTabWidget()
            page1 = QTextBrowser()
            page1.setHtml(HTML_HELP)
            tabs.addTab(page1, 'Справка')
            formulas = QWidget()
            formula_layout = QVBoxLayout(formulas)
            formula_layout.setContentsMargins(0, 0, 0, 0)
            formula_index = tabs.addTab(formulas, 'Формулы модели')

            def open_formulas(index):
                if index == formula_index and not formula_layout.count():
                    formula_layout.addWidget(FormulaPanel())

            tabs.currentChanged.connect(open_formulas)
            cross = QWidget()
            cl = QVBoxLayout(cross)
            cl.addWidget(QLabel('Анимация движения мелющих тел в поперечном разрезе барабана.'))
            cl.addWidget(HelpAnimationWidget('cross'), 1)
            tabs.addTab(cross, 'Разрез по ширине')
            length = QWidget()
            ll = QVBoxLayout(length)
            ll.addWidget(QLabel('Продольный разрез мельницы с потоком материала и мелющими телами.'))
            ll.addWidget(HelpAnimationWidget('length'), 1)
            tabs.addTab(length, 'Разрез по длине')
            lay.addWidget(tabs, 1)
            bb = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
            bb.rejected.connect(dlg.reject)
            bb.accepted.connect(dlg.accept)
            lay.addWidget(bb)
            dlg.exec()
        act.triggered.connect(show_help)

    def _add_export_menu(window):
        bar = window.menuBar()
        if getattr(window, '_export_menu', None) is not None:
            return
        menu = bar.addMenu('Экспорт')
        window._export_menu = menu
        act = QAction('Выбрать данные для экспорта…', window)
        menu.addAction(act)
        act.triggered.connect(lambda: ExportDialog(window).exec())

    def _build_segment_ui(window):
        box = QFrame()
        box.setObjectName('simulation-journal-frame')
        box.setStyleSheet('QFrame#simulation-journal-frame {border:1px solid #375a72; border-radius:6px; background:#12283a;}')
        bl = QVBoxLayout(box)
        bl.setContentsMargins(0, 0, 0, 8)
        bl.setSpacing(6)
        note = QLabel('Здесь показаны подтверждённые отрезки. Продолжение учитывает износ, запас материала '
                      'и состояние перехода между марками. Новая серия появится после записи её первого отрезка.')
        note.setWordWrap(True)
        note.setStyleSheet('padding:0 10px; color:#bcd2de;')
        bl.addWidget(note)
        table = QTableWidget()
        table.setColumnCount(4)
        table.setHorizontalHeaderLabels(['№', 'Марка цемента', 'Длительность', 'Время записи'])
        table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Interactive)
        table.verticalHeader().hide()
        table.setHorizontalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
        table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        table.setMinimumHeight(160)
        table.doubleClicked.connect(lambda *_: _open_current_segment(window))
        bl.addWidget(QLabel('Записанные отрезки'))
        bl.addWidget(table)
        open_btn = QPushButton('Открыть выбранную запись')
        open_btn.clicked.connect(lambda *_: _open_current_segment(window))
        bl.addWidget(open_btn, 0, Qt.AlignmentFlag.AlignLeft)
        window._segment_log_frame = box
        window._segment_table = table
        window._journal_note = note
        window._journal_archive = None
        window._sim_segments = []
        window._series_id = None
        window._session_history_result = None
        window._history_notice = ''

    def _open_current_segment(window):
        table = getattr(window, '_segment_table', None)
        if table is None or table.currentRow() < 0:
            return
        idx = table.currentRow()
        segment = journal_segments(window)[idx]
        SimulationDetailDialog(segment, window).exec()


    def build(self):
        old_build(self)
        _hide_helper_headings(self)
        _add_help_menu(self)
        _add_export_menu(self)
        from model_inspection_ui import install_menu
        install_menu(self)
        _build_segment_ui(self)
        # Keep legacy top-level indices stable while exposing the page inside the simulation.
        recommendation_tab = self.right.tabs.widget(3)
        with (QSignalBlocker(self.right.tabs), QSignalBlocker(self.right.picker),
              QSignalBlocker(self._simulation_view.tabs)):
            self.right.tabs.removeTab(3)
            self.right.tabs.insertTab(3, QWidget(), '')
            self.right.picker.removeItem(3)
            self.right.picker.insertItem(3, '')
            self._simulation_view.tabs.addTab(recommendation_tab, 'Рекомендации')
        workspace_ui._visible_page(self.right, 3, False)
        recommendation_layout = recommendation_tab.layout()
        if recommendation_layout is not None:
            explanation = QLabel(
                'Подбор проверяет всю длительность симуляции и показывает час каждой операции. '
                'Операции добавляются в план только после явного подтверждения.')
            explanation.setWordWrap(True)
            recommendation_layout.insertWidget(3, explanation)
        # clearer tab texts, keep essence and remove numeric prefixes.
        for idx, text in ((0, 'Обзор'), (1, 'Контроль помола'), (2, 'Мелющие тела'),
                          (self.sim_tab_index, 'Симуляция работы'),
                          (self.timeline_editor_index, 'Журнал и история')):
            self.right.tabs.setTabText(idx, text)
            self.right.picker.setItemText(idx, text)
        # make all top-level splitters stretch remaining visible pane.
        for splitter in self.findChildren(QSplitter):
            if splitter.count() >= 2:
                splitter.setStretchFactor(0, 1)
                splitter.setStretchFactor(1, 2)
        _refresh_segment_log(self)

    def record_simulation(self):
        if not self.sim_record.isEnabled() or self.database.record_block_reason():
            return
        prior = self._sim_segments if self._segment_pending_continuing else []
        series_id = self._series_id if prior else uuid4()
        result = {key: value for key, value in self._sim_result.items() if not key.startswith('_')}
        result.update(optimized=None, action=None, actions=[])
        if result.get('evaluated'):
            result.update(status='Сохранён базовый прогноз с утверждённым планом изменений.',
                          evaluated=0, search_levels={})
        snapshot = self._segment_pending_snapshot
        cement = result['final_state']['cement_state']['profile']
        recorded_at = datetime.now().astimezone()
        segment = {
            'index': len(prior) + 1, 'segment_id': str(uuid4()),
            'previous_segment_id': prior[-1].get('segment_id') if prior else None,
            'cement': cement, 'duration': _infer_duration_text(result),
            'timestamp': recorded_at.strftime('%Y-%m-%d %H:%M:%S'),
            'recorded_at': recorded_at.astimezone(timezone.utc).strftime('%Y-%m-%dT%H:%M:%S.%fZ'),
            'snapshot': snapshot, 'plan': self._segment_pending_plan, 'result': result,
        }
        segments = prior + [segment]
        set_current_series(self, series_id, segments, combine_segments(segments))
        set_journal_archive(self, select_tab=False)
        self._history_notice = ''
        self.database.record_segment(series_id, segment)
        self.load_config(next_segment_config(segment), calculate=False)
        self.schedule()
        self.sim_status.setText(f'Отрезок №{segment["index"]} записан. Готовится следующий прогноз.')

    MillWindow._build = build
    MillWindow._record_simulation = record_simulation
    workspace_ui._journal_view = journal_view
    timeline_ui._timeline_history_plot = history_plot
