"""Selectable, GUI-independent export for the desktop mill operator workflow.

A single exporter is used for JSON and XLSX. XLSX uses XlsxWriter (already
required by the project), so a frozen executable does not need openpyxl.
"""
from __future__ import annotations

import json
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory

CELL_TEXT_LIMIT = 32767


@contextmanager
def atomic_output(path: Path):
    """Публикует готовый файл, сохраняя предыдущий при ошибке записи."""
    with TemporaryDirectory(dir=path.parent) as folder:
        output = Path(folder) / path.name
        yield output
        output.replace(path)


def _as_text(value):
    if value is None:
        return ''
    if isinstance(value, (dict, list, tuple)):
        return json.dumps(value, ensure_ascii=False, default=str)
    return str(value)


def _config_rows(config):
    for name, value in config.items():
        text = _as_text(value)
        if len(text) <= CELL_TEXT_LIMIT:
            yield {'Параметр': name, 'Значение': text}
        else:
            for index, start in enumerate(range(0, len(text), CELL_TEXT_LIMIT), 1):
                yield {'Параметр': f'{name} (часть {index})',
                       'Значение': text[start:start + CELL_TEXT_LIMIT]}


def save_selected_export(payload: dict, path: str | Path) -> None:
    """Save selected sections, not unrelated app data, to a path ending in .json/.xlsx.

    User-entered strings are treated as text in Excel, never as formulas.
    Nested inputs (e.g. original chamber media rows) are retained as JSON in
    the snapshot sheet; the JSON export preserves their complete structure.
    """
    path = Path(path)
    suffix = path.suffix.lower()
    if suffix not in ('.json', '.xlsx'):
        raise ValueError('Поддерживается экспорт только в .xlsx и .json')
    with atomic_output(path) as output:
        if suffix == '.json':
            output.write_text(json.dumps(payload, ensure_ascii=False, indent=2, default=str),
                              encoding='utf-8')
        else:
            _write_xlsx(payload, output)


def _write_xlsx(payload, path):
    import xlsxwriter

    wb = xlsxwriter.Workbook(str(path), {'strings_to_formulas': False,
                                        'strings_to_urls': False})
    heading = wb.add_format({'bold': True, 'bg_color': '#DDE8EE',
                             'border': 1, 'valign': 'top'})
    cell = wb.add_format({'text_wrap': True, 'valign': 'top'})

    def put(ws, row, col, value, fmt=None):
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            ws.write_number(row, col, value, fmt)
        else:
            # Never interpret strings beginning with =, +, @ as formulae.
            text = _as_text(value)
            if len(text) > CELL_TEXT_LIMIT:
                raise ValueError('Значение превышает предел ячейки Excel. Для полной выгрузки выберите JSON.')
            ws.write_string(row, col, text, fmt)

    def sheet_for(name):
        ws = wb.add_worksheet(name[:31])
        ws.freeze_panes(1, 0)
        ws.set_column(0, 0, 28)
        ws.set_column(1, 20, 34)
        return ws

    def write_rows(title, rows):
        ws = sheet_for(title)
        if not rows:
            put(ws, 0, 0, 'Состояние', heading)
            put(ws, 1, 0, 'Нет данных')
            return
        headers = list(dict.fromkeys(k for row in rows for k in row.keys()))
        for column, header in enumerate(headers):
            put(ws, 0, column, header, heading)
        for r, values in enumerate(rows, 1):
            for c, name in enumerate(headers):
                put(ws, r, c, values.get(name, ''), cell)

    try:
        ws = sheet_for('Сводка')
        put(ws, 0, 0, 'Дата экспорта', heading)
        put(ws, 0, 1, payload.get('created_at', ''))
        put(ws, 1, 0, 'Разделы', heading)
        put(ws, 1, 1, ', '.join(payload.get('selected', [])))
        if 'journal_title' in payload:
            put(ws, 2, 0, 'Архивная серия', heading)
            put(ws, 2, 1, payload['journal_title'])
        if 'segments' in payload:
            write_rows('Журнал симуляций', payload['segments'])
        for key, title in (
            ('sim_status', 'Результат режима'),
            ('recommendations', 'Рекомендации'),
            ('sample_table', 'Таблица проб'),
            ('granulometry', 'Грансостав по метражам'),
            ('start_table', 'Начальная загрузка'),
            ('journal_initial', 'Исходное состояние'),
        ):
            if key in payload:
                write_rows(title, payload[key])
        if 'journal_tables' in payload:
            for key, rows in payload['journal_tables'].items():
                write_rows(f'Журнал {key}', rows)
        if 'current_config' in payload:
            write_rows('Текущая конфигурация', list(_config_rows(payload['current_config'])))
        if 'segment_details' in payload:
            for segment in payload['segment_details']:
                write_rows(f'Симуляция {segment["index"]}', list(_config_rows(segment.get('snapshot', {}))))
    finally:
        wb.close()
