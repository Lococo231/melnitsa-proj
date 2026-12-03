"""Чтение архивных книг без Excel, вычисления формул и изменения оригиналов."""
from __future__ import annotations

from contextlib import closing
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from io import BytesIO
from pathlib import Path
from zipfile import ZipFile

import xlrd
from openpyxl import load_workbook


WORKBOOK_SUFFIXES = {'.xls', '.xlsx'}
ARCHIVE_LIMIT = 50 * 1024 * 1024
SHEET_CELL_LIMIT = 2_000_000


@dataclass(frozen=True)
class ArchivedSheet:
    title: str
    visibility: str
    rows: list[list]
    columns: int


@dataclass(frozen=True)
class ArchivedWorkbook:
    archive: str
    entry: str
    content: bytes

    def read_sheets(self, cancelled):
        try:
            parser = _xls_sheets if Path(self.entry).suffix.lower() == '.xls' else _xlsx_sheets
            yield from parser(self.content, cancelled)
        except InterruptedError:
            raise
        except Exception as exc:
            raise ValueError(f'Не удалось прочитать книгу «{self.entry}»: {exc}') from exc


def _check_archive(archive):
    if sum(member.file_size for member in archive.infolist()) > ARCHIVE_LIMIT:
        raise ValueError('Распакованный архив превышает 50 МБ.')


def _check_sheet(height, width):
    if height > 1_048_576 or width > 16_384 or height * max(1, width) > SHEET_CELL_LIMIT:
        raise ValueError('Лист превышает предел в 2 000 000 ячеек.')


def _cell(value, kind=None):
    if isinstance(value, (date, datetime, time)):
        return {'type': type(value).__name__, 'value': value.isoformat()}
    if isinstance(value, timedelta):
        return {'type': 'duration', 'value': value.total_seconds()}
    if kind == 'e':
        return {'type': 'error', 'value': value}
    return value


def _legacy_cell(cell, datemode):
    if cell.ctype in (xlrd.XL_CELL_EMPTY, xlrd.XL_CELL_BLANK):
        return None
    if cell.ctype == xlrd.XL_CELL_BOOLEAN:
        return bool(cell.value)
    if cell.ctype == xlrd.XL_CELL_DATE:
        stamp = xlrd.xldate_as_datetime(cell.value, datemode)
        if 0 <= cell.value < 1:
            stamp = stamp.time()
        return _cell(stamp)
    if cell.ctype == xlrd.XL_CELL_ERROR:
        return _cell(xlrd.error_text_from_code.get(cell.value, str(cell.value)), 'e')
    return cell.value


def _xls_sheets(content, cancelled):
    book = xlrd.open_workbook(file_contents=content, on_demand=True, ragged_rows=True)
    try:
        for index in range(book.nsheets):
            _check_cancelled(cancelled)
            sheet = book.sheet_by_index(index)
            _check_sheet(sheet.nrows, sheet.ncols)
            rows = []
            for index_row in range(sheet.nrows):
                _check_cancelled(cancelled)
                row = [_legacy_cell(cell, book.datemode) for cell in sheet.row(index_row)]
                rows.append(row + [None] * (sheet.ncols - len(row)))
            states = ('visible', 'hidden', 'veryHidden')
            yield ArchivedSheet(sheet.name, states[sheet.visibility], rows, sheet.ncols)
            book.unload_sheet(index)
    finally:
        book.release_resources()


def _xlsx_sheets(content, cancelled):
    with ZipFile(BytesIO(content)) as archive:
        _check_archive(archive)
    with closing(load_workbook(BytesIO(content), read_only=True, keep_links=False)) as formulas, \
            closing(load_workbook(BytesIO(content), read_only=True, data_only=True, keep_links=False)) as values:
        for sheet in formulas.worksheets:
            _check_cancelled(cancelled)
            declared_rows, declared_columns = sheet.max_row or 0, sheet.max_column or 0
            _check_sheet(declared_rows, declared_columns)
            cached = values[sheet.title]
            sheet.reset_dimensions()
            cached.reset_dimensions()
            rows = []
            columns = declared_columns
            for formula_row, value_row in zip(sheet.iter_rows(), cached.iter_rows(), strict=True):
                _check_cancelled(cancelled)
                columns = max(columns, len(formula_row))
                _check_sheet(len(rows) + 1, columns)
                row = []
                for formula, value in zip(formula_row, value_row, strict=True):
                    stored = _cell(value.value, value.data_type)
                    if formula.data_type == 'f':
                        text = formula.value if isinstance(formula.value, str) else getattr(formula.value, 'text', None)
                        if text is not None:
                            stored = {'type': 'formula', 'formula': text, 'value': stored}
                    row.append(stored)
                rows.append(row)
            if rows:
                _check_sheet(max(declared_rows, len(rows)), columns)
                for row in rows:
                    row.extend([None] * (columns - len(row)))
                rows.extend([[None] * columns for _ in range(declared_rows - len(rows))])
            else:
                columns = 0
            yield ArchivedSheet(sheet.title, sheet.sheet_state, rows, columns)


def _check_cancelled(cancelled):
    if cancelled():
        raise InterruptedError('Импорт книг остановлен.')


def read_workbooks(paths, cancelled):
    for path in map(Path, paths):
        _check_cancelled(cancelled)
        if path.stat().st_size > ARCHIVE_LIMIT:
            raise ValueError(f'Файл «{path.name}» превышает 50 МБ.')
        if path.suffix.casefold() in WORKBOOK_SUFFIXES:
            yield ArchivedWorkbook('', path.name, path.read_bytes())
        elif path.suffix.casefold() == '.zip':
            with ZipFile(path, metadata_encoding='cp866') as archive:
                _check_archive(archive)
                entries = [item for item in archive.infolist() if not item.is_dir()
                           and Path(item.filename).suffix.casefold() in WORKBOOK_SUFFIXES]
                if not entries:
                    raise ValueError(f'В архиве «{path.name}» нет книг XLS или XLSX.')
                for item in entries:
                    _check_cancelled(cancelled)
                    yield ArchivedWorkbook(path.name, item.filename, archive.read(item))
        else:
            raise ValueError(f'Выберите ZIP, XLS или XLSX вместо «{path.name}».')
