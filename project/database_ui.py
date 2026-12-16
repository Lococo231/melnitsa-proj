"""Команды пресетов и архивов с фоновым доступом к PostgreSQL."""
from __future__ import annotations

import os
import secrets
import sys
from uuid import uuid4
from pathlib import Path
from threading import Event
from hashlib import sha256

import psycopg
from psycopg.conninfo import conninfo_to_dict, make_conninfo
from PySide6.QtCore import (QObject, QProcess, QProcessEnvironment, QRunnable, QSignalBlocker,
                            QStandardPaths, QThreadPool, QTimer, Qt, Signal, Slot)
from PySide6.QtWidgets import QFileDialog, QInputDialog, QLabel, QLineEdit, QMessageBox, QPushButton

from component_preset_ui import apply_component
from component_presets import TITLES
from database_bootstrap import SNAPSHOT, prepare_database
from database_browser import DatabaseBrowser
from operation_timeline import check_continuation, next_segment_config, saved_cement_state
from operator_export import atomic_output
from operator_workflow_ui import set_current_series
from postgres_storage import DEFAULT_DSN, JournalConflict, PostgresStorage
from preset_files import read_preset, write_preset
from simulation_journal import combine_segments


def _error_message(error):
    if isinstance(error, psycopg.Error):
        if error.sqlstate == '3F000':
            return 'В PostgreSQL отсутствует схема melnitsa. См. инструкцию подключения в README.'
        if error.sqlstate:
            return f'Ошибка PostgreSQL ({error.sqlstate}). Проверьте состояние базы и права доступа.'
        return 'Не удалось подключиться к PostgreSQL. Проверьте сервер и параметры подключения.'
    return str(error)


def _password_from_env_file(path):
    try:
        lines = path.read_text(encoding='utf-8').splitlines()
    except OSError:
        return ''
    for line in lines:
        key, separator, value = line.partition('=')
        if separator and key.strip() == 'MELNITSA_POSTGRES_PASSWORD':
            value = value.strip()
            if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
                value = value[1:-1]
            return value
    return ''


def _password_from_pgpass():
    configured = os.getenv('PGPASSFILE')
    if configured:
        path = Path(configured)
    elif os.name == 'nt':
        path = Path(os.getenv('APPDATA') or Path.home() / 'AppData' / 'Roaming') / 'postgresql' / 'pgpass.conf'
    else:
        path = Path.home() / '.pgpass'
    try:
        lines = path.read_text(encoding='utf-8').splitlines()
    except OSError:
        return ''
    for line in lines:
        if not line or line.startswith('#'):
            continue
        fields = []
        field = []
        escaped = False
        for character in line:
            if escaped:
                field.append(character)
                escaped = False
            elif character == '\\':
                escaped = True
            elif character == ':':
                fields.append(''.join(field))
                field.clear()
            else:
                field.append(character)
        if escaped:
            field.append('\\')
        fields.append(''.join(field))
        if len(fields) != 5:
            continue
        host, port, database, user, password = fields
        # Общие правила читает сам libpq. В Docker передаём только пароль этой базы.
        if (host in ('127.0.0.1', 'localhost') and port == '5433'
                and database == 'melnitsa' and user == 'melnitsa'):
            return password
    return ''


def _local_database_password(resource_root, data_folder):
    password_file = data_folder / 'postgres-password'
    try:
        password = password_file.read_text(encoding='utf-8')
    except OSError:
        password = ''
    if password:
        return password
    return (os.getenv('MELNITSA_POSTGRES_PASSWORD')
            or _password_from_env_file(resource_root / '.env')
            or _password_from_pgpass())


def _save_local_database_password(data_folder, password):
    data_folder.mkdir(parents=True, exist_ok=True)
    path = data_folder / 'postgres-password'
    path.write_text(password, encoding='utf-8')
    if os.name != 'nt':
        path.chmod(0o600)


class _DatabaseTask(QRunnable):
    def __init__(self, work, finished, callback):
        super().__init__()
        self.work = work
        self.finished = finished
        self.callback = callback

    def run(self):
        try:
            result = self.work()
        except Exception as error:
            self.finished.emit(self.callback, None, error)
        else:
            self.finished.emit(self.callback, result, None)


