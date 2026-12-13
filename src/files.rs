use crate::config::{Config, SIEVES};
use crate::model::{self, EDGES};
use crate::timeline::{self, Segment};
use anyhow::{Context, Result, bail, ensure};
use calamine::{Data, DataType, Reader, SheetVisible, Xls, Xlsx};
use rust_xlsxwriter::Workbook;
use serde::{Deserialize, Serialize};
use serde_json::{Value, json};
use sha2::Digest;
use std::io::{Cursor, Read, Write};
use std::path::{Path, PathBuf};

const MIB: usize = 1024 * 1024;
const MAX_WORKBOOK: usize = 50 * MIB;
const MAX_EXPANDED_TEXT: usize = 32 * MIB;
const MAX_JOURNAL: usize = 256 * MIB;

pub fn read_bounded(path: &Path, max: usize) -> Result<Vec<u8>> {
    let mut buffer = Vec::new();
    std::fs::File::open(path)?
        .take(max as u64 + 1)
        .read_to_end(&mut buffer)?;
    ensure!(buffer.len() <= max, "Файл превышает допустимый размер");
    Ok(buffer)
}

pub fn atomic_output(
    path: &Path,
    write: impl FnOnce(&mut std::fs::File) -> Result<()>,
) -> Result<()> {
    let parent = path
        .parent()
        .filter(|p| !p.as_os_str().is_empty())
        .unwrap_or(Path::new("."));
    let mut file = tempfile::NamedTempFile::new_in(parent)?;
    write(file.as_file_mut())?;
    file.as_file().sync_all()?;
    file.persist(path)?;
    Ok(())
}

pub fn write_json(path: &Path, value: &impl Serialize) -> Result<()> {
    atomic_output(path, |file| {
        serde_json::to_writer(&mut *file, value)?;
        file.write_all(b"\n")?;
        Ok(())
    })
}

pub fn preset(value: Value) -> Result<Config> {
    let object = value
        .as_object()
        .context("Файл пресета должен содержать объект JSON")?;
    ensure!(
        !object.keys().any(|k| k.starts_with('_'))
            && ["mills", "media", "feed_fraction"]
                .iter()
                .all(|k| object.contains_key(*k)),
        "В пресете нужны геометрия, загрузка и грансостав"
    );
    let infer_days = !object.contains_key("simulation_days");
    let mut cfg: Config = serde_json::from_value(value)?;
    if infer_days && cfg.simulation_hours_per_day > 0. {
        let last_event = cfg
            .manual_reloads
            .iter()
            .map(|x| x.hour)
            .chain(cfg.throughput_schedule.iter().map(|x| x.hour))
            .fold(0., f64::max);
        cfg.simulation_days = cfg
            .simulation_days
            .max((last_event / cfg.simulation_hours_per_day).ceil() as u16)
            .min(365);
    }
    cfg.validate()?;
    cfg.validate_events(&cfg.events(), f64::INFINITY)?;
    ensure!(
        (99. ..=101.).contains(&cfg.feed_fraction.iter().sum::<f64>()),
        "Сумма долей грансостава должна быть около 100%"
    );
    Ok(cfg)
}

pub fn read_preset(path: &Path) -> Result<Config> {
    let bytes = read_bounded(path, MIB)?;
    preset(serde_json::from_slice(
        bytes.strip_prefix(b"\xef\xbb\xbf").unwrap_or(&bytes),
    )?)
}

pub fn clinker_csv(path: &Path) -> Result<[Option<f64>; 10]> {
    let bytes = read_bounded(path, MIB)?;
    let bytes = bytes.strip_prefix(b"\xef\xbb\xbf").unwrap_or(&bytes);
    let header = bytes.split(|&v| v == b'\n').next().unwrap_or_default();
    let separator = if header.contains(&b';') {
        b';'
    } else if header.contains(&b'\t') {
        b'\t'
    } else {
        b','
    };
    let mut reader = csv::ReaderBuilder::new()
        .delimiter(separator)
        .from_reader(bytes);
    let headers = reader.headers()?;
    let class = headers
        .iter()
        .position(|v| v.trim() == "class")
        .context("В CSV отсутствует поле class")?;
    let value = headers
        .iter()
        .position(|v| v.trim() == "percent")
        .context("В CSV отсутствует поле percent")?;
    let mut output = [None; 10];
    for line in reader.records() {
        let line = line?;
        let label = line[class].trim().replace('.', ",");
        let index = crate::config::CLASSES
            .iter()
            .position(|&c| c == label)
            .with_context(|| format!("Неизвестный класс {label}"))?;
        ensure!(output[index].is_none(), "Класс {label} повторяется");
        let number = cell_number(&Value::String(line[value].to_owned()))?;
        ensure!(
            (0. ..=100.).contains(&number),
            "Проверьте долю класса {label}"
        );
        output[index] = Some(number);
    }
    ensure!(
        output.iter().all(Option::is_some)
            && (99. ..=101.).contains(&output.iter().flatten().sum::<f64>()),
        "Нужны все десять классов, сумма долей около 100%"
    );
    Ok(output)
}

