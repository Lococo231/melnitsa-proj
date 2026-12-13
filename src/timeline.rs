use crate::config::{
    Config, Direction, Event, MEASURED, Media, MediaEvent, PARAMETERS, PROFILES, hour_key,
    hour_value,
};
use crate::model::{self, Cohort, MaterialState, Quality};
use anyhow::{Result, bail, ensure};
use serde::{Deserialize, Serialize};
use std::collections::{BTreeMap, BTreeSet};
use std::sync::atomic::{AtomicBool, Ordering};

#[derive(Clone, Debug, Serialize, Deserialize)]
pub struct CementState {
    pub profile: String,
    pub shares: BTreeMap<String, f64>,
    pub remaining_h: f64,
}
impl CementState {
    fn steady(profile: &str) -> Self {
        Self {
            profile: profile.into(),
            shares: BTreeMap::from([(profile.into(), 1.)]),
            remaining_h: 0.,
        }
    }
}
#[derive(Clone)]
struct Transition {
    start: f64,
    initial: CementState,
}
impl Transition {
    fn at(&self, hour: f64) -> CementState {
        let duration = self.initial.remaining_h;
        let remaining_h = (self.start + duration - hour).clamp(0., duration);
        if remaining_h <= 1e-9 {
            return CementState::steady(&self.initial.profile);
        }
        let fraction = remaining_h / duration;
        let mut shares: BTreeMap<_, _> = self
            .initial
            .shares
            .iter()
            .map(|(key, value)| (key.clone(), value * fraction))
            .collect();
        *shares.entry(self.initial.profile.clone()).or_default() += 1. - fraction;
        CementState {
            profile: self.initial.profile.clone(),
            shares,
            remaining_h,
        }
    }
    fn change(&mut self, profile: &str, hour: f64, duration: f64) {
        if profile == self.initial.profile {
            return;
        }
        let before = self.at(hour);
        self.start = hour;
        self.initial = CementState {
            profile: profile.into(),
            shares: before.shares,
            remaining_h: duration,
        };
    }
}

pub const TARGET_LABELS: [&str; 4] = ["R0,08", "R0,045", "Блейн", "Выпуск"];
pub type Bound = (Option<f64>, Option<f64>);
pub fn bounds(profile: &str) -> [Bound; 3] {
    let (r008, r0045, blaine) = match PROFILES.iter().position(|&p| p == profile) {
        Some(1) => (Some(1.5), Some((30., 34.)), Some((3500., 3800.))),
        Some(2) => (None, Some((28., 32.)), Some((3800., 4200.))),
        Some(3) => (Some(3.), Some((34., 38.)), Some((3000., 3400.))),
        Some(4) => (Some(3.), Some((34., 38.)), Some((3000., 3500.))),
        Some(5) => (None, None, None),
        _ => (Some(2.), Some((33., 36.)), Some((3200., 3500.))),
    };
    let pair = |v: Option<(f64, f64)>| v.map_or((None, None), |(lo, hi)| (Some(lo), Some(hi)));
    [(None, r008), pair(r0045), pair(blaine)]
}
pub fn target_checks(quality: &Quality, cement: &CementState, target: f64) -> ([bool; 4], f64) {
    let mut violations = [false; 4];
    let mut distance = 0.;
    if cement.remaining_h == 0. {
        for (i, ((lo, hi), value)) in bounds(&cement.profile)
            .into_iter()
            .zip(quality.metrics())
            .enumerate()
        {
            if lo.is_none() && hi.is_none() {
                continue;
            }
            let deviation = value.map_or(10., |x| {
                lo.map_or(0., |l| (l - x - 1e-10).max(0.) / l.abs().max(1.))
                    + hi.map_or(0., |h| (x - h - 1e-10).max(0.) / h.abs().max(1.))
            });
            violations[i] = deviation > 0.;
            distance += deviation;
        }
    }
    violations[3] = quality.product.is_none() || quality.product_tph < target - 0.01;
    distance += (target - quality.product_tph).max(0.) / target.max(1.);
    (violations, distance)
}

