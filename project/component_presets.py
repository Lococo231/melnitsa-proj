"""Подготовка измеренных грансоставов и загрузок из диапазонов Excel."""
from __future__ import annotations

import math
import re

from openpyxl.utils.cell import range_boundaries

from model import CLASSES, SIEVES
from ui_data import TABLE_NUMERIC_DECIMALS, TABLE_NUMERIC_MAX, numeric


TITLES = {'clinker': 'Пресеты клинкера', 'media': 'Пресеты мелющих тел'}
FINE_CLASSES = CLASSES[-3:]
_PASSING = {'проход', 'поддон', 'дно'}
_MAX_NUMERIC_TEXT = 128
_PAIR = re.compile(r'\s*(?:[Ø⌀Ф]\s*)?(\d+(?:[.,]\d+)?)\s*(?:мм)?\s*[-–—]\s*'
                   r'(\d+(?:[.,]\d+)?)\s*(тн?\.?|кг)?\s*', re.I)


def _value(cell):
    if isinstance(cell, dict):
        return cell.get('value') if cell.get('type') == 'formula' else None
    return cell


def excel_range_bounds(address):
    if len(address) > 64:
        raise ValueError('Укажите диапазон Excel в виде B25:C32.')
    try:
        return range_boundaries(address.strip().upper())
    except ValueError as exc:
        raise ValueError(f'Некорректный диапазон «{address}». Пример B25:C32.') from exc


def _range(rows, address):
    first_col, first_row, last_col, last_row = excel_range_bounds(address)
    if not all((first_col, first_row, last_col, last_row)) or not (
            1 <= first_row <= last_row <= len(rows) and 1 <= first_col <= last_col):
        raise ValueError(f'Диапазон «{address}» выходит за пределы листа.')
    if (last_row - first_row + 1) * (last_col - first_col + 1) > 1024:
        raise ValueError('Выберите только ячейки с данными пресета.')
    source = rows[first_row - 1:last_row]
    if last_col > max(map(len, source), default=0):
        raise ValueError(f'Диапазон «{address}» выходит за пределы листа.')
    cells = [[_value(row[col]) if col < len(row) else None for col in range(first_col - 1, last_col)]
             for row in source]
    return (first_col, first_row, last_col, last_row), cells


def _number(value, label, unit_pattern=''):
    if value is None or isinstance(value, bool):
        raise ValueError(f'В исходных ячейках отсутствует числовое значение «{label}».')
    if isinstance(value, str):
        if len(value) > _MAX_NUMERIC_TEXT:
            raise ValueError(f'В ячейке «{label}» ожидается число с единицей измерения.')
        if unit_pattern:
            value = re.sub(unit_pattern, '', value.strip(), flags=re.I)
    return numeric(value, label)


def _valid_shares(values):
    if any(value < 0 or value > 100 for value in values) or not 99 <= math.fsum(values) <= 101:
        raise ValueError('Доли должны быть в пределах 0–100 %, сумма около 100 %.')


def _stored_number(value, label):
    if type(value) not in (int, float):
        raise ValueError(f'В пресете ожидается число «{label}».')
    return numeric(value, label)


def validate_component(kind, payload):
    if not isinstance(payload, dict):
        raise ValueError('Некорректные данные пресета.')
    if kind == 'clinker':
        fractions = payload.get('fractions')
        if not isinstance(fractions, list) or len(fractions) != len(CLASSES):
            raise ValueError('Для грансостава нужны 10 фракций.')
        passing = payload.get('passing_063')
        if passing is None:
            _valid_shares([_stored_number(value, label) for label, value in zip(CLASSES, fractions)])
        else:
            if fractions[-3:] != [None] * 3:
                raise ValueError('Суммарный проход должен храниться отдельно от его трёх фракций.')
            _valid_shares([_stored_number(value, label) for label, value in zip(CLASSES[:-3], fractions[:-3])]
                          + [_stored_number(passing, 'Проход через 0,63 мм')])
    elif kind == 'media':
        loads = payload.get('loads')
        if not isinstance(loads, list) or not loads:
            raise ValueError('Укажите хотя бы одну фракцию мелющих тел.')
        totals = {}
        for item in loads:
            if not isinstance(item, dict):
                raise ValueError('Некорректная запись загрузки.')
            chamber = item.get('chamber')
            size = _stored_number(item.get('diameter_mm'), 'Диаметр, мм')
            mass = _stored_number(item.get('initial_t'), 'Масса, т')
            if type(chamber) is not int or chamber not in (1, 2):
                raise ValueError('Проверьте камеру, диаметр и массу мелющих тел.')
            minimum = 10. ** -TABLE_NUMERIC_DECIMALS
            if not minimum <= size <= TABLE_NUMERIC_MAX or not 0 <= mass <= TABLE_NUMERIC_MAX:
                raise ValueError('Диаметр или масса выходят за пределы редактора загрузки.')
            totals[chamber] = totals.get(chamber, 0.) + mass
        if any(not math.isfinite(mass) or mass <= 0 for mass in totals.values()):
            raise ValueError('Для каждой выбранной камеры нужна конечная положительная масса загрузки.')
    else:
        raise ValueError('Неизвестный вид пресета.')