pub fn lab_json(path: &Path, mut cfg: Config) -> Result<Config> {
    let bytes = read_bounded(path, MIB)?;
    let data: Value =
        serde_json::from_slice(bytes.strip_prefix(b"\xef\xbb\xbf").unwrap_or(&bytes))?;
    let data = data
        .as_object()
        .context("Лабораторный протокол должен быть объектом JSON")?;
    let allowed = [
        "bond_test",
        "work_index_kwh_t",
        "grindability",
        "abrasion_factor",
        "feed_bulk_density",
    ];
    ensure!(
        allowed.iter().any(|key| data.contains_key(*key)),
        "В протоколе нет лабораторных параметров"
    );
    if let Some(bond) = data.get("bond_test") {
        cfg.bond_test = serde_json::from_value(bond.clone())?;
        cfg.work_index_kwh_t = None;
    } else if let Some(wi) = data.get("work_index_kwh_t") {
        cfg.work_index_kwh_t = serde_json::from_value(wi.clone())?;
        cfg.bond_test = None;
    }
    if let Some(v) = data.get("grindability") {
        cfg.grindability = cell_number(v)?;
    }
    if let Some(v) = data.get("abrasion_factor") {
        cfg.abrasion_factor = cell_number(v)?;
    }
    if let Some(v) = data.get("feed_bulk_density") {
        let density = cell_number(v)?;
        ensure!(density > 0., "Насыпная плотность должна быть положительной");
        cfg.extra.insert("feed_bulk_density".into(), density.into());
    }
    cfg.validate()?;
    Ok(cfg)
}

#[derive(Clone, Debug, Serialize, Deserialize)]
pub struct Journal {
    #[serde(default = "uuid::Uuid::new_v4")]
    pub archive_id: uuid::Uuid,
    pub series: Vec<Vec<Segment>>,
    pub active: Option<usize>,
}
impl Default for Journal {
    fn default() -> Self {
        Self {
            archive_id: uuid::Uuid::new_v4(),
            series: Vec::new(),
            active: None,
        }
    }
}

fn series_fingerprint(segments: &[Segment]) -> Result<[u8; 32]> {
    let mut hash = sha2::Sha256::new();
    for segment in segments {
        let mut value = serde_json::to_value(segment)?;
        if let Some(object) = value.as_object_mut() {
            object.remove("recorded_at");
            object.remove("applied_events");
        }
        if let Some(changes) = value["changes"].as_array_mut() {
            for change in changes {
                if let Some(object) = change.as_object_mut() {
                    object.remove("fields");
                }
            }
        }
        if let Some(rows) = value["rows"].as_array_mut() {
            for row in rows {
                if let Some(object) = row.as_object_mut() {
                    object.remove("machine");
                    object.remove("archived_pieces");
                    object.remove("archived_media_t");
                }
            }
        }
        hash.update(serde_json::to_vec(&value)?);
    }
    Ok(hash.finalize().into())
}

