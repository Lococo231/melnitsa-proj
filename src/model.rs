use crate::config::{Config, FEED, Media, Shape};
use anyhow::{Result, ensure};
use serde::{Deserialize, Serialize};
use std::f64::consts::PI;

pub const N: usize = 15;
pub const EDGES: [f64; N + 1] = [
    80., 40., 20., 10., 5., 2.5, 1.25, 0.63, 0.2, 0.08, 0.045, 0.032, 0.02, 0.01, 0.005, 0.001,
];
const FEED_MID: [f64; 10] = [60., 28., 14., 7., 3.5, 1.8, 0.9, 0.24, 0.06, 0.02];
const FEED_EDGES: [f64; 11] = [80., 40., 20., 10., 5., 2.5, 1.25, 0.63, 0.08, 0.045, 0.01];
const FRAGMENT_RATIO: f64 = 0.55;
pub type Fractions = [f64; N];

#[derive(Clone, Debug, Serialize, Deserialize)]
pub struct Cohort {
    pub media: Media,
    pub pieces: u64,
    pub diameter_mm: f64,
    pub segregation_mm: f64,
    pub initial_kg: f64,
    pub abrasion_kg: f64,
    pub discarded_kg: f64,
}

impl Cohort {
    pub fn new(media: Media, pieces: u64) -> Self {
        let diameter_mm = media.diameter_mm;
        let initial_kg = pieces as f64 * media.piece_mass(diameter_mm);
        Self {
            media,
            pieces,
            diameter_mm,
            segregation_mm: diameter_mm,
            initial_kg,
            abrasion_kg: 0.,
            discarded_kg: 0.,
        }
    }
    pub fn mass_kg(&self) -> f64 {
        self.media.piece_mass(self.diameter_mm) * self.pieces as f64
    }
    pub fn remove(&mut self, count: u64) {
        let retained = (self.pieces - count) as f64 / self.pieces as f64;
        self.pieces -= count;
        self.initial_kg *= retained;
        self.abrasion_kg *= retained;
        self.discarded_kg *= retained;
    }
}

pub fn initial_cohorts(cfg: &Config) -> Result<Vec<Cohort>> {
    let mut cohorts = Vec::new();
    for row in &cfg.media {
        let count = row.pieces(row.initial_t)?;
        if count > 0 {
            cohorts.push(Cohort::new(row.clone(), count));
        }
    }
    Ok(cohorts)
}

fn sum(a: &Fractions) -> f64 {
    a.iter().sum()
}
fn dot(a: &Fractions, b: &Fractions) -> f64 {
    a.iter().zip(b).map(|(x, y)| x * y).sum()
}
fn midpoint() -> Fractions {
    std::array::from_fn(|i| (EDGES[i] * EDGES[i + 1]).sqrt())
}
fn normalize(a: &Fractions) -> Option<Fractions> {
    let total = sum(a);
    (total > 1e-12).then(|| a.map(|v| v / total))
}
fn expand(a: &[f64; 10]) -> Fractions {
    let total: f64 = a.iter().sum();
    let a = a.map(|v| v / total);
    let coarse = (0.63_f64 / 0.2).ln() / (0.63_f64 / 0.08).ln();
    [
        a[0],
        a[1],
        a[2],
        a[3],
        a[4],
        a[5],
        a[6],
        a[7] * coarse,
        a[7] * (1. - coarse),
        a[8],
        a[9] * 0.45,
        a[9] * 0.30,
        a[9] * 0.15,
        a[9] * 0.08,
        a[9] * 0.02,
    ]
}
fn sieve_weight(hi: f64, lo: f64, sieve: f64) -> f64 {
    ((hi / sieve).ln() / (hi / lo).ln()).clamp(0., 1.)
}
pub fn residue(comp: &Fractions, sieve: f64) -> f64 {
    100. * comp
        .iter()
        .enumerate()
        .map(|(i, part)| part * sieve_weight(EDGES[i], EDGES[i + 1], sieve))
        .sum::<f64>()
}
fn passing_size<const K: usize>(comp: &[f64], edges: &[f64; K]) -> f64 {
    let total: f64 = comp.iter().sum();
    let (mut lo, mut hi) = (edges[K - 1], edges[0]);
    for _ in 0..50 {
        let mid = (lo * hi).sqrt();
        let retained: f64 = comp
            .iter()
            .enumerate()
            .map(|(i, x)| x * sieve_weight(edges[i], edges[i + 1], mid))
            .sum();
        if retained > total * 0.2 {
            lo = mid;
        } else {
            hi = mid;
        }
    }
    1000. * (lo * hi).sqrt()
}