#[derive(Clone, Debug, Serialize, Deserialize)]
pub struct Row {
    pub hour: f64,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub machine: Option<crate::config::Mill>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub archived_pieces: Option<u64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub archived_media_t: Option<f64>,
    pub quality: Quality,
    pub cement: CementState,
    pub produced_t: f64,
    pub wear_t: f64,
    pub violations: [bool; 4],
    pub diameter_mass: Vec<(usize, f64, f64)>,
}
impl Row {
    pub fn compliant(&self) -> bool {
        !self.violations.iter().any(|v| *v)
    }
}
#[derive(Clone, Debug, Serialize, Deserialize)]
pub struct State {
    pub cohorts: Vec<Cohort>,
    pub material: MaterialState,
    pub accumulated_wear_t: f64,
    pub accumulated_product_t: f64,
    pub reference: f64,
    pub consumed: Vec<Event>,
    pub cement: CementState,
}
#[derive(Clone, Debug, Serialize, Deserialize)]
pub struct Change {
    pub hour: f64,
    pub operation: String,
    pub detail: String,
    #[serde(default, skip_serializing_if = "serde_json::Map::is_empty")]
    pub fields: serde_json::Map<String, serde_json::Value>,
}
#[derive(Clone, Debug, Serialize, Deserialize)]
pub struct Segment {
    pub config: Config,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub recorded_at: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub applied_events: Option<Vec<Event>>,
    pub rows: Vec<Row>,
    pub final_state: State,
    pub changes: Vec<Change>,
}
impl Segment {
    pub fn hours(&self) -> f64 {
        self.config.end()
    }

    pub(crate) fn plan_events(&self, previous: Option<&Segment>) -> Vec<&Event> {
        self.applied_events.as_ref().map_or_else(
            || segment_events(&self.final_state, previous),
            |events| events.iter().collect(),
        )
    }

    pub(crate) fn mill_at(&self, hour: f64, previous: Option<&Segment>) -> crate::config::Mill {
        let parameters = self.plan_events(previous).into_iter().filter_map(|e| {
            if let Event::Parameter(change) = e {
                Some(change)
            } else {
                None
            }
        });
        let mut mill = self.config.mills[0].clone();
        for change in parameters_at(parameters, hour) {
            set_mill_parameter(&mut mill, &change.parameter, change.value);
        }
        mill
    }
}

pub(crate) fn segment_events<'a>(state: &'a State, previous: Option<&Segment>) -> Vec<&'a Event> {
    let old = previous.map_or(&[][..], |s| s.final_state.consumed.as_slice());
    if let Some(new) = state.consumed.strip_prefix(old) {
        return new.iter().collect();
    }
    let mut consumed: Vec<_> = old.iter().collect();
    state
        .consumed
        .iter()
        .filter(|event| {
            if let Some(i) = consumed.iter().position(|old| old == event) {
                consumed.remove(i);
                false
            } else {
                true
            }
        })
        .collect()
}

pub(crate) fn parameters_at<'a>(
    events: impl Iterator<Item = &'a crate::config::ParameterEvent>,
    hour: f64,
) -> Vec<&'a crate::config::ParameterEvent> {
    let mut ordered: Vec<_> = events
        .filter(|e| hour_key(e.hour) <= hour_key(hour))
        .collect();
    ordered.sort_by_key(|e| hour_key(e.hour));
    ordered
}

pub(crate) fn set_mill_parameter(
    mill: &mut crate::config::Mill,
    key: &str,
    value: f64,
) -> Option<f64> {
    Some(match key {
        "rpm" => std::mem::replace(&mut mill.rpm, value),
        "power_kw" => std::mem::replace(&mut mill.power_kw, value),
        "diameter_m" => {
            let previous = std::mem::replace(&mut mill.diameter_m, value);
            for chamber in &mut mill.chambers {
                let old = chamber.diameter_m.unwrap_or(previous);
                chamber.diameter_m = Some(if (old - previous).abs() < 1e-6 {
                    value
                } else {
                    old.min(value)
                });
            }
            previous
        }
        _ => return None,
    })
}