impl Journal {
    pub fn path() -> Option<PathBuf> {
        std::env::var_os("LOCALAPPDATA")
            .map(PathBuf::from)
            .or_else(|| std::env::var_os("XDG_DATA_HOME").map(PathBuf::from))
            .or_else(|| {
                std::env::var_os("HOME").map(|home| PathBuf::from(home).join(".local/share"))
            })
            .map(|dir| dir.join("melnitsa-rust").join("journal.json"))
    }
    pub fn load(path: &Path) -> Result<Self> {
        let data = read_bounded(path, MAX_JOURNAL)?;
        let journal: Self = serde_json::from_slice(&data)?;
        journal.validate()?;
        Ok(journal)
    }
    pub fn validate(&self) -> Result<()> {
        ensure!(
            self.active.is_none_or(|i| i < self.series.len()),
            "Серия журнала не найдена"
        );
        for series in &self.series {
            ensure!(!series.is_empty(), "Пустая серия в журнале");
            for s in series {
                s.config.validate()?;
                ensure!(
                    s.rows.first().is_some_and(|r| r.hour == 0.)
                        && s.rows
                            .last()
                            .is_some_and(|r| (r.hour - s.hours()).abs() < 1e-8)
                        && s.rows.windows(2).all(|w| w[0].hour < w[1].hour),
                    "Некорректная шкала журнала"
                );
                ensure!(
                    (0. ..=1.).contains(&s.final_state.material.clog)
                        && s.final_state
                            .material
                            .stocks
                            .iter()
                            .flatten()
                            .all(|v| v.is_finite() && *v >= 0.),
                    "Некорректный конечный запас в журнале"
                );
                for batch in &s.final_state.cohorts {
                    batch.media.validate(s.config.mills[0].chambers.len())?;
                    ensure!(
                        batch.pieces <= 1_000_000_000_000_000
                            && batch.diameter_mm >= 0.
                            && batch.segregation_mm >= 0.
                            && (batch.diameter_mm > 0. || batch.pieces == 0),
                        "Некорректная партия в журнале"
                    );
                }
            }
        }
        Ok(())
    }
    pub fn writer_lock(path: &Path) -> Result<std::fs::File> {
        if let Some(dir) = path.parent() {
            std::fs::create_dir_all(dir)?;
        }
        let lock = std::fs::OpenOptions::new()
            .create(true)
            .truncate(false)
            .read(true)
            .write(true)
            .open(path.with_extension("lock"))?;
        fs2::FileExt::try_lock_exclusive(&lock)
            .context("Журнал уже открыт для записи в другом окне")?;
        Ok(lock)
    }

    pub fn merge(&mut self, incoming: Self) -> Result<Option<usize>> {
        let mut selected = None;
        let active = incoming
            .active
            .or_else(|| incoming.series.len().checked_sub(1));
        for (i, series) in incoming.series.into_iter().enumerate() {
            let digest = series_fingerprint(&series)?;
            let mut matching = None;
            for (j, current) in self.series.iter().enumerate() {
                if current.len() == series.len()
                    && current.first().map(|s| &s.config.mills[0].name)
                        == series.first().map(|s| &s.config.mills[0].name)
                    && current.iter().zip(&series).all(|(a, b)| {
                        a.recorded_at
                            .as_ref()
                            .zip(b.recorded_at.as_ref())
                            .is_none_or(|(a, b)| a == b)
                    })
                {
                    let comparable = series_fingerprint(current)?;
                    if comparable == digest {
                        matching = Some(j);
                        break;
                    }
                }
            }
            let index = matching.unwrap_or_else(|| {
                self.series.push(series);
                self.series.len() - 1
            });
            if active == Some(i) {
                selected = Some(index);
            }
        }
        Ok(selected)
    }

    pub fn save(&self, path: &Path) -> Result<()> {
        if let Some(parent) = path.parent().filter(|p| !p.as_os_str().is_empty()) {
            std::fs::create_dir_all(parent)?;
        }
        atomic_output(path, |file| {
            serde_json::to_writer(&mut *file, self)?;
            ensure!(
                file.metadata()?.len() <= MAX_JOURNAL as u64,
                "Журнал превышает 256 МБ. Сохраните отдельный архив."
            );
            Ok(())
        })
    }
    pub fn current(&self) -> &[Segment] {
        self.active
            .and_then(|i| self.series.get(i))
            .map(Vec::as_slice)
            .unwrap_or_default()
    }
    pub fn commit(&mut self, mut segment: Segment, continuing: bool, path: &Path) -> Result<()> {
        segment.recorded_at =
            Some(chrono::Local::now().to_rfc3339_opts(chrono::SecondsFormat::Secs, false));
        if continuing {
            let i = self.active.context("Продолжаемая серия отсутствует")?;
            self.series[i].push(segment);
            if let Err(e) = self.save(path) {
                self.series[i].pop();
                return Err(e);
            }
        } else {
            let old = self.active.replace(self.series.len());
            self.series.push(vec![segment]);
            if let Err(e) = self.save(path) {
                self.series.pop();
                self.active = old;
                return Err(e);
            }
        }
        Ok(())
    }
}

