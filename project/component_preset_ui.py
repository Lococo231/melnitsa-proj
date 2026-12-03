"""Создание компонентных пресетов из листа и установка измеренных параметров."""
from __future__ import annotations

from PySide6.QtCore import QSignalBlocker, Qt, Signal
from PySide6.QtWidgets import (QCheckBox, QComboBox, QDialog, QDialogButtonBox, QDoubleSpinBox,
                               QFormLayout, QHBoxLayout, QLabel, QLineEdit, QMessageBox, QPlainTextEdit,
                               QPushButton, QVBoxLayout)

from component_presets import FINE_CLASSES, clinker_from_sheet, excel_range_bounds, media_from_sheet, validate_component
from model import CLASSES, MATERIALS, media_row


def _label(text):
    label = QLabel(text)
    label.setTextFormat(Qt.TextFormat.PlainText)
    label.setWordWrap(True)
    return label


def _buttons(dialog, layout, accept_text, accept=None):
    buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
    buttons.button(QDialogButtonBox.StandardButton.Ok).setText(accept_text)
    buttons.accepted.connect(accept or dialog.accept)
    buttons.rejected.connect(dialog.reject)
    layout.addWidget(buttons)
    return buttons


class SheetPresetDialog(QDialog):
    save_requested = Signal()

    def __init__(self, parent, kind, rows, address, name, source):
        super().__init__(parent)
        self.setWindowTitle('Пресет клинкера из листа' if kind == 'clinker' else 'Пресет мелющих тел из листа')
        self.resize(655, 485)
        self.kind, self.rows = kind, rows
        self.data = None
        self.ranges = []
        layout = QVBoxLayout(self)
        layout.addWidget(_label(source))
        form = QFormLayout()
        self.name = QLineEdit(name)
        form.addRow('Имя пресета', self.name)
        self.mode = QComboBox()
        self.units = QCheckBox()
        if kind == 'clinker':
            for title, key in (('Сито и фракционный остаток', 'fractional'),
                               ('Сито и полный остаток', 'cumulative'),
                               ('10 долей по порядку фракций', 'ordered')):
                self.mode.addItem(title, key)
            self.units.setText('Числа записаны в долях от 0 до 1')
            self.first = QLineEdit(address)
            self.first.setPlaceholderText('Например B25:C32')
            self.second = None
            form.addRow('Ячейки листа', self.first)
        else:
            for title, key in (('Первый столбец Ø, последний масса', 'columns'),
                               ('Две строки Ø и масса', 'rows'),
                               ('Столбец с парами «Ø – масса»', 'text')):
                self.mode.addItem(title, key)
            self.units.setText('Масса записана в килограммах')
            self.first, self.second = QLineEdit(), QLineEdit()
            self.first.setPlaceholderText('Например L38:P39')
            self.second.setPlaceholderText('Например Q38:V39')
            if address:
                selected = QHBoxLayout()
                selected.addWidget(_label(f'Выделено {address}'))
                selected_bounds = excel_range_bounds(address)

                def assign_range(field, other):
                    try:
                        same_cells = excel_range_bounds(other.text()) == selected_bounds
                    except ValueError:
                        same_cells = False
                    if same_cells:
                        other.clear()
                    field.setText(address)

                for number, (field, other) in enumerate(((self.first, self.second), (self.second, self.first)), 1):
                    assign = QPushButton(f'В камеру {number}')
                    assign.clicked.connect(lambda _, edit=field, opposite=other: assign_range(edit, opposite))
                    selected.addWidget(assign)
                form.addRow(selected)
            form.addRow('Камера 1', self.first)
            form.addRow('Камера 2', self.second)
        form.addRow('Запись в листе', self.mode)
        form.addRow(self.units)
        layout.addLayout(form)
        self.preview = QPlainTextEdit()
        self.preview.setReadOnly(True)
        layout.addWidget(self.preview, 1)
        self.status = _label('')
        self.status.hide()
        layout.addWidget(self.status)
        buttons = _buttons(self, layout, 'Сохранить в базе', self.save_requested.emit)
        self.save = buttons.button(QDialogButtonBox.StandardButton.Ok)
        check = buttons.addButton('Проверить диапазон', QDialogButtonBox.ButtonRole.ActionRole)
        check.clicked.connect(self._preview)
        self.first.textChanged.connect(self._invalidate)
        if self.second is not None:
            self.second.textChanged.connect(self._invalidate)
        self.mode.currentIndexChanged.connect(self._invalidate)
        self.units.toggled.connect(self._invalidate)
        self.name.textChanged.connect(self._can_save)
        self._invalidate()

    def set_save_status(self, text):
        self.status.setText(text)
        self.status.setVisible(bool(text))

    def reject(self):
        if self.isEnabled():
            super().reject()

    def _can_save(self):
        self.save.setEnabled(self.data is not None and bool(self.name.text().strip()))

    def _invalidate(self):
        self.data = None
        self._can_save()
        self.set_save_status('')
        text = ('Выберите ячейки с ситами и долями. Для фракционных остатков включите строку «проход».'
                if self.kind == 'clinker' else
                'Укажите диапазоны по камерам. Форма и материал задаются при установке.')
        self.preview.setPlainText(text)

    def _preview(self):
        self.data = None
        self.set_save_status('')
        try:
            first = self.first.text().strip()
            mode = self.mode.currentData()
            if self.kind == 'clinker':
                data = clinker_from_sheet(self.rows, first, mode, proportions=self.units.isChecked())
                ranges = [first]
                lines = [f'{label} мм · {value:.6g} %' for label, value in zip(CLASSES, data['fractions'])
                         if value is not None]
                if data.get('passing_063') is not None:
                    lines.append(f'Проход 0,63 мм · {data["passing_063"]:.6g} % суммарно')
                    if data['passing_063']:
                        lines.append('При установке укажите три доли внутри этого прохода.')
            else:
                blocks = {chamber: edit.text().strip() for chamber, edit in enumerate((self.first, self.second), 1)
                          if edit.text().strip()}
                data = media_from_sheet(self.rows, blocks, mode, kilograms=self.units.isChecked())
                ranges = list(blocks.values())
                lines = [f'Камера {row["chamber"]} · Ø{row["diameter_mm"]:g} мм · {row["initial_t"]:g} т'
                         for row in data['loads']]
            self.data, self.ranges = data, ranges
            self.preview.setPlainText('\n'.join(lines))
        except ValueError as exc:
            self.preview.setPlainText(str(exc))
        self._can_save()


