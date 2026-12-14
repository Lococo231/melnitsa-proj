use crate::config::{Config, Media};
use crate::files::{self, Sheet};
use crate::model::{self, Cohort, Quality};
use anyhow::{Context, Result, ensure};
use serde_json::{Value, json};
use std::path::Path;
use std::sync::atomic::{AtomicBool, Ordering};

pub fn fresh_quality(cfg: &Config, cohorts: &[Cohort], spatial: bool) -> Result<Quality> {
    let state = model::initialize(cfg, cohorts, cfg.requested())?;
    model::snapshot(cfg, cohorts, cfg.requested(), &state, spatial)
}

#[derive(Clone, Debug)]
pub struct Sample {
    pub number: u32,
    pub chamber: usize,
    pub position: f64,
    pub residues: Vec<(f64, f64)>,
}
#[derive(Clone, Debug)]
pub struct Diagram {
    pub title: String,
    pub samples: Vec<Sample>,
    pub warnings: Vec<String>,
}
pub struct Fit {
    pub selection: f64,
    pub fines: f64,
    pub before: f64,
    pub after: f64,
}
pub fn diagrams(path: &Path) -> Result<Vec<Diagram>> {
    let books = files::read_books(path)?;
    let mut diagrams = Vec::new();
    for book in books {
        for sheet in book.sheets {
            if let Some(diagram) = parse_diagram(&book.entry, &sheet)? {
                diagrams.push(diagram);
            }
        }
    }
    ensure!(
        !diagrams.is_empty(),
        "В книгах нет таблицы с заголовком «Ключ разреза»"
    );
    Ok(diagrams)
}
fn parse_diagram(book: &str, sheet: &Sheet) -> Result<Option<Diagram>> {
    let text = |cell: &Value| cell.as_str().unwrap_or("").trim().to_lowercase();
    let Some((header, key)) = sheet
        .cells
        .iter()
        .take(30)
        .enumerate()
        .find_map(|(i, row)| {
            row.iter()
                .position(|v| text(v) == "ключ разреза")
                .map(|j| (i, j))
        })
    else {
        return Ok(None);
    };
    let mut columns = Vec::new();
    for (j, value) in sheet.cells[header].iter().enumerate() {
        let title = text(value);
        if title.contains("полн") && title.contains("остат") && title.contains("сит") {
            let start = title.find(|c: char| c.is_ascii_digit());
            let Some(start) = start else {
                continue;
            };
            let token: String = title[start..]
                .chars()
                .take_while(|c| c.is_ascii_digit() || matches!(c, '.' | ','))
                .collect();
            let sieve: f64 = token.replace(',', ".").parse()?;
            ensure!(
                sieve > 0. && !columns.iter().any(|&(_, v)| v == sieve),
                "Недопустимое или повторное сито"
            );
            columns.push((j, sieve));
        }
    }
    ensure!(
        !columns.is_empty(),
        "Отсутствуют колонки полных остатков в «{}»",
        sheet.title
    );
    let mut samples: Vec<Sample> = Vec::new();
    let mut warnings = Vec::new();
    for (i, row) in sheet.cells.iter().enumerate().skip(header + 1) {
        let Some(key) = row.get(key).and_then(Value::as_str) else {
            continue;
        };
        let fields: Vec<_> = key.split(';').map(str::trim).collect();
        if fields.len() != 3 {
            continue;
        }
        let number = fields[0].parse();
        let position = fields[1].replace(',', ".").parse();
        let chamber = fields[2]
            .trim_start_matches(['К', 'к', 'K', 'k'])
            .trim()
            .parse();
        let (Ok(number), Ok(position), Ok(chamber)): (_, Result<f64, _>, Result<usize, _>) =
            (number, position, chamber)
        else {
            warnings.push(format!("Строка {}: не распознан ключ «{key}»", i + 1));
            continue;
        };
        if !position.is_finite() || !(1..=2).contains(&chamber) || position < 0. {
            warnings.push(format!("Строка {}: проверьте камеру и метраж", i + 1));
            continue;
        }
        ensure!(
            !samples
                .iter()
                .any(|s| s.number == number && s.position == position && s.chamber == chamber),
            "Повторная проба {key}"
        );
        let mut residues = Vec::new();
        for &(j, sieve) in &columns {
            let Some(cell) = row
                .get(j)
                .filter(|v| !v.is_null() && v.as_str() != Some(""))
            else {
                continue;
            };
            match files::cell_number(cell) {
                Ok(v) if (0. ..=100.).contains(&v) => residues.push((sieve, v)),
                _ => warnings.push(format!(
                    "Строка {}, R{sieve}: пропущено неверное значение",
                    i + 1
                )),
            }
        }
        residues.sort_by(|a, b| b.0.total_cmp(&a.0));
        if residues.windows(2).any(|w| w[1].1 < w[0].1 - 0.05) {
            warnings.push(format!("Проба {number}: нарушена монотонность остатков"));
        }
        if chamber == 2 && residues.iter().any(|&(s, v)| s >= 10. && v > 0.) {
            warnings.push(format!(
                "Проба {number}: частицы ≥10 мм во второй камере при идеальном отсечении модели"
            ));
        }
        samples.push(Sample {
            number,
            chamber,
            position,
            residues,
        });
    }
    Ok((!samples.is_empty()).then(|| Diagram {
        title: format!("{book} / {}", sheet.title),
        samples,
        warnings,
    }))
}
pub fn compare_rows(
    quality: &Quality,
    diagram: &Diagram,
    range: std::ops::Range<usize>,
) -> Vec<(u32, usize, f64, f64, f64, Option<f64>)> {
    let mut rows = Vec::new();
    let mut offset = 0;
    for sample in &diagram.samples {
        if offset >= range.end {
            break;
        }
        let start = range.start.saturating_sub(offset);
        let end = (range.end - offset).min(sample.residues.len());
        offset += sample.residues.len();
        if start >= end {
            continue;
        }
        let predicted = model::interpolate(&quality.points, sample.chamber, sample.position);
        for &(s, measured) in &sample.residues[start..end] {
            rows.push((
                sample.number,
                sample.chamber,
                sample.position,
                s,
                measured,
                predicted.map(|a| model::residue(&a, s)),
            ));
        }
    }
    rows
}
pub fn fit(cfg: &Config, diagram: &Diagram, cancel: &AtomicBool) -> Result<Fit> {
    cfg.validate()?;
    let cohorts = model::initial_cohorts(cfg)?;
    let error = |selection, fines| -> Result<f64> {
        ensure!(!cancel.load(Ordering::Relaxed), "Калибровка отменена");
        let mut current = cfg.clone();
        current.selection_rate_h = selection;
        current.fines_attrition_rate_h = fines;
        let predicted = fresh_quality(&current, &cohorts, true)?;
        let errors: Vec<_> = compare_rows(&predicted, diagram, 0..usize::MAX)
            .into_iter()
            .filter_map(|row| row.5.map(|v| (row.4 - v).powi(2)))
            .collect();
        ensure!(
            errors.len() >= 2,
            "Нужны минимум две сопоставимые пробы с остатками"
        );
        Ok((errors.iter().sum::<f64>() / errors.len() as f64).sqrt())
    };
    let before = error(cfg.selection_rate_h, cfg.fines_attrition_rate_h)?;
    let (mut a, mut b, mut best) = (cfg.selection_rate_h, cfg.fines_attrition_rate_h, before);
    for step in [0.8_f64, 0.4, 0.2, 0.08, 0.03] {
        let center = (a.max(0.1), b.max(0.03));
        for x in [-2., -1., 0., 1., 2.] {
            for y in [-2., -1., 0., 1., 2.] {
                let x = (center.0 * (x * step).exp()).min(6000.);
                let y = (center.1 * (y * step).exp()).min(6000.);
                let metric = error(x, y)?;
                if metric < best {
                    (a, b, best) = (x, y, metric);
                }
            }
        }
    }
    Ok(Fit {
        selection: a,
        fines: b,
        before,
        after: best,
    })
}

