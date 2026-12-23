"""Первый запуск локального PostgreSQL из проверенного снимка комплекта."""
import os
from contextlib import ExitStack
from hashlib import sha256
from pathlib import Path
import secrets
import signal
import socket
import subprocess
import sys
import tempfile
import time

import psycopg
from psycopg.conninfo import conninfo_to_dict, make_conninfo


# pg_restore может выполнять SQL. Предлагаем восстановление только проверенного снимка.
SNAPSHOT_SIZE = 626700
DIGEST = 'dba779ff88d3c7234dac4c54c02d6cae49dea0dfcb67bd88d977b93fc96f2c64'
EMBEDDED_DUMPS = {
    'melnitsa-20261222.dump': (SNAPSHOT_SIZE, DIGEST),
    'melnitsa-20261216.dump': (1313327, 'e7f3b95289b82bb79713494b8a86255dc6c19cfd47e7cd24b58c07f5d2fb8cad'),
}


def is_embedded(folder):
    return getattr(sys, 'frozen', False) and folder == Path(sys._MEIPASS) / 'embedded_database'


def verified_dump(path, *, embedded):
    if path.is_symlink() or not path.is_file():
        return None
    expected = EMBEDDED_DUMPS.get(path.name) if embedded else (SNAPSHOT_SIZE, DIGEST)
    if not expected or path.stat().st_size != expected[0]:
        return None
    with path.open('rb') as source:
        data = source.read(expected[0] + 1)
    return data if sha256(data).hexdigest() == expected[1] else None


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


def _choose_dump(folder, confirm, stop):
    """Проверяем именно те байты, которые попадут в pg_restore."""
    embedded = is_embedded(folder)
    found = False
    for path in folder.glob('*.dump'):
        if stop.is_set():
            raise RuntimeError('Подготовка базы отменена.')
        found = True
        data = verified_dump(path, embedded=embedded)
        if data is not None:
            if confirm(path, ''):
                return data
            break
    else:
        if embedded:
            raise RuntimeError('Встроенный снимок повреждён. Замените EXE проверенной копией.')
        if confirm(None, 'Контрольная сумма дампа не совпала с проверенным снимком.'
                   if found else 'В папке database нет дампа.'):
            return None
    raise RuntimeError('Создание базы отложено. Нажмите «Повторить», чтобы вернуться к выбору.')


def _docker_volumes(docker, stop):
    code, volumes = _run([*docker, 'volume', 'ls', '-q'], stop)
    if code:
        endpoint = docker[-1]
        if endpoint == f"unix://{os.getenv('XDG_RUNTIME_DIR')}/docker.sock":
            command = ['systemctl', '--user', 'start', 'docker.service']
        elif endpoint in ('unix:///var/run/docker.sock', 'unix:///run/docker.sock') and sys.platform == 'linux':
            command = ['systemctl', 'start', 'docker.service']
        else:
            command = ['docker', 'desktop', 'start']
        _run(command, stop, timeout=90)
        code, volumes = _run([*docker, 'volume', 'ls', '-q'], stop)
        if code:
            raise RuntimeError('Не удалось запустить Docker. Проверьте доступ командой docker info '
                               'и нажмите «Повторить».')
    return volumes.splitlines()


class PasswordRequired(RuntimeError):
    pass


def _wait_for_schema(storage, stop, *, docker_only=False):
    # Docker может опубликовать порт до готовности PostgreSQL.
    deadline = time.monotonic() + 30
    while not stop.is_set():
        try:
            return storage.schema_is_new(docker_only=docker_only)
        except psycopg.OperationalError as error:
            if error.sqlstate in ('28P01', '28000') or 'password' in str(error).lower():
                raise PasswordRequired('Введите пароль существующей базы PostgreSQL.') from None
            if time.monotonic() >= deadline:
                raise
            stop.wait(1)
    raise RuntimeError('Подготовка базы отменена.')