#[derive(Clone, Debug, Serialize, Deserialize)]
pub struct Point {
    pub chamber: usize,
    pub position_m: f64,
    pub fractions: Option<Fractions>,
    pub fill: Option<f64>,
    pub stock_t: Option<f64>,
    pub media: Vec<(f64, f64)>,
}

pub fn interpolate(points: &[Point], chamber: usize, position_m: f64) -> Option<Fractions> {
    let mut rows = points.iter().filter(|p| p.chamber == chamber);
    let mut left = rows.next()?;
    if position_m < left.position_m - 1e-8 {
        return None;
    }
    for right in rows {
        if position_m <= right.position_m + 1e-8 {
            let weight = ((position_m - left.position_m) / (right.position_m - left.position_m))
                .clamp(0., 1.);
            return match (left.fractions, right.fractions) {
                (Some(a), Some(b)) => Some(std::array::from_fn(|i| {
                    a[i] * (1. - weight) + b[i] * weight
                })),
                _ => None,
            };
        }
        left = right;
    }
    None
}

#[derive(Clone, Debug, Serialize, Deserialize)]
pub struct ChamberMetrics {
    pub chamber: usize,
    pub fill: f64,
    pub mass_t: f64,
    pub diameter_mm: Option<f64>,
    pub pieces: u64,
    pub stock_t: f64,
}

#[derive(Clone, Debug, Serialize, Deserialize)]
pub struct Quality {
    pub r008: Option<f64>,
    pub r0045: Option<f64>,
    pub blaine: Option<f64>,
    pub product: Option<Fractions>,
    pub requested_tph: f64,
    pub product_tph: f64,
    pub charge_tph: f64,
    pub actual_feed_tph: f64,
    pub screen_tph: Option<f64>,
    pub screen_capacity_tph: Option<f64>,
    pub clog: Option<f64>,
    pub retained_t: Option<f64>,
    pub f80_um: f64,
    pub p80_um: Option<f64>,
    pub operating_wi: Option<f64>,
    pub lab_wi: Option<f64>,
    pub chambers: Vec<ChamberMetrics>,
    pub material_t: f64,
    pub points: Vec<Point>,
}
impl Quality {
    pub fn metrics(&self) -> [Option<f64>; 3] {
        [self.r008, self.r0045, self.blaine]
    }
}