struct Runtime {
    cfg: Config,
    cohorts: Vec<Cohort>,
    material: MaterialState,
    reference: f64,
    requested: f64,
    default_target: f64,
    schedule_active: bool,
    transition: Transition,
    wear_t: f64,
    produced_t: f64,
}

pub fn compatible(cfg: &Config, previous: &Segment) -> bool {
    if cfg.mills.len() != 1 || previous.config.mills.len() != 1 {
        return false;
    }
    let mill = &cfg.mills[0];
    let old = &previous.config.mills[0];
    mill.name == old.name
        && mill.diaphragm_m == old.diaphragm_m
        && mill
            .chambers
            .iter()
            .map(|ch| ch.length_m)
            .eq(old.chambers.iter().map(|ch| ch.length_m))
        && cfg.media == previous.config.media
}

fn pending(cfg: &Config, previous: Option<&Segment>) -> Result<(Vec<Event>, Vec<Event>)> {
    let mut pending = Vec::new();
    let mut retained = Vec::new();
    let mut old = if let Some(previous) = previous {
        ensure!(
            compatible(cfg, previous),
            "Изменилась мельница, длина камер или начальная загрузка. Начните новую серию."
        );
        previous.final_state.consumed.clone()
    } else {
        vec![]
    };
    for event in cfg.events() {
        if let Some(i) = old.iter().position(|e| *e == event) {
            retained.push(old.remove(i));
        } else {
            pending.push(event);
        }
    }
    cfg.validate_events(&pending, cfg.end())?;
    pending.retain(|e| e.hour() <= cfg.end());
    Ok((pending, retained))
}

fn change_media(cohorts: &mut Vec<Cohort>, event: &MediaEvent) -> Result<(u64, f64)> {
    let row = &event.target;
    if event.direction == Direction::Add {
        let count = match event.pieces {
            Some(n) => n,
            None => row.pieces(event.tons)?,
        };
        let batch = Cohort::new(row.clone(), count);
        let kg = batch.mass_kg();
        cohorts.push(batch);
        return Ok((count, kg / 1000.));
    }
    let group: Vec<_> = cohorts
        .iter()
        .enumerate()
        .filter(|(_, c)| c.pieces > 0 && c.media.same_group(row))
        .map(|(i, c)| (i, c.pieces))
        .collect();
    let available: u64 = group.iter().map(|(_, n)| n).sum();
    ensure!(
        available > 0,
        "Нет доступных тел для выгрузки ({})",
        row.label()
    );
    let mass: f64 = group.iter().map(|(i, _)| cohorts[*i].mass_kg()).sum();
    let count = event
        .pieces
        .unwrap_or_else(|| (event.tons * 1000. / (mass / available as f64) + 0.5).floor() as u64);
    ensure!(
        count > 0 && count <= available,
        "Количество для выгрузки должно быть от 1 до {available} шт."
    );
    let mut apportioned: Vec<_> = group
        .iter()
        .map(|&(i, n)| {
            let share = u128::from(count) * u128::from(n);
            (
                i,
                (share / u128::from(available)) as u64,
                share % u128::from(available),
                n,
            )
        })
        .collect();
    let remaining = count - apportioned.iter().map(|(_, n, _, _)| n).sum::<u64>();
    apportioned.sort_by_key(|(_, _, remainder, n)| std::cmp::Reverse((*remainder, *n)));
    let mut removed = 0.;
    for (rank, (i, base, _, _)) in apportioned.into_iter().enumerate() {
        let n = base + u64::from((rank as u64) < remaining);
        removed += n as f64 * cohorts[i].media.piece_mass(cohorts[i].diameter_mm);
        cohorts[i].remove(n);
    }
    Ok((count, removed / 1000.))
}