def _docker_commands(root, stop):
    code, endpoint = _run(['docker', 'context', 'inspect', '--format', '{{.Endpoints.docker.Host}}'], stop)
    if code or not endpoint.startswith((b'unix:///', b'npipe:////./pipe/')):
        raise RuntimeError('Для запуска базы требуется локальный Docker.')
    docker = ['docker', '--host', endpoint.decode().strip()]
    return docker, [*docker, 'compose', '--project-name', 'melnitsa', '-f', str(root / 'compose.yaml')]


def _check_port(compose, port, password, stop):
    code, address = _run([*compose, 'port', 'postgres', '5432'], stop, password=password or 'unused')
    if code or address.strip() != f'127.0.0.1:{port}'.encode():
        raise RuntimeError(f'Не удалось подтвердить, что порт {port} принадлежит контейнеру мельницы.')


def prepare_database(storage, root, folder, data_folder, stop, confirm, *, allow_start=True):
    """До чтения журнала. None означает, что запуск отключён, а подключения пока нет."""
    params = conninfo_to_dict(storage.dsn)
    port = int(params['port'])
    password = params.get('password')
    with socket.socket() as sock:
        sock.settimeout(4)
        try:
            sock.connect(('127.0.0.1', port))
        except ConnectionRefusedError:
            running = False
        else:
            running = True
    if not running and not allow_start:
        return None
    if running:
        try:
            if not _wait_for_schema(storage, stop, docker_only=True):
                return ''
        except PasswordRequired:
            if not allow_start:
                return None
            # Не просим ввести пароль для постороннего сервера на том же порту.
            _, compose = _docker_commands(root, stop)
            _check_port(compose, port, None, stop)
            raise

    docker, compose = _docker_commands(root, stop)
    new_volume = False
    if not running:
        if not all((root / p).is_file() for p in ('compose.yaml', 'scripts/init_postgres.sql')):
            raise RuntimeError('Не найдены compose.yaml или scripts/init_postgres.sql. Проверьте папку проекта.')
        new_volume = b'melnitsa_postgres_data' not in _docker_volumes(docker, stop)
        if new_volume:
            dump = _choose_dump(folder, confirm, stop)
            if not password:
                data_folder.mkdir(parents=True, exist_ok=True)
                path = data_folder / 'postgres-password'
                password = secrets.token_urlsafe(32)
                with open(path, 'x', encoding='utf-8', opener=lambda p, flags: os.open(p, flags, 0o600)) as f:
                    f.write(password)
                storage.dsn = make_conninfo(storage.dsn, password=password)
        if not password:
            raise PasswordRequired('Том PostgreSQL уже есть. Введите пароль существующей базы.')
        code, _ = _run([*compose, 'up', '-d', '--no-recreate', 'postgres'], stop,
                       password=password, timeout=180)
        if code:
            raise RuntimeError('Не удалось запустить PostgreSQL. Проверьте Docker Compose и порт 5433.')

    _check_port(compose, port, password, stop)
    if not running and not _wait_for_schema(storage, stop):
        return 'PostgreSQL запущен. Используется существующая база.'
    if not new_volume:
        dump = _choose_dump(folder, confirm, stop)
    if dump is None:
        storage.snapshot_pending = False
        storage.catalog()
        return 'PostgreSQL запущен без загрузки дампа.'
    if not _wait_for_schema(storage, stop, docker_only=True):
        return 'База уже заполнена. Восстановление пропущено.'
    _check_port(compose, port, password, stop)
    code, _ = _run([*compose, 'exec', '-T', '-u', 'postgres', 'postgres', 'pg_restore',
                    '-U', 'melnitsa', '-d', 'melnitsa', '--schema=melnitsa', '--strict-names',
                    '--no-owner', '--no-acl', '--exit-on-error', '--single-transaction'],
                   stop, password=password or 'unused', data=dump, timeout=90)
    if code or storage.schema_is_new():
        raise RuntimeError('Не удалось загрузить снимок PostgreSQL. Проверьте контейнер и нажмите «Повторить».')
    if is_embedded(folder):
        return 'База восстановлена из встроенного снимка. Можно продолжать работу.'
    return 'База восстановлена из папки database. Можно продолжать работу.'