def clinker_from_sheet(rows, address, layout, *, proportions=False):
    _, block = _range(rows, address)
    factor = 100. if proportions else 1.
    unit = '' if proportions else r'\s*%$'
    if layout == 'ordered':
        if len(block) != 1 and len(block[0]) != 1:
            raise ValueError('Для долей по порядку выберите одну строку или один столбец.')
        fractions = [_number(cell, 'Доля фракции', unit) * factor for row in block for cell in row]
        result = {'fractions': fractions}
    else:
        if len(block[0]) != 2:
            raise ValueError('Выберите два столбца. Слева сито, справа остаток.')
        if layout not in ('fractional', 'cumulative'):
            raise ValueError('Выберите способ записи остатков.')
        declared_pass = None
        if isinstance(block[-1][0], str) and block[-1][0].strip().lower() in _PASSING:
            declared_pass = _number(block.pop()[1], 'Проход', unit) * factor
        sieves = [_number(row[0], 'Сито, мм', r'\s*мм$') for row in block]
        if sieves not in (SIEVES, SIEVES[:-2]):
            raise ValueError('Нужны сита от 40 мм до 0,63 или 0,045 мм в убывающем порядке.')
        fractions = [_number(row[1], 'Остаток', unit) * factor for row in block]
        if layout == 'cumulative':
            cumulative = [0.] + fractions
            fractions = [right - left for left, right in zip(cumulative, cumulative[1:])]
            passing = 100. - cumulative[-1] if declared_pass is None else declared_pass
        else:
            if declared_pass is None:
                raise ValueError('Включите строку «проход» с измеренной долей под последним ситом.')
            passing = declared_pass
        if len(sieves) == len(SIEVES):
            result = {'fractions': fractions + [passing]}
        else:
            result = {'fractions': fractions + [None] * 3, 'passing_063': passing}
    validate_component('clinker', result)
    return result


def media_from_sheet(rows, ranges, layout, *, kilograms=False):
    factor = 0.001 if kilograms else 1.
    mass_unit = r'\s*кг$' if kilograms else r'\s*тн?\.?$'
    loads = []
    regions = []
    for chamber, address in sorted(ranges.items()):
        region, block = _range(rows, address)
        left, top, right, bottom = region
        if any(left <= last_col and first_col <= right and top <= last_row and first_row <= bottom
               for first_col, first_row, last_col, last_row in regions):
            raise ValueError('Диапазоны камер пересекаются. Укажите отдельные ячейки для каждой камеры.')
        regions.append(region)
        if layout == 'columns':
            if len(block[0]) < 2:
                raise ValueError('Выберите диапазон от столбца диаметров до столбца масс.')
            pairs = [(row[0], row[-1]) for row in block]
        elif layout == 'rows':
            if len(block) != 2:
                raise ValueError('Выберите две строки. Верхняя содержит диаметры, нижняя массы.')
            pairs = list(zip(*block))
        elif layout == 'text':
            if len(block[0]) != 1:
                raise ValueError('Выберите один столбец с парами «диаметр – масса».')
            pairs = []
            for (cell,) in block:
                match = _PAIR.fullmatch(cell) if isinstance(cell, str) and len(cell) <= _MAX_NUMERIC_TEXT else None
                if match is None or (match[3] and (match[3].lower() == 'кг') != kilograms):
                    raise ValueError('В каждой выбранной ячейке ожидается пара «диаметр – масса» в указанных единицах.')
                pairs.append(match.groups()[:2])
        else:
            raise ValueError('Выберите способ записи загрузки.')
        for size, mass in pairs:
            loads.append({'chamber': chamber, 'diameter_mm': _number(size, 'Диаметр', r'^[Ø⌀Ф]\s*|\s*мм$'),
                          'initial_t': _number(mass, 'Масса', mass_unit) * factor})
    result = {'loads': loads}
    validate_component('media', result)
    return result
