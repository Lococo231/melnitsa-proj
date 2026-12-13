use crate::{
    config::{Config, Direction, Event},
    files,
    model::{self, EDGES},
    timeline::{Recommendation, Row, Segment, TARGET_LABELS},
};
use anyhow::{Context, Result, bail, ensure};
use rust_xlsxwriter::{Format, Workbook, Worksheet};
use serde_json::{Map, Value, json};
use std::path::Path;
use std::sync::atomic::{AtomicBool, Ordering};

#[derive(Clone, Copy, PartialEq, Eq)]
pub enum Section {
    Segments,
    Details,
    Status,
    Recommendations,
    Samples,
    InitialMedia,
    History,
    Configuration,
}

impl Section {
    pub const ALL: [Self; 8] = [
        Self::Segments,
        Self::Details,
        Self::Status,
        Self::Recommendations,
        Self::Samples,
        Self::InitialMedia,
        Self::History,
        Self::Configuration,
    ];
    pub fn label(self) -> &'static str {
        match self {
            Self::Segments => "Журнал симуляций",
            Self::Details => "Снимки и планы отрезков",
            Self::Status => "Результат проверки режима",
            Self::Recommendations => "Рекомендации",
            Self::Samples => "Пробы и грансостав по метражам",
            Self::InitialMedia => "Начальная загрузка",
            Self::History => "История показателей и операций",
            Self::Configuration => "Конфигурация",
        }
    }
    fn key(self) -> &'static str {
        match self {
            Self::Segments => "segments",
            Self::Details => "segment_details",
            Self::Status => "sim_status",
            Self::Recommendations => "recommendations",
            Self::Samples => "sample_table",
            Self::InitialMedia => "start_table",
            Self::History => "journal_tables",
            Self::Configuration => "current_config",
        }
    }
}

pub struct Data<'a> {
    pub cfg: Option<&'a Config>,
    pub current: Option<&'a Row>,
    pub segments: &'a [Segment],
    pub predecessor: Option<&'a Segment>,
    pub recommendation: Option<&'a Recommendation>,
    pub title: &'a str,
}

pub fn save(path: &Path, sections: &[Section], data: &Data<'_>, cancel: &AtomicBool) -> Result<()> {
    ensure!(!sections.is_empty(), "Выберите хотя бы один раздел");
    let payload = payload(sections, data, cancel)?;
    let suffix = path
        .extension()
        .and_then(|s| s.to_str())
        .unwrap_or_default();
    if suffix.eq_ignore_ascii_case("json") {
        files::atomic_output(path, |file| {
            active(cancel)?;
            let mut writer = std::io::BufWriter::new(file);
            serde_json::to_writer(&mut writer, &payload)?;
            std::io::Write::flush(&mut writer)?;
            active(cancel)
        })
    } else if suffix.eq_ignore_ascii_case("xlsx") {
        write_xlsx(path, &payload, cancel)
    } else {
        bail!("Укажите расширение .xlsx или .json");
    }
}

fn active(cancel: &AtomicBool) -> Result<()> {
    ensure!(!cancel.load(Ordering::Relaxed), "Экспорт отменён");
    Ok(())
}