struct Zone {
    chamber: usize,
    position_m: f64,
    hold_ref: f64,
    selection: Fractions,
    transport: Fractions,
    distribution: Vec<(usize, f64)>,
    fill: f64,
}
struct Grid {
    zones: Vec<Zone>,
    starts: Vec<(usize, f64)>,
    screen: Option<usize>,
    metrics: Vec<ChamberMetrics>,
    passing: Fractions,
    daughters: Fractions,
    feed: Fractions,
    gross: f64,
    charge_limit: f64,
    caps: Vec<f64>,
}
impl Grid {
    fn new(cfg: &Config, cohorts: &[Cohort], requested: f64) -> Result<Self> {
        let m = &cfg.mills[0];
        let k_ch = m.chambers.len();
        let volumes: Vec<_> = m
            .chambers
            .iter()
            .map(|ch| PI / 4. * ch.length_m * ch.diameter_m.unwrap_or(m.diameter_m).powi(2))
            .collect();
        let total_volume: f64 = volumes.iter().sum();
        let gross = requested * (1. + cfg.recycle_ratio);
        ensure!(
            gross.is_finite() && gross > 0.,
            "Некорректный поток через мельницу"
        );
        let mid = midpoint();
        let passing = mid.map(|d| (1. - (d / 10.).powi(2)).max(0.));
        let daughters = std::array::from_fn(|i| {
            if i + 1 == N {
                0.
            } else {
                (1. - FRAGMENT_RATIO) / (1. - FRAGMENT_RATIO.powi((N - i - 1) as i32))
            }
        });
        let mut charge_limit: f64 = 1.;
        let mut zones = Vec::new();
        let mut starts = Vec::new();
        let mut metrics = Vec::new();
        let (mut offset, mut screen) = (0., None);
        for (index, ch) in m.chambers.iter().enumerate() {
            let chamber = index + 1;
            let chamber_cohorts: Vec<_> = cohorts
                .iter()
                .enumerate()
                .filter(|(_, c)| c.media.chamber == chamber && c.pieces > 0 && c.diameter_mm > 0.)
                .collect();
            let masses: Vec<_> = chamber_cohorts.iter().map(|(_, c)| c.mass_kg()).collect();
            let solid: Vec<_> = chamber_cohorts
                .iter()
                .zip(&masses)
                .map(|((_, c), kg)| kg / c.media.material.properties().0)
                .collect();
            let total_mass: f64 = masses.iter().sum();
            let cylpebs: f64 = chamber_cohorts
                .iter()
                .zip(&masses)
                .filter(|((_, c), _)| c.media.shape == Shape::Cylpebs)
                .map(|(_, kg)| kg)
                .sum();
            let packing = if cylpebs > total_mass / 2. {
                0.62
            } else {
                0.585
            };
            let fill = solid.iter().sum::<f64>() / (packing * volumes[index]);
            let diameter = (total_mass > 0.).then(|| {
                chamber_cohorts
                    .iter()
                    .zip(&masses)
                    .map(|((_, c), kg)| c.diameter_mm * kg)
                    .sum::<f64>()
                    / total_mass
            });
            let pieces = chamber_cohorts.iter().map(|(_, c)| c.pieces).sum();
            metrics.push(ChamberMetrics {
                chamber,
                fill,
                mass_t: total_mass / 1000.,
                diameter_mm: diameter,
                pieces,
                stock_t: 0.,
            });

            let score = |row: &Media, d: f64, n: u64| -> [f64; 2] {
                if d <= cfg.retention_mm || n == 0 {
                    return [0.; 2];
                }
                let grind = row.material.properties().2 * n as f64;
                [
                    row.piece_mass(d) * grind * d * d / (d * d + 2500.),
                    row.surface(d) * grind,
                ]
            };
            let mut actual = [0.; 2];
            let mut reference = [0.; 2];
            for (_, c) in &chamber_cohorts {
                let s = score(&c.media, c.diameter_mm, c.pieces);
                for i in 0..2 {
                    actual[i] += s[i];
                }
            }
            for row in cfg.media.iter().filter(|r| r.chamber == chamber) {
                let s = score(row, row.diameter_mm, row.pieces(row.initial_t)?);
                for i in 0..2 {
                    reference[i] += s[i];
                }
            }
            for i in 0..2 {
                if k_ch == 1 || i == index {
                    let ratio = if reference[i] > 0. {
                        actual[i] / reference[i]
                    } else {
                        f64::from(actual[i] > 0.)
                    };
                    charge_limit = charge_limit.min(ratio);
                }
            }

            let k = (ch.length_m / 0.25).ceil().max(1.) as usize;
            let uniform = 1. / k as f64;
            let hold_ref = cfg.material_hold_t * volumes[index] / total_volume * uniform;
            let velocity = gross / hold_ref;
            let (low, high) = match (k_ch, chamber) {
                (2, 1) => (40., 90.),
                (1, _) => (15., 90.),
                _ => (15., 50.),
            };
            let mut distribution = Vec::with_capacity(chamber_cohorts.len());
            let mut rates: Vec<Fractions> = Vec::with_capacity(chamber_cohorts.len());
            for (_, c) in &chamber_cohorts {
                let mu = ((high - c.segregation_mm) / (high - low)).clamp(0., 1.);
                let mut p: Vec<_> = (0..k)
                    .map(|j| {
                        (-0.5 * (((j as f64 + 0.5) * uniform - mu) / cfg.segregation_width).powi(2))
                            .exp()
                    })
                    .collect();
                let p_sum = p.iter().sum::<f64>();
                for fraction in &mut p {
                    *fraction = (1. - cfg.segregation_strength) * uniform
                        + cfg.segregation_strength * *fraction / p_sum;
                }
                distribution.push(p);
                let d = c.diameter_mm;
                let scale = cfg.selection_mu * d * d;
                let shape = c.media.material.properties().2
                    * if c.media.shape == Shape::Cylpebs {
                        1.15
                    } else {
                        1.
                    };
                rates.push(std::array::from_fn(|i| {
                    if i + 1 == N {
                        0.
                    } else {
                        let size = mid[i];
                        let impact = cfg.selection_rate_h
                            * (d / 50.).powf(-cfg.selection_eta)
                            * size.powf(cfg.selection_alpha)
                            / (1. + (size / scale).powf(cfg.selection_lambda));
                        let abrasion =
                            cfg.fines_attrition_rate_h * (50. / d) / (1. + (size / 0.08).powi(2));
                        (impact + abrasion) * shape
                    }
                }));
            }
            let local_fill = |j| {
                distribution
                    .iter()
                    .zip(&solid)
                    .map(|(p, v)| p[j] * v)
                    .sum::<f64>()
                    / (packing * volumes[index] * uniform)
            };
            let max_fill = (0..k).map(local_fill).fold(0., f64::max);
            let limit = 0.40_f64.max(fill);
            let blend = if max_fill > limit {
                (limit - fill) / (max_fill - fill).max(1e-12)
            } else {
                1.
            };
            let psi = m.rpm * ch.diameter_m.unwrap_or(m.diameter_m).sqrt() / 42.3;
            let speed = (psi / 0.76).clamp(0., 1.) * (-((psi - 0.76) / 0.21).powi(2)).exp();
            starts.push((zones.len(), offset));
            for j in 0..k {
                let local_fill = fill + blend * (local_fill(j) - fill);
                let loading =
                    (local_fill / 0.30).min(1.) * (-((local_fill - 0.30) / 0.20).powi(2)).exp();
                let local: Vec<_> = chamber_cohorts
                    .iter()
                    .zip(&distribution)
                    .zip(&masses)
                    .map(|(((i, _), p), kg)| (*i, (uniform + blend * (p[j] - uniform)) * kg))
                    .collect();
                let local_mass = local.iter().map(|(_, kg)| kg).sum::<f64>().max(1e-12);
                let selection = std::array::from_fn(|i| {
                    local
                        .iter()
                        .zip(&rates)
                        .map(|((_, kg), rate)| kg * rate[i] / local_mass)
                        .sum::<f64>()
                        * speed
                        * loading
                        * cfg.grindability
                });
                let transport = if k_ch == 2 && index == 0 && j == k - 1 {
                    screen = Some(zones.len());
                    passing.map(|p| p * velocity)
                } else {
                    [velocity; N]
                };
                ensure!(
                    selection
                        .iter()
                        .chain(&transport)
                        .all(|v| v.is_finite() && *v >= 0.),
                    "Скорости разрушения и транспорта вышли за численный диапазон"
                );
                zones.push(Zone {
                    chamber,
                    position_m: offset + (j + 1) as f64 * ch.length_m * uniform,
                    hold_ref,
                    selection,
                    transport,
                    distribution: local,
                    fill: local_fill,
                });
            }
            offset += ch.length_m + m.diaphragm_m;
        }
        let caps = zones
            .iter()
            .map(|z| z.hold_ref * cfg.hold_limit_factor)
            .collect();
        Ok(Self {
            zones,
            starts,
            screen,
            metrics,
            passing,
            daughters,
            feed: expand(&cfg.feed_fraction),
            gross,
            charge_limit: charge_limit * gross,
            caps,
        })
    }

