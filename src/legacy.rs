use crate::{
    config::{Config, Event, Media},
    files,
    model::{self, Cohort, MaterialState, Quality},
    timeline::{CementState, Change, Row, Segment, State},
};
use anyhow::{Context, Result, ensure};
use serde::Deserialize;
use serde_json::Value;

// Read the published Python archive schema. Imported records retain observed rows and final state.
#[derive(Deserialize)]
struct Saved {
    snapshot: Value,
    #[serde(default)]
    recorded_at: Option<String>,
    #[serde(default)]
    timestamp: Option<String>,
    #[serde(default)]
    plan: Option<SavedPlans>,
    result: SavedRun,
}
#[derive(Deserialize)]
struct SavedRun {
    baseline: Vec<SavedRow>,
    final_state: SavedState,
    hours: f64,
    #[serde(default)]
    days: Option<u16>,
    #[serde(default)]
    hours_per_day: Option<f64>,
    #[serde(default)]
    cement_changes: Vec<Value>,
    #[serde(default)]
    media_changes: Vec<Value>,
    #[serde(default)]
    parameter_changes: Vec<Value>,
}
#[derive(Deserialize)]
struct SavedState {
    cohorts: Vec<SavedCohort>,
    material_state: SavedMaterial,
    wear_cumulative_t: f64,
    production_t: f64,
    reference_weight: f64,
    #[serde(default)]
    cement_state: Option<CementState>,
    #[serde(default)]
    consumed_plans: Option<SavedPlans>,
}
#[derive(Deserialize)]
struct SavedCohort {
    #[serde(flatten)]
    media: Media,
    n: u64,
    d: f64,
    #[serde(default)]
    seg_d: Option<f64>,
    initial_kg: f64,
    #[serde(default)]
    cumulative_loss_kg: f64,
    #[serde(default)]
    removed_kg: f64,
}
#[derive(Deserialize)]
struct SavedMaterial {
    stocks_t: Vec<model::Fractions>,
    clog_fraction: f64,
    initial_stock_t: f64,
    cumulative_feed_t: f64,
    cumulative_out_t: f64,
    last_feed_tph: f64,
    last_out_tph: f64,
}
#[derive(Deserialize, Default)]
#[serde(default)]
struct SavedPlans {
    throughput_schedule: Vec<crate::config::FeedEvent>,
    manual_reloads: Vec<crate::config::Reload>,
    media_events: Vec<crate::config::MediaEvent>,
    parameter_events: Vec<crate::config::ParameterEvent>,
    cement_events: Vec<crate::config::CementEvent>,
}
impl SavedPlans {
    fn events(self) -> Vec<Event> {
        self.manual_reloads
            .into_iter()
            .map(Event::Reload)
            .chain(self.throughput_schedule.into_iter().map(Event::Feed))
            .chain(self.parameter_events.into_iter().map(Event::Parameter))
            .chain(self.cement_events.into_iter().map(Event::Cement))
            .chain(self.media_events.into_iter().map(Event::Media))
            .collect()
    }
}
#[derive(Deserialize)]
struct SavedRow {
    hour: f64,
    media_mass_t: Option<f64>,
    piece_count: Option<u64>,
    rpm: Option<f64>,
    power_kw: Option<f64>,
    diameter_m: Option<f64>,
    profile: String,
    #[serde(default)]
    cement_shares: std::collections::BTreeMap<String, f64>,
    #[serde(default)]
    cement_remaining_h: f64,
    production_t: f64,
    wear_cumulative_t: f64,
    r008: Option<f64>,
    r0045: Option<f64>,
    blaine_proxy: Option<f64>,
    throughput: f64,
    fresh_feed_tph: f64,
    actual_feed_tph: f64,
    charge_capacity_tph: f64,
    screen_flow_tph: Option<f64>,
    screen_capacity_tph: Option<f64>,
    clog_fraction: Option<f64>,
    retained_t: Option<f64>,
    material_hold_t: f64,
    quality_available: bool,
    #[serde(default)]
    violations: Vec<String>,
    #[serde(default)]
    spatial_fractions: Option<Vec<SavedPoint>>,
    #[serde(default)]
    charge_sizes: Vec<(usize, f64, f64)>,
    #[serde(default)]
    chamber_hold_t: std::collections::BTreeMap<String, f64>,
}
#[derive(Deserialize)]
struct SavedPoint {
    chamber: usize,
    position_m: f64,
    fractions: Option<model::Fractions>,
}
impl SavedRow {
    fn cement(&self) -> CementState {
        let shares = if self.cement_shares.is_empty() {
            std::collections::BTreeMap::from([(self.profile.clone(), 1.)])
        } else {
            self.cement_shares.clone()
        };
        CementState {
            profile: self.profile.clone(),
            shares,
            remaining_h: self.cement_remaining_h,
        }
    }
}