class DatabaseUi(QObject):
    finished = Signal(object, object, object)

    def __init__(self, window):
        super().__init__(window)
        self.window = window
        # Microsoft Store Python перенаправляет запись в AppData отдельно от EXE.
        if os.name == 'nt':
            folder = Path.home() / '.melnitsa'
        else:
            folder = Path(QStandardPaths.writableLocation(QStandardPaths.StandardLocation.GenericDataLocation)) / 'melnitsa'
        self.data_folder = folder
        self.storage = PostgresStorage(DEFAULT_DSN, folder / 'pending-journals')
        self.resource_root = Path(getattr(sys, '_MEIPASS', Path(__file__).resolve().parent.parent))
        password = _local_database_password(self.resource_root, folder)
        if password:
            self.storage.dsn = make_conninfo(self.storage.dsn, password=password)
        self.local_db_process = None
        self.archive_process = None
        self.archive_temp_path = None
        self.archive_preparing = False
        self.restart_required = False
        self._archive_retry_was_active = False
        self.local_db_checking = False
        self.pool = QThreadPool(self)
        self.pool.setMaxThreadCount(1)
        self.stage_pool = QThreadPool(self)
        self.stage_pool.setMaxThreadCount(1)
        self.finished.connect(self._finished, Qt.ConnectionType.QueuedConnection)
        self.closed = self.busy = False
        self._stop = Event()
        self._staging = 0
        self._close_after_stage = False
        self._sending = self._send_again = False
        self._unstaged = []
        self._history_mill = None
        self._history_version = -1
        self._history_request = None
        self._history_result = None
        self._history_error = None
        self._checking_record = self._staged_record = None
        self._journal_conflicts = set()
        self.browser = None
        self._retry_timer = QTimer(self)
        self._retry_timer.setSingleShot(True)
        self._retry_timer.setInterval(30000)
        self._retry_timer.timeout.connect(self.retry_journals)
        self.journal_status = QLabel()
        window.statusBar().addPermanentWidget(self.journal_status)

        presets = window.preset_menu
        presets.addSeparator()
        presets.addAction('Сохранить текущие параметры в базу…', self.save_current_preset)
        presets.addAction('Загрузить пресет из базы…', self.open_preset)
        presets.addAction('Импортировать JSON в базу…', self.import_preset)
        presets.addAction('Экспортировать пресет из базы в JSON…', self.export_preset)
        journals = window.journal_menu
        window.file_menu.insertMenu(window.file_menu.actions()[-1], journals)
        journals.addAction('Открыть серию из базы…', self.open_series)
        journals.addAction('Импортировать производственный журнал CSV…', window.open_history)
        journals.addAction('Открыть производственный журнал из базы…', self.open_production)
        journals.addAction('Импортировать книги ZIP, XLS и XLSX…', self.import_workbooks)
        journals.addAction('Повторить отправку журналов', lambda: self.retry_journals(show_status=True))
        journals.addSeparator()
        journals.addAction('Запустить PostgreSQL в Docker…', self.start_local_postgres)
        journals.addAction('Сохранить дамп базы PostgreSQL…', self.export_database_dump)
        journals.addAction('Восстановить базу из дампа…', self.restore_database_dump)
        window.menuBar().addAction('База данных…', lambda: self.open_browser())
        self.snapshot_folder = (Path(sys.executable).parent if getattr(sys, 'frozen', False)
                                else self.resource_root) / 'database'
        self.setup_notice = QPushButton('База не подключена…')
        self.setup_notice.clicked.connect(self._show_setup_error)
        window.statusBar().addPermanentWidget(self.setup_notice)
        self.setup_notice.hide()
        if any((self.snapshot_folder / f'{SNAPSHOT}{s}').is_file() for s in ('.dump.age', '.dump')):
            self._prepare_database()
        else:
            self.retry_journals()

    def _show_setup_error(self):
        dialog = QMessageBox(QMessageBox.Icon.Warning, 'Подготовка PostgreSQL', self.setup_notice.toolTip(),
                             QMessageBox.StandardButton.Retry | QMessageBox.StandardButton.Close, self.window)
        dialog.button(QMessageBox.StandardButton.Retry).setText('Повторить')
        dialog.button(QMessageBox.StandardButton.Close).setText('Закрыть')
        if dialog.exec() == QMessageBox.StandardButton.Retry:
            if self.local_db_checking or self.local_db_process or self.archive_preparing or self.archive_process:
                self.window.statusBar().showMessage('Дождитесь завершения текущей операции с базой.', 5000)
            else:
                self._prepare_database()

    def _prepare_database(self):
        self.setup_notice.hide()
        self.local_db_checking = True
        self.storage.snapshot_pending = True
        self.window.statusBar().showMessage('Проверяется локальная база. При первом запуске Docker может скачать PostgreSQL…')

        def prepared(message, error):
            self.local_db_checking = False
            if error is not None:
                self.setup_notice.setToolTip(_error_message(error))
                self.setup_notice.show()
                self.window.statusBar().showMessage(_error_message(error), 30000)
            else:
                self.window.statusBar().showMessage(message or 'Подключение к PostgreSQL проверено.', 12000)
                self._refresh_browser_if_open()
                if self._history_error is not None:
                    self._discard_history_lookup()
                    if not self.window._live_controller.timer.isActive():
                        self.window._live_controller.submit()
            self.retry_journals()

        try:
            root = self._compose_root()
        except OSError as error:
            prepared(None, error)
            return
        storage, data_folder, stop = self.storage, self.data_folder, self._stop
        folder = self.snapshot_folder

        def prepare():
            message = prepare_database(storage, root, folder, data_folder, stop)
            storage.snapshot_pending = False
            return message

        self._start(prepare, prepared)

    def _archive_block_reason(self, *, restoring=False):
        if (self.busy or self.local_db_process is not None or self.local_db_checking
                or self.archive_process is not None or self.archive_preparing):
            return 'Дождитесь завершения текущей операции с базой.'
        if self._staging or self._sending or self._unstaged:
            return 'Сначала дождитесь сохранения и отправки ожидающих записей журнала.'
        if self.storage.conflicted_segment_ids():
            return 'Сначала разрешите конфликты версий в локальной очереди журналов.'
        if restoring and self.storage.pending_journal_count():
            return 'Сначала дождитесь отправки записей из локальной очереди, затем повторите восстановление.'
        try:
            compose_root = self._compose_root()
        except OSError as exc:
            return f'Не удалось подготовить файлы Docker Compose в каталоге данных: {exc}'
        if not (compose_root / 'compose.yaml').is_file():
            return 'Не найден compose.yaml. Запустите приложение из папки проекта или переустановите его.'
        if not self._compose_password():
            return 'Не найден пароль локальной базы. Запустите PostgreSQL через приложение и сохраните пароль.'
        return ''

    def _compose_password(self):
        return (conninfo_to_dict(self.storage.dsn).get('password')
                or _local_database_password(self.resource_root, self.data_folder))

    def _compose_root(self):
        if not getattr(sys, 'frozen', False):
            return self.resource_root
        source_files = ('compose.yaml', 'scripts/init_postgres.sql')
        contents = [(relative, (self.resource_root / relative).read_bytes())
                    for relative in source_files]
        identity = sha256(b''.join(data for _, data in contents)).hexdigest()[:16]
        target = self.data_folder / 'docker' / identity
        for relative, data in contents:
            destination = target / relative
            if not destination.is_file() or destination.read_bytes() != data:
                destination.parent.mkdir(parents=True, exist_ok=True)
                with atomic_output(destination) as temporary:
                    temporary.write_bytes(data)
        return target

    def _begin_archive(self):
        self.archive_preparing = True
        self._archive_retry_was_active = self._retry_timer.isActive()
        self._retry_timer.stop()
        self.refresh_record_action()

    def _end_archive(self):
        self.archive_preparing = False
        self.refresh_record_action()
        if not self.closed and self._archive_retry_was_active:
            self._retry_timer.start()
        self._archive_retry_was_active = False

    def _start_archive_process(self, args, done, *, input_path=None, output_path=None):
        process = QProcess(self)
        compose_root = self._compose_root()
        process.setWorkingDirectory(str(compose_root))
        process.setProgram('docker')
        process.setArguments(['compose', '--project-name', 'melnitsa', '-f',
                              str(compose_root / 'compose.yaml'), 'exec', '-u', 'postgres', '-T',
                              'postgres', *args])
        environment = QProcessEnvironment.systemEnvironment()
        environment.insert('MELNITSA_POSTGRES_PASSWORD',
                           self._compose_password())
        process.setProcessEnvironment(environment)
        process.setProcessChannelMode(QProcess.ProcessChannelMode.SeparateChannels)
        if input_path is not None:
            process.setStandardInputFile(str(input_path))
        if output_path is not None:
            process.setStandardOutputFile(str(output_path))

        def finish(code=1, exit_status=None):
            if self.archive_process is not process:
                return
            error_text = bytes(process.readAllStandardError()).decode('utf-8', errors='replace').strip()
            self.archive_process = None
            process.deleteLater()
            done(code == 0 and exit_status == QProcess.ExitStatus.NormalExit, error_text)

        process.finished.connect(finish)

        def process_error(error):
            if error == QProcess.ProcessError.FailedToStart:
                finish()

        process.errorOccurred.connect(process_error)
        self.archive_process = process
        process.start()

    def export_database_dump(self):
        reason = self._archive_block_reason()
        if reason:
            QMessageBox.information(self.window, 'Дамп PostgreSQL', reason)
            return
        path, _ = QFileDialog.getSaveFileName(
            self.window, 'Сохранить дамп PostgreSQL',
            str(Path.home() / 'melnitsa-backup.dump'), 'Дамп PostgreSQL (*.dump)')
        if not path:
            return
        destination = Path(path)
        if destination.suffix.lower() != '.dump':
            destination = destination.with_suffix('.dump')
        temporary = destination.with_name(f'.{destination.name}.{uuid4().hex}.partial')
        self.archive_temp_path = temporary
        self._begin_archive()
        self.busy = True
        self.window.statusBar().showMessage('Сохраняются ожидающие журналы перед созданием дампа…')

        def dumped(ok, error):
            self._end_archive()
            self.archive_temp_path = None
            if ok:
                try:
                    if not temporary.is_file() or temporary.stat().st_size == 0:
                        raise OSError('pg_dump создал пустой файл')
                    if os.name != 'nt':
                        temporary.chmod(0o600)
                    temporary.replace(destination)
                except OSError as exc:
                    temporary.unlink(missing_ok=True)
                    QMessageBox.warning(self.window, 'Дамп PostgreSQL', f'Не удалось сохранить файл: {exc}')
                    return
                self.window.statusBar().showMessage(f'Дамп PostgreSQL сохранён: {destination}', 10000)
                QMessageBox.information(
                    self.window, 'Дамп PostgreSQL',
                    f'Дамп сохранён в файл:\n{destination}\n\n'
                    'Для переноса загрузите его как файл релиза в приватном GitHub-репозитории. '
                    'Не добавляйте дамп с производственными данными в публичный репозиторий.')
            else:
                temporary.unlink(missing_ok=True)
                detail = error or 'Docker Compose не смог выполнить pg_dump.'
                QMessageBox.warning(self.window, 'Ошибка создания дампа', detail)

        def flushed(result, error):
            self.busy = False
            if error is not None:
                self._end_archive()
                QMessageBox.warning(self.window, 'Не удалось подготовить дамп', _error_message(error))
                return
            _, errors = result
            if errors or self._unstaged or self.storage.pending_journal_count():
                self._end_archive()
                detail = _error_message(errors[0][1]) if errors else 'Остались ожидающие записи журнала.'
                QMessageBox.warning(self.window, 'Дамп не создан',
                                    'Сначала устраните ошибки отправки журналов в базу.\n\n' + detail)
                return
            self.window.statusBar().showMessage('Создаётся дамп базы PostgreSQL…')
            self._start_archive_process(['pg_dump', '-U', 'postgres', '-d', 'melnitsa', '-n', 'melnitsa', '-Fc'],
                                        dumped, output_path=temporary)

        if not self._start(lambda: self.storage.flush_journals(self._stop.is_set), flushed):
            self.busy = False
            self._end_archive()
            temporary.unlink(missing_ok=True)

    def restore_database_dump(self):
        reason = self._archive_block_reason(restoring=True)
        if reason:
            QMessageBox.information(self.window, 'Восстановление PostgreSQL', reason)
            return
        path, _ = QFileDialog.getOpenFileName(
            self.window, 'Выберите дамп PostgreSQL', str(Path.home()), 'Дамп PostgreSQL (*.dump)')
        if not path:
            return
        source = Path(path)
        self._begin_archive()
        self.window.statusBar().showMessage('Проверяется файл дампа PostgreSQL…')

        def validated(ok, error):
            if not ok:
                self._end_archive()
                self.window.statusBar().clearMessage()
                QMessageBox.warning(self.window, 'Некорректный дамп PostgreSQL',
                                    error or 'Файл не является читаемым архивом pg_dump.')
                return
            answer = QMessageBox.warning(
                self.window, 'Восстановление PostgreSQL',
                f'Будут перезаписаны таблицы и данные схемы приложения в локальной базе:\n{source}\n\n'
                'Используйте только доверенный файл. После восстановления закройте и снова откройте приложение. '
                'Продолжить?',
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No)
            if answer != QMessageBox.StandardButton.Yes:
                self._end_archive()
                self.window.statusBar().clearMessage()
                return

            self.window.statusBar().showMessage('Восстанавливается база PostgreSQL…')

            def restored(ok, restore_error):
                if ok:
                    self.restart_required = True
                self._end_archive()
                self.window.statusBar().clearMessage()
                if ok:
                    QMessageBox.information(
                        self.window, 'Восстановление PostgreSQL',
                        'База восстановлена. Закройте приложение и запустите его снова, чтобы перечитать журнал.')
                else:
                    QMessageBox.warning(self.window, 'Ошибка восстановления PostgreSQL',
                                        restore_error or 'pg_restore завершился с ошибкой. '
                                        'Проверьте журнал Docker.')

            self._start_archive_process(
                ['pg_restore', '-U', 'postgres', '--role=melnitsa', '-d', 'melnitsa',
                 '--schema=melnitsa', '--strict-names',
                 '--clean', '--if-exists', '--no-owner', '--no-acl', '--exit-on-error', '--single-transaction'],
                restored, input_path=source)

        self._start_archive_process(['pg_restore', '--list'], validated,
                                    input_path=source, output_path=QProcess.nullDevice())

    def start_local_postgres(self):
        if self.local_db_process is not None or self.local_db_checking:
            self.window.statusBar().showMessage('Запуск PostgreSQL уже выполняется.')
            return
        try:
            resource_root = self._compose_root()
        except OSError as error:
            QMessageBox.warning(self.window, 'PostgreSQL',
                                f'Не удалось подготовить Docker Compose: {error}')
            return
        compose_file = resource_root / 'compose.yaml'
        init_script = resource_root / 'scripts' / 'init_postgres.sql'
        if not compose_file.is_file() or not init_script.is_file():
            QMessageBox.warning(self.window, 'PostgreSQL',
                                'Не найдены compose.yaml или scripts/init_postgres.sql. '
                                'Переустановите приложение или запустите его из папки проекта.')
            return

        password = _local_database_password(resource_root, self.data_folder)
        persist_password = False
        if not password:
            entered, accepted = QInputDialog.getText(
                self.window, 'Запуск PostgreSQL',
                'Пароль пользователя базы. Для новой базы оставьте поле пустым — пароль будет создан автоматически:',
                QLineEdit.EchoMode.Password)
            if not accepted:
                return
            if entered and entered.strip():
                password = entered
                persist_password = True
            else:
                password = secrets.token_urlsafe(32)
                try:
                    _save_local_database_password(self.data_folder, password)
                except OSError as error:
                    QMessageBox.warning(self.window, 'PostgreSQL',
                                        f'Не удалось сохранить пароль в каталоге данных приложения: {error}')
                    return

        self.storage.dsn = make_conninfo(self.storage.dsn, password=password)

        process = QProcess(self)
        process.setWorkingDirectory(str(resource_root))
        process.setProgram('docker')
        process.setArguments(['compose', '--project-name', 'melnitsa', '-f', str(compose_file), 'up', '-d'])
        environment = QProcessEnvironment.systemEnvironment()
        environment.insert('MELNITSA_POSTGRES_PASSWORD', password)
        process.setProcessEnvironment(environment)
        process.setProcessChannelMode(QProcess.ProcessChannelMode.MergedChannels)

        def finish(code=1, exit_status=None):
            if self.local_db_process is not process:
                return
            output = bytes(process.readAllStandardOutput()).decode('utf-8', errors='replace').strip()
            self.local_db_process = None
            process.deleteLater()
            if code == 0 and exit_status == QProcess.ExitStatus.NormalExit:
                self.local_db_checking = True
                self._check_local_database_password(password, persist=persist_password)
            else:
                detail = output or process.errorString()
                QMessageBox.warning(
                    self.window, 'Не удалось запустить PostgreSQL',
                    'Проверьте, что Docker запущен и команда Docker Compose доступна.\n\n' + detail)

        process.finished.connect(finish)

        def process_error(error):
            if error == QProcess.ProcessError.FailedToStart:
                finish()

        process.errorOccurred.connect(process_error)
        self.local_db_process = process
        self.window.statusBar().showMessage('Запускается контейнер PostgreSQL…')
        process.start()

    def _check_local_database_password(self, password, *, persist, attempt=0):
        if self.closed:
            self.local_db_checking = False
            return
        self.window.statusBar().showMessage(f'Проверяется подключение к PostgreSQL… ({attempt + 1}/15)')

        def checked(_catalog, error):
            if error is None:
                self.local_db_checking = False
                if persist:
                    try:
                        _save_local_database_password(self.data_folder, password)
                    except OSError as save_error:
                        QMessageBox.warning(self.window, 'Пароль PostgreSQL',
                                            f'Подключение работает, но пароль не удалось сохранить: {save_error}')
                if self.storage.snapshot_pending:
                    self._prepare_database()
                    return
                self.setup_notice.hide()
                self.window.statusBar().showMessage('Контейнер PostgreSQL запущен, подключение проверено.', 10000)
                self._retry_timer.start(3000)
                QTimer.singleShot(3000, self._refresh_browser_if_open)
                return
            if getattr(error, 'sqlstate', None) == '28P01':
                entered, accepted = QInputDialog.getText(
                    self.window, 'Пароль PostgreSQL',
                    'Контейнер запущен, но пароль не подошёл. Введите пароль существующей базы:',
                    QLineEdit.EchoMode.Password)
                if accepted and entered:
                    self.storage.dsn = make_conninfo(self.storage.dsn, password=entered)
                    self._check_local_database_password(entered, persist=True)
                else:
                    self.local_db_checking = False
                    QMessageBox.warning(self.window, 'PostgreSQL',
                                        'Контейнер запущен, но подключение приложения не подтверждено. '
                                        'Повторите запуск и введите верный пароль.')
                return
            if attempt < 14:
                QTimer.singleShot(2000, lambda: self._check_local_database_password(
                    password, persist=persist, attempt=attempt + 1))
                return
            self.local_db_checking = False
            QMessageBox.warning(self.window, 'PostgreSQL',
                                'Контейнер запущен, но база не ответила за время ожидания. '
                                'Проверьте журнал Docker и попробуйте обновить каталог позже.')

        probe = self.storage.schema_is_new if self.storage.snapshot_pending else self.storage.catalog
        if not self._start(probe, checked):
            self.local_db_checking = False

    def _refresh_browser_if_open(self):
        if not self.closed and self.browser is not None and self.browser.isVisible():
            self.browser.refresh()

    def _start(self, work, callback, *, immediate=False):
        if self.closed:
            return False
        task = _DatabaseTask(work, self.finished, callback)
        if immediate:
            return self.pool.tryStart(task)
        self.pool.start(task)
        return True

    @Slot(object, object, object)
    def _finished(self, callback, result, error):
        if not self.closed:
            try:
                callback(result, error)
            except Exception as exc:
                self.window._error(_error_message(exc))

    def _request(self, work, done, status='Запрос к PostgreSQL…'):
        if self.archive_preparing or self.archive_process is not None:
            QMessageBox.information(self.window, 'PostgreSQL', 'Дождитесь завершения операции с дампом.')
            return
        self.busy = True
        self.window.statusBar().showMessage(status)

        def finish(result, error):
            self.busy = False
            if error is not None:
                self.window._error(_error_message(error))
                return
            self.window.statusBar().clearMessage()
            done(result)

        self._start(work, finish)

    def _choose(self, title, items, empty):
        if not items:
            QMessageBox.information(self.window, title, empty)
            return None
        value, accepted = QInputDialog.getItem(self.window, title, 'Выберите запись', items, 0, False)
        return items.index(value) if accepted else None

    def _save_named(self, load, default_name):
        name, accepted = QInputDialog.getText(self.window, 'Сохранение пресета в базе',
                                             'Имя пресета', text=default_name)
        if accepted:
            self._request(lambda: self.storage.save_preset(name, load()),
                          lambda saved: self.window.statusBar().showMessage(f'Пресет «{saved}» сохранён в PostgreSQL', 8000))

    def save_current_preset(self):
        if self.busy:
            return
        try:
            config = self.window.collect_standalone_config()
        except ValueError as exc:
            self.window._error(str(exc))
            return
        self._save_named(lambda: config, config['mills'][0]['name'])

    def import_preset(self):
        if self.busy:
            return
        path = self.window._choose_open(self.window, 'Импорт пресета в PostgreSQL', 'JSON (*.json)')
        if path:
            path = Path(path)
            self._save_named(lambda: read_preset(path), path.stem)

    def _choose_preset(self, title, done):
        if self.busy:
            return

        def selected(names):
            index = self._choose(title, names, 'В PostgreSQL пока нет пресетов.')
            if index is not None:
                done(names[index])

        self._request(self.storage.preset_names, selected)

    def open_preset(self):
        def load(name):
            controller = self.window._live_controller
            version = controller.version

            def apply(config):
                if controller.version != version:
                    raise ValueError('Параметры изменились во время загрузки. Откройте пресет снова.')
                self.window.apply_preset(config, name)

            self._request(lambda: self.storage.get_preset(name), apply)

        self._choose_preset('Загрузка пресета из базы', load)

    def export_preset(self):
        def save(name):
            path = self.window.preset_destination()
            if path is not None:
                self._request(lambda: write_preset(path, self.storage.get_preset(name)),
                              lambda _: self.window.statusBar().showMessage(f'Пресет сохранён в {path}', 8000))

        self._choose_preset('Экспорт пресета из базы в JSON', save)

    def open_component(self, kind):
        if self.busy:
            QMessageBox.information(self.window, TITLES[kind], 'Дождитесь завершения текущего запроса.')
            return

        def selected(names):
            index = self._choose(TITLES[kind], names, 'Пресеты этого вида можно создать из листа в «База данных…».')
            if index is None:
                return
            name = names[index]
            controller = self.window._live_controller
            version = controller.version

            def loaded(result):
                if controller.version != version:
                    raise ValueError('Параметры изменились во время загрузки. Откройте пресет снова.')
                data, _ = result
                self.install_component(kind, name, data)

            self._request(lambda: self.storage.get_component(kind, name), loaded)

        self._request(lambda: self.storage.component_names(kind), selected)

    def install_component(self, kind, name, data, *, parent=None):
        parent = self.window if parent is None else parent
        try:
            return apply_component(self.window, parent, kind, name, data)
        except ValueError as exc:
            QMessageBox.warning(parent, TITLES[kind], str(exc))
            return False

    def open_browser(self, kind=''):
        if self.browser is None:
            self.browser = DatabaseBrowser(self.window, self, _error_message)
        self.browser.show_category(kind)

    def open_series(self):
        self.open_browser('simulation')

    def _discard_history_lookup(self):
        if self._history_request is not None:
            self._history_request.set()
        self._history_request = self._history_mill = self._history_result = self._history_error = None

    def restore_history(self, config):
        """Вернуть False, пока первая загрузка серии для мельницы ещё выполняется."""
        w = self.window
        mill = config['mills'][0]['name']
        if not w._segment_continue.isChecked():
            self._discard_history_lookup()
            return True
        if w._sim_segments and w._sim_segments[-1]['snapshot']['mills'][0]['name'] == mill:
            if self._history_mill != mill:
                self._discard_history_lookup()
            return True
        if self._checking_record is not None:
            w._workspace_overview_hint.setText('Сохраняется предыдущий отрезок…')
            return False
        version = w._live_controller.version
        if self._history_mill != mill or (self._history_error is not None and version != self._history_version):
            self._discard_history_lookup()
            self._history_mill = mill
            self._history_version = version
            request = self._history_request = Event()
            w._workspace_overview_hint.setText('Читается журнал выбранной мельницы…')

            def read():
                def cancelled():
                    return self._stop.is_set() or request.is_set()

                if cancelled():
                    return None
                _, errors = self.storage.flush_journals(cancelled)
                if cancelled():
                    return None
                found = self.storage.latest_series(mill)
                if cancelled():
                    return None
                if found is None:
                    return None, errors
                series_id, segments = found
                return (series_id, segments, combine_segments(segments)), errors

            def loaded(result, error):
                if request is not self._history_request or request.is_set():
                    return
                self._history_request = None
                self._history_error = error
                if error is None:
                    self._history_result, errors = result
                    self._notice_conflicts(errors)
                if not w._live_controller.timer.isActive():
                    w._live_controller.submit()

            self._start(read, loaded)
            return False
        if self._history_request is not None:
            return False
        w._history_notice = ''
        if self._history_result is None:
            if w._sim_segments:
                set_current_series(w, None, [], None)
            if self._history_error is not None:
                w._history_notice = 'Не удалось прочитать предыдущую серию из PostgreSQL.'
            return True
        series_id, segments, combined = self._history_result
        compatible = True
        try:
            restored = next_segment_config(segments[-1])
            check_continuation(config, restored)
        except ValueError:
            compatible = False
            w._history_notice = ('Начальные параметры отличаются от предыдущей серии. '
                                 'Её можно продолжить с сохранёнными параметрами через «Архив…».')
        set_current_series(w, series_id, segments, combined, continuing=compatible)
        if compatible and version == w._startup_version:
            # При медленном ответе БД не перезаписываем уже сделанные правки.
            w.load_config(restored, calculate=False)
            config.update(w.collect_config(check_schedule_horizon=False))
            w._history_notice = 'Восстановлены параметры последнего отрезка и конечные уставки.'
        elif compatible and w._profile_explicit_mill != mill:
            grade = saved_cement_state(segments[-1])['profile']
            with QSignalBlocker(w.cement_profile):
                w.cement_profile.setCurrentText(grade)
            config['cement_profile'] = grade
        return True

    def open_production(self):
        self.open_browser('production')

    def import_workbooks(self):
        parent = self.browser if self.browser is not None and self.browser.isVisible() else self.window
        if self.busy:
            QMessageBox.information(parent, 'Импорт книг', 'Дождитесь завершения текущего запроса.')
            return
        names, _ = QFileDialog.getOpenFileNames(parent, 'Импорт книг в PostgreSQL', str(Path.home()),
                                                'Архивы и книги (*.zip *.xls *.xlsx)')
        if not names:
            return

        def imported(counts):
            books, sheets, skipped = counts
            if self.browser is not None and self.browser.isVisible():
                self.browser.refresh()
            QMessageBox.information(parent, 'Импорт книг',
                                    f'Добавлено книг: {books}. Листов: {sheets}. Уже в базе: {skipped}.')

        self._request(lambda: self.storage.import_workbooks(names, self._stop.is_set), imported,
                      'Импорт книг в PostgreSQL…')

    def record_segment(self, series_id, segment):
        self._checking_record = segment.get('segment_id')
        self.refresh_record_action()
        self._stage({'kind': 'simulation', 'series_id': str(series_id),
                     'mill': segment['snapshot']['mills'][0]['name'], 'segment': segment.copy()})

    def has_journal_conflict(self):
        return any(s.get('segment_id') in self._journal_conflicts for s in self.window._sim_segments)

    def _notice_conflicts(self, errors):
        conflicts = [reason for _, reason in errors if isinstance(reason, JournalConflict)]
        self._journal_conflicts.update(reason.segment_id for reason in conflicts if reason.segment_id is not None)
        return bool(conflicts)

    def record_block_reason(self):
        if self.restart_required:
            return 'База восстановлена. Перезапустите приложение перед записью нового отрезка.'
        if self.archive_preparing or self.archive_process is not None:
            return 'Выполняется операция с базой PostgreSQL.'
        if self._checking_record is not None:
            return 'Сохраняется предыдущий отрезок.'
        if self.window._segment_continue.isChecked():
            if self.has_journal_conflict():
                return ('В PostgreSQL другая версия серии. Продолжите её из архива '
                        'или снимите флажок для новой серии.')
            if not self.window._sim_segments and self._history_error is not None:
                return ('Не удалось прочитать предыдущую серию. Откройте её из архива '
                        'или снимите флажок для новой серии.')
        return ''

    def refresh_record_action(self):
        w = self.window
        reason = self.record_block_reason()
        w.sim_record.setEnabled(not reason and not w._sim_dirty and not w._sim_running)
        w.sim_record_feedback.setText(reason)
        w.sim_record_feedback.setVisible(bool(reason))

    def record_production(self, mill, source, rows):
        if self.archive_preparing or self.archive_process is not None:
            self.window.statusBar().showMessage('Дождитесь завершения операции с дампом PostgreSQL.')
            return
        self._stage({'kind': 'production', 'mill': mill, 'source': source, 'rows': rows})

    def retry_journals(self, *, show_status=False):
        if self.archive_preparing or self.archive_process is not None:
            return
        waiting, self._unstaged = self._unstaged, []
        for record in waiting:
            self._stage(record)
        self._send_journals(show_status=show_status)
        if show_status and self._history_error is not None:
            self.window.schedule()

    def _stage(self, record):
        self._staging += 1

        def finish(error):
            self._staging -= 1
            segment_id = record.get('segment', {}).get('segment_id')
            if error is not None:
                if isinstance(error, JournalConflict) and error.segment_id is not None:
                    self._journal_conflicts.add(error.segment_id)
                    if self._checking_record == error.segment_id:
                        self._checking_record = None
                self._unstaged.append(record)
                self.journal_status.setText('Ошибка сохранения журнала')
                self.journal_status.setToolTip(_error_message(error))
                self._retry_timer.start()
            else:
                if segment_id is not None and segment_id == self._checking_record:
                    self._staged_record = segment_id
                self._send_journals(show_status=True)
            self.refresh_record_action()
            if self._staging == 0 and self._close_after_stage:
                self._close_after_stage = False
                QTimer.singleShot(0, self.window.close)

        def staged(_, error):
            if error is None:
                finish(None)
            else:
                self._start(lambda: self.storage.save_journal(record), lambda _, db_error: finish(db_error))

        self.stage_pool.start(_DatabaseTask(lambda: self.storage.stage_journal(record), self.finished, staged))

    def _send_journals(self, *, show_status=False):
        if self.archive_preparing or self.archive_process is not None:
            return
        if self._sending:
            self._send_again = self._send_again or show_status or bool(self._staging)
            return
        self._sending = True
        staged_record = self._staged_record

        def status(result, error):
            self._sending = False
            record_checked = False
            if staged_record is not None and staged_record == self._checking_record:
                self._checking_record = self._staged_record = None
                record_checked = True
            conflicts = error is None and self._notice_conflicts(result[1])
            if error is None:
                self._journal_conflicts.update(result[2])
            if self._unstaged:
                self._retry_timer.start()
            elif error is not None:
                self.journal_status.setText('Журналы ожидают отправки в PostgreSQL')
                self.journal_status.setToolTip(_error_message(error))
                self._retry_timer.start()
            elif result[1]:
                filename, reason = result[1][0]
                self.journal_status.setText('Конфликт версий журнала' if conflicts else 'Часть записей ожидает отправки')
                self.journal_status.setToolTip(f'{filename}\n{_error_message(reason)}')
                if any(not isinstance(item, JournalConflict) for _, item in result[1]):
                    self._retry_timer.start()
                else:
                    self._retry_timer.stop()
            else:
                self._retry_timer.stop()
                if result[2]:
                    self.journal_status.setText('Есть локальные копии с конфликтом версий')
                    self.journal_status.setToolTip('Копии сохранены в подпапке conflicts очереди журналов.')
                else:
                    self.journal_status.clear()
                if result[0] or show_status:
                    self.window.statusBar().showMessage('Журналы сохранены в PostgreSQL', 8000)
            self.refresh_record_action()
            controller = self.window._live_controller
            if record_checked and controller.prepared_version != controller.version and not controller.timer.isActive():
                controller.submit()
            if self._send_again:
                self._send_again = False
                self._send_journals(show_status=True)

        def send():
            sent, errors = self.storage.flush_journals(self._stop.is_set)
            return sent, errors, self.storage.conflicted_segment_ids()

        self._start(send, status)

    def ready_to_close(self):
        if self.closed:
            return True
        if self.archive_preparing or self.archive_process is not None:
            self.window.statusBar().showMessage('Дождитесь завершения операции с дампом PostgreSQL…')
            return False
        if self._staging:
            self._close_after_stage = True
            self.window.statusBar().showMessage('Сохраняются записи журнала…')
            return False
        if self._unstaged:
            answer = QMessageBox.question(self.window, 'Завершение работы',
                                          'Часть записей осталась только в памяти. '
                                          'При закрытии эти записи будут потеряны. Закрыть приложение?',
                                          QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                                          QMessageBox.StandardButton.No)
            return answer == QMessageBox.StandardButton.Yes
        return True

    def shutdown(self):
        self.closed = True
        self._stop.set()
        self._discard_history_lookup()
        self._retry_timer.stop()
        local_process, self.local_db_process = self.local_db_process, None
        if local_process is not None:
            if local_process.state() != QProcess.ProcessState.NotRunning:
                local_process.kill()
                local_process.waitForFinished(3000)
            local_process.deleteLater()
        process, self.archive_process = self.archive_process, None
        if process is not None:
            if process.state() != QProcess.ProcessState.NotRunning:
                process.kill()
                process.waitForFinished(3000)
            process.deleteLater()
        if self.archive_temp_path is not None:
            if process is None or process.state() == QProcess.ProcessState.NotRunning:
                try:
                    self.archive_temp_path.unlink(missing_ok=True)
                except OSError:
                    pass
            self.archive_temp_path = None
