"""Экспорт прогноза цементной мельницы в Excel с диаграммами.

Использует публичную библиотеку XlsxWriter (pip install XlsxWriter),
не требует artifact_tool или доступа к сервисам OpenAI.
"""
from __future__ import annotations

from io import BytesIO
from math import isfinite
from typing import Any

import xlsxwriter
from xlsxwriter.utility import xl_col_to_name

from model import (SIEVES, config_at_time, initial_cohorts, lab_bond_from_config,
                   piece_count, quality_at, recommends)
from operation_timeline import simulate_operation_timeline
from production_planning import PROFILES, assessments, plan_reload, profile_name, starting_media
from shift_simulation import operation_day


def clean(value: Any) -> Any:
    """Корректное Excel-значение без NaN/Inf и сложных типов."""
    if value is None:
        return ""
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value if isfinite(value) else ""
    return str(value)


class Report:
    def __init__(self, workbook):
        self.wb = workbook
        self.header = workbook.add_format({"bold": True, "font_color": "#FFFFFF", "bg_color": "#163A50",
                                           "text_wrap": True, "valign": "vcenter", "border": 0})
        self.title = workbook.add_format({"bold": True, "font_size": 15, "font_color": "#FFFFFF", "bg_color": "#0E2938"})
        self.input = workbook.add_format({"font_color": "#006EA0", "bg_color": "#EAF4FA"})
        self.numeric = workbook.add_format({"num_format": "#,##0.000"})
        self.emphasis = workbook.add_format({"bold": True, "bg_color": "#EAF4FA", "num_format": "#,##0.00"})
        self.link = workbook.add_format({"font_color": "#0563C1", "underline": 1})

    def sheet(self, name: str, rows: list[dict], widths: dict | None = None):
        ws = self.wb.add_worksheet(name)
        ws.freeze_panes(1, 0)
        ws.set_default_row(19)
        if not rows:
            ws.write(0, 0, "Нет данных")
            ws.set_column(0, 0, 22)
            return ws, [], 1
        cols = list(rows[0].keys())
        ws.set_row(0, 31)
        for j, key in enumerate(cols):
            ws.write(0, j, key, self.header)
            width = (widths or {}).get(key, min(31, max(16, len(str(key)) + 3)))
            ws.set_column(j, j, width, self.numeric)
        for i, row in enumerate(rows, start=1):
            for j, key in enumerate(cols):
                v = row.get(key)
                if v is None:
                    continue
                v = clean(v)
                if isinstance(v, bool):
                    ws.write_boolean(i, j, v)
                elif isinstance(v, (float, int)):
                    ws.write_number(i, j, v, self.numeric)
                elif isinstance(v, str) and (v.startswith('https://') or v.startswith('http://')):
                    ws.write_url(i, j, v, self.link, v)
                else:
                    ws.write_string(i, j, v)
        if len(rows) > 1:
            ws.autofilter(0, 0, len(rows), len(cols)-1)
        return ws, cols, len(rows) + 1  # row count including header, 1-indexed end

    def line(self, ws, name: str, x_col: int, traces: list[tuple[int, str]], last: int,
             cell: str = "P2", rows: int = 16, x_label: str = "Наработка, ч", y_label: str = ""):
        if last <= 2 or not traces:
            return
        chart = self.wb.add_chart({"type": "line"})
        sheet = ws.name
        for col, label in traces:
            chart.add_series({
                "name": label,
                "categories": [sheet, 1, x_col, last - 1, x_col],
                "values": [sheet, 1, col, last - 1, col],
                "line": {"width": 2.25},
            })
        chart.set_title({"name": name})
        chart.set_legend({"position": "bottom"})
        chart.set_x_axis({"name": x_label, "major_gridlines": {"visible": False}})
        chart.set_y_axis({"name": y_label, "major_gridlines": {"visible": True,
                                                                     "line": {"color": "#E4EAF0"}}})
        chart.set_size({"width": 680, "height": max(310, rows * 22)})
        chart.set_chartarea({"border": {"none": True}, "fill": {"color": "#FFFFFF"}})
        chart.set_plotarea({"border": {"none": True}})
        ws.insert_chart(cell, chart, {"x_offset": 8, "y_offset": 4})


def _quality_value(quality, key):
    return quality[key] if quality['quality_available'] else None