#[derive(Clone)]
pub struct ChargeVariant {
    pub media: Vec<Media>,
    pub rmse: f64,
    pub score: f64,
}
pub fn inverse(
    cfg: &Config,
    measured: &[(f64, f64)],
    cancel: &AtomicBool,
) -> Result<Vec<ChargeVariant>> {
    cfg.validate()?;
    ensure!(
        (2..=36).contains(&cfg.media.len())
            && measured.len() >= 2
            && measured
                .iter()
                .all(|(s, v)| (0.001..=80.).contains(s) && (0. ..=100.).contains(v)),
        "Укажите 2–36 фракций тел и минимум два полных остатка от 0 до 100%"
    );
    let mut sorted = measured.to_vec();
    sorted.sort_by(|a, b| b.0.total_cmp(&a.0));
    ensure!(
        !sorted
            .windows(2)
            .any(|w| w[0].0 == w[1].0 || w[0].1 > w[1].1),
        "Сита должны различаться, а остатки возрастать к меньшему ситу"
    );
    let groups: Vec<Vec<usize>> = (1..=cfg.mills[0].chambers.len())
        .map(|ch| {
            cfg.media
                .iter()
                .enumerate()
                .filter(|(_, row)| row.chamber == ch)
                .map(|(i, _)| i)
                .collect()
        })
        .collect();
    let nominal: Vec<_> = cfg.media.iter().map(|r| r.initial_t).collect();
    let totals: Vec<_> = groups
        .iter()
        .map(|g| g.iter().map(|i| nominal[*i]).sum::<f64>())
        .collect();
    ensure!(
        totals.iter().all(|&m| m > 0.) && groups.iter().any(|g| g.len() > 1),
        "Укажите положительную массу каждой камеры и разные диаметры хотя бы в одной"
    );
    let evaluate = |mass: &[f64]| -> Result<Option<ChargeVariant>> {
        ensure!(!cancel.load(Ordering::Relaxed), "Обратный поиск отменён");
        let mut current = cfg.clone();
        for (row, t) in current.media.iter_mut().zip(mass) {
            row.initial_t = *t;
        }
        let cohorts = model::initial_cohorts(&current)?;
        let quality = fresh_quality(&current, &cohorts, false)?;
        let Some(comp) = quality.product else {
            return Ok(None);
        };
        if quality.chambers.iter().any(|c| c.fill > 0.40) {
            return Ok(None);
        }
        let rmse = (measured
            .iter()
            .map(|(s, r)| (model::residue(&comp, *s) - r).powi(2))
            .sum::<f64>()
            / measured.len() as f64)
            .sqrt();
        let prior: f64 = groups
            .iter()
            .zip(&totals)
            .map(|(g, t)| {
                g.iter()
                    .map(|i| ((mass[*i] - nominal[*i]) / t).powi(2))
                    .sum::<f64>()
            })
            .sum();
        for row in &mut current.media {
            row.initial_t =
                row.pieces(row.initial_t)? as f64 * row.piece_mass(row.diameter_mm) / 1000.;
        }
        Ok(Some(ChargeVariant {
            media: current.media,
            rmse,
            score: rmse * rmse + prior,
        }))
    };
    let mut ranked = Vec::new();
    for bias in [0., -1., 1.] {
        let mut mass = nominal.clone();
        if bias != 0. {
            for (g, total) in groups.iter().zip(&totals) {
                let diameters: Vec<_> = g.iter().map(|&i| cfg.media[i].diameter_mm).collect();
                let span = (diameters.iter().copied().fold(0., f64::max)
                    - diameters.iter().copied().fold(f64::INFINITY, f64::min))
                .max(1.);
                let average = diameters.iter().sum::<f64>() / g.len() as f64;
                let weights: Vec<_> = diameters
                    .into_iter()
                    .map(|d| (bias * (d - average) / span).exp())
                    .collect();
                let sum: f64 = weights.iter().sum();
                for (&i, weight) in g.iter().zip(weights) {
                    mass[i] = total * weight / sum;
                }
            }
        }
        let initial = evaluate(&mass)?;
        let mut best = initial.as_ref().map_or(f64::INFINITY, |v| v.score);
        ranked.extend(initial);
        for size in [0.20, 0.08, 0.03] {
            let mut candidates = Vec::new();
            for (g, total) in groups.iter().zip(&totals) {
                for &i in g {
                    let delta = mass[i].min(total * size);
                    if delta <= 1e-8 {
                        continue;
                    }
                    candidates.extend(g.iter().filter(|&&j| j != i).map(|&j| (i, j, delta)));
                }
            }
            let mut next = mass.clone();
            for n in 0..candidates.len().min(48) {
                let index = if candidates.len() > 48 {
                    n * (candidates.len() - 1) / 47
                } else {
                    n
                };
                let (i, j, delta) = candidates[index];
                let mut trial = mass.clone();
                trial[i] -= delta;
                trial[j] += delta;
                if let Some(result) = evaluate(&trial)? {
                    if result.score < best {
                        best = result.score;
                        next = trial;
                    }
                    ranked.push(result);
                }
            }
            mass = next;
        }
    }
    ranked.sort_by(|a, b| a.score.total_cmp(&b.score));
    let mut variants: Vec<ChargeVariant> = Vec::new();
    for variant in ranked {
        if variants.iter().any(|v| {
            v.media
                .iter()
                .zip(&variant.media)
                .map(|(a, b)| (a.initial_t - b.initial_t).abs())
                .sum::<f64>()
                < 0.03 * totals.iter().sum::<f64>()
        }) {
            continue;
        }
        variants.push(variant);
        if variants.len() == 3 {
            break;
        }
    }
    ensure!(
        !variants.is_empty(),
        "Нет допустимых составов с выпуском и заполнением до 40%"
    );
    Ok(variants)
}