pub fn export_xlsx(path: &Path, segments: &[Segment]) -> Result<()> {
    ensure!(!segments.is_empty(), "Нет отрезков для выгрузки");
    let mut book = Workbook::new();
    let parent = path
        .parent()
        .filter(|p| !p.as_os_str().is_empty())
        .unwrap_or(Path::new("."));
    book.set_tempdir(parent)?;
    let sheet = book.add_worksheet().set_name("Показатели")?;
    sheet.write_row(
        0,
        0,
        [
            "Наработка, ч",
            "R0,08, %",
            "R0,045, %",
            "Блейн расч., см²/г",
            "Заданная подача, т/ч",
            "Выпуск, т/ч",
            "Выпуск за период, т",
            "Износ за период, т",
            "Запас, т",
            "Засорение, %",
            "Марка",
            "Переход, осталось ч",
            "Отклонения",
        ],
    )?;
    let (mut index, mut offset) = (1_u32, 0.);
    let origin = &segments[0].rows[0];
    for s in segments {
        for r in &s.rows {
            let q = &r.quality;
            let fields = [
                Some(r.hour + offset),
                q.r008,
                q.r0045,
                q.blaine,
                Some(q.requested_tph),
                Some(q.product_tph),
                Some(r.produced_t - origin.produced_t),
                Some(r.wear_t - origin.wear_t),
                Some(q.material_t),
                q.clog.map(|v| 100. * v),
            ];
            for (col, value) in fields.into_iter().enumerate() {
                if let Some(v) = value {
                    sheet.write_number(index, col as u16, v)?;
                }
            }
            sheet.write_string(index, 10, &r.cement.profile)?;
            sheet.write_number(index, 11, r.cement.remaining_h)?;
            let violations = r
                .violations
                .iter()
                .zip(timeline::TARGET_LABELS)
                .filter(|(v, _)| **v)
                .map(|(_, label)| label)
                .collect::<Vec<_>>()
                .join(", ");
            sheet.write_string(index, 12, violations)?;
            index += 1;
        }
        offset += s.hours();
    }
    sheet.set_freeze_panes(1, 0)?;
    sheet.autofit();
    let sheet = book.add_worksheet().set_name("Операции")?;
    sheet.write_row(0, 0, ["Наработка, ч", "Операция", "Параметры"])?;
    (index, offset) = (1, 0.);
    for s in segments {
        for change in &s.changes {
            sheet.write_number(index, 0, change.hour + offset)?;
            sheet.write_string(index, 1, &change.operation)?;
            sheet.write_string(index, 2, &change.detail)?;
            index += 1;
        }
        offset += s.hours();
    }
    sheet.autofit();
    let sheet = book.add_worksheet().set_name("Мелющие тела")?;
    sheet.write_row(
        0,
        0,
        ["Наработка, ч", "Камера", "Текущий диаметр, мм", "Масса, т"],
    )?;
    (index, offset) = (1, 0.);
    for s in segments {
        for row in &s.rows {
            for &(chamber, d, mass) in &row.diameter_mass {
                sheet.write_row(index, 0, [offset + row.hour, chamber as f64, d, mass])?;
                index += 1;
            }
        }
        offset += s.hours();
    }
    sheet.autofit();
    let sheet = book.add_worksheet().set_name("Грансостав по метражам")?;
    sheet.write_row(0, 0, ["Наработка, ч", "Камера", "Метраж, м"])?;
    sheet.write_row(
        0,
        3,
        EDGES.windows(2).map(|w| format!("{}–{} мм, %", w[1], w[0])),
    )?;
    (index, offset) = (1, 0.);
    for s in segments {
        for row in &s.rows {
            for point in &row.quality.points {
                sheet.write_row(
                    index,
                    0,
                    [offset + row.hour, point.chamber as f64, point.position_m],
                )?;
                if let Some(parts) = point.fractions {
                    sheet.write_row(index, 3, parts.map(|v| v * 100.))?;
                }
                index += 1;
            }
        }
        offset += s.hours();
    }
    sheet.autofit();
    let final_segment = segments.last().unwrap();
    let sheet = book.add_worksheet().set_name("Полные остатки")?;
    sheet.write_row(0, 0, ["Камера", "Метраж, м"])?;
    let sieves = &final_segment.config.sieves_mm;
    sheet.write_row(0, 2, sieves.iter().map(|s| format!("R{s}, %")))?;
    for (i, p) in final_segment
        .rows
        .last()
        .unwrap()
        .quality
        .points
        .iter()
        .enumerate()
    {
        let row = i as u32 + 1;
        sheet.write_row(row, 0, [p.chamber as f64, p.position_m])?;
        if let Some(a) = p.fractions {
            sheet.write_row(row, 2, sieves.iter().map(|s| model::residue(&a, *s)))?;
        }
    }
    sheet.autofit();
    let sheet = book.add_worksheet().set_name("Входные данные")?;
    sheet.write_row(0, 0, ["Отрезок", "Часть", "Параметры и план JSON"])?;
    let mut row = 1;
    for (i, segment) in segments.iter().enumerate() {
        let text = serde_json::to_string_pretty(&segment.config)?;
        let chars: Vec<_> = text.chars().collect();
        for (part, chunk) in chars.chunks(16000).enumerate() {
            sheet.write_number(row, 0, (i + 1) as f64)?;
            sheet.write_number(row, 1, (part + 1) as f64)?;
            sheet.write_string(row, 2, chunk.iter().collect::<String>())?;
            row += 1;
        }
    }
    sheet.set_column_width(2, 92)?;
    atomic_output(path, |file| {
        book.save_to_writer(file)?;
        Ok(())
    })
}