    fn chamber_ranges(&self) -> impl Iterator<Item = std::ops::Range<usize>> + '_ {
        let ends = self
            .starts
            .iter()
            .skip(1)
            .map(|(j, _)| *j)
            .chain(std::iter::once(self.zones.len()));
        self.starts
            .iter()
            .map(|(j, _)| *j)
            .zip(ends)
            .map(|(start, end)| start..end)
    }

    fn spread(&self, stocks: &mut [Fractions]) {
        for range in self.chamber_ranges() {
            for j in (range.start + 1..range.end).rev() {
                let total = sum(&stocks[j]);
                if total > self.caps[j] {
                    let excess = stocks[j].map(|v| v * (1. - self.caps[j] / total));
                    for (i, removed) in excess.into_iter().enumerate() {
                        stocks[j][i] -= removed;
                        stocks[j - 1][i] += removed;
                    }
                }
            }
        }
    }

    fn retained(&self, masses: &Fractions) -> f64 {
        dot(masses, &self.passing.map(|p| 1. - p))
    }

    fn solve_cell(
        &self,
        zone: &Zone,
        source: &Fractions,
        inverse_step: f64,
        factor: f64,
    ) -> Option<(Fractions, Fractions)> {
        let mut hold = [0.; N];
        let mut transfer = 0.;
        let velocity = zone.transport.map(|v| v * factor);
        for i in 0..N {
            let denominator = inverse_step + zone.selection[i] + velocity[i];
            let available = source[i] + transfer;
            if denominator <= 0. && available > 1e-12 {
                return None;
            }
            if denominator > 0. {
                hold[i] = available / denominator;
            }
            // Геометрический закон дочерних фракций даёт линейную рекурсию по классам.
            transfer = FRAGMENT_RATIO * transfer + self.daughters[i] * zone.selection[i] * hold[i];
        }
        Some((hold, std::array::from_fn(|i| velocity[i] * hold[i])))
    }

    fn initial(&self, cfg: &Config) -> MaterialState {
        let mut flow = self.feed.map(|v| v * self.gross);
        let mut stocks = Vec::with_capacity(self.zones.len());
        let mut blocked = false;
        for z in &self.zones {
            match self.solve_cell(z, &flow, 0., 1.) {
                Some((hold, out)) if !blocked => {
                    stocks.push(hold);
                    flow = out;
                }
                _ => {
                    stocks.push([0.; N]);
                    blocked = true;
                }
            }
        }
        let retained = self.screen.map_or(0., |j| self.retained(&stocks[j]));
        let a = cfg.screen_clog_ratio * retained / (cfg.material_hold_t * 0.1).max(1e-9);
        let capacity = cfg.screen_capacity_tph / self.gross;
        let scale = if blocked {
            0.
        } else {
            let screen_scale = if self.screen.is_some() {
                (2. * capacity / (1. + (1. + 4. * a * capacity).sqrt())).min(1.)
            } else {
                1.
            };
            screen_scale
                .min(
                    cfg.material_hold_t * cfg.hold_limit_factor
                        / stocks.iter().map(sum).sum::<f64>().max(1e-12),
                )
                .min(1.)
        };
        let mut scale_charge = (self.charge_limit / (self.gross * scale).max(1e-12)).min(1.);
        for range in self.chamber_ranges() {
            let stock = stocks[range.clone()].iter().map(sum).sum::<f64>() * scale;
            scale_charge =
                scale_charge.min(self.caps[range].iter().sum::<f64>() / stock.max(1e-12));
        }
        for row in &mut stocks {
            *row = row.map(|v| v * scale * scale_charge);
        }
        self.spread(&mut stocks);
        let scale_local = self
            .caps
            .iter()
            .zip(&stocks)
            .map(|(cap, stock)| cap / sum(stock).max(1e-12))
            .fold(1., f64::min);
        for row in &mut stocks {
            *row = row.map(|v| v * scale_local);
        }
        let last_out_tph = dot(
            &self.zones.last().unwrap().transport,
            stocks.last().unwrap(),
        );
        MaterialState {
            initial_stock_t: stocks.iter().map(sum).sum(),
            stocks,
            clog: if blocked {
                0.
            } else {
                a * scale / (1. + a * scale)
            },
            cumulative_feed_t: 0.,
            cumulative_out_t: 0.,
            last_feed_tph: self.gross * scale * scale_charge * scale_local,
            last_out_tph,
        }
    }
}