fn payload(
    sections: &[Section],
    data: &Data<'_>,
    cancel: &AtomicBool,
) -> Result<Map<String, Value>> {
    let mut out = Map::new();
    out.insert(
        "created_at".into(),
        chrono::Local::now()
            .to_rfc3339_opts(chrono::SecondsFormat::Secs, false)
            .into(),
    );
    out.insert(
        "selected".into(),
        json!(sections.iter().map(|s| s.key()).collect::<Vec<_>>()),
    );
    out.insert("journal_title".into(), data.title.into());
    for &section in sections {
        active(cancel)?;
        let value = match section {
            Section::Segments => Value::Array(
                data.segments
                    .iter()
                    .enumerate()
                    .map(|(i, s)| segment_header(i, s))
                    .collect(),
            ),
            Section::Details => {
                let mut details = Vec::new();
                let mut predecessor = data.predecessor;
                for (i, segment) in data.segments.iter().enumerate() {
                    active(cancel)?;
                    let mut row = segment_header(i, segment);
                    row["snapshot"] = serde_json::to_value(&segment.config)?;
                    row["plan"] = plan(segment, predecessor);
                    details.push(row);
                    predecessor = Some(segment);
                }
                Value::Array(details)
            }
            Section::Status => {
                let segment = data
                    .segments
                    .last()
                    .context("Рассчитайте отрезок перед выгрузкой режима")?;
                let failure = segment.rows.iter().find(|row| !row.compliant());
                let (message, hour, violations) = failure.map_or_else(
                    || ("В контрольных точках отклонений от целей нет", None, vec![]),
                    |row| {
                        (
                            "Обнаружено отклонение от технологических целей",
                            Some(row.hour),
                            violations(row),
                        )
                    },
                );
                json!([{"Результат проверки": message, "Первое отклонение, ч": hour, "Показатели": violations}])
            }
            Section::Recommendations => recommendations(
                data.recommendation
                    .context("Выполните подбор плана перед выгрузкой")?,
                data.segments.last(),
            ),
            Section::Samples => {
                let cfg = data.cfg.context("Нет сит для выбранного среза")?;
                let row = data
                    .current
                    .context("Дождитесь расчёта текущего среза перед экспортом")?;
                ensure!(
                    !row.quality.points.is_empty(),
                    "В выбранном срезе нет пространственных точек"
                );
                out.insert("sample_hour".into(), row.hour.into());
                let (sample_table, granulometry) = samples(row, cfg);
                out.insert("granulometry".into(), Value::Array(granulometry));
                Value::Array(sample_table)
            }
            Section::InitialMedia => {
                initial_media(data.cfg.context("Нет конфигурации для исходной загрузки")?)?
            }
            Section::History => {
                let first = data.segments.first().context("Нет отрезков для журнала")?;
                let r = first.rows.first().context("Нет начального состояния")?;
                let mill = r
                    .machine
                    .clone()
                    .unwrap_or_else(|| first.mill_at(r.hour, data.predecessor));
                let pieces = r
                    .quality
                    .chambers
                    .iter()
                    .map(|ch| ch.pieces as u128)
                    .sum::<u128>();
                let mass = r
                    .archived_media_t
                    .unwrap_or_else(|| r.quality.chambers.iter().map(|ch| ch.mass_t).sum::<f64>());
                let pieces = r.archived_pieces.or_else(|| {
                    (pieces > 0 || mass == 0.).then_some(pieces.min(u64::MAX as u128) as u64)
                });
                out.insert("journal_initial".into(), json!([{
                    "Состояние": "Начало работы", "Час": r.hour, "Марка цемента": r.cement.profile,
                    "Производительность, т/ч": r.quality.product_tph, "Масса мелющих тел, т": mass,
                    "Количество, шт": pieces, "Обороты, об/мин": mill.rpm, "Диаметр барабана, м": mill.diameter_m,
                }]));
                history(data.segments, r, cancel)?
            }
            Section::Configuration => {
                let mut cfg = data.cfg.context("Нет конфигурации для выгрузки")?.clone();
                cfg.horizon_h = cfg.end();
                cfg.validate()?;
                serde_json::to_value(cfg)?
            }
        };
        out.insert(section.key().into(), value);
    }
    Ok(out)
}

fn segment_header(i: usize, s: &Segment) -> Value {
    json!({
        "index": i + 1,
        "cement": s.final_state.cement.profile,
        "duration": format!("{} ч · {} × {} ч", s.hours(), s.config.simulation_days, s.config.simulation_hours_per_day),
        "timestamp": s.recorded_at,
    })
}

fn plan(segment: &Segment, previous: Option<&Segment>) -> Value {
    let mut loads = Vec::new();
    let mut feed = Vec::new();
    let mut parameters = Vec::new();
    let mut cement = Vec::new();
    let mut media = Vec::new();
    for event in segment.plan_events(previous) {
        match event {
            Event::Reload(e) => loads.push(e),
            Event::Feed(e) => feed.push(e),
            Event::Parameter(e) => parameters.push(e),
            Event::Cement(e) => cement.push(e),
            Event::Media(e) => media.push(e),
        }
    }
    json!({"manual_reloads": loads, "throughput_schedule": feed, "parameter_events": parameters,
        "cement_events": cement, "media_events": media})
}