def export_forecast(cfg: dict, result: dict) -> bytes:
    """Выгрузить показанную траекторию, не запуская новый расчёт или поиск."""
    from simulation_journal import history_rows

    output = BytesIO()
    with xlsxwriter.Workbook(output, {"in_memory": True}) as workbook:
        report = Report(workbook)
        first, last = result['baseline'][0], result['baseline'][-1]
        report.sheet('Сводка', [{
            'Сценарий': 'Текущий прогноз отрезка',
            'Мельница': cfg['mills'][0]['name'],
            'Наработка отрезка, ч': result['hours'],
            'Марка в начале': first['profile'], 'Марка в конце': last['profile'],
            'Выпуск за отрезок, т': last['production_t'] - first['production_t'],
            'Износ за отрезок, т': last['wear_cumulative_t'] - first['wear_cumulative_t'],
        }])
        _write_shift_sheets(report, cfg, None, result=result)
        report.sheet('Показатели', history_rows(result))
    return output.getvalue()


def export_excel(cfg: dict, run: dict, *, cancel_event=None) -> bytes:
    """Готовый .xlsx как bytes; подходит для st.download_button и Python CLI."""
    output = BytesIO()
    wb = xlsxwriter.Workbook(output, {"in_memory": True})
    report = Report(wb)
    try:
        start = (run.get("state_history") or [{}])[0]
        q0 = quality_at(config_at_time(cfg, 0.), start.get("cohorts") or initial_cohorts(cfg),
                        state=start.get("material_state"))
        q1 = quality_at(config_at_time(cfg, cfg["horizon_h"]), run["cohorts"],
                        state=run.get("material_state"))
        recommended = recommends(cfg, run)
        lab_wi,lab_wi_origin = lab_bond_from_config(cfg)

        summary = wb.add_worksheet("Сводка")
        summary.hide_gridlines(2)
        summary.merge_range("A1:F1", "Цементная мельница · Отдельный расчёт от начальной загрузки", report.title)
        summary.set_row(0, 35)
        summary.write_row("A3", ["Параметр", "Значение", "Пояснение / происхождение"], report.header)
        summary.set_row(2, 30)
        summary.set_column("A:A", 46)
        summary.set_column("B:B", 23)
        summary.set_column("C:C", 69)
        summary.freeze_panes(3, 0)
        inputs = [
            ("Производительность в начале, т/ч", q0["product_tph"], "Расчётный выпуск в начале периода"),
            ("Средняя производительность, т/ч", run["throughput"]["average_product_tph"], "Выпуск за период / часы"),
            ("Произведено за период, т", run["throughput"]["total_production_t"], "Сумма Q(t) × Δt"),
            ("Внутренний поток через мельницу, т/ч", run["throughput"]["mill_feed_tph"], "При возврате сепаратора"),
            ("Мощность, кВт", sum(m["power_kw"] for m in cfg["mills"]), "Из исходных параметров приводов"),
            ("Удельная энергия, кВт·ч/т", run["throughput"]["operating_specific_energy"], "Мощность / продукт"),
            ("F80 подачи, мкм", q1["f80_um"], "Расчёт из импортированного грансостава клинкера"),
            ("P80 продукта, мкм", _quality_value(q1, "p80_um"), "Расчёт из модельного состава продукта"),
            ("Wi лабораторный (Бонд), кВт·ч/т", lab_wi, lab_wi_origin),
            ("Wi эксплуатационный, кВт·ч/т", q1["operating_wi_kwh_t"], "Оценка по мощности, Q, F80, P80; НЕ лабораторный Bond Wi"),
            ("Наработка, ч", cfg["horizon_h"], "Состояние на конец горизонта"),
            ("Базовый износ, г/т", cfg["wear_g_t"], "По импортированной истории" if cfg.get("wear_calibrated") else "Демонстрационное значение, не измерение"),
            ("Показатель закона износа Δ", cfg["delta"], "0 — поверхность; 1 — модель d³"),
            ("Относительная абразивность", cfg["abrasion_factor"], "Нужна калибровка на данных предприятия"),
            ("Масса исходной загрузки, т", run["initial_media_t"], "По размерам и загрузке"),
            ("Потеря массы за период, т", run["total_wear_t"], "Результат численной интеграции"),
            ("R0.08 в начале, %", _quality_value(q0, "r008"), "Модель, не лабораторное измерение"),
            ("R0.08 в конце, %", _quality_value(q1, "r008"), "Модель, не лабораторное измерение"),
            ("R0.045 в конце, %", _quality_value(q1, "r0045"), "Модель, не лабораторное измерение"),
            ("Блейн-прокси, см²/г", _quality_value(q1, "blaine_proxy"), "Эмпирический индикатор, не лабораторное измерение"),
        ]
        for idx, (name, value, note) in enumerate(inputs, 3):
            summary.write_string(idx, 0, name)
            if value is None:
                summary.write_string(idx, 1, "нет данных")
            else:
                summary.write_number(idx, 1, float(value), report.input)
            summary.write_string(idx, 2, note)
        base = 3 + len(inputs) + 2
        summary.write_string(base, 0, "Расчётный удельный расход по периоду, г/т")
        # 0-based: B4 -> выпуск Q, B8 -> наработка, B13 -> масса износа, т
        # Прямой расчёт вместо ссылки на фиксированные строки (список сводки изменяется).
        production=run["throughput"]["total_production_t"]
        actual_g_t=run["total_wear_t"]*1_000_000/production if production>0 else 0
        summary.write_number(base,1,actual_g_t,report.emphasis)
        summary.merge_range(base + 2, 0, base + 2, 5,
                            "Примечание: прогнозные графики — результаты расчёта, не данные АСУ ТП.")
        summary.set_row(base + 2, 29)

        hist = run["rows"]
        wsh, wcols, wend = report.sheet("Износ_во_времени", hist,
            {"hours": 17, "production_t": 19, "loss_t": 16, "total_media_t": 20})
        loss_col=wcols.index("loss_t")
        mass_col=wcols.index("total_media_t")
        q_col=wcols.index("Производительность, т/ч")
        prod_col=wcols.index("production_t")
        report.line(wsh, "Кумулятивная потеря массы, т", 0, [(loss_col, "Износ, т")], wend,
                    "P2", y_label="т")
        report.line(wsh, "Масса мелющих тел, т", 0, [(mass_col, "Остаток, т")], wend,
                    "P21", y_label="т")
        report.line(wsh, "Производительность во времени, т/ч", 0, [(q_col, "Подача Q")], wend,
                    "P59", y_label="т/ч")
        rate_idx=len(wcols)
        wsh.write(0,rate_idx,"Удельный расход интервала, г/т",report.header)
        wsh.set_column(rate_idx,rate_idx,31,report.numeric)
        loss_letter=xl_col_to_name(loss_col)
        prod_letter=xl_col_to_name(prod_col)
        for excel_row in range(3,wend+1):
            wsh.write_formula(excel_row-1,rate_idx,
                f"=IFERROR(({loss_letter}{excel_row}-{loss_letter}{excel_row-1})*1000000/"
                f"({prod_letter}{excel_row}-{prod_letter}{excel_row-1}),0)",report.numeric)
        report.line(wsh,"Удельный расход по шагам, г/т",0,[(rate_idx,"г/т")],wend,
                    "P78",y_label="г/т")

        diam = run.get("diameter_history", [])
        if diam:
            sh, cols, n = report.sheet("Диаметры_во_времени", diam)
            report.line(sh, "Уменьшение диаметра по фракциям, мм", 0,
                        [(i, cols[i]) for i in range(1, min(len(cols), 5))], n,
                        "Q2", y_label="мм")
        fractions = run.get("fraction_mass_history", [])
        if fractions:
            sh, cols, n = report.sheet("Масса_фракций_по_времени", fractions)
            report.line(sh, "Масса отдельных фракций, т", 0,
                        [(i, cols[i]) for i in range(1, min(len(cols), 5))], n,
                        "Q2", y_label="т")
        coeff = run.get("coefficient_history", [])
        if coeff:
            sh, cols, n = report.sheet("Износ_по_фракциям_г_т", coeff)
            report.line(sh, "Удельный износ отдельных фракций, г/т", 0,
                        [(i, cols[i]) for i in range(1, min(len(cols), 5))], n,
                        "Q2", y_label="г/т")
            if "Вся загрузка, г/т" in cols:
                report.line(sh, "Суммарный расход мелющих тел, г/т", 0,
                    [(cols.index("Вся загрузка, г/т"), "Суммарно")], n, "Q22", y_label="г/т")

        report.sheet("Фракции_износ", run["cohort_results"])
        report.sheet("Догрузка", recommended or [{"Состояние": "Догрузка пока не требуется"}])

        quality = [
            {"Наработка, ч": hour, "R0.08, %": _quality_value(q, "r008"),
             "R0.045, %": _quality_value(q, "r0045"),
             "Блейн-прокси, см²/г": _quality_value(q, "blaine_proxy")}
            for hour, q in ((0., q0), (hist[-1]["hours"], q1))
        ]
        sh, cols, n = report.sheet("Тонкость_во_времени", quality)
        if n > 2:
            report.line(sh, "Полные остатки во времени, %", 0,
                [(1, "R0.08"), (2, "R0.045")], n, "F2", y_label="%")

        probes = q1["samples"]
        sh, cols, n = report.sheet("Диаграмма_помола", probes)
        if n > 2:
            x = cols.index("Расстояние по камерам, м") if "Расстояние по камерам, м" in cols else 1
            series = [(cols.index(f"R{x:g}, %"),f"R{x:g}") for x in cfg.get("sieves_mm",[.08,.045]) if f"R{x:g}, %" in cols][:8]
            report.line(sh, "Полные остатки по длине камер", x, series, n,
                        "N2", x_label="Расстояние, м", y_label="%")

        geometry = []
        for drum, mill in enumerate(cfg["mills"], 1):
            for chamber, ch in enumerate(mill["chambers"], 1):
                geometry.append({"Барабан": drum, "Название": mill.get("name", "Мельница"),
                                 "Диаметр барабана, м": mill["diameter_m"],
                                 "Внутренний диаметр камеры, м":ch.get("diameter_m",mill["diameter_m"]),
                                 "Длина барабана, м": mill["length_m"],
                                 "Камера": chamber, "Длина камеры, м": ch["length_m"],
                                 "Обороты, об/мин": mill["rpm"],
                                 "Мощность, кВт": mill["power_kw"]})
        report.sheet("Геометрия", geometry)
        sources = [
            {"Раздел": "Закон износа", "Источник": "Austin & Klimpel, Powder Technology (1985)", "URL": "https://www.sciencedirect.com/science/article/pii/0032591085800267"},
            {"Раздел": "Износ цементной мельницы", "Источник": "Çolak et al., Powder Technology (2018)", "URL": "https://www.sciencedirect.com/science/article/pii/S0032591017309130"},
            {"Раздел": "GMCR, г/т", "Источник": "FLSmidth KPI handbook", "URL": "https://www.cementbook.com/downloads/tech/gen/fls_kpi_handbook.pdf"},
            {"Раздел": "Удельная энергия", "Источник": "SMC Testing / GMG", "URL": "https://www.smctesting.com/about/publications?file=publication_file&id=197&task=download"},
            {"Раздел": "Параметры АСУ ТП", "Источник": "Industrial cement mill dataset (2025)", "URL": "https://pmc.ncbi.nlm.nih.gov/articles/PMC12117027/"},
            {"Раздел": "Осевой тест", "Источник": "Cement Mill Axial Test", "URL": "https://www.thecementgrindingoffice.com/Preview.pdf"},
        ]
        report.sheet("Источники", sources, {"URL": 70, "Источник": 47})
        _write_production_sheets(wb, report, cfg, run, q1, cancel_event)
        _write_shift_sheets(report, cfg, cancel_event)
    finally:
        wb.close()
    return output.getvalue()