#[derive(Clone, Debug, Serialize, Deserialize)]
pub struct MaterialState {
    pub stocks: Vec<Fractions>,
    pub clog: f64,
    pub initial_stock_t: f64,
    pub cumulative_feed_t: f64,
    pub cumulative_out_t: f64,
    pub last_feed_tph: f64,
    pub last_out_tph: f64,
}
impl MaterialState {
    fn validate(&self, grid: &Grid) -> Result<()> {
        ensure!(
            self.stocks.len() == grid.zones.len(),
            "Изменение сетки требует новой серии"
        );
        ensure!(
            self.stocks
                .iter()
                .flatten()
                .all(|v| v.is_finite() && *v >= 0.)
                && (0. ..=1.).contains(&self.clog)
                && [
                    self.initial_stock_t,
                    self.cumulative_feed_t,
                    self.cumulative_out_t,
                    self.last_feed_tph,
                    self.last_out_tph
                ]
                .iter()
                .all(|v| v.is_finite() && *v >= 0.),
            "Некорректный запас материала"
        );
        Ok(())
    }
}

pub fn initialize(cfg: &Config, cohorts: &[Cohort], requested: f64) -> Result<MaterialState> {
    Ok(Grid::new(cfg, cohorts, requested)?.initial(cfg))
}