fn violations(row: &Row) -> Vec<&'static str> {
    row.violations
        .iter()
        .zip(TARGET_LABELS)
        .filter(|(failed, _)| **failed)
        .map(|(_, label)| label)
        .collect()
}

fn recommendations(recommendation: &Recommendation, baseline: Option<&Segment>) -> Value {
    if recommendation.actions.is_empty() {
        return json!([{"Результат": recommendation.empty_status(baseline), "Проверено сценариев": recommendation.evaluated}]);
    }
    Value::Array(recommendation.actions.iter().map(|a| {
        json!({
            "Час наработки": a.hour, "Камера": a.target.chamber,
            "Операция": if a.direction == Direction::Add { "Догрузка" } else { "Выгрузка" },
            "Тип": a.target.shape.label(), "Материал": a.target.material.label(), "Ø, мм": a.target.diameter_mm,
            "L/D": a.target.aspect, "Количество, шт": a.pieces, "Масса кандидата, т": a.tons,
            "Начало соответствия, ч": recommendation.valid_from, "Период соответствия, ч": recommendation.duration,
            "Проверено сценариев": recommendation.evaluated,
        })
    }).collect())
}

fn samples(r: &Row, cfg: &Config) -> (Vec<Value>, Vec<Value>) {
    let mut samples = Vec::new();
    let mut granulometry = Vec::new();
    for (i, point) in r.quality.points.iter().enumerate() {
        let mut sample = json!({"Точка": i + 1, "Расстояние по камерам, м": point.position_m, "Камера": point.chamber});
        for &sieve in &cfg.sieves_mm {
            let key = format!("R{sieve}, %").replacen('.', ",", 1);
            sample[key] = json!(
                point
                    .fractions
                    .as_ref()
                    .map(|composition| model::residue(composition, sieve))
            );
        }
        let mut classes = json!({"Камера": point.chamber, "Метраж от входа, м": point.position_m});
        for (i, w) in EDGES.windows(2).enumerate() {
            classes[format!("{}–{} мм, %", w[1], w[0])] =
                json!(point.fractions.map(|a| a[i] * 100.));
        }
        classes["Сумма, %"] = json!(point.fractions.map(|a| a.iter().sum::<f64>() * 100.));
        samples.push(sample);
        granulometry.push(classes);
    }
    (samples, granulometry)
}

fn initial_media(cfg: &Config) -> Result<Value> {
    let rows = cfg.media.iter().map(|r| {
        let pieces = r.pieces(r.initial_t)?;
        Ok(json!({"Камера": r.chamber, "Тип": r.shape.label(), "Материал": r.material.label(),
            "Ø, мм": r.diameter_mm, "L/D": r.aspect, "Задано, т": r.initial_t,
            "Начальная масса, т": pieces as f64 * r.piece_mass(r.diameter_mm) / 1000., "Количество, шт": pieces}))
    }).collect::<Result<Vec<_>>>()?;
    Ok(Value::Array(rows))
}