impl Runtime {
    fn new(cfg: &Config, previous: Option<&Segment>) -> Result<Self> {
        cfg.validate()?;
        let requested = cfg.requested();
        let (cohorts, material, reference, transition, wear_t, produced_t) =
            if let Some(old) = previous {
                ensure!(
                    compatible(cfg, old),
                    "Изменилась мельница или начальная загрузка"
                );
                let state = &old.final_state;
                let mut transition = Transition {
                    start: 0.,
                    initial: state.cement.clone(),
                };
                transition.change(cfg.profile(), 0., cfg.cement_transition_h);
                (
                    state.cohorts.clone(),
                    state.material.clone(),
                    state.reference,
                    transition,
                    state.accumulated_wear_t,
                    state.accumulated_product_t,
                )
            } else {
                let cohorts = model::initial_cohorts(cfg)?;
                let reference = model::reference_weight(cfg, &cohorts);
                let material = model::initialize(cfg, &cohorts, requested)?;
                (
                    cohorts,
                    material,
                    reference,
                    Transition {
                        start: 0.,
                        initial: CementState::steady(cfg.profile()),
                    },
                    0.,
                    0.,
                )
            };
        Ok(Self {
            cfg: cfg.clone(),
            cohorts,
            material,
            reference,
            requested,
            default_target: requested,
            schedule_active: true,
            transition,
            wear_t,
            produced_t,
        })
    }

    fn execute(&mut self, event: &Event, hour: f64) -> Result<Change> {
        if let Some(media) = event.as_media() {
            let (n, mass) = change_media(&mut self.cohorts, &media)?;
            if self.reference <= 0. {
                self.reference = model::reference_weight(&self.cfg, &self.cohorts);
            }
            return Ok(Change {
                hour,
                operation: if media.direction == Direction::Add {
                    "Догрузка"
                } else {
                    "Выгрузка"
                }
                .into(),
                detail: format!("{} · {n} шт. · {mass:.4} т", media.target.label()),
                fields: serde_json::Map::from_iter([
                    ("Камера".into(), media.target.chamber.into()),
                    ("Диаметр, мм".into(), media.target.diameter_mm.into()),
                    (
                        "Изменение, т".into(),
                        (if media.direction == Direction::Remove {
                            -mass
                        } else {
                            mass
                        })
                        .into(),
                    ),
                    (
                        "Изменение, шт".into(),
                        (if media.direction == Direction::Remove {
                            -(n as i64)
                        } else {
                            n as i64
                        })
                        .into(),
                    ),
                ]),
            });
        }
        let mut fields = serde_json::Map::new();
        let (operation, detail) = match event {
            Event::Cement(e) => {
                let profile = self.transition.initial.profile.clone();
                self.transition
                    .change(&e.profile, hour, self.cfg.cement_transition_h);
                fields.insert("Марка до".into(), profile.clone().into());
                fields.insert("Марка после".into(), e.profile.clone().into());
                ("Смена марки", format!("{profile} → {}", e.profile))
            }
            Event::Feed(e) if self.schedule_active => {
                let old = self.requested;
                self.requested = e.tph;
                if hour == 0. {
                    self.default_target = e.tph;
                }
                fields.insert("Было, т/ч".into(), old.into());
                fields.insert("Стало, т/ч".into(), e.tph.into());
                ("График подачи", format!("{old:.2} → {:.2} т/ч", e.tph))
            }
            Event::Feed(_) => ("График подачи", "Действует явная уставка оператора".into()),
            Event::Parameter(e) => {
                let mill = &mut self.cfg.mills[0];
                let label = PARAMETERS
                    .iter()
                    .find(|p| p.0 == e.parameter)
                    .map(|p| p.1)
                    .unwrap_or(&e.parameter);
                let value = e.value;
                let old = if let Some(old) = set_mill_parameter(mill, &e.parameter, value) {
                    old
                } else {
                    match e.parameter.as_str() {
                        "fresh_feed_tph" => {
                            self.schedule_active = false;
                            self.cfg.throughput_mode = MEASURED.into();
                            self.cfg.fresh_feed_tph = value;
                            self.default_target = value;
                            std::mem::replace(&mut self.requested, value)
                        }
                        "recycle_ratio" => std::mem::replace(&mut self.cfg.recycle_ratio, value),
                        "material_hold_t" => {
                            std::mem::replace(&mut self.cfg.material_hold_t, value)
                        }
                        "moisture_pct" => std::mem::replace(&mut self.cfg.moisture_pct, value),
                        "temperature_c" => std::mem::replace(&mut self.cfg.temperature_c, value),
                        _ => bail!("Недопустимый параметр"),
                    }
                };
                fields.insert("Переменная".into(), label.into());
                fields.insert("Было".into(), old.into());
                fields.insert("Стало".into(), value.into());
                (
                    "Изменение параметра",
                    format!("{label} · {old:.3} → {value:.3}"),
                )
            }
            _ => unreachable!("операции с телами уже обработаны"),
        };
        Ok(Change {
            hour,
            operation: operation.into(),
            detail,
            fields,
        })
    }
    fn row(&self, hour: f64, spatial: bool, media_details: bool) -> Result<Row> {
        let quality = model::snapshot(
            &self.cfg,
            &self.cohorts,
            self.requested,
            &self.material,
            spatial,
        )?;
        let cement = self.transition.at(hour);
        let (violations, _) = target_checks(
            &quality,
            &cement,
            self.cfg.target_product_tph.unwrap_or(self.default_target),
        );
        let diameter_mass = if media_details {
            self.cohorts
                .iter()
                .filter(|c| c.pieces > 0)
                .map(|c| (c.media.chamber, c.diameter_mm, c.mass_kg() / 1000.))
                .collect()
        } else {
            vec![]
        };
        Ok(Row {
            hour,
            machine: self.cfg.mills.first().cloned(),
            archived_pieces: None,
            archived_media_t: None,
            quality,
            cement,
            produced_t: self.produced_t,
            wear_t: self.wear_t,
            violations,
            diameter_mass,
        })
    }
    fn advance(&mut self, dt: f64) -> Result<()> {
        let (wear, product) = model::advance(
            &self.cfg,
            &mut self.cohorts,
            &mut self.material,
            self.requested,
            self.reference,
            dt,
        )?;
        self.wear_t += wear;
        self.produced_t += product;
        Ok(())
    }
}