pub fn snapshot(
    cfg: &Config,
    cohorts: &[Cohort],
    requested: f64,
    state: &MaterialState,
    spatial: bool,
) -> Result<Quality> {
    let grid = Grid::new(cfg, cohorts, requested)?;
    state.validate(&grid)?;
    let recycle = 1. + cfg.recycle_ratio;
    let capacity = grid
        .screen
        .map(|_| cfg.screen_capacity_tph * (1. - state.clog));
    let outgoing = |j: usize| {
        let volume: Fractions =
            std::array::from_fn(|i| grid.zones[j].transport[i] * state.stocks[j][i]);
        if grid.screen == Some(j) && sum(&volume) > capacity.unwrap_or(f64::INFINITY) {
            volume.map(|v| v * capacity.unwrap() / sum(&volume))
        } else {
            volume
        }
    };
    let outlet = outgoing(grid.zones.len() - 1);
    let gross = sum(&outlet);
    let product = (gross > 1e-9).then(|| outlet.map(|v| v / gross));
    let f80 = passing_size(&cfg.feed_fraction, &FEED_EDGES);
    let p80 = product.map(|a| passing_size(&a, &EDGES));
    let product_tph = gross / recycle;
    let wi = p80
        .filter(|p| *p < f80 && product_tph > 0. && cfg.mills[0].power_kw > 0.)
        .map(|p| cfg.mills[0].power_kw / product_tph / (10. * (1. / p.sqrt() - 1. / f80.sqrt())));
    let mut points = Vec::new();
    if spatial {
        for (start, pos) in &grid.starts {
            points.push(Point {
                chamber: grid.zones[*start].chamber,
                position_m: *pos,
                fill: None,
                stock_t: None,
                media: vec![],
                fractions: if *start == 0 {
                    Some(grid.feed)
                } else {
                    normalize(&outgoing(start - 1))
                },
            });
            let chamber = grid.zones[*start].chamber;
            for (j, z) in grid
                .zones
                .iter()
                .enumerate()
                .skip(*start)
                .take_while(|(_, z)| z.chamber == chamber)
            {
                points.push(Point {
                    chamber,
                    position_m: z.position_m,
                    fractions: normalize(&state.stocks[j]),
                    fill: Some(z.fill),
                    stock_t: Some(sum(&state.stocks[j])),
                    media: z
                        .distribution
                        .iter()
                        .map(|(i, kg)| (cohorts[*i].diameter_mm, kg / 1000.))
                        .collect(),
                });
            }
        }
    }
    let stock_by_chamber: Vec<_> = grid
        .chamber_ranges()
        .map(|range| state.stocks[range].iter().map(sum).sum())
        .collect();
    let mut chambers = grid.metrics.clone();
    for (ch, stock) in chambers.iter_mut().zip(stock_by_chamber) {
        ch.stock_t = stock;
    }
    let mid = midpoint();
    let screen = grid.screen;
    let quality = Quality {
        r008: product.map(|a| residue(&a, 0.08)),
        r0045: product.map(|a| residue(&a, 0.045)),
        blaine: product.map(|a| {
            60000.
                * cfg.blaine_calibration
                * a.iter()
                    .zip(mid)
                    .map(|(f, d)| f / (cfg.cement_density_kg_m3 * d))
                    .sum::<f64>()
        }),
        product,
        requested_tph: requested,
        product_tph,
        charge_tph: grid.charge_limit / recycle,
        actual_feed_tph: state.last_feed_tph,
        screen_tph: screen.map(|j| sum(&outgoing(j))),
        screen_capacity_tph: capacity,
        clog: screen.map(|_| state.clog),
        retained_t: screen.map(|j| grid.retained(&state.stocks[j])),
        f80_um: f80,
        p80_um: p80,
        operating_wi: wi,
        lab_wi: cfg.lab_index()?,
        chambers,
        material_t: state.stocks.iter().map(sum).sum(),
        points,
    };
    ensure!(
        quality.material_t.is_finite()
            && quality.product_tph.is_finite()
            && quality.metrics().iter().flatten().all(|v| v.is_finite()),
        "Показатели вышли за численный диапазон"
    );
    Ok(quality)
}