pub fn segment(value: Value, previous: Option<&Segment>) -> Result<Segment> {
    let saved: Saved =
        serde_json::from_value(value).context("Не удалось прочитать формат отрезка Python")?;
    let run = saved.result;
    let mut cfg = files::preset(saved.snapshot)?;
    if let Some(days) = run.days {
        cfg.simulation_days = days;
    }
    cfg.simulation_hours_per_day = run
        .hours_per_day
        .unwrap_or(run.hours / cfg.simulation_days as f64);
    cfg.horizon_h = run.hours;
    cfg.validate()?;
    ensure!(
        (cfg.end() - run.hours).abs() < 1e-8,
        "Некорректный горизонт отрезка Python"
    );
    let last = run
        .baseline
        .last()
        .context("В журнале Python отсутствуют расчётные точки")?;
    let cement = run
        .final_state
        .cement_state
        .unwrap_or_else(|| last.cement());
    let cohorts: Vec<_> = run
        .final_state
        .cohorts
        .into_iter()
        .map(|c| Cohort {
            media: c.media,
            pieces: c.n,
            diameter_mm: c.d,
            segregation_mm: c.seg_d.unwrap_or(c.d),
            initial_kg: c.initial_kg,
            abrasion_kg: c.cumulative_loss_kg,
            discarded_kg: c.removed_kg,
        })
        .collect();
    for c in &cohorts {
        c.media.validate(cfg.mills[0].chambers.len())?;
    }
    let old = run.final_state.material_state;
    let material = MaterialState {
        stocks: old.stocks_t,
        clog: old.clog_fraction,
        initial_stock_t: old.initial_stock_t,
        cumulative_feed_t: old.cumulative_feed_t,
        cumulative_out_t: old.cumulative_out_t,
        last_feed_tph: old.last_feed_tph,
        last_out_tph: old.last_out_tph,
    };
    let applied = saved.plan.map(SavedPlans::events);
    let consumed = run.final_state.consumed_plans.map_or_else(
        || {
            let Some(applied) = &applied else {
                return vec![];
            };
            let mut configured = cfg.events();
            let mut consumed: Vec<_> = previous
                .into_iter()
                .flat_map(|previous| &previous.final_state.consumed)
                .filter_map(|event| {
                    configured
                        .iter()
                        .position(|v| v == event)
                        .map(|i| configured.remove(i))
                })
                .collect();
            consumed.extend(applied.iter().cloned());
            consumed
        },
        SavedPlans::events,
    );
    let state = State {
        cohorts,
        material,
        accumulated_product_t: run.final_state.production_t,
        accumulated_wear_t: run.final_state.wear_cumulative_t,
        reference: run.final_state.reference_weight,
        consumed,
        cement,
    };
    let current_events = applied.as_ref().map_or_else(
        || crate::timeline::segment_events(&state, previous),
        |events| events.iter().collect(),
    );
    let parameters: Vec<_> = current_events
        .into_iter()
        .filter_map(|e| {
            if let Event::Parameter(change) = e {
                Some(change)
            } else {
                None
            }
        })
        .collect();
    let operating_at = |hour| {
        let mut operating = cfg.clone();
        for e in crate::timeline::parameters_at(parameters.iter().copied(), hour) {
            match e.parameter.as_str() {
                "recycle_ratio" => operating.recycle_ratio = e.value,
                "material_hold_t" => operating.material_hold_t = e.value,
                _ => {
                    crate::timeline::set_mill_parameter(
                        &mut operating.mills[0],
                        &e.parameter,
                        e.value,
                    );
                }
            }
        }
        operating
    };
    let mut operating = operating_at(last.hour);
    archived_settings(&mut operating.mills[0], last)?;
    operating.validate()?;
    let q_final = model::snapshot(
        &operating,
        &state.cohorts,
        last.fresh_feed_tph,
        &state.material,
        true,
    )?;
    let two_chambers = cfg.mills[0].chambers.len() == 2;
    let last_index = run.baseline.len() - 1;
    let mut rows = Vec::with_capacity(run.baseline.len());
    for (i, row) in run.baseline.into_iter().enumerate() {
        let cement = row.cement();
        let violations = std::array::from_fn(|i| {
            let prefix = ["R0,08", "R0,045", "Блейн", "Производительность"][i];
            row.violations.iter().any(|label| label.starts_with(prefix))
        });
        let mut quality = if i == last_index {
            q_final.clone()
        } else {
            historical_quality(&cfg, &q_final, &row)
        };
        let present = |v| if row.quality_available { v } else { None };
        quality.r008 = present(row.r008);
        quality.r0045 = present(row.r0045);
        quality.blaine = present(row.blaine_proxy);
        quality.product_tph = row.throughput;
        quality.requested_tph = row.fresh_feed_tph;
        quality.actual_feed_tph = row.actual_feed_tph;
        quality.charge_tph = row.charge_capacity_tph;
        quality.screen_tph = row.screen_flow_tph;
        quality.screen_capacity_tph = row.screen_capacity_tph;
        quality.clog = two_chambers.then_some(row.clog_fraction).flatten();
        quality.retained_t = two_chambers.then_some(row.retained_t).flatten();
        quality.material_t = row.material_hold_t;
        let mut machine = cfg.mills[0].clone();
        for change in crate::timeline::parameters_at(parameters.iter().copied(), row.hour) {
            crate::timeline::set_mill_parameter(&mut machine, &change.parameter, change.value);
        }
        archived_settings(&mut machine, &row)?;
        if let Some(points) = row.spatial_fractions {
            if i == last_index {
                for (p, archived) in quality.points.iter_mut().zip(points) {
                    if p.chamber == archived.chamber
                        && (p.position_m - archived.position_m).abs() < 1e-8
                    {
                        p.fractions = archived.fractions;
                    }
                }
            } else {
                quality.points = points
                    .into_iter()
                    .map(|p| model::Point {
                        chamber: p.chamber,
                        position_m: p.position_m,
                        fractions: p.fractions,
                        fill: None,
                        stock_t: None,
                        media: vec![],
                    })
                    .collect();
            }
        }
        rows.push(Row {
            hour: row.hour,
            machine: Some(machine),
            archived_pieces: row.piece_count,
            archived_media_t: row.media_mass_t,
            quality,
            cement,
            produced_t: row.production_t,
            wear_t: row.wear_cumulative_t,
            violations,
            diameter_mass: row.charge_sizes,
        });
    }
    let mut changes = Vec::new();
    for (name, data) in [
        ("Смена марки", run.cement_changes),
        ("Мелющие тела", run.media_changes),
        ("Изменение параметра", run.parameter_changes),
    ] {
        for row in data {
            let Some(hour) = row["Час наработки"].as_f64() else {
                continue;
            };
            let detail = row
                .as_object()
                .map(|fields| {
                    fields
                        .iter()
                        .filter(|(k, _)| {
                            k.as_str() != "Час наработки" && k.as_str() != "День / час"
                        })
                        .map(|(k, v)| {
                            format!(
                                "{k}: {}",
                                v.as_str().map_or_else(|| v.to_string(), str::to_owned)
                            )
                        })
                        .collect::<Vec<_>>()
                        .join(" · ")
                })
                .unwrap_or_default();
            changes.push(Change {
                hour,
                operation: name.into(),
                detail,
                fields: row.as_object().cloned().unwrap_or_default(),
            });
        }
    }
    changes.sort_by(|a, b| a.hour.total_cmp(&b.hour));
    Ok(Segment {
        config: cfg,
        recorded_at: saved.recorded_at.or(saved.timestamp),
        applied_events: applied,
        rows,
        final_state: state,
        changes,
    })
}

