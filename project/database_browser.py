"""Каталог PostgreSQL и просмотр данных. Запросы выполняет DatabaseUi."""
from __future__ import annotations

from html import escape
import json
import re
from pathlib import Path, PurePosixPath
from threading import Event

from openpyxl.utils import get_column_letter
from PySide6.QtCore import (QAbstractTableModel, QModelIndex, QSignalBlocker, QSortFilterProxyModel,
                           Qt, QTimer)
from PySide6.QtWidgets import (QAbstractItemView, QComboBox, QDialog, QFileDialog, QHBoxLayout,
                               QLabel, QLineEdit, QMenu, QPlainTextEdit, QPushButton, QSplitter,
                               QStackedWidget, QTableView, QToolButton, QVBoxLayout, QWidget)

from component_preset_ui import SheetPresetDialog
from component_presets import TITLES
from model import CLASSES
from operator_export import atomic_output
from operator_workflow_ui import resume_series, set_journal_archive
from simulation_journal import combine_segments


KINDS = {'workbook': 'Книги Excel', 'production': 'Журналы производства',
         'simulation': 'Серии симуляций', 'preset': 'Пресеты', **TITLES}
PRODUCTION_COLUMNS = {
    'period': 'Период', 'production_t': 'Выпуск, т', 'start_media_t': 'Загрузка в начале, т',
    'reload_t': 'Догрузка, т', 'end_media_t': 'Загрузка в конце, т',
    'removed_media_t': 'Выгрузка, т', 'loss_t': 'Износ, т', 'gmcr_g_t': 'Расход, г/т',
}


def _display(value):
    if isinstance(value, dict):
        stored = value.get('value')
        return _display(stored) if stored is not None else value.get('formula', '')
    if value is None:
        return ''
    return str(value)


class TableModel(QAbstractTableModel):
    def __init__(self, parent):
        super().__init__(parent)
        self.rows = []
        self.headers = ()
        self.columns = 0

    def replace(self, rows, headers=(), *, columns=None):
        self.beginResetModel()
        self.rows = rows
        self.headers = headers
        self.columns = len(headers) if columns is None else columns
        self.endResetModel()

    def rowCount(self, parent=QModelIndex()):
        return 0 if parent.isValid() else len(self.rows)

    def columnCount(self, parent=QModelIndex()):
        return 0 if parent.isValid() else self.columns

    def data(self, index, role=Qt.ItemDataRole.DisplayRole):
        if not index.isValid():
            return None
        row = self.rows[index.row()]
        value = row[index.column()] if index.column() < len(row) else None
        if role == Qt.ItemDataRole.DisplayRole:
            return _display(value)
        if role == Qt.ItemDataRole.ToolTipRole:
            text = value.get('formula') if isinstance(value, dict) else None
            return '<qt>' + _escape_tooltip(text or _display(value)) + '</qt>' if value is not None else None
        if role == Qt.ItemDataRole.UserRole:
            return value
        return None

    def headerData(self, section, orientation, role=Qt.ItemDataRole.DisplayRole):
        if role == Qt.ItemDataRole.DisplayRole:
            if orientation == Qt.Orientation.Vertical:
                return section + 1
            return self.headers[section] if self.headers else get_column_letter(section + 1)
        return None


def _escape_tooltip(text):
    return escape(text).replace('\n', '<br>')


class _CatalogProxy(QSortFilterProxyModel):
    def filterAcceptsRow(self, row, parent):
        query = self.filterRegularExpression()
        model = self.sourceModel()
        return any(query.match(model.index(row, column, parent).data() or '').hasMatch() for column in (1, 2))