#[derive(Debug)]
pub struct Sheet {
    pub title: String,
    pub visibility: String,
    pub cells: Vec<Vec<Value>>,
}
pub struct SourceBook {
    pub archive: String,
    pub entry: String,
    pub bytes: Vec<u8>,
    pub sheets: Vec<Sheet>,
}

fn archive(bytes: &[u8]) -> Result<zip::ZipArchive<Cursor<&[u8]>>> {
    let zip = zip::ZipArchive::new(Cursor::new(bytes))?;
    let size = zip
        .decompressed_size()
        .context("Не удалось определить распакованный размер ZIP")?;
    ensure!(
        size <= MAX_WORKBOOK as u128 && zip.len() <= 4096,
        "Слишком большой архив"
    );
    Ok(zip)
}

fn cell_value(value: Data) -> Value {
    match value {
        Data::Int(v) => v.into(),
        Data::Float(v) => v.into(),
        Data::Bool(v) => v.into(),
        Data::String(v) => v.into(),
        Data::DateTimeIso(v) => json!({"type": "datetime", "value": v}),
        Data::DurationIso(v) => json!({"type": "duration", "value": v}),
        Data::DateTime(v) => v.as_datetime().map_or_else(
            || json!({"type": "date", "value": v.as_f64()}),
            |t| json!({"type": "datetime", "value": t.to_string().replace(' ', "T")}),
        ),
        Data::Error(v) => json!({"type": "error", "value": v.to_string()}),
        Data::Empty => Value::Null,
    }
}
fn visibility(value: SheetVisible) -> String {
    match value {
        SheetVisible::Visible => "visible",
        SheetVisible::Hidden => "hidden",
        SheetVisible::VeryHidden => "veryHidden",
    }
    .into()
}
fn dimensions(row: u32, col: u32, budget: usize, title: &str) -> Result<()> {
    ensure!(
        row < 10000 && col < 200 && (row as usize + 1) * (col as usize + 1) <= budget,
        "Слишком большой лист «{title}»"
    );
    Ok(())
}
fn workbook(
    bytes: &[u8],
    entry: &str,
    budget: &mut usize,
    text_budget: &mut usize,
) -> Result<Vec<Sheet>> {
    if entry.to_lowercase().ends_with(".xlsx") {
        archive(bytes)?;
        let mut book = Xlsx::new(Cursor::new(bytes))?;
        let names = book.sheets_metadata().to_vec();
        ensure!(names.len() <= 100, "В книге слишком много листов");
        return names.into_iter().filter(|sheet| sheet.typ == calamine::SheetType::WorkSheet).map(|sheet| {
            let title = sheet.name;
            let mut cells: Vec<Vec<Value>> = Vec::new();
            let mut width = 0;
            let mut read = book.worksheet_cells_reader(&title)?;
            while let Some(cell) = read.next_cell()? {
                let (r, c) = cell.get_position();
                width = width.max(c as usize + 1);
                dimensions(r.max(cells.len().saturating_sub(1) as u32), (width - 1) as u32, *budget, &title)?;
                if cells.len() <= r as usize { cells.resize_with(r as usize + 1, Vec::new); }
                let row = &mut cells[r as usize];
                if row.len() <= c as usize { row.resize(c as usize + 1, Value::Null); }
                if let Some(text) = cell.get_value().get_string() {
                    consume_text(text_budget, text.len())?;
                }
                row[c as usize] = cell_value(Data::from(cell.get_value().clone()));
            }
            drop(read);
            let mut read = book.worksheet_cells_reader(&title)?;
            while let Some(cell) = read.next_formula()? {
                if cell.get_value().is_empty() { continue; }
                let (r, c) = cell.get_position();
                width = width.max(c as usize + 1);
                dimensions(r.max(cells.len().saturating_sub(1) as u32), (width - 1) as u32, *budget, &title)?;
                if cells.len() <= r as usize { cells.resize_with(r as usize + 1, Vec::new); }
                let row = &mut cells[r as usize];
                if row.len() <= c as usize { row.resize(c as usize + 1, Value::Null); }
                consume_text(text_budget, cell.get_value().len())?;
                row[c as usize] = json!({"type": "formula", "formula": format!("={}", cell.get_value()),
                    "value": std::mem::take(&mut row[c as usize])});
            }
            *budget -= cells.len() * width;
            for row in &mut cells { row.resize(width, Value::Null); }
            Ok(Sheet { title, visibility: visibility(sheet.visible), cells })
        }).collect();
    }
    preflight_xls(bytes, *budget, text_budget)?;
    let mut book = Xls::new(Cursor::new(bytes))?;
    let names = book.sheets_metadata().to_vec();
    ensure!(names.len() <= 100, "В книге слишком много листов");
    names
        .into_iter()
        .map(|sheet| {
            let title = sheet.name;
            let table = book.worksheet_range(&title)?;
            let (height, width) = if let Some((r, c)) = table.end() {
                dimensions(r, c, *budget, &title)?;
                (r as usize + 1, c as usize + 1)
            } else {
                (0, 0)
            };
            *budget -= height * width;
            let cells = (0..height)
                .map(|r| {
                    (0..width)
                        .map(|c| {
                            table
                                .get_value((r as u32, c as u32))
                                .map_or(Value::Null, |v| cell_value(v.clone()))
                        })
                        .collect()
                })
                .collect();
            Ok(Sheet {
                title,
                visibility: visibility(sheet.visible),
                cells,
            })
        })
        .collect()
}