fn history(segments: &[Segment], first: &Row, cancel: &AtomicBool) -> Result<Value> {
    let mut readings = Vec::new();
    let (mut cement, mut media, mut parameters) = (Vec::new(), Vec::new(), Vec::new());
    let mut offset = 0.;
    let mut days = 0;
    for segment in segments {
        active(cancel)?;
        for row in &segment.rows {
            let q = &row.quality;
            readings.push(json!({
                "Наработка, ч": offset + row.hour, "Марка цемента": row.cement.profile,
                "До конца перехода, ч": row.cement.remaining_h, "Доли марок": row.cement.shares,
                "R0,08, %": q.r008, "R0,045, %": q.r0045, "Блейн расч., см²/г": q.blaine,
                "Качество определено": q.r008.is_some(),
                "Заданная подача, т/ч": q.requested_tph, "Ограничение загрузки, т/ч": q.charge_tph,
                "Фактическая подача, т/ч": q.actual_feed_tph, "Выпуск, т/ч": q.product_tph,
                "Выпуск за период, т": row.produced_t - first.produced_t, "Износ за период, т": row.wear_t - first.wear_t,
                "Запас, т": q.material_t, "Засорение, %": q.clog.map(|v| v * 100.),
                "Проход перегородки, т/ч": q.screen_tph, "Отклонения": violations(row),
            }));
        }
        for change in &segment.changes {
            let mut row = Value::Object(change.fields.clone());
            row["Час наработки"] = (change.hour + offset).into();
            let shift = segment.config.simulation_hours_per_day;
            let shifts = change.hour / shift;
            let near = shifts.round();
            let boundary =
                if crate::config::hour_key(near * shift) == crate::config::hour_key(change.hour) {
                    near
                } else {
                    shifts.ceil()
                };
            let position = boundary.max(1.) as usize - 1;
            let within = (change.hour - position as f64 * shift).clamp(0., shift);
            row["День / час"] = format!(
                "день {}, час {within:.2} из {shift:.2}",
                days + position + 1
            )
            .into();
            if row.get("Операция").is_none() {
                row["Операция"] = change.operation.clone().into();
            }
            row["Параметры"] = change.detail.clone().into();
            match change.operation.as_str() {
                "Смена марки" => cement.push(row),
                "Догрузка" | "Выгрузка" | "Мелющие тела" => {
                    media.push(row)
                }
                _ => parameters.push(row),
            }
        }
        offset += segment.hours();
        days += usize::from(segment.config.simulation_days);
    }
    Ok(Value::Object(Map::from_iter([
        ("cement".into(), Value::Array(cement)),
        ("media".into(), Value::Array(media)),
        ("parameter".into(), Value::Array(parameters)),
        ("Показатели".into(), Value::Array(readings)),
    ])))
}

fn write_xlsx(path: &Path, payload: &Map<String, Value>, cancel: &AtomicBool) -> Result<()> {
    let mut book = Workbook::new();
    let parent = path
        .parent()
        .filter(|p| !p.as_os_str().is_empty())
        .unwrap_or(Path::new("."));
    book.set_tempdir(parent)?;
    let heading = Format::new().set_bold();
    let mut summary = json!({
        "Дата экспорта": payload["created_at"], "Источник": payload["journal_title"], "Разделы": payload["selected"],
    });
    if let Some(hour) = payload.get("sample_hour") {
        summary["Час пространственного среза"] = hour.clone();
    }
    table(&mut book, &heading, "Сводка", &[summary], cancel)?;
    for (key, name) in [
        ("segments", "Журнал симуляций"),
        ("sim_status", "Результат режима"),
        ("recommendations", "Рекомендации"),
        ("sample_table", "Таблица проб"),
        ("granulometry", "Грансостав по метражам"),
        ("start_table", "Начальная загрузка"),
        ("journal_initial", "Исходное состояние"),
    ] {
        if let Some(rows) = payload.get(key).and_then(Value::as_array) {
            table(&mut book, &heading, name, rows, cancel)?;
        }
    }
    if let Some(history) = payload.get("journal_tables").and_then(Value::as_object) {
        for (key, rows) in history {
            let label = match key.as_str() {
                "cement" => "Смены марки",
                "media" => "Догрузки и выгрузки",
                "parameter" => "Изменения режима",
                _ => "Показатели",
            };
            table(
                &mut book,
                &heading,
                label,
                rows.as_array().context("Некорректная таблица журнала")?,
                cancel,
            )?;
        }
    }
    if let Some(config) = payload.get("current_config") {
        configuration(
            &mut book,
            &heading,
            "Текущая конфигурация",
            config,
            None,
            cancel,
        )?;
    }
    if let Some(details) = payload.get("segment_details").and_then(Value::as_array) {
        if details.len() <= 32 {
            for (i, segment) in details.iter().enumerate() {
                configuration(
                    &mut book,
                    &heading,
                    &format!("Симуляция {}", i + 1),
                    &segment["snapshot"],
                    Some(&segment["plan"]),
                    cancel,
                )?;
            }
        } else {
            // The XLSX writer keeps a temporary file for each worksheet until the save ends.
            let table = book
                .add_worksheet_with_constant_memory()
                .set_name("Снимки и планы")?;
            table.set_freeze_panes(1, 0)?;
            table.write_row_with_format(0, 0, ["Отрезок", "Параметр", "Значение"], &heading)?;
            table.set_column_width(2, 72.)?;
            let mut row = 1;
            for (i, segment) in details.iter().enumerate() {
                active(cancel)?;
                for (parameter, value) in
                    configuration_rows(&segment["snapshot"], Some(&segment["plan"]))?
                {
                    table.write_number(row, 0, (i + 1) as f64)?;
                    table.write_string(row, 1, parameter)?;
                    table.write_string(row, 2, value)?;
                    row += 1;
                }
            }
        }
    }
    files::atomic_output(path, |file| {
        active(cancel)?;
        book.save_to_writer(file)?;
        active(cancel)
    })
}