struct Clock {
    ticks: Vec<i64>,
    observed: BTreeSet<i64>,
    events: BTreeMap<i64, Vec<Event>>,
}
impl Clock {
    fn new(cfg: &Config, pending: Vec<Event>, initial_transition: f64) -> Self {
        let end = cfg.end();
        let steps = ((end / cfg.step_h.max(end / 400.)).ceil() as usize)
            .max((end.ceil() as usize).min(400))
            .max(1);
        let n = steps.min(100);
        let mut observed: BTreeSet<_> = (0..=n)
            .map(|i| hour_key(end * i as f64 / n as f64))
            .collect();
        observed.extend(
            (1..=cfg.simulation_days).map(|d| hour_key(d as f64 * cfg.simulation_hours_per_day)),
        );
        let mut events: BTreeMap<_, Vec<_>> = BTreeMap::new();
        for event in pending {
            let hour = hour_key(event.hour());
            if matches!(event, Event::Cement(_)) {
                let complete = hour_value(hour) + cfg.cement_transition_h;
                if complete <= end {
                    observed.insert(hour_key(complete));
                }
            }
            observed.insert(hour);
            events.entry(hour).or_default().push(event);
        }
        if initial_transition > 0. && initial_transition <= end {
            observed.insert(hour_key(initial_transition));
        }
        let mut ticks = observed.clone();
        ticks.extend((0..=steps).map(|i| hour_key(end * i as f64 / steps as f64)));
        Self {
            ticks: ticks.into_iter().collect(),
            observed,
            events,
        }
    }
}

fn check_cancel(cancel: &AtomicBool) -> Result<()> {
    ensure!(!cancel.load(Ordering::Relaxed), "Расчёт отменён");
    Ok(())
}

pub fn overview(cfg: &Config, previous: Option<&Segment>) -> Result<Row> {
    if let Some(segment) = previous
        && compatible(cfg, segment)
        && let Some(saved) = segment.rows.last()
    {
        return Ok(saved.clone());
    }
    Runtime::new(cfg, None)?.row(0., true, true)
}

