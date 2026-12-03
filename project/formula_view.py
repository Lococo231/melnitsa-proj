"""Отдельный Qt-рендерер справочника с формулами Mathtext."""
from functools import lru_cache
from html import escape
from io import BytesIO

from matplotlib.font_manager import FontProperties
from matplotlib.mathtext import math_to_image
from PySide6.QtCore import QUrl
from PySide6.QtGui import QImage, QTextDocument
from PySide6.QtWidgets import QCheckBox, QTextBrowser, QVBoxLayout, QWidget

from formula_reference import SECTIONS, SOURCES

FIELD_SECTIONS = {
    'diameter_m': 'geometry', 'diaphragm_m': 'geometry',
    'ch1': 'geometry', 'ch1d': 'geometry', 'ch2': 'geometry', 'ch2d': 'geometry',
    'rpm': 'selection', 'power_kw': 'wear',
    'fresh_feed_tph': 'capacity', 'measured_total_t': 'capacity', 'measured_hours': 'capacity',
    'throughput_mode': 'capacity', 'target_product_tph': 'capacity', 'recycle_ratio': 'capacity',
    'material_hold_t': 'balance', 'step_h': 'balance', 'horizon_h': 'geometry',
    'moisture_pct': 'wear', 'temperature_c': 'wear',
    'new_sieve': 'quality', 'reload_threshold_pct': 'wear',
}


@lru_cache(maxsize=64)
def _render_math(expression):
    buffer = BytesIO()
    math_to_image('$' + expression + '$', buffer, prop=FontProperties(size=18, math_fontfamily='stix'),
                  dpi=192, format='png', color='#20303b')
    return buffer.getvalue()


def _symbols(symbols):
    parts = []
    for symbol in symbols.split(', '):
        body, _, subscript = symbol.partition('_')
        text = f'<i>{escape(body)}</i>'
        if subscript:
            text += f'<sub>{escape(subscript)}</sub>'
        parts.append(text)
    return ', '.join(parts)


class FormulaBrowser(QTextBrowser):
    def __init__(self, *, title='', description='', section=None):
        super().__init__()
        self.setOpenExternalLinks(True)
        self.setStyleSheet('QTextBrowser {background:#fff; color:#20303b; border:1px solid #8698a2;}')
        self.document().setDocumentMargin(15)
        self._intro = title, description, section
        self.set_equations_as_text(False)

    def set_equations_as_text(self, enabled):
        title, description, section = self._intro
        content = []
        if title:
            text = escape(description).replace('\n', '<br>')
            content.append(f'<h2>{escape(title)}</h2><p>{text}</p>')
        else:
            content.append('<h2>Формулы модели мельницы</h2>'
                           '<p>Коэффициенты в справочнике предварительные и предназначены для исследовательских расчётов.</p>')
            links = ' · '.join(f'<a href="#{key}">{item.title}</a>' for key, item in SECTIONS.items())
            content.append(f'<p>{links}</p>')
        number = 0
        for key, item in SECTIONS.items():
            first = number + 1
            number += len(item.equations)
            if title and key != section:
                continue
            content.append(f'<h3><a name="{key}"></a>{escape(item.title)}</h3>')
            for index, expression in enumerate(item.equations, first):
                if enabled:
                    content.append(f'<p>({index}) <tt>{escape(expression)}</tt></p>')
                    continue
                image = QImage.fromData(_render_math(expression), 'PNG')
                name = f'math://equation/{index}.png'
                self.document().addResource(QTextDocument.ResourceType.ImageResource, QUrl(name), image)
                width = min(490, max(1, image.width() // 2))
                height = round(image.height() * width / image.width())
                content.append(
                    f'<table width="100%" cellpadding="5"><tr><td align="center">'
                    f'<img src="{name}" width="{width}" height="{height}" alt="{escape(expression, quote=True)}">'
                    f'</td><td width="44" align="right">({index})</td></tr></table>')
            definitions = ''.join(f'<br>{_symbols(label)} — {escape(definition)}' for label, definition in item.definitions)
            content.append(f'<p><b>Где</b>{definitions}</p>')
            if item.note:
                content.append(f'<p>{escape(item.note)}</p>')
        if not title:
            content.append('<h3>Источники модели</h3><p>' + '<br>'.join(
                f'<a href="{url}">{escape(label)}</a>' for label, url in SOURCES) + '</p>')
        self.setHtml('<html><head><style>'
                     'body{font-family:"Segoe UI",sans-serif;font-size:12pt;color:#20303b;}'
                     'h2,h3{color:#174c65;} p{margin:8px 0;} a{color:#195779;}'
                     '</style></head><body>' + ''.join(content) + '</body></html>')


class FormulaPanel(QWidget):
    def __init__(self, *, title='', description='', section=None):
        super().__init__()
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        self.browser = FormulaBrowser(title=title, description=description, section=section)
        if not title or section in SECTIONS:
            text = QCheckBox('Формулы текстом (LaTeX)')
            text.toggled.connect(self.browser.set_equations_as_text)
            layout.addWidget(text)
        layout.addWidget(self.browser, 1)