def _fine_shares(parent, preset_name, passing, current, decimals):
    dialog = QDialog(parent)
    dialog.setWindowTitle('Доли внутри прохода 0,63 мм')
    layout = QVBoxLayout(dialog)
    layout.addWidget(_label(f'«{preset_name}»\nИзмеренный проход 0,63 мм составляет {passing:.6g} % от всей пробы. '
                           'Задайте первые две доли внутри этого прохода. Третья равна остатку до 100 %.'))
    form = QFormLayout()
    fields = []
    for label in FINE_CLASSES[:2]:
        spin = QDoubleSpinBox()
        spin.setRange(-1, 100)
        spin.setDecimals(2)
        spin.setSingleStep(1.)
        spin.setSpecialValueText('Укажите долю')
        spin.setValue(-1)
        spin.setSuffix(' %')
        form.addRow(label + ' мм', spin)
        fields.append(spin)
    remainder = QLabel()
    form.addRow(FINE_CLASSES[-1] + ' мм', remainder)
    layout.addLayout(form)
    use_current = QPushButton('Взять пропорции из текущих полей')
    use_current.setEnabled(sum(current) > 0)
    layout.addWidget(use_current)
    buttons = _buttons(dialog, layout, 'Установить грансостав')

    def update():
        values = [field.value() for field in fields]
        left = round(100. - sum(values), 2)
        ready = all(value >= 0 for value in values)
        text = f'{left:.2f} %' if left >= 0 else 'Доли превышают 100 %'
        remainder.setText(text if ready else '—')
        buttons.button(QDialogButtonBox.StandardButton.Ok).setEnabled(ready and left >= 0)

    def copy_current():
        first = round(100 * current[0] / sum(current), 2)
        fields[0].setValue(first)
        fields[1].setValue(min(100. - first, 100 * current[1] / sum(current)))

    for field in fields:
        field.valueChanged.connect(update)
    use_current.clicked.connect(copy_current)
    update()
    if not dialog.exec():
        return None
    first, second = [field.value() for field in fields]
    scale = 10 ** decimals
    total = round(passing * scale)
    edges = [0, round(total * first / 100.), round(total * (first + second) / 100.), total]
    return [(right - left) / scale for left, right in zip(edges, edges[1:])]