pub fn history_csv(path: &Path) -> Result<(Vec<Value>, f64)> {
    let raw = files::read_bounded(path, 32 * 1024 * 1024)?;
    let (text, _, errors) = encoding_rs::UTF_8.decode(&raw);
    let text = if errors {
        encoding_rs::WINDOWS_1251.decode(&raw).0
    } else {
        text
    };
    ensure!(!text.contains('\0'), "CSV содержит нулевой символ");
    let header = text.lines().next().context("Пустой CSV")?;
    let delimiter = if header.contains(';') { b';' } else { b',' };
    let mut rows = csv::ReaderBuilder::new()
        .delimiter(delimiter)
        .from_reader(text.as_bytes());
    let keys = [
        "period",
        "production_t",
        "start_media_t",
        "reload_t",
        "end_media_t",
        "removed_media_t",
    ];
    let columns = keys
        .iter()
        .map(|key| {
            rows.headers()?
                .iter()
                .position(|h| h == *key)
                .with_context(|| format!("В CSV отсутствует поле {key}"))
        })
        .collect::<Result<Vec<_>>>()?;
    let mut output = Vec::new();
    let (mut total_loss, mut total_production) = (0., 0.);
    for record in rows.records() {
        let record = record?;
        ensure!(output.len() < 100_000, "В журнале более 100 000 строк");
        let parse = |i: usize| -> Result<f64> {
            let n: f64 = record[columns[i]].trim().replace(',', ".").parse()?;
            ensure!(
                n.is_finite() && n >= 0.,
                "Некорректное значение в {}",
                keys[i]
            );
            Ok(n)
        };
        let (product, start, reload, end, removed) =
            (parse(1)?, parse(2)?, parse(3)?, parse(4)?, parse(5)?);
        let loss = start + reload - end - removed;
        let gmcr = loss * 1e6 / product;
        ensure!(
            loss >= -0.001 && product > 0. && gmcr.is_finite(),
            "Проверьте баланс и выпуск"
        );
        total_loss += loss;
        total_production += product;
        output.push(json!({"period": &record[columns[0]], "production_t": product, "start_media_t": start,
            "reload_t": reload, "end_media_t": end, "removed_media_t": removed, "loss_t": loss, "gmcr_g_t": gmcr}));
    }
    let gross = 1e6 * total_loss / total_production;
    ensure!(
        !output.is_empty() && gross.is_finite(),
        "Не удалось рассчитать расход по журналу"
    );
    Ok((output, gross))
}