def _write_production_sheets(wb, report, cfg, run, final_quality, cancel_event):
    profile = profile_name(cfg)
    q = run['rows'][-1]['Производительность, т/ч']
    checks = assessments(cfg, final_quality, q)
    check_rows = [{
        'Показатель': r['label'], 'Прогноз': r['value']
        if r['key'] == 'throughput' or final_quality['quality_available'] else None,
        'Минимум': r['minimum'], 'Максимум': r['maximum'],
        'Соответствие': 'ДА' if r['ok'] else 'НЕТ',
        'Тип требования': 'Технологическая карта / уставка' if r['key'] != 'throughput'
                            else 'Заданный минимум выпуска',
    } for r in checks]
    report.sheet('Нормы_и_выпуск', check_rows)

    load = starting_media(cfg)
    sh, cols, end_row = report.sheet('Начальная_загрузка', load)
    if load:
        sh.write(end_row + 1, 0, 'ИТОГО, т', report.emphasis)
        sh.write_number(end_row + 1, cols.index('Начальная масса, т'),
                        sum(r['Начальная масса, т'] for r in load), report.emphasis)
        sh.write(end_row + 3, 0, 'Количество тел целое, масса приведена к нему; округление half-up при вводе тонн.')

    plan = plan_reload(cfg, run, cancelled=cancel_event.is_set if cancel_event is not None else None)
    plan_rows = []
    for media in plan['rows']:
        count = piece_count(media, media['initial_t'])
        plan_rows.append({'Камера': media['chamber'], 'Тип': media['type'],
                          'Материал': media['material'], 'Ø, мм': media['diameter_mm'],
                          'L/D': media['aspect'], 'Догрузить, т': media['initial_t'],
                          'Количество, шт': count})
    if not plan_rows:
        plan_rows = [{'Состояние': 'Нулевой расчётный объём / отсутствует допустимый сценарий'}]
    sh, _, end = report.sheet('План_догрузки_к_концу', plan_rows)
    sh.write(end + 2, 0, 'Технологическая карта: ' + profile)
    sh.write(end + 3, 0, 'Решение: ' + plan['status'])
    sh.write(end + 4, 0, 'Всего, т:')
    sh.write_number(end + 4, 1, plan['total_t'])
    sh.write(end + 5, 0, 'План на конец горизонта. Предел подачи зависит от состояния загрузки.')
    sh.write(end + 6, 0, 'Без подтверждения лаборатории и калибровки модель не удостоверяет качество цемента.')

    # Аналог заводской схемы: проба/точка, место, секции каждого сита.
    sieve_sizes = sorted(cfg.get('sieves_mm', SIEVES), reverse=True)
    samples = final_quality['samples']
    ws = wb.add_worksheet('Пробы_по_длине')
    ws.hide_gridlines(2)
    ws.freeze_panes(4, 3)
    ws.set_column(0, 0, 12)
    ws.set_column(1, 1, 20)
    ws.set_column(2, 2, 15)
    ws.set_column(3, 3 + 3*len(sieve_sizes)-1, 21)
    last_col = 2 + 3*len(sieve_sizes)
    ws.merge_range(0, 0, 0, max(last_col, 4),
                   'ДИАГРАММА ПОМОЛА · расчётное распределение по длине', report.title)
    ws.set_row(0, 36)
    ws.merge_range(1, 0, 1, max(last_col, 4),
                   'Форма по образцам производства; веса проб не измерялись, поэтому ячейки «г» пустые.')
    ws.merge_range(2, 0, 3, 0, '№ пробы', report.header)
    ws.merge_range(2, 1, 3, 1, 'Место, м', report.header)
    ws.merge_range(2, 2, 3, 2, 'Камера', report.header)
    for i, size in enumerate(sieve_sizes):
        first = 3 + 3*i
        ws.merge_range(2, first, 2, first+2, f'Сито № {size:g} мм', report.header)
        for k, title in enumerate(('Остаток, г (не измер.)',
                                   'Фракц. остаток, %', 'Полный остаток, %')):
            ws.write(3, first+k, title, report.header)
    ws.set_row(2, 26)
    ws.set_row(3, 42)
    for idx, row in enumerate(samples):
        r = idx + 4
        ws.write_number(r, 0, idx+1, report.numeric)
        ws.write_number(r, 1, row['Расстояние по камерам, м'], report.numeric)
        ws.write_number(r, 2, row.get('Камера', 1), report.numeric)
        prev = 0.0
        for j, size in enumerate(sieve_sizes):
            # R(s) -- полный (кумулятивный) остаток на данном сите.
            value = row[f'R{size:g}, %']
            if value is None:
                prev = None
                continue
            total = max(0.0, min(100.0, value))
            if prev is not None:
                ws.write_number(r, 3 + 3*j + 1, max(0.0, total - prev), report.numeric)
            ws.write_number(r, 3 + 3*j + 2, total, report.numeric)
            prev = total
    if samples:
        ws.autofilter(3, 0, len(samples) + 3, last_col)
    ws.write(5 + len(samples), 0, 'Раздел камер:')
    ws.write(5 + len(samples), 1, cfg['mills'][0]['chambers'][0]['length_m'])
    ws.write(6 + len(samples), 0, 'Профиль:')
    ws.write(6 + len(samples), 1, profile)
    ws.write(7 + len(samples), 0, 'Проверка проводится по расчётным значениям, а не по протоколу физиспытаний.')