fn consume_text(budget: &mut usize, length: usize) -> Result<()> {
    *budget = budget
        .checked_sub(length)
        .context("Слишком большой объём текстовых ячеек в книгах")?;
    Ok(())
}
// The XLS reader allocates dense ranges during open. Check BIFF coordinates and shared strings first.
fn preflight_xls(bytes: &[u8], mut budget: usize, text_budget: &mut usize) -> Result<()> {
    let mut compound = cfb::CompoundFile::open(Cursor::new(bytes))?;
    let name = if compound.is_stream("/Workbook") {
        "/Workbook"
    } else {
        "/Book"
    };
    let mut stream = Vec::new();
    compound
        .open_stream(name)?
        .take(MAX_WORKBOOK as u64 + 1)
        .read_to_end(&mut stream)?;
    ensure!(stream.len() <= MAX_WORKBOOK, "Слишком большая книга XLS");
    let word = |data: &[u8]| u16::from_le_bytes([data[0], data[1]]) as usize;
    let dword = |data: &[u8]| u32::from_le_bytes([data[0], data[1], data[2], data[3]]) as usize;
    let mut sheets = Vec::new();
    let mut string_pool = Vec::new();
    let mut in_pool = false;
    let mut references = std::collections::BTreeMap::<usize, usize>::new();
    let mut remaining = stream.as_slice();
    while remaining.len() >= 4 {
        let code = word(remaining);
        let len = word(&remaining[2..]);
        let payload = remaining
            .get(4..4 + len)
            .context("Повреждённая запись XLS")?;
        remaining = &remaining[4 + len..];
        in_pool = code == 0x00fc || (in_pool && code == 0x003c);
        if in_pool {
            string_pool.push(payload);
        }
        if code == 0x0085 && payload.len() >= 4 {
            sheets.push(dword(payload));
        }
        if code == 0x000a {
            break;
        }
        ensure!(sheets.len() <= 100, "В книге слишком много листов");
    }
    for position in sheets {
        remaining = stream
            .get(position..)
            .context("Неверное смещение листа XLS")?;
        let (mut h, mut w) = (0_usize, 0_usize);
        while remaining.len() >= 4 {
            let code = word(remaining);
            let len = word(&remaining[2..]);
            let payload = remaining
                .get(4..4 + len)
                .context("Повреждённая запись листа XLS")?;
            remaining = &remaining[4 + len..];
            if code == 0x00fd && len >= 10 {
                *references.entry(dword(&payload[6..])).or_default() += 1;
            }
            match code {
                0x000a => break,
                0x0200 if len >= 14 => {
                    ensure!(
                        dword(payload) <= dword(&payload[4..])
                            && word(&payload[8..]) <= word(&payload[10..]),
                        "Повреждены границы листа XLS"
                    );
                    h = h.max(dword(&payload[4..]));
                    w = w.max(word(&payload[10..]));
                }
                0x0200 if len >= 10 => {
                    ensure!(
                        word(payload) <= word(&payload[2..])
                            && word(&payload[4..]) <= word(&payload[6..]),
                        "Повреждены границы листа XLS"
                    );
                    h = h.max(word(&payload[2..]));
                    w = w.max(word(&payload[6..]));
                }
                0x0203 | 0x0204 | 0x0205 | 0x027e | 0x00fd | 0x00bd | 0x0006 if len >= 4 => {
                    h = h.max(word(payload) + 1);
                    let col = if code == 0x00bd {
                        word(&payload[len - 2..])
                    } else {
                        word(&payload[2..])
                    };
                    w = w.max(col + 1);
                }
                _ => {}
            }
            ensure!(
                h <= 10000 && w <= 200 && h * w <= budget,
                "Слишком большой лист XLS"
            );
        }
        budget -= h * w;
    }
    if !string_pool.is_empty() {
        check_xls_text(string_pool, &references, text_budget)?;
    }
    Ok(())
}