fn archived_settings(mill: &mut crate::config::Mill, row: &SavedRow) -> Result<()> {
    for (key, value, low, high) in [
        ("diameter_m", row.diameter_m, 1., 10.),
        ("rpm", row.rpm, 0., 40.),
        ("power_kw", row.power_kw, 0., 30000.),
    ] {
        if let Some(value) = value {
            ensure!(
                (low..=high).contains(&value) && (key != "rpm" || value > 0.),
                "Некорректный архивный параметр {key}"
            );
            if key != "diameter_m" || mill.diameter_m != value {
                crate::timeline::set_mill_parameter(mill, key, value);
            }
        }
    }
    Ok(())
}

fn historical_quality(cfg: &Config, final_quality: &Quality, row: &SavedRow) -> Quality {
    let mut quality = final_quality.clone();
    quality.points.clear();
    quality.product = None;
    quality.p80_um = None;
    quality.operating_wi = None;
    for chamber in &mut quality.chambers {
        let data = row
            .charge_sizes
            .iter()
            .filter(|(ch, _, _)| *ch == chamber.chamber);
        let mass: f64 = data.clone().map(|(_, _, mass)| mass).sum();
        chamber.diameter_mm = (mass > 0.).then(|| data.map(|(_, d, m)| d * m).sum::<f64>() / mass);
        chamber.mass_t = mass;
        chamber.stock_t = row
            .chamber_hold_t
            .get(&chamber.chamber.to_string())
            .copied()
            .unwrap_or_default();
        chamber.pieces = 0;
        chamber.fill = 0.;
    }
    quality.chambers.truncate(cfg.mills[0].chambers.len());
    quality
}
