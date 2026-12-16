"""Общий формат JSON для файлов пресетов и записей в базе."""
from __future__ import annotations

import json
import math
from copy import deepcopy
from pathlib import Path

from operation_timeline import _validate_events
from operator_export import atomic_output
from production_planning import profile_name
from ui_data import (FIELDS, MEDIA_FIELDS, RELOAD_FIELDS, THROUGHPUT_FIELDS,
                     is_valid_input, row_from_cells, simulation_period)

MAX_JSON_IMPORT_BYTES = 1024 * 1024


def read_json_document(path: Path):
    with path.open('rb') as source:
        data = source.read(MAX_JSON_IMPORT_BYTES + 1)
    if len(data) > MAX_JSON_IMPORT_BYTES:
        raise ValueError('JSON-файл превышает ограничение 1 МБ.')
    return json.loads(data.decode('utf-8-sig'))


def check_json_strings(value):
    if isinstance(value, str):
        if '\0' in value:
            raise ValueError('Текст JSON содержит нулевой символ.')
    elif isinstance(value, dict):
        for key, item in value.items():
            check_json_strings(key)
            check_json_strings(item)
    elif isinstance(value, (list, tuple)):
        for item in value:
            check_json_strings(item)


def validate_preset(config):
    if not isinstance(config, dict) or any(not isinstance(key, str) or key.startswith('_') for key in config):
        raise ValueError('Файл должен содержать параметры мельницы без служебных полей.')
    try:
        check_json_strings(config)
        text = json.dumps(config, ensure_ascii=False, indent=2, allow_nan=False)
        text.encode('utf-8')
        days, hours = simulation_period(config)
        normalized = deepcopy(config)
        normalized['horizon_h'] = days * hours
        is_valid_input(normalized)
        for kind, fields in (('media', MEDIA_FIELDS), ('manual_reloads', RELOAD_FIELDS),
                             ('throughput_schedule', THROUGHPUT_FIELDS)):
            rows = normalized.get(kind, [])
            if not isinstance(rows, list):
                raise ValueError('Таблица пресета должна быть списком строк.')
            normalized[kind] = [row_from_cells(kind, {key: row.get(key, 1. if key == 'aspect' else '')
                                                      for key, _ in fields}, row) for row in rows]
        _validate_events(normalized, math.inf, enforce_count_limits=False)
        profile_name(config)
        if not 99 <= sum(config['feed_fraction']) <= 101:
            raise ValueError('Сумма долей грансостава должна быть около 100%.')
        for fields in FIELDS.values():
            for key, label, kind in fields:
                if kind == 'float' and not math.isfinite(float(config.get(key, 0.))):
                    raise ValueError(f'Параметр «{label}» должен быть конечным числом.')
        target = config.get('target_product_tph')
        if target is not None and not math.isfinite(float(target)):
            raise ValueError('Минимальный выпуск должен быть конечным числом.')
    except (AttributeError, KeyError, TypeError, OverflowError) as exc:
        raise ValueError('Некорректная структура параметров пресета.') from exc
    return text


def read_preset(path: Path):
    config = read_json_document(path)
    validate_preset(config)
    return config


def write_preset(path: Path, config):
    text = validate_preset(config)
    with atomic_output(path) as output:
        output.write_text(text, encoding='utf-8')
