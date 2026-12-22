"""Хранение пресетов и архивов в PostgreSQL без зависимости от Qt."""
from __future__ import annotations

import json
import math
import os
from contextlib import closing, contextmanager
from dataclasses import dataclass
from datetime import datetime
from hashlib import sha256
from io import StringIO
from pathlib import Path
from uuid import UUID, uuid4

import psycopg
from psycopg.conninfo import conninfo_to_dict
from psycopg.types.json import Jsonb

from operator_export import atomic_output
from component_presets import validate_component
from preset_files import check_json_strings, validate_preset
from spreadsheet_archive import read_workbooks

DEFAULT_DSN = 'host=127.0.0.1 port=5433 dbname=melnitsa user=melnitsa'
SHEET_JSON_LIMIT = 50 * 1024 * 1024

SCHEMA = """
CREATE TABLE IF NOT EXISTS melnitsa.presets (
    name text PRIMARY KEY,
    config jsonb NOT NULL CHECK (jsonb_typeof(config) = 'object'),
    created_at timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS melnitsa.simulation_segments (
    series_id uuid NOT NULL,
    segment_no integer NOT NULL CHECK (segment_no > 0),
    mill text NOT NULL,
    segment jsonb NOT NULL CHECK (jsonb_typeof(segment) = 'object'),
    created_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (series_id, segment_no)
);
CREATE TABLE IF NOT EXISTS melnitsa.production_journals (
    digest text PRIMARY KEY,
    mill text NOT NULL,
    source text NOT NULL,
    rows jsonb NOT NULL CHECK (jsonb_typeof(rows) = 'array'),
    created_at timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS melnitsa.workbooks (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    archive text NOT NULL,
    entry text NOT NULL,
    digest text NOT NULL,
    content bytea NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (archive, entry, digest)
);
CREATE TABLE IF NOT EXISTS melnitsa.workbook_sheets (
    workbook_id bigint NOT NULL REFERENCES melnitsa.workbooks(id) ON DELETE CASCADE,
    position integer NOT NULL,
    title text NOT NULL,
    visibility text NOT NULL,
    row_count integer NOT NULL CHECK (row_count >= 0),
    column_count integer NOT NULL CHECK (column_count >= 0),
    rows jsonb NOT NULL CHECK (jsonb_typeof(rows) = 'array'),
    PRIMARY KEY (workbook_id, position)
);
CREATE TABLE IF NOT EXISTS melnitsa.component_presets (
    kind text NOT NULL CHECK (kind IN ('clinker', 'media')),
    name text NOT NULL,
    data jsonb NOT NULL CHECK (jsonb_typeof(data) = 'object'),
    workbook_id bigint NOT NULL,
    sheet_position integer NOT NULL,
    ranges text[] NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (kind, name),
    FOREIGN KEY (workbook_id, sheet_position) REFERENCES melnitsa.workbook_sheets(workbook_id, position)
);
"""


@dataclass(frozen=True)
class CatalogEntry:
    kind: str
    key: str
    title: str
    source: str
    created_at: datetime
    count: int


class JournalConflict(ValueError):
    def __init__(self, segment, message):
        super().__init__(message)
        self.segment_id = segment.get('segment_id')


