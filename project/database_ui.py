"""Команды пресетов и архивов с фоновым доступом к PostgreSQL."""
from __future__ import annotations

import os
from pathlib import Path
from threading import Event

import psycopg
from PySide6.QtCore import QObject, QRunnable, QSignalBlocker, QStandardPaths, QThreadPool, QTimer, Qt, Signal, Slot
from PySide6.QtWidgets import QFileDialog, QInputDialog, QLabel, QMessageBox

from component_preset_ui import apply_component
from component_presets import TITLES
from database_browser import DatabaseBrowser
from operation_timeline import check_continuation, saved_cement_state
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
        self.storage = PostgresStorage(os.getenv('MELNITSA_DATABASE_URL') or DEFAULT_DSN,
                                      folder / 'pending-journals')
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
        window.menuBar().addAction('База данных…', lambda: self.open_browser())
        self.retry_journals()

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
            check_continuation(config, segments[-1]['snapshot'])
        except ValueError:
            compatible = False
            w._history_notice = ('Начальные параметры отличаются от предыдущей серии. '
                                 'Её можно продолжить с сохранёнными параметрами через «Архив…».')
        set_current_series(w, series_id, segments, combined, continuing=compatible)
        if compatible and w._profile_explicit_mill != mill:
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
        self._stage({'kind': 'production', 'mill': mill, 'source': source, 'rows': rows})

    def retry_journals(self, *, show_status=False):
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