pub fn simulate(cfg: &Config, previous: Option<&Segment>, cancel: &AtomicBool) -> Result<Segment> {
    let mut runtime = Runtime::new(cfg, previous)?;
    let (pending, mut consumed) = pending(cfg, previous)?;
    let mut rows = Vec::new();
    let mut changes = Vec::new();
    let clock = Clock::new(cfg, pending.clone(), runtime.transition.initial.remaining_h);
    let stride = clock.observed.len().div_ceil(63).max(1);
    // На нулевом часу начальная загрузка и подача учитываются до равновесной инициализации запаса.
    for (i, &tick) in clock.ticks.iter().enumerate() {
        check_cancel(cancel)?;
        let hour = hour_value(tick);
        if let Some(events) = clock.events.get(&tick) {
            for event in events {
                changes.push(runtime.execute(event, hour)?);
            }
        }
        if i == 0 && previous.is_none() {
            runtime.material =
                model::initialize(&runtime.cfg, &runtime.cohorts, runtime.requested)?;
        }
        let last = i + 1 == clock.ticks.len();
        if clock.observed.contains(&tick) {
            let spatial = last || rows.len() % stride == 0;
            rows.push(runtime.row(hour, spatial, true)?);
        }
        if !last {
            runtime.advance(hour_value(clock.ticks[i + 1] - tick))?;
        }
    }
    consumed.extend(pending.iter().cloned());
    let state = State {
        cohorts: runtime.cohorts,
        material: runtime.material,
        reference: runtime.reference,
        accumulated_wear_t: runtime.wear_t,
        accumulated_product_t: runtime.produced_t,
        consumed,
        cement: runtime.transition.at(cfg.end()),
    };
    let mut config = cfg.clone();
    config.horizon_h = cfg.end();
    Ok(Segment {
        config,
        recorded_at: None,
        applied_events: Some(pending),
        rows,
        final_state: state,
        changes,
    })
}

#[derive(Clone, Debug)]
pub struct Recommendation {
    pub actions: Vec<MediaEvent>,
    pub valid_from: Option<f64>,
    pub duration: f64,
    pub evaluated: usize,
}

impl Recommendation {
    pub fn empty_status(&self, baseline: Option<&Segment>) -> &'static str {
        if baseline.is_some_and(|s| s.rows.iter().all(Row::compliant)) {
            "На базовой траектории отклонений нет."
        } else if self.evaluated == 0 {
            "Среди доступных фракций отсутствуют операции для проверки."
        } else {
            "Среди проверенных вариантов соответствие целям не найдено."
        }
    }
}

fn candidates(cfg: &Config, runtime: &Runtime, hour: f64) -> Result<Vec<MediaEvent>> {
    let mut groups: Vec<Media> = Vec::new();
    for row in cfg
        .media
        .iter()
        .chain(runtime.cohorts.iter().map(|c| &c.media))
    {
        if !groups.iter().any(|r| r.same_group(row)) {
            groups.push(row.clone());
        }
    }
    for ch in 1..=cfg.mills[0].chambers.len() {
        if let Some(base) = cfg.media.iter().find(|r| r.chamber == ch) {
            let sizes: &[f64] = match (cfg.mills[0].chambers.len(), ch) {
                (1, _) => &[90., 80., 70., 60., 50., 40., 30., 25., 20., 17.],
                (2, 1) => &[90., 80., 70., 60., 50., 40.],
                _ => &[50., 40., 30., 25., 20., 17.],
            };
            for &d in sizes.iter().filter(|&&d| d > cfg.retention_mm) {
                let row = Media {
                    diameter_mm: d,
                    initial_t: 0.,
                    ..base.clone()
                };
                if !groups.iter().any(|r| r.same_group(&row)) {
                    groups.push(row);
                }
            }
        }
    }
    let mut groups_actions = Vec::new();
    for target in &groups {
        let group: Vec<_> = runtime
            .cohorts
            .iter()
            .filter(|c| c.media.same_group(target))
            .collect();
        let live: u64 = group.iter().map(|c| c.pieces).sum();
        let t = group.iter().map(|c| c.mass_kg()).sum::<f64>() / 1000.;
        let nominal = cfg
            .media
            .iter()
            .filter(|r| r.same_group(target))
            .map(|r| r.initial_t)
            .sum::<f64>();
        let scale = t.max(nominal);
        let mut actions = Vec::new();
        let mut seen = BTreeSet::new();
        for tons in [
            scale * 0.05,
            0.5,
            scale * 0.10,
            1.,
            scale * 0.20,
            2.,
            scale * 0.35,
            4.,
        ] {
            for direction in [Direction::Add, Direction::Remove] {
                let pieces = if direction == Direction::Add {
                    target.pieces(tons)?
                } else if t > 0. {
                    (tons / t * live as f64 + 0.5).floor() as u64
                } else {
                    0
                };
                if pieces > 0
                    && (direction == Direction::Add || pieces <= live)
                    && seen.insert((direction == Direction::Add, pieces))
                {
                    actions.push(MediaEvent {
                        hour,
                        direction,
                        target: target.clone(),
                        tons,
                        pieces: Some(pieces),
                    });
                }
            }
        }
        groups_actions.push(actions);
    }
    let mut result = Vec::new();
    for index in 0..groups_actions
        .iter()
        .map(Vec::len)
        .max()
        .unwrap_or_default()
    {
        for actions in &groups_actions {
            if let Some(action) = actions.get(index) {
                result.push(action.clone());
                if result.len() == 84 {
                    return Ok(result);
                }
            }
        }
    }
    Ok(result)
}