fn step_material(cfg: &Config, grid: &Grid, state: &mut MaterialState, dt: f64) -> Result<f64> {
    state.validate(grid)?;
    let steps = ((dt / 0.5).ceil() as usize).clamp(1, 8);
    let h = dt / steps as f64;
    let max_hold: f64 = grid.caps.iter().sum();
    let ref_hold = (cfg.material_hold_t * 0.1).max(1e-9);
    let mut out_total = 0.;
    let mut next = vec![[0.; N]; grid.zones.len()];
    let mut trial = next.clone();
    for _ in 0..steps {
        let capacity = if let Some(j) = grid.screen {
            let block =
                cfg.screen_clear_h * cfg.screen_clog_ratio * grid.retained(&state.stocks[j])
                    / ref_hold;
            let rate = block + cfg.screen_clear_h;
            let eq = block / rate;
            state.clog = eq + (state.clog - eq) * (-rate * h).exp();
            cfg.screen_capacity_tph * (1. - state.clog)
        } else {
            f64::INFINITY
        };
        let old_mass: f64 = state.stocks.iter().map(sum).sum();
        let solve = |q, next: &mut [Fractions]| {
            let mut inflow = grid.feed.map(|v| v * q);
            for (j, zone) in grid.zones.iter().enumerate() {
                let source = std::array::from_fn(|i| state.stocks[j][i] / h + inflow[i]);
                let cell = |factor| {
                    grid.solve_cell(zone, &source, 1. / h, factor)
                        .expect("положительный обратный шаг")
                };
                let (mut stocks, mut flow) = cell(1.);
                if grid.screen == Some(j) && sum(&flow) > capacity {
                    let (mut lo, mut hi) = (0., 1.);
                    for _ in 0..28 {
                        let mid = (lo + hi) / 2.;
                        if sum(&cell(mid).1) > capacity {
                            hi = mid;
                        } else {
                            lo = mid;
                        }
                    }
                    (stocks, flow) = cell(lo);
                }
                next[j] = stocks;
                inflow = flow;
            }
            grid.spread(next);
            sum(&inflow)
        };
        let over_capacity = |stocks: &[Fractions]| {
            stocks
                .iter()
                .zip(&grid.caps)
                .any(|(a, cap)| sum(a) > cap + 1e-8)
        };
        let mut feed = grid
            .charge_limit
            .min(((max_hold - old_mass) / h + state.last_out_tph).max(0.));
        let mut out = solve(feed, &mut next);
        if feed > 0. && over_capacity(&next) {
            let (mut lo, mut hi) = (0., feed);
            out = solve(0., &mut next);
            for _ in 0..24 {
                let mid = (lo + hi) / 2.;
                let trial_out = solve(mid, &mut trial);
                if over_capacity(&trial) {
                    hi = mid;
                } else {
                    lo = mid;
                    out = trial_out;
                    std::mem::swap(&mut next, &mut trial);
                }
            }
            feed = lo;
        }
        let drift = next.iter().map(sum).sum::<f64>() - old_mass - (feed - out) * h;
        ensure!(
            drift.abs() <= 1e-7 * old_mass.max(feed * h).max(out * h).max(1.)
                && next.iter().flatten().all(|v| v.is_finite() && *v >= 0.),
            "Нарушен массовый баланс материала"
        );
        std::mem::swap(&mut state.stocks, &mut next);
        state.last_feed_tph = feed;
        state.last_out_tph = out;
        state.cumulative_feed_t += feed * h;
        state.cumulative_out_t += out * h;
        out_total += out * h;
    }
    Ok(out_total / (1. + cfg.recycle_ratio))
}