fn check_xls_text(
    chunks: Vec<&[u8]>,
    references: &std::collections::BTreeMap<usize, usize>,
    budget: &mut usize,
) -> Result<()> {
    let mut continuations = chunks.into_iter();
    let mut part = continuations
        .next()
        .and_then(|first| first.get(8..))
        .context("Повреждена таблица строк XLS")?;
    let mut index = 0;
    loop {
        while part.is_empty() {
            let Some(next) = continuations.next() else {
                return Ok(());
            };
            part = next;
        }
        let Some((header, rest)) = part.split_at_checked(3) else {
            anyhow::bail!("Повреждён заголовок строки XLS");
        };
        let mut length = u16::from_le_bytes([header[0], header[1]]) as usize;
        let flags = header[2];
        part = rest;
        consume_text(
            budget,
            length
                .saturating_mul(4)
                .saturating_mul(references.get(&index).copied().unwrap_or(0)),
        )?;
        let mut extra = 0_usize;
        if flags & 8 != 0 {
            let (field, rest) = part
                .split_at_checked(2)
                .context("Повреждены форматы строки XLS")?;
            extra += u16::from_le_bytes([field[0], field[1]]) as usize * 4;
            part = rest;
        }
        if flags & 4 != 0 {
            let (field, rest) = part
                .split_at_checked(4)
                .context("Повреждено расширение строки XLS")?;
            extra = extra
                .checked_add(u32::from_le_bytes(field.try_into().expect("четыре байта")) as usize)
                .context("Расширение строки XLS слишком большое")?;
            part = rest;
        }
        let mut width = if flags & 1 == 0 { 1 } else { 2 };
        while length > 0 {
            let count = length.min(part.len() / width);
            part = &part[count * width..];
            length -= count;
            if length > 0 {
                let (flags, rest) = continuations
                    .next()
                    .and_then(|r| r.split_first())
                    .context("Строка XLS оборвана")?;
                width = if flags & 1 == 0 { 1 } else { 2 };
                part = rest;
            }
        }
        while extra > part.len() {
            extra -= part.len();
            part = continuations
                .next()
                .context("Расширение строки XLS оборвано")?;
        }
        part = &part[extra..];
        index += 1;
    }
}

pub fn read_books(path: &Path) -> Result<Vec<SourceBook>> {
    let bytes = read_bounded(path, MAX_WORKBOOK)?;
    let filename = path
        .file_name()
        .context("Не указано имя книги")?
        .to_string_lossy()
        .into_owned();
    let suffix = filename.to_lowercase();
    let mut budget = 1_000_000;
    let mut text_budget = MAX_EXPANDED_TEXT;
    if suffix.ends_with(".xls") || suffix.ends_with(".xlsx") {
        let sheets = workbook(&bytes, &filename, &mut budget, &mut text_budget)?;
        return Ok(vec![SourceBook {
            archive: String::new(),
            entry: filename,
            bytes,
            sheets,
        }]);
    }
    ensure!(suffix.ends_with(".zip"), "Выберите XLSX, XLS или ZIP");
    let mut zip = archive(&bytes)?;
    let mut books = Vec::new();
    let mut remaining_bytes = MAX_WORKBOOK;
    for i in 0..zip.len() {
        let mut file = zip.by_index(i)?;
        let name = file.name().to_owned();
        if file.is_dir()
            || ![".xls", ".xlsx"]
                .iter()
                .any(|ext| name.to_lowercase().ends_with(ext))
        {
            continue;
        }
        ensure!(books.len() < 25, "В ZIP должно быть не более 25 книг");
        let mut bytes = Vec::new();
        (&mut file)
            .take(remaining_bytes as u64 + 1)
            .read_to_end(&mut bytes)?;
        ensure!(bytes.len() <= remaining_bytes, "Слишком большой архив книг");
        remaining_bytes -= bytes.len();
        let sheets = workbook(&bytes, &name, &mut budget, &mut text_budget)?;
        books.push(SourceBook {
            archive: String::new(),
            entry: name,
            bytes,
            sheets,
        });
    }
    ensure!(!books.is_empty(), "В архиве отсутствуют XLSX или XLS");
    Ok(books)
}