def _media_properties(parent, preset_name, loads):
    dialog = QDialog(parent)
    dialog.setWindowTitle('Форма и материал мелющих тел')
    layout = QVBoxLayout(dialog)
    layout.addWidget(_label(f'«{preset_name}»\nУкажите форму и материал для расчёта. '
                           'При установке будут заменены загрузки указанных камер.'))
    form = QFormLayout()
    choices = {}
    for chamber in sorted({row['chamber'] for row in loads}):
        shape, material = QComboBox(), QComboBox()
        shape.addItems(['Шары', 'Цильпебс'])
        material.addItems(MATERIALS)
        for box in (shape, material):
            box.setPlaceholderText('Выберите')
            box.setCurrentIndex(-1)
        aspect = QDoubleSpinBox()
        aspect.setDecimals(3)
        aspect.setRange(.001, 100)
        aspect.setValue(1.)
        aspect.setEnabled(False)
        shape.currentIndexChanged.connect(lambda index, field=aspect: field.setEnabled(index == 1))
        form.addRow(f'Камера {chamber} · форма', shape)
        form.addRow(f'Камера {chamber} · материал', material)
        form.addRow(f'Камера {chamber} · L/D', aspect)
        choices[chamber] = shape, material, aspect
    layout.addLayout(form)
    buttons = _buttons(dialog, layout, 'Установить загрузку')
    install = buttons.button(QDialogButtonBox.StandardButton.Ok)

    def update():
        install.setEnabled(all(shape.currentIndex() >= 0 and material.currentIndex() >= 0
                               for shape, material, _ in choices.values()))

    for shape, material, _ in choices.values():
        shape.currentIndexChanged.connect(update)
        material.currentIndexChanged.connect(update)
    update()
    if not dialog.exec():
        return None
    rows = []
    for load in loads:
        chamber = load['chamber']
        shape, material, aspect = choices[chamber]
        rows.append(media_row(1, chamber, load['diameter_mm'], load['initial_t'],
                              shape.currentText(), material.currentText(),
                              aspect.value() if shape.currentIndex() else 1.))
    return rows


def apply_component(window, parent, kind, name, data):
    validate_component(kind, data)
    outcome = f'Установлен пресет «{name}»'
    if kind == 'clinker':
        fractions = list(data['fractions'])
        passing = data.get('passing_063')
        if passing is not None:
            fine_fields = window.feed_spins[-3:]
            fine = (_fine_shares(parent, name, passing, [spin.value() for spin in fine_fields],
                                 fine_fields[0].decimals())
                    if passing else [0.] * 3)
            if fine is None:
                return False
            fractions[-3:] = fine
        editor_values = [round(value, spin.decimals()) for spin, value in zip(window.feed_spins, fractions)]
        validate_component('clinker', {'fractions': editor_values})
        window._set_feed_fractions(editor_values)
    else:
        loads = data['loads']
        chambers = {row['chamber'] for row in loads}
        if max(chambers) > window.chamber_count():
            raise ValueError('У пресета есть загрузка второй камеры. Сначала выберите двухкамерную мельницу.')
        previous = (window._table_rows('media', exclude_chambers=chambers)
                    if len(chambers) < window.chamber_count() else [])
        measured = _media_properties(parent, name, loads)
        if measured is None:
            return False
        def chamber(row):
            return row['chamber']

        rows = sorted(previous + measured, key=chamber)
        if window._sim_segments and window._segment_continue.isChecked():
            saved = window._sim_segments[-1]['snapshot']['media']
            if rows == sorted(saved, key=chamber):
                rows = saved
            else:
                answer = QMessageBox.question(parent, 'Новая серия симуляции',
                                              'Начальная загрузка изменится. Первая запись откроет новую серию. '
                                              'Установить загрузку?', QMessageBox.StandardButton.Yes |
                                              QMessageBox.StandardButton.No, QMessageBox.StandardButton.No)
                if answer != QMessageBox.StandardButton.Yes:
                    return False
                with QSignalBlocker(window._segment_continue):
                    window._segment_continue.setChecked(False)
                outcome += ' · первая запись откроет новую серию'
        window._fill_table('media', rows)
        window.schedule()
    window.statusBar().showMessage(outcome, 8000)
    return True