def _write_shift_sheets(report, cfg, cancel_event, *, result=None):
    # Старые конфигурации до внедрения смен не содержат календаря работы.
    # Не подменяем его вымышленными днями и не обрезаем производственный график Q(t).
    if 'simulation_days' not in cfg or 'simulation_hours_per_day' not in cfg:
        profile=profile_name(cfg)
        note='Не рассчитано: для сравнения смен задайте дни и часы работы в интерфейсе.'
        report.sheet('Симуляция_смен', [{'Состояние':note}])
        report.sheet('Коррекция_загрузки', [{'Состояние':note}])
        report.sheet('Границы_цемента', [
            {'Профиль':profile,'Показатель':key,
             'Минимум':bound.get('min'),'Максимум':bound.get('max'),
             'Тип':'Технологическая карта из HTML (не ГОСТ)'}
            for key,bound in PROFILES[profile].items()
        ] or [{'Профиль':profile,'Показатель':'Нет ограничений'}])
        return
    if result is None:
        result=simulate_operation_timeline(cfg, optimize=True, observations=85, cancel_event=cancel_event)
    baseline=result['baseline']
    improved={round(row['hour'],8):row for row in (result.get('optimized') or [])}
    rows=[]
    for b in baseline:
        a=improved.get(round(b['hour'],8))
        rows.append({
            'Наработка, ч':b['hour'],
            'Рабочий день / час':operation_day(b['hour'],result['hours_per_day']),
            'R0,08 без':_quality_value(b, 'r008'), 'R0,08 после':_quality_value(a, 'r008') if a else None,
            'R0,045 без':_quality_value(b, 'r0045'), 'R0,045 после':_quality_value(a, 'r0045') if a else None,
            'Блейн без (модель)':_quality_value(b, 'blaine_proxy'),
            'Блейн после (модель)':_quality_value(a, 'blaine_proxy') if a else None,
            'Q, т/ч':b['throughput'],
            'Без операции в норме':b['ok'],
            'После операции в норме':a['ok'] if a else None,
        })
    ws,cols,last=report.sheet('Симуляция_смен',rows)
    if len(rows)>1:
        for name,src,dst,place,units in (
            ('R0,08','R0,08 без','R0,08 после','O2','%'),
            ('R0,045','R0,045 без','R0,045 после','O22','%'),
            ('Блейн (прокси)','Блейн без (модель)','Блейн после (модель)','O42','см²/г')):
            traces=[(cols.index(src),'Без операции')]
            if improved:
                traces.append((cols.index(dst),'После операции'))
            report.line(ws,name+': сравнение',0,traces,last,cell=place,y_label=units)
    table = []
    for act in result['actions']:
        r=act['target']
        pcs=int(act['pieces'])
        table.append({'Состояние':result['status'],
                'Операция':'Догрузка' if act['direction']=='add' else 'Выгрузка',
                'Час работы':act['hour'],
                'День / час':operation_day(act['hour'],result['hours_per_day']),
                'Камера':r['chamber'],'Тип':r['type'],
                'Материал':r['material'],'Диаметр, мм':r['diameter_mm'],
                'Масса, т':act['tons'],'Количество, шт':pcs,
                'В пределах целей после, ч':act['valid_hours']})
    if not table:
        table = [{'Состояние':result['status'],'Операция':'Нет'}]
    ws,_,last=report.sheet('Коррекция_загрузки',table)
    ws.write(last+2,0,'Источник диапазонов: сохранённый HTML; технологические цели, не обязательные требования ГОСТ.')
    ws.write(last+3,0,'Надёжность: модель не прошла полную заводскую калибровку; Блейн расчётный.')
    ws.write(last+4,0,'Фактический выпуск рассчитан по материальному балансу с учётом предела подачи по загрузке.')
    ws.write(last+5,0,'Нормативы проверяются по дискретным контрольным точкам, а не в непрерывном времени.')
    ws.write(last+6,0,f'Проверено вариантов операций: {result["evaluated"]}')
    ws, _, last = report.sheet('Границы_цемента', [
        {'Профиль':result['profile'],'Показатель':key,
         'Минимум':bound.get('min'),'Максимум':bound.get('max'),
         'Тип':'Технологическая карта из HTML (не ГОСТ)'}
        for key,bound in PROFILES[result['profile']].items()
    ] or [{'Профиль':result['profile'],'Показатель':'Нет ограничений'}])
    # История событий с рабочим часом и днём наработки.
    for sheet,key in (('Изменения_цемента','cement_changes'),
                      ('Изменения_тел','media_changes'),
                      ('Изменения_параметров','parameter_changes')):
        entries=result.get(key,[])
        report.sheet(sheet,entries if entries else [{'Состояние':'Изменений нет'}])