impl Runtime {
    fn duplicate(&self) -> Self {
        Self {
            cfg: self.cfg.clone(),
            cohorts: self.cohorts.clone(),
            material: self.material.clone(),
            reference: self.reference,
            requested: self.requested,
            default_target: self.default_target,
            schedule_active: self.schedule_active,
            transition: self.transition.clone(),
            wear_t: self.wear_t,
            produced_t: self.produced_t,
        }
    }
}
#[derive(Clone, Copy)]
struct Score {
    valid_from: Option<f64>,
    duration: f64,
    distance: f64,
    mass: f64,
    eligible: bool,
}
fn trial(
    origin: &Runtime,
    clock: &Clock,
    start: usize,
    new_series: bool,
    actions: &[&MediaEvent],
    cancel: &AtomicBool,
) -> Result<Option<Score>> {
    let mut runtime = origin.duplicate();
    let hour = hour_value(clock.ticks[start]);
    let mut mass = 0.;
    for action in actions {
        let before: f64 = runtime.cohorts.iter().map(Cohort::mass_kg).sum();
        if runtime
            .execute(&Event::Media((*action).clone()), hour)
            .is_err()
        {
            return Ok(None);
        }
        let after: f64 = runtime.cohorts.iter().map(Cohort::mass_kg).sum();
        mass += (after - before).abs() / 1000.;
    }
    if new_series && start == 0 {
        runtime.material = model::initialize(&runtime.cfg, &runtime.cohorts, runtime.requested)?;
    }
    let first = runtime.row(hour, false, false)?;
    let eligible = first
        .quality
        .chambers
        .iter()
        .all(|c| (0.18 - 1e-9..=0.40 + 1e-9).contains(&c.fill));
    let mut score = Score {
        valid_from: None,
        duration: 0.,
        distance: f64::INFINITY,
        mass,
        eligible,
    };
    for i in start..clock.ticks.len() {
        check_cancel(cancel)?;
        let tick = clock.ticks[i];
        let now = hour_value(tick);
        if i > start
            && let Some(events) = clock.events.get(&tick)
        {
            for event in events {
                if runtime.execute(event, now).is_err() {
                    return Ok(None);
                }
            }
        }
        if clock.observed.contains(&tick) {
            let r = if i == start {
                first.clone()
            } else {
                runtime.row(now, false, false)?
            };
            let (_, distance) = target_checks(
                &r.quality,
                &r.cement,
                runtime
                    .cfg
                    .target_product_tph
                    .unwrap_or(runtime.default_target),
            );
            score.distance = distance;
            if r.compliant() && now <= hour + 4. + 1e-9 && score.valid_from.is_none() {
                score.valid_from = Some(now);
            }
            if let Some(from) = score.valid_from {
                score.duration = now - from;
            }
            if !r.compliant() && (score.valid_from.is_some() || now >= hour + 4.) {
                break;
            }
        }
        if let Some(next) = clock.ticks.get(i + 1) {
            runtime.advance(hour_value(*next - tick))?;
        }
    }
    Ok(Some(score))
}