def _journal_values(value):
    if isinstance(value, dict):
        return {key: _journal_values(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_journal_values(item) for item in value]
    if isinstance(value, float) and not math.isfinite(value):
        return None
    return value


def _journal_segment(record):
    if not isinstance(record, dict) or not isinstance(record.get('mill'), str):
        raise ValueError('В записи журнала должно быть название мельницы.')
    if record.get('kind') == 'production':
        if not isinstance(record.get('source'), str) or not isinstance(record.get('rows'), list):
            raise ValueError('Некорректный производственный журнал в очереди.')
        return None
    if record.get('kind') != 'simulation':
        raise ValueError('Неизвестный тип записи в очереди журналов.')
    series_id = record.get('series_id')
    if not isinstance(series_id, UUID):
        if not isinstance(series_id, str):
            raise ValueError('Некорректный идентификатор серии.')
        UUID(series_id)
    segment = record.get('segment')
    if not isinstance(segment, dict) or type(segment.get('index')) is not int or segment['index'] < 1:
        raise ValueError('Некорректный отрезок в очереди журналов.')
    for key in ('segment_id', 'previous_segment_id'):
        identity = segment.get(key)
        if identity is not None and (not isinstance(identity, str) or str(UUID(identity)) != identity):
            raise ValueError('Некорректный идентификатор отрезка.')
    return segment


def _dump_sheet(rows):
    with StringIO() as output:
        for part in json.JSONEncoder(allow_nan=False).iterencode(rows):
            if output.tell() + len(part) > SHEET_JSON_LIMIT:
                raise ValueError('Данные одного листа превышают 50 МБ в JSON.')
            output.write(part)
        check_json_strings(rows)
        return output.getvalue()


class _TimedConnection(psycopg.Connection):
    def wait(self, gen, *args, **kwargs):
        # Серверный таймаут не прерывает ожидание ответа при потере сети.
        kwargs.setdefault('timeout', 20.)
        try:
            return super().wait(gen, *args, **kwargs)
        except psycopg.OperationalError:
            self.close()
            raise


class PostgresStorage:
    def __init__(self, dsn: str, pending_root: Path):
        self.dsn = dsn
        self.pending_root = Path(pending_root)
        self._initialized = False
        self.snapshot_pending = False

    @contextmanager
    def _connect(self, *, initialize=True):
        target = self._target()
        loopback = ('127.0.0.1', '::1', 'localhost')
        if (target['host'].lower() not in loopback
                or target['hostaddr'] and target['hostaddr'] not in loopback):
            raise ValueError('Приложение подключается только к локальной базе PostgreSQL. '
                             'Для второго компьютера используйте файл дампа.')
        # На локальном порту может оказаться другой сервер. Не передаём ему пароль открытым текстом.
        with _TimedConnection.connect(self.dsn, port=target['port'], connect_timeout=3,
                                      application_name='melnitsa', require_auth='!password') as conn:
            conn.execute("SET statement_timeout = '15s'")
            conn.execute("SET lock_timeout = '3s'")
            if initialize and not self._initialized:
                conn.execute("SELECT pg_advisory_xact_lock(hashtext('melnitsa.schema'))")
                if self.snapshot_pending and self._empty_schema(conn):
                    raise RuntimeError('Схема пуста. Откройте «Файл → Журналы PostgreSQL → '
                                       'Запустить PostgreSQL в Docker…» для выбора способа создания базы.')
                conn.execute(SCHEMA)
            conn.commit()
            if initialize:
                self._initialized = True
            try:
                yield conn
            except psycopg.errors.UndefinedTable:
                self._initialized = False
                raise

    @staticmethod
    def _empty_schema(conn):
        return conn.execute("""
            SELECT EXISTS (SELECT FROM pg_namespace WHERE nspname = 'melnitsa')
               AND NOT EXISTS (SELECT FROM pg_class WHERE relnamespace = to_regnamespace('melnitsa'))
        """).fetchone()[0]

    def schema_is_new(self, *, docker_only=False):
        """Проверить схему до первого CREATE TABLE и отправки очереди."""
        with self._connect(initialize=False) as conn:
            # В Compose внешний порт 5433 направлен на внутренний 5432.
            if docker_only and conn.execute("SELECT inet_server_port()").fetchone()[0] != 5432:
                return False
            return self._empty_schema(conn)

    def preset_names(self):
        with self._connect() as conn:
            return [name for name, in conn.execute('SELECT name FROM melnitsa.presets ORDER BY name')]

    def get_preset(self, name):
        with self._connect() as conn:
            row = conn.execute('SELECT config FROM melnitsa.presets WHERE name = %s', (name,)).fetchone()
        if row is None:
            raise ValueError('Пресет больше не доступен в базе.')
        return row[0]

    def save_preset(self, name, config):
        name = name.strip()
        if not name or '\0' in name:
            raise ValueError('Введите имя пресета.')
        validate_preset(config)
        with self._connect() as conn:
            cursor = conn.execute('''
                INSERT INTO melnitsa.presets (name, config) VALUES (%s, %s)
                ON CONFLICT (name) DO NOTHING
            ''', (name, Jsonb(config)))
            if cursor.rowcount == 0:
                raise ValueError('В базе уже есть пресет с этим именем. Укажите другое имя.')
        return name

    def component_names(self, kind):
        with self._connect() as conn:
            return [name for name, in conn.execute('''
                SELECT name FROM melnitsa.component_presets WHERE kind = %s ORDER BY name
            ''', (kind,))]

    def get_component(self, kind, name):
        with self._connect() as conn:
            row = conn.execute('''
                SELECT p.data, concat(w.entry, ' / ', s.title, ' · ', array_to_string(p.ranges, ', '))
                FROM melnitsa.component_presets p
                JOIN melnitsa.workbook_sheets s ON (s.workbook_id, s.position) = (p.workbook_id, p.sheet_position)
                JOIN melnitsa.workbooks w ON w.id = p.workbook_id
                WHERE p.kind = %s AND p.name = %s
            ''', (kind, name)).fetchone()
        if row is None:
            raise ValueError('Пресет больше не доступен в базе.')
        validate_component(kind, row[0])
        return row

    def save_component(self, kind, name, data, workbook_id, sheet_position, ranges):
        name = name.strip()
        if not name or '\0' in name:
            raise ValueError('Введите имя пресета.')
        check_json_strings((data, ranges))
        validate_component(kind, data)
        with self._connect() as conn:
            inserted = conn.execute('''
                INSERT INTO melnitsa.component_presets (kind, name, data, workbook_id, sheet_position, ranges)
                VALUES (%s, %s, %s, %s, %s, %s) ON CONFLICT (kind, name) DO NOTHING RETURNING name
            ''', (kind, name, Jsonb(data), workbook_id, sheet_position, ranges)).fetchone()
            if inserted is None:
                raise ValueError('Пресет этого вида с таким именем уже есть. Укажите другое имя.')
        return name

    def get_series(self, series_id):
        with self._connect() as conn:
            return [segment for segment, in conn.execute('''
                SELECT segment FROM melnitsa.simulation_segments
                WHERE series_id = %s ORDER BY segment_no
            ''', (series_id,))]

    def latest_series(self, mill: str | None = None):
        """Последняя записанная серия во всём журнале или для выбранной мельницы."""
        with self._connect() as conn:
            rows = conn.execute('''
                SELECT series_id, segment FROM melnitsa.simulation_segments
                WHERE series_id = (
                    SELECT series_id FROM melnitsa.simulation_segments
                    WHERE %(mill)s::text IS NULL OR mill = %(mill)s
                    ORDER BY coalesce(segment->>'recorded_at',
                        to_char(created_at AT TIME ZONE 'UTC', 'YYYY-MM-DD"T"HH24:MI:SS.US"Z"')) DESC,
                        created_at DESC, segment_no DESC
                    LIMIT 1
                ) ORDER BY segment_no
            ''', {'mill': mill}).fetchall()
        return (rows[0][0], [segment for _, segment in rows]) if rows else None

    def series_summary(self, series_id):
        with self._connect() as conn:
            return conn.execute('''
                SELECT segment_no, segment->>'cement', segment->>'duration', segment->>'timestamp'
                FROM melnitsa.simulation_segments WHERE series_id = %s ORDER BY segment_no
            ''', (series_id,)).fetchall()

    def get_production(self, digest):
        with self._connect() as conn:
            row = conn.execute('''
                SELECT rows FROM melnitsa.production_journals WHERE digest = %s
            ''', (digest,)).fetchone()
        if row is None:
            raise ValueError('Журнал больше не доступен в базе.')
        return row[0]

    def catalog(self):
        with self._connect() as conn:
            data = conn.execute('''
                SELECT 'workbook', w.id::text, w.entry, w.archive, w.created_at, count(s.position)
                FROM melnitsa.workbooks w
                LEFT JOIN melnitsa.workbook_sheets s ON s.workbook_id = w.id
                GROUP BY w.id
                UNION ALL
                SELECT 'simulation', series_id::text, min(mill), '', min(created_at), count(*)
                FROM melnitsa.simulation_segments GROUP BY series_id
                UNION ALL
                SELECT 'production', digest, mill, source, created_at, jsonb_array_length(rows)
                FROM melnitsa.production_journals
                UNION ALL
                SELECT 'preset', name, name, coalesce(config #>> '{mills,0,name}', ''), created_at, 1
                FROM melnitsa.presets
                UNION ALL
                SELECT p.kind, p.name, p.name,
                       concat(w.entry, ' / ', s.title, ' · ', array_to_string(p.ranges, ', ')), p.created_at,
                       CASE WHEN p.kind = 'media' THEN jsonb_array_length(p.data->'loads')
                            ELSE jsonb_array_length(p.data->'fractions')
                                 - CASE WHEN p.data->>'passing_063' IS NOT NULL THEN 2 ELSE 0 END END
                FROM melnitsa.component_presets p
                JOIN melnitsa.workbook_sheets s ON (s.workbook_id, s.position) = (p.workbook_id, p.sheet_position)
                JOIN melnitsa.workbooks w ON w.id = p.workbook_id
                ORDER BY 5 DESC, 1, 2
            ''')
            return [CatalogEntry(*entry) for entry in data]

    def load_workbook_sheets(self, workbook_id):
        with self._connect() as conn:
            return conn.execute('''
                SELECT position, title, visibility, row_count, column_count FROM melnitsa.workbook_sheets
                WHERE workbook_id = %s ORDER BY position
            ''', (workbook_id,)).fetchall()

    def load_sheet_rows(self, workbook_id, position):
        with self._connect() as conn:
            row = conn.execute('''
                SELECT rows FROM melnitsa.workbook_sheets WHERE workbook_id = %s AND position = %s
            ''', (workbook_id, position)).fetchone()
        if row is None:
            raise ValueError('Лист больше не доступен в базе.')
        return row[0]

    def workbook_original(self, workbook_id):
        with self._connect() as conn:
            row = conn.execute('SELECT content FROM melnitsa.workbooks WHERE id = %s', (workbook_id,)).fetchone()
        if row is None:
            raise ValueError('Книга больше не доступна в базе.')
        return row[0]

    def import_workbooks(self, paths, cancelled):
        imported = skipped = sheets = 0
        with self._connect() as conn:
            for book in read_workbooks(paths, cancelled):
                check_json_strings((book.archive, book.entry))
                receipt = conn.execute('''
                    INSERT INTO melnitsa.workbooks (archive, entry, digest, content)
                    VALUES (%s, %s, %s, %s) ON CONFLICT (archive, entry, digest) DO NOTHING
                    RETURNING id
                ''', (book.archive, book.entry, sha256(book.content).hexdigest(), book.content)).fetchone()
                if receipt is None:
                    skipped += 1
                    continue
                with closing(book.read_sheets(cancelled)) as source_sheets:
                    for position, sheet in enumerate(source_sheets):
                        if cancelled():
                            raise InterruptedError('Импорт книг остановлен.')
                        check_json_strings(sheet.title)
                        conn.execute('''
                            INSERT INTO melnitsa.workbook_sheets
                                (workbook_id, position, title, visibility, row_count, column_count, rows)
                            VALUES (%s, %s, %s, %s, %s, %s, %s)
                        ''', (receipt[0], position, sheet.title, sheet.visibility, len(sheet.rows), sheet.columns,
                              Jsonb(sheet.rows, dumps=_dump_sheet)))
                        sheets += 1
                imported += 1
            if cancelled():
                raise InterruptedError('Импорт книг остановлен.')
        return imported, sheets, skipped

    def _target(self):
        params = conninfo_to_dict(self.dsn)
        if params.get('service') or os.getenv('PGSERVICE'):
            raise ValueError('Для PostgreSQL укажите адрес локальной базы напрямую, без service/PGSERVICE.')
        if not all(params.get(key) for key in ('host', 'dbname', 'user')):
            raise ValueError('Для подключения нужны адрес базы, имя базы и пользователь.')
        return {key: params[key] for key in ('host', 'dbname', 'user')} | {
            'port': params.get('port') or '5432',
            'hostaddr': params.get('hostaddr') or os.getenv('PGHOSTADDR'),
        }

    def _outbox(self):
        # Пароль может смениться, а очередь должна остаться у той же базы.
        key = sha256(json.dumps(self._target(), sort_keys=True).encode()).hexdigest()
        return self.pending_root / key

    def pending_journal_count(self):
        return sum(1 for _ in self._outbox().glob('*.json'))

    def stage_journal(self, record):
        data = _journal_values(record)
        check_json_strings(data)
        folder = self._outbox()
        folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        segment = _journal_segment(data)
        if segment is not None:
            prefix = f"series-{UUID(str(data['series_id']))}-{segment['index']:09d}"
            receipt = segment.get('segment_id') or uuid4()
        else:
            prefix = 'production'
            receipt = uuid4()
        path = folder / f'{prefix}-{UUID(str(receipt))}.json'
        with atomic_output(path) as output:
            output.write_text(json.dumps(data, ensure_ascii=False, allow_nan=False), encoding='utf-8')
            if os.name != 'nt':
                output.chmod(0o600)

    def save_journal(self, record):
        data = _journal_values(record)
        check_json_strings(data)
        with self._connect() as conn:
            self._insert_journal(conn, data)

    def conflicted_segment_ids(self):
        return {path.stem[-36:] for path in (self._outbox() / 'conflicts').glob('series-*.json')}

    @staticmethod
    def _insert_journal(conn, record, *, rejected=()):
        segment = _journal_segment(record)
        if segment is not None:
            if segment.get('previous_segment_id') in rejected:
                raise JournalConflict(segment, 'Предыдущий отрезок сохранён как конфликтующая запись.')
            series_id, index = record['series_id'], segment['index']
            if index > 1:
                previous = conn.execute('''
                    SELECT segment->>'segment_id' FROM melnitsa.simulation_segments
                    WHERE series_id = %s AND segment_no = %s
                ''', (series_id, index - 1)).fetchone()
                if previous is None:
                    raise ValueError('Предыдущий отрезок серии ещё ожидает отправки.')
                if previous[0] != segment.get('previous_segment_id'):
                    raise JournalConflict(segment, 'В базе другая версия предыдущего отрезка серии.')
            inserted = conn.execute('''
                INSERT INTO melnitsa.simulation_segments (series_id, segment_no, mill, segment)
                VALUES (%s, %s, %s, %s) ON CONFLICT (series_id, segment_no) DO NOTHING
                RETURNING 1
            ''', (series_id, index, record['mill'], Jsonb(segment))).fetchone()
            if inserted is None:
                identical = conn.execute('''
                    SELECT segment = %s FROM melnitsa.simulation_segments WHERE series_id = %s AND segment_no = %s
                ''', (Jsonb(segment), series_id, index)).fetchone()
                if not identical or not identical[0]:
                    raise JournalConflict(segment, 'Этот номер уже занят другим отрезком серии.')
        else:
            digest = sha256(json.dumps(record, sort_keys=True).encode()).hexdigest()
            conn.execute('''
                INSERT INTO melnitsa.production_journals (digest, mill, source, rows)
                VALUES (%s, %s, %s, %s) ON CONFLICT (digest) DO NOTHING
            ''', (digest, record['mill'], record['source'], Jsonb(record['rows'])))

    def flush_journals(self, cancelled):
        folder = self._outbox()
        paths = sorted(folder.glob('*.json'))
        if not paths or cancelled():
            return 0, []
        sent = 0
        errors = []
        conflicts = folder / 'conflicts'
        rejected = self.conflicted_segment_ids()
        with self._connect() as conn:
            for path in paths:
                if cancelled():
                    break
                try:
                    record = json.loads(path.read_text(encoding='utf-8'))
                    with conn.transaction():
                        self._insert_journal(conn, record, rejected=rejected)
                    path.unlink(missing_ok=True)
                    sent += 1
                except FileNotFoundError:
                    continue  # Другое окно уже отправило эту запись.
                except JournalConflict as exc:
                    errors.append((path.name, exc))
                    rejected.add(path.stem[-36:])
                    try:
                        conflicts.mkdir(mode=0o700, exist_ok=True)
                        path.replace(conflicts / path.name)
                    except FileNotFoundError:
                        pass
                    except OSError as move_error:
                        errors.append((path.name, move_error))
                except (KeyError, TypeError, ValueError, OSError, psycopg.DataError, psycopg.IntegrityError) as exc:
                    errors.append((path.name, exc))
        return sent, errors