fn base_weight(cfg: &Config, c: &Cohort) -> f64 {
    if c.diameter_mm <= cfg.retention_mm || c.pieces == 0 {
        return 0.;
    }
    c.pieces as f64 * c.media.surface(c.diameter_mm) * (c.diameter_mm / 50.).powf(cfg.delta)
}
pub fn reference_weight(cfg: &Config, cohorts: &[Cohort]) -> f64 {
    cohorts.iter().map(|c| base_weight(cfg, c)).sum()
}
fn wear_weights(cfg: &Config, metrics: &[ChamberMetrics], cohorts: &[Cohort]) -> Vec<f64> {
    let geometric_mean = |parts: &[f64; 10]| {
        (parts
            .iter()
            .zip(FEED_MID)
            .map(|(p, d)| p * d.ln())
            .sum::<f64>()
            / parts.iter().sum::<f64>())
        .exp()
    };
    let feed = (geometric_mean(&cfg.feed_fraction) / geometric_mean(&FEED))
        .clamp(0.5, 2.)
        .powf(cfg.feed_coarseness_exponent);
    let hardness = (1. / cfg.grindability.max(0.1)).powf(cfg.hardness_exponent);
    let wet = 1. + 0.08 * cfg.moisture_pct.clamp(0., 10.) / 2.;
    let heat = 1. + 0.001 * (cfg.temperature_c - 95.).max(0.);
    let m = &cfg.mills[0];
    cohorts
        .iter()
        .map(|c| {
            let weight = base_weight(cfg, c);
            if weight == 0. {
                return 0.;
            }
            let idx = c.media.chamber - 1;
            let frac = m.rpm * m.chambers[idx].diameter_m.unwrap_or(m.diameter_m).sqrt() / 42.3;
            let chamber = &metrics[idx];
            let speed = (frac.max(0.01) / cfg.wear_ref_rpm_fraction).powf(cfg.speed_exponent);
            let fill =
                (chamber.fill.max(0.01) / cfg.wear_reference_fill).powf(cfg.loading_exponent);
            let power = (m.power_kw.max(1.)
                / (chamber.mass_t.max(1.) * m.chambers.len() as f64 * 13.))
                .max(0.1)
                .powf(cfg.power_exponent);
            weight
                * cfg.abrasion_factor
                * speed
                * fill
                * power
                * wet
                * heat
                * (if idx == 0 { 1.10 } else { 0.92 })
                * feed
                * hardness
                * c.media.material.properties().1
                * (if c.media.shape == Shape::Cylpebs {
                    1.08
                } else {
                    1.
                })
        })
        .collect()
}

pub fn advance(
    cfg: &Config,
    cohorts: &mut [Cohort],
    state: &mut MaterialState,
    requested: f64,
    reference: f64,
    dt: f64,
) -> Result<(f64, f64)> {
    if dt <= 0. {
        return Ok((0., 0.));
    }
    let grid = Grid::new(cfg, cohorts, requested)?;
    let produced = step_material(cfg, &grid, state, dt)?;
    let mut wear_kg = 0.;
    if cfg.wear_g_t == 0. || reference <= 0. {
        return Ok((wear_kg, produced));
    }
    let weights = wear_weights(cfg, &grid.metrics, cohorts);
    let mut exposure = vec![0.; cohorts.len()];
    for (zone, stock) in grid.zones.iter().zip(&state.stocks) {
        let relative = sum(stock) / zone.hold_ref;
        for (i, kg) in &zone.distribution {
            exposure[*i] += kg * relative;
        }
    }
    for ((c, weight), contact_mass) in cohorts.iter_mut().zip(weights).zip(exposure) {
        let old_mass = c.mass_kg();
        if old_mass <= 0. || weight <= 0. {
            continue;
        }
        let effective = (1. - cfg.wear_contact_fraction) * (produced / dt) * contact_mass
            / old_mass.max(1e-12)
            + cfg.wear_contact_fraction * cfg.wear_contact_reference_tph;
        let loss = cfg.wear_g_t / 1000. * weight / reference * effective * dt;
        ensure!(
            loss.is_finite() && loss >= 0.,
            "Износ вышел за численный диапазон"
        );
        if loss == 0. {
            continue;
        }
        let loss = loss.min(old_mass);
        c.abrasion_kg += loss;
        wear_kg += loss;
        let old_d = c.diameter_mm;
        c.diameter_mm *= ((old_mass - loss) / old_mass).cbrt();
        let rel = -dt / cfg.segregation_tau_h;
        c.segregation_mm = c.diameter_mm
            + (old_d - c.diameter_mm) * rel.exp_m1() / rel
            + (c.segregation_mm - old_d) * rel.exp();
        if c.diameter_mm <= cfg.retention_mm {
            c.discarded_kg += c.mass_kg();
            c.pieces = 0;
        }
    }
    Ok((wear_kg / 1000., produced))
}