fn table(
    book: &mut Workbook,
    heading: &Format,
    name: &str,
    rows: &[Value],
    cancel: &AtomicBool,
) -> Result<()> {
    active(cancel)?;
    let sheet = book.add_worksheet_with_constant_memory().set_name(name)?;
    sheet.set_freeze_panes(1, 0)?;
    if rows.is_empty() {
        sheet.write_string_with_format(0, 0, "Состояние", heading)?;
        sheet.write_string(1, 0, "Нет данных")?;
        return Ok(());
    }
    let mut columns = Vec::new();
    for row in rows.iter().filter_map(Value::as_object) {
        for key in row.keys() {
            if !columns.contains(&key) {
                columns.push(key);
            }
        }
    }
    columns.sort_by_key(|key| {
        [
            "index",
            "Точка",
            "Наработка, ч",
            "Час наработки",
            "Камера",
            "Расстояние по камерам, м",
            "Метраж от входа, м",
        ]
        .iter()
        .position(|&s| s == key.as_str())
        .unwrap_or(usize::MAX)
    });
    for (i, key) in columns.iter().enumerate() {
        sheet.write_string_with_format(0, i as u16, key.as_str(), heading)?;
        let width = if matches!(key.as_str(), "Значение" | "Параметры") {
            72.
        } else {
            (key.chars().count() + 3).clamp(14, 38) as f64
        };
        sheet.set_column_width(i as u16, width)?;
    }
    for (i, row) in rows.iter().enumerate() {
        if i % 256 == 0 {
            active(cancel)?;
        }
        for (j, key) in columns.iter().enumerate() {
            if let Some(value) = row.get(key.as_str()) {
                write_cell(sheet, (i + 1) as u32, j as u16, value)?;
            }
        }
    }
    Ok(())
}

fn write_cell(sheet: &mut Worksheet, row: u32, col: u16, v: &Value) -> Result<()> {
    if let Some(n) = v.as_f64() {
        sheet.write_number(row, col, n)?;
    } else if let Some(b) = v.as_bool() {
        sheet.write_boolean(row, col, b)?;
    } else if !v.is_null() {
        let text = v.as_str().map_or_else(|| v.to_string(), str::to_owned);
        ensure!(
            text.encode_utf16().count() <= 32767,
            "Значение слишком длинное для Excel. Выберите JSON."
        );
        sheet.write_string(row, col, text)?;
    }
    Ok(())
}

fn configuration(
    book: &mut Workbook,
    heading: &Format,
    name: &str,
    cfg: &Value,
    plan: Option<&Value>,
    cancel: &AtomicBool,
) -> Result<()> {
    let rows = configuration_rows(cfg, plan)?
        .into_iter()
        .map(|(key, value)| json!({"Параметр": key, "Значение": value}))
        .collect::<Vec<_>>();
    table(book, heading, name, &rows, cancel)
}

fn configuration_rows(cfg: &Value, plan: Option<&Value>) -> Result<Vec<(String, String)>> {
    let mut rows = Vec::new();
    let mut append = |key: &str, value: &Value| {
        let text = if value.is_null() {
            String::new()
        } else {
            value
                .as_str()
                .map_or_else(|| value.to_string(), str::to_owned)
        };
        let chars: Vec<_> = text.chars().collect();
        if chars.len() <= 16000 {
            rows.push((key.into(), text));
        } else {
            for (i, chunk) in chars.chunks(16000).enumerate() {
                rows.push((format!("{key} (часть {})", i + 1), chunk.iter().collect()));
            }
        }
    };
    for (key, value) in cfg
        .as_object()
        .context("Некорректный снимок конфигурации")?
    {
        append(key, value);
    }
    if let Some(plan) = plan {
        append("План отрезка", plan);
    }
    Ok(rows)
}