class DatabaseBrowser(QDialog):
    def __init__(self, owner, database, error_message):
        super().__init__(owner)
        self.setWindowTitle('База данных мельницы')
        self.resize(1060, 740)
        self.database = database
        self.storage = database.storage
        self.error_message = error_message
        self.entries = []
        self.entry = None
        self._catalog_request = Event()
        self._detail_request = Event()
        self._sheet_request = Event()
        self._selection_timer = QTimer(self)
        self._selection_timer.setSingleShot(True)
        self._selection_timer.setInterval(140)
        self._selection_timer.timeout.connect(self._load_selected)

        layout = QVBoxLayout(self)
        filters = QHBoxLayout()
        layout.addLayout(filters)
        self.category = QComboBox()
        self.category.addItem('Все записи', '')
        for key, title in KINDS.items():
            self.category.addItem(title, key)
        filters.addWidget(self.category)
        self.search = QLineEdit()
        self.search.setPlaceholderText('Поиск по названию или источнику')
        self.search.setAccessibleName('Поиск в каталоге')
        self.search.setClearButtonEnabled(True)
        filters.addWidget(self.search, 1)
        refresh = QPushButton('Обновить')
        refresh.clicked.connect(self.refresh)
        filters.addWidget(refresh)
        start_database = QPushButton('Запустить PostgreSQL…')
        start_database.clicked.connect(database.start_local_postgres)
        filters.addWidget(start_database)
        import_button = QPushButton('Импорт книг…')
        import_button.clicked.connect(database.import_workbooks)
        filters.addWidget(import_button)
        self.catalog_status = QLabel()
        self.catalog_status.setTextFormat(Qt.TextFormat.PlainText)
        self.catalog_status.setWordWrap(True)
        layout.addWidget(self.catalog_status)

        split = QSplitter(Qt.Orientation.Vertical)
        self.catalog = self._table()
        self.catalog.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.catalog.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.catalog_model = TableModel(self)
        self.catalog_proxy = _CatalogProxy(self)
        self.catalog_proxy.setSourceModel(self.catalog_model)
        self.catalog_proxy.setFilterCaseSensitivity(Qt.CaseSensitivity.CaseInsensitive)
        self.catalog_proxy.setSortRole(Qt.ItemDataRole.UserRole)
        self.catalog.setModel(self.catalog_proxy)
        self.catalog.setSortingEnabled(True)
        self.catalog.sortByColumn(3, Qt.SortOrder.DescendingOrder)
        split.addWidget(self.catalog)

        detail = QWidget()
        detail_layout = QVBoxLayout(detail)
        detail_layout.setContentsMargins(0, 0, 0, 0)
        self.detail_status = QLabel()
        self.detail_status.setTextFormat(Qt.TextFormat.PlainText)
        self.detail_status.setWordWrap(True)
        detail_layout.addWidget(self.detail_status)

        self.sheet_tools = QWidget()
        tools = QHBoxLayout(self.sheet_tools)
        tools.setContentsMargins(0, 0, 0, 0)
        self.sheets = QComboBox()
        self.sheets.setAccessibleName('Лист Excel')
        tools.addWidget(self.sheets, 1)
        self.create_preset = QToolButton()
        self.create_preset.setText('Создать пресет…')
        self.create_preset.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
        create_menu = QMenu(self.create_preset)
        create_menu.addAction('Клинкер', lambda: self._create_component('clinker'))
        create_menu.addAction('Мелющие тела', lambda: self._create_component('media'))
        self.create_preset.setMenu(create_menu)
        tools.addWidget(self.create_preset)
        original = QPushButton('Сохранить оригинал…')
        original.clicked.connect(self._save_original)
        tools.addWidget(original)
        detail_layout.addWidget(self.sheet_tools)
        self.series_button = QPushButton('Открыть графики и события серии')
        self.series_button.clicked.connect(self._open_series)
        detail_layout.addWidget(self.series_button, 0, Qt.AlignmentFlag.AlignLeft)
        self.resume_button = QPushButton('Продолжить с параметрами серии')
        self.resume_button.clicked.connect(lambda: self._open_series(resume=True))
        detail_layout.addWidget(self.resume_button, 0, Qt.AlignmentFlag.AlignLeft)
        self.component_button = QPushButton('Установить в симулятор…')
        self.component_button.clicked.connect(self._install_component)
        detail_layout.addWidget(self.component_button, 0, Qt.AlignmentFlag.AlignLeft)

        self.details = QStackedWidget()
        self.grid = self._table()
        self.grid_model = TableModel(self)
        self.grid.setModel(self.grid_model)
        self.grid.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.details.addWidget(self.grid)
        self.preset_text = QPlainTextEdit()
        self.preset_text.setReadOnly(True)
        self.details.addWidget(self.preset_text)
        detail_layout.addWidget(self.details, 1)
        split.addWidget(detail)
        split.setSizes([240, 460])
        layout.addWidget(split, 1)

        self.category.currentIndexChanged.connect(self._filter_catalog)
        self.search.textChanged.connect(self._search_catalog)
        self.catalog.selectionModel().currentRowChanged.connect(self._selection_changed)
        self.sheets.currentIndexChanged.connect(self._load_sheet)
        self._clear_details('Выберите запись в каталоге.')

    @staticmethod
    def _table():
        table = QTableView()
        table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        table.setWordWrap(False)
        table.horizontalHeader().setDefaultSectionSize(142)
        return table

    def show_category(self, kind):
        self.category.setCurrentIndex(max(0, self.category.findData(kind)))
        self.show()
        self.raise_()
        self.activateWindow()
        self.refresh()

    def refresh(self, *, keep_details=False, notice=''):
        self._catalog_request.set()
        request = self._catalog_request = Event()
        self.catalog_status.setText('Читается каталог PostgreSQL…')

        def loaded(entries, error):
            if request.is_set():
                return
            if error is not None:
                self.catalog_status.setText(self.error_message(error))
                return
            self.entries = entries
            self._filter_catalog(keep_details=keep_details)
            if notice:
                self.catalog_status.setText(f'{notice} {self.catalog_status.text()}')

        self.database._start(lambda: None if request.is_set() else self.storage.catalog(), loaded)

    def _filter_catalog(self, *, keep_details=False):
        category = self.category.currentData()
        old_index = self.catalog_proxy.mapToSource(self.catalog.currentIndex())
        entry = self.filtered[old_index.row()] if keep_details and old_index.isValid() else None
        self.filtered = [entry for entry in self.entries if not category or entry.kind == category]
        current = QModelIndex()
        with QSignalBlocker(self.catalog.selectionModel()):
            self.catalog_model.replace(
                [(KINDS[item.kind], item.title, item.source,
                  item.created_at.astimezone().strftime('%Y-%m-%d %H:%M:%S'),
                  item.count if item.kind != 'preset' else None) for item in self.filtered],
                ('Раздел', 'Название', 'Источник', 'Добавлено', 'Листы / записи'))
            if entry is not None:
                row = next((row for row, item in enumerate(self.filtered)
                            if (item.kind, item.key) == (entry.kind, entry.key)), None)
                if row is not None:
                    current = self.catalog_proxy.mapFromSource(self.catalog_model.index(row, 0))
                    self.catalog.setCurrentIndex(current)
        for index, width in enumerate((165, 380, 145, 165, 115)):
            self.catalog.setColumnWidth(index, width)
        if not current.isValid() or entry != self.entry:
            self._selection_changed(current, QModelIndex())
        self._show_result_count()

    def _search_catalog(self, text):
        self.catalog_proxy.setFilterFixedString(text)
        self._show_result_count()

    def _show_result_count(self):
        count = self.catalog_proxy.rowCount()
        if not self.entries:
            message = 'В базе пока нет записей.'
        elif not count:
            message = 'По выбранным условиям записей нет.'
        else:
            message = f'Показано {count} из {len(self.entries)} записей.'
        self.catalog_status.setText(message)

    def _clear_details(self, status):
        self.entry = None
        self.component_data = None
        self.create_preset.setEnabled(False)
        self.sheet_tools.hide()
        self.series_button.hide()
        self.resume_button.hide()
        self.component_button.hide()
        self.details.setCurrentWidget(self.grid)
        self.grid_model.replace([])
        self.preset_text.clear()
        self.detail_status.setText(status)

    def _selection_changed(self, current, previous):
        self._detail_request.set()
        self._sheet_request.set()
        self._selection_timer.stop()
        self._clear_details('Загрузка записи…' if current.isValid() else 'Выберите запись в каталоге.')
        if current.isValid():
            self._selection_timer.start()

    def _load_selected(self):
        index = self.catalog_proxy.mapToSource(self.catalog.currentIndex())
        if not index.isValid():
            return
        entry = self.entry = self.filtered[index.row()]
        request = self._detail_request = Event()

        def load():
            if entry.kind == 'workbook':
                return self.storage.load_workbook_sheets(entry.key)
            if entry.kind == 'production':
                return self.storage.get_production(entry.key)
            if entry.kind == 'preset':
                return json.dumps(self.storage.get_preset(entry.key), ensure_ascii=False, indent=2)
            if entry.kind in TITLES:
                return self.storage.get_component(entry.kind, entry.key)
            return self.storage.series_summary(entry.key)

        def loaded(result, error):
            if request.is_set():
                return
            if error is not None:
                self._clear_details(self.error_message(error))
                return
            self.detail_status.setText(entry.title)
            if entry.kind == 'workbook':
                self.sheets.blockSignals(True)
                self.sheets.clear()
                for sheet in result:
                    suffix = ' · скрытый лист' if sheet[2] != 'visible' else ''
                    self.sheets.addItem(sheet[1] + suffix, sheet)
                self.sheets.blockSignals(False)
                self.sheet_tools.show()
                if result:
                    self._load_sheet()
                else:
                    self.detail_status.setText(entry.title + ' · листов с ячейками нет')
            elif entry.kind == 'preset':
                self.preset_text.setPlainText(result)
                self.details.setCurrentWidget(self.preset_text)
            elif entry.kind == 'production':
                self.grid_model.replace([tuple(row.get(key) for key in PRODUCTION_COLUMNS) for row in result],
                                        tuple(PRODUCTION_COLUMNS.values()))
            elif entry.kind in TITLES:
                self._show_component(entry, *result)
            else:
                self.grid_model.replace(result, ('№', 'Марка цемента', 'Длительность', 'Время записи'))
                for column, width in enumerate((48, 220, 205, 176)):
                    self.grid.setColumnWidth(column, width)
                if result:
                    self.series_button.setEnabled(True)
                    self.series_button.show()
                    self.resume_button.setEnabled(True)
                    self.resume_button.show()

        self.database._start(lambda: None if request.is_set() else load(), loaded)

    def _load_sheet(self):
        sheet = self.sheets.currentData()
        if self.entry is None or self.entry.kind != 'workbook' or sheet is None:
            return
        entry = self.entry
        position, title, _, row_count, columns = sheet
        self._sheet_request.set()
        request = self._sheet_request = Event()
        self.create_preset.setEnabled(False)
        self.grid_model.replace([])
        self.detail_status.setText(f'{entry.title} · читается лист «{title}»…')

        def loaded(rows, error):
            if request.is_set():
                return
            if error is not None:
                self.detail_status.setText(self.error_message(error))
                return
            self.grid_model.replace(rows, columns=columns)
            self.create_preset.setEnabled(bool(rows and columns))
            self.detail_status.setText(f'{entry.title} · {title} · строк {row_count}, столбцов {columns}'
                                       if row_count else f'{entry.title} · {title} · пустой лист')

        self.database._start(lambda: None if request.is_set() else self.storage.load_sheet_rows(entry.key, position),
                             loaded)

    def _create_component(self, kind):
        entry = self.entry
        if entry is None or entry.kind != 'workbook' or not self.create_preset.isEnabled():
            return
        position, title, *_ = self.sheets.currentData()
        selection = self.grid.selectionModel().selection()
        address = ''
        if selection:
            left = min(rect.left() for rect in selection)
            right = max(rect.right() for rect in selection)
            top = min(rect.top() for rect in selection)
            bottom = max(rect.bottom() for rect in selection)
            if sum(rect.width() * rect.height() for rect in selection) == (right - left + 1) * (bottom - top + 1):
                address = f'{get_column_letter(left + 1)}{top + 1}:{get_column_letter(right + 1)}{bottom + 1}'
        name = PurePosixPath(entry.title.replace('\\', '/')).stem
        dialog = SheetPresetDialog(self, kind, self.grid_model.rows, address, name, f'{entry.title} / {title}')

        def save():
            name, data, ranges = dialog.name.text(), dialog.data, dialog.ranges

            def saved(_, error):
                dialog.setEnabled(True)
                if error is None:
                    dialog.accept()
                else:
                    dialog.set_save_status(self.error_message(error))

            def insert():
                return self.storage.save_component(kind, name, data, entry.key, position, ranges)

            if self.database._start(insert, saved, immediate=True):
                dialog.set_save_status('Сохранение в PostgreSQL…')
                dialog.setEnabled(False)
            else:
                dialog.set_save_status('Дождитесь завершения текущего запроса и повторите сохранение.')

        dialog.save_requested.connect(save)
        if dialog.exec() == QDialog.DialogCode.Accepted:
            name = dialog.name.text().strip()
            self.refresh(keep_details=True, notice=f'«{name}» сохранён в разделе «{TITLES[kind]}».')
        dialog.deleteLater()

    def _show_component(self, entry, data, source):
        self.component_data = data
        self.detail_status.setText(f'{entry.title} · {source}')
        if entry.kind == 'clinker':
            rows = [(label, value if value is not None else 'Нет замера')
                    for label, value in zip(CLASSES, data['fractions'])]
            if data.get('passing_063') is not None:
                rows.append(('Проход 0,63 мм', data['passing_063']))
            self.grid_model.replace(rows, ('Фракция, мм', 'Доля, %'))
        else:
            rows = [(item['chamber'], item['diameter_mm'], item['initial_t']) for item in data['loads']]
            self.grid_model.replace(rows, ('Камера', 'Диаметр, мм', 'Масса, т'))
        self.component_button.show()

    def _install_component(self):
        if self.entry is not None and self.component_data is not None:
            if self.database.install_component(self.entry.kind, self.entry.key, self.component_data, parent=self):
                self.hide()

    def _open_series(self, *, resume=False):
        entry = self.entry
        if entry is None or entry.kind != 'simulation':
            return
        window = self.parentWidget()
        version = window._live_controller.version
        request = self._detail_request
        self.series_button.setEnabled(False)
        self.resume_button.setEnabled(False)
        self.detail_status.setText('Читается история серии…')

        def read():
            if request.is_set():
                return None
            segments = self.storage.get_series(entry.key)
            if not segments:
                raise ValueError('Серия больше не доступна в базе.')
            return segments, combine_segments(segments)

        def loaded(result, error):
            if request.is_set():
                return
            self.series_button.setEnabled(True)
            self.resume_button.setEnabled(True)
            if error is not None:
                self.detail_status.setText(self.error_message(error))
                return
            segments, combined = result
            if resume:
                if version != window._live_controller.version:
                    self.detail_status.setText('Параметры изменились во время чтения. Повторите открытие серии.')
                    return
                resume_series(window, entry.key, segments, combined)
            else:
                title = f'{entry.title} · {segments[0]["timestamp"]} · отрезков {len(segments)}'
                set_journal_archive(window, (title, segments, combined))
            self.hide()

        self.database._start(read, loaded)

    def _save_original(self):
        entry = self.entry
        if entry is None or entry.kind != 'workbook':
            return
        default = PurePosixPath(entry.title.replace('\\', '/')).name
        default = re.sub(r'[<>:"/\\|?*\x00-\x1f]', '_', default)
        path, _ = QFileDialog.getSaveFileName(self, 'Сохранить оригинал Excel',
                                              str(Path.home() / default), 'Excel (*.xls *.xlsx)')
        if path:
            def save():
                content = self.storage.workbook_original(entry.key)
                with atomic_output(Path(path)) as output:
                    output.write_bytes(content)

            def saved(_, error):
                self.catalog_status.setText(self.error_message(error) if error else 'Оригинал сохранён.')

            self.database._start(save, saved)

    def hideEvent(self, event):
        self._catalog_request.set()
        self._selection_timer.stop()
        self._detail_request.set()
        self._sheet_request.set()
        super().hideEvent(event)