pub fn cell_range<'a>(cells: &'a [Vec<Value>], address: &str) -> Result<Vec<&'a [Value]>> {
    fn coordinate(value: &str) -> Option<(usize, usize)> {
        let value = value.trim().replace('$', "").to_ascii_uppercase();
        let k = value.find(|c: char| !c.is_ascii_uppercase())?;
        let col = value[..k].bytes().try_fold(0_usize, |n, b| {
            n.checked_mul(26)?.checked_add((b - b'A' + 1) as usize)
        })?;
        let row = value[k..].parse::<usize>().ok()?;
        Some((row.checked_sub(1)?, col.checked_sub(1)?))
    }
    let (first, last) = address.split_once(':').unwrap_or((address, address));
    let (r0, c0) = coordinate(first).context("Укажите диапазон Excel, например B2:C10")?;
    let (r1, c1) = coordinate(last).context("Укажите диапазон Excel, например B2:C10")?;
    ensure!(
        r0 <= r1
            && c0 <= c1
            && r1 < cells.len()
            && c1 < 200
            && (r1 - r0 + 1) * (c1 - c0 + 1) <= 1024,
        "Диапазон отсутствует или слишком большой"
    );
    cells[r0..=r1]
        .iter()
        .map(|r| r.get(c0..=c1).context("Диапазон выходит за пределы данных"))
        .collect()
}

pub fn cell_number(cell: &Value) -> Result<f64> {
    let cell = if cell.get("type").and_then(Value::as_str) == Some("formula") {
        &cell["value"]
    } else {
        cell
    };
    let number = if let Some(n) = cell.as_f64() {
        n
    } else if let Some(t) = cell.as_str() {
        t.trim()
            .trim_start_matches(['Ø', '⌀', 'Ф'])
            .trim_end_matches(['%', '.'])
            .trim()
            .trim_end_matches("мм")
            .trim_end_matches("кг")
            .trim_end_matches("тн")
            .trim_end_matches("т")
            .trim()
            .replace(',', ".")
            .parse()
            .context("Ожидается числовая ячейка")?
    } else {
        bail!("В исходной ячейке отсутствует число");
    };
    ensure!(number.is_finite(), "В ячейке ожидается конечное число");
    Ok(number)
}

pub fn clinker_block(
    block: &[&[Value]],
    layout: usize,
    proportions: bool,
) -> Result<([Option<f64>; 10], Option<f64>)> {
    let scale = if proportions { 100. } else { 1. };
    let number = |x: &Value| cell_number(x).map(|v| v * scale);
    let mut parts = [None; 10];
    let mut partial = None;
    if layout == 0 {
        ensure!(
            (block.len() == 1 || block[0].len() == 1)
                && block.iter().map(|r| r.len()).sum::<usize>() == 10,
            "Нужны 10 долей в одной строке или столбце"
        );
        for (i, cell) in block.iter().flat_map(|r| r.iter()).enumerate() {
            parts[i] = Some(number(cell)?);
        }
    } else {
        ensure!(block[0].len() == 2, "Нужны два столбца: сито и остаток");
        let mut rows = block;
        let passed = ["проход", "поддон", "дно"].contains(
            &block.last().unwrap()[0]
                .as_str()
                .unwrap_or("")
                .trim()
                .to_lowercase()
                .as_str(),
        );
        let declared = if passed {
            rows = &block[..block.len() - 1];
            Some(number(&block.last().unwrap()[1])?)
        } else {
            None
        };
        ensure!(
            [7, 9].contains(&rows.len()),
            "Нужно 7 или 9 сит в убывающем порядке"
        );
        let mut last = 0.;
        for (i, row) in rows.iter().enumerate() {
            ensure!(
                (cell_number(&row[0])? - SIEVES[i]).abs() < 1e-9,
                "Проверьте значения и порядок сит"
            );
            let value = number(&row[1])?;
            parts[i] = Some(if layout == 2 { value - last } else { value });
            last = value;
        }
        let passing = if layout == 2 {
            declared.unwrap_or(100. - last)
        } else {
            declared.context("Добавьте строку «Проход»")?
        };
        if rows.len() == 7 {
            partial = Some(passing);
        } else {
            parts[9] = Some(passing);
        }
    }
    let all: Vec<_> = parts.iter().copied().flatten().chain(partial).collect();
    ensure!(
        all.iter().all(|v| (0. ..=100.).contains(v))
            && (99. ..=101.).contains(&all.iter().sum::<f64>()),
        "Доли должны быть в пределах 0–100%, сумма около 100%"
    );
    Ok((parts, partial))
}
