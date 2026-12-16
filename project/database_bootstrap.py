"""Первый запуск локального PostgreSQL из проверенного снимка комплекта."""
import os
from contextlib import ExitStack
from hashlib import sha256
from pathlib import Path
import secrets
import signal
import socket
import subprocess
import tempfile
import time

import psycopg
from psycopg.conninfo import conninfo_to_dict, make_conninfo


# pg_restore может выполнять SQL. Автоматически доверяем только этому снимку.
SNAPSHOT = 'melnitsa-20261216'
DIGEST = 'e7f3b95289b82bb79713494b8a86255dc6c19cfd47e7cd24b58c07f5d2fb8cad'


def _run(args, stop, *, password=None, data=None, timeout=30):
    env = os.environ.copy()
    if stop.is_set():
        raise RuntimeError('Подготовка базы отменена.')
    if '--host' in args:
        env.pop('DOCKER_CONTEXT', None)
        env.pop('DOCKER_HOST', None)
    if password:
        env['MELNITSA_POSTGRES_PASSWORD'] = password
    with ExitStack() as stack:
        source = subprocess.DEVNULL
        if data:
            source = stack.enter_context(tempfile.TemporaryFile())
            source.write(data)
            source.seek(0)
        output = stack.enter_context(tempfile.TemporaryFile())
        try:
            process = stack.enter_context(subprocess.Popen(
                args, env=env, stdin=source, stdout=output, stderr=subprocess.DEVNULL,
                start_new_session=os.name != 'nt',
                creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0)))
        except FileNotFoundError:
            raise RuntimeError(f'Не найдена команда {args[0]}. Установите её и нажмите «Повторить».') from None
        deadline = time.monotonic() + timeout
        while not stop.is_set() and time.monotonic() < deadline:
            if process.poll() is not None:
                output.seek(0)
                return process.returncode, output.read()
            stop.wait(0.1)
        # Docker запускает Compose отдельным процессом.
        if process.poll() is None:
            if os.name == 'nt':
                try:
                    subprocess.run(['taskkill.exe', '/PID', str(process.pid), '/T', '/F'],
                                   capture_output=True, timeout=3, creationflags=subprocess.CREATE_NO_WINDOW)
                except (OSError, subprocess.TimeoutExpired):
                    pass
                process.kill()
            else:
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
        raise RuntimeError(f'Превышено время ожидания {args[0]}.')


def _read_dump(folder, data_folder, stop):
    plain = folder / f'{SNAPSHOT}.dump'
    if plain.is_file():
        data = plain.read_bytes()
    else:
        filename = f'{SNAPSHOT}.agekey'
        key = next((p / filename for p in (Path.home(), data_folder, data_folder / 'release-backups')
                    if (p / filename).is_file()), None)
        if key is None:
            raise RuntimeError(f'Скопируйте ключ {filename} в домашнюю папку и нажмите «Повторить».')
        code, data = _run(['age', '-d', '-i', str(key), str(folder / f'{SNAPSHOT}.dump.age')], stop)
        if code:
            raise RuntimeError('Не удалось расшифровать снимок. Проверьте ключ и файл .dump.age.')
    if sha256(data).hexdigest() != DIGEST:
        raise RuntimeError('Контрольная сумма снимка не совпала. Восстановите папку database из Git.')
    return data


def prepare_database(storage, root, folder, data_folder, stop):
    """Выполняется первой задачей последовательной очереди БД, до чтения журнала."""
    port = int(conninfo_to_dict(storage.dsn)['port'])
    with socket.socket() as sock:
        sock.settimeout(4)
        try:
            sock.connect(('127.0.0.1', port))
        except ConnectionRefusedError:
            running = False
        else:
            running = True
    if running and not storage.schema_is_new(docker_only=True):
        return ''

    code, endpoint = _run(['docker', 'context', 'inspect', '--format', '{{.Endpoints.docker.Host}}'], stop)
    if code or not endpoint.startswith((b'unix:///', b'npipe:////./pipe/')):
        raise RuntimeError('Для запуска базы требуется локальный Docker.')
    docker = ['docker', '--host', endpoint.decode().strip()]
    compose = [*docker, 'compose', '--project-name', 'melnitsa', '-f', str(root / 'compose.yaml')]
    password = conninfo_to_dict(storage.dsn).get('password')
    dump = None
    if running:
        code, services = _run([*compose, 'ps', '--services', '--status', 'running'], stop,
                              password=password or 'unused')
        if not code and b'postgres' not in services.splitlines():
            return 'Подключение вне проекта Docker. Автозагрузка снимка пропущена.'
    if not running:
        code, volumes = _run([*docker, 'volume', 'ls', '-q'], stop)
        if code:
            raise RuntimeError('Запустите Docker и нажмите «Повторить».')
        if b'melnitsa_postgres_data' not in volumes.splitlines():
            dump = _read_dump(folder, data_folder, stop)
            if not password:
                data_folder.mkdir(parents=True, exist_ok=True)
                path = data_folder / 'postgres-password'
                password = secrets.token_urlsafe(32)
                with open(path, 'x', encoding='utf-8', opener=lambda p, flags: os.open(p, flags, 0o600)) as f:
                    f.write(password)
                storage.dsn = make_conninfo(storage.dsn, password=password)
        if not password:
            raise RuntimeError('Том PostgreSQL уже есть. Укажите его пароль через «Запустить PostgreSQL в Docker…».')
        code, _ = _run([*compose, 'up', '-d', '--no-recreate', 'postgres'], stop,
                       password=password, timeout=180)
        if code:
            raise RuntimeError('Не удалось запустить PostgreSQL. Проверьте Docker Compose и порт 5433.')
        deadline = time.monotonic() + 30
        while True:
            if stop.is_set():
                return ''
            try:
                if not storage.schema_is_new():
                    return 'PostgreSQL запущен. Используется существующая база.'
                break
            except psycopg.OperationalError as error:
                if error.sqlstate == '28P01' or time.monotonic() >= deadline:
                    raise
                stop.wait(1)

    code, address = _run([*compose, 'port', 'postgres', '5432'], stop, password=password)
    if code or address.strip() != f'127.0.0.1:{port}'.encode():
        if running and not code and address.strip():
            return 'Подключение вне проекта Docker. Автозагрузка снимка пропущена.'
        raise RuntimeError('Не удалось подтвердить, что порт PostgreSQL принадлежит контейнеру мельницы.')
    if dump is None:
        dump = _read_dump(folder, data_folder, stop)
    code, _ = _run([*compose, 'exec', '-T', '-u', 'postgres', 'postgres', 'pg_restore',
                    '-U', 'melnitsa', '-d', 'melnitsa', '--schema=melnitsa', '--strict-names',
                    '--no-owner', '--no-acl', '--exit-on-error', '--single-transaction'],
                   stop, password=password, data=dump, timeout=90)
    if code or storage.schema_is_new():
        raise RuntimeError('Не удалось загрузить снимок PostgreSQL. Проверьте контейнер и нажмите «Повторить».')
    return 'База восстановлена из папки database. Можно продолжать работу.'