pub fn recommend(
    cfg: &Config,
    previous: Option<&Segment>,
    baseline: &Segment,
    cancel: &AtomicBool,
) -> Result<Recommendation> {
    let Some(bad) = baseline.rows.iter().position(|r| !r.compliant()) else {
        return Ok(Recommendation {
            actions: vec![],
            valid_from: None,
            duration: 0.,
            evaluated: 0,
        });
    };
    let hour = baseline.rows[bad.saturating_sub(1)].hour;
    let (pending, _) = pending(cfg, previous)?;
    let mut runtime = Runtime::new(cfg, previous)?;
    let clock = Clock::new(cfg, pending, runtime.transition.initial.remaining_h);
    let start = clock
        .ticks
        .binary_search(&hour_key(hour))
        .expect("час базовой траектории");
    for i in 0..=start {
        check_cancel(cancel)?;
        let tick = clock.ticks[i];
        if let Some(events) = clock.events.get(&tick) {
            for e in events {
                runtime.execute(e, hour_value(tick))?;
            }
        }
        if i == 0 && previous.is_none() {
            runtime.material =
                model::initialize(&runtime.cfg, &runtime.cohorts, runtime.requested)?;
        }
        if i < start {
            runtime.advance(hour_value(clock.ticks[i + 1] - tick))?;
        }
    }
    let candidates = candidates(cfg, &runtime, hour)?;
    let mut best: Option<(Vec<usize>, Score)> = None;
    let mut evaluated = 0;
    let mut level: Vec<Vec<usize>> = (0..candidates.len()).map(|i| vec![i]).collect();
    let rank = |(indices, score): &(Vec<usize>, Score)| {
        (
            score.valid_from.is_none(),
            -score.duration,
            indices.len(),
            score.mass,
            score.distance,
        )
    };
    for depth in 1..=3 {
        let mut ranked = Vec::new();
        for indices in level {
            check_cancel(cancel)?;
            evaluated += 1;
            let actions: Vec<_> = indices.iter().map(|i| &candidates[*i]).collect();
            if let Some(score) = trial(
                &runtime,
                &clock,
                start,
                previous.is_none(),
                &actions,
                cancel,
            )? {
                let result = (indices, score);
                if score.eligible
                    && score.duration > 1e-9
                    && score.valid_from.is_some()
                    && best
                        .as_ref()
                        .is_none_or(|current| rank(&result) < rank(current))
                {
                    best = Some(result.clone());
                }
                ranked.push(result);
            }
        }
        if depth == 3
            || best
                .as_ref()
                .is_some_and(|(_, score)| score.duration >= cfg.end() - hour - 1e-9)
        {
            break;
        }
        ranked.sort_by(|a, b| {
            let score_rank = |v: &(Vec<usize>, Score)| (-v.1.duration, v.1.distance, v.1.mass);
            score_rank(a)
                .partial_cmp(&score_rank(b))
                .unwrap_or(std::cmp::Ordering::Equal)
        });
        let mut combinations = BTreeSet::new();
        let mut next = Vec::new();
        let limit = if depth == 1 { 120 } else { 60 };
        for candidate in 0..candidates.len() {
            for (seed, _) in ranked.iter().take(20) {
                if seed.iter().any(|i| {
                    candidates[*i]
                        .target
                        .same_group(&candidates[candidate].target)
                }) {
                    continue;
                }
                let mut combination = seed.clone();
                combination.push(candidate);
                combination.sort_unstable();
                if combinations.insert(combination.clone()) {
                    next.push(combination);
                }
                if next.len() == limit {
                    break;
                }
            }
            if next.len() == limit {
                break;
            }
        }
        level = next;
    }
    let (actions, valid_from, duration) = best.map_or((vec![], None, 0.), |(indices, score)| {
        (
            indices.iter().map(|i| candidates[*i].clone()).collect(),
            score.valid_from,
            score.duration,
        )
    });
    Ok(Recommendation {
        actions,
        valid_from,
        duration,
        evaluated,
    })
}
