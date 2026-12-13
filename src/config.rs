use anyhow::{Result, ensure};
use serde::{Deserialize, Serialize};
use std::collections::BTreeMap;

pub const FEED: [f64; 10] = [0., 8.37, 21.99, 29.08, 18.32, 14.15, 5.48, 1.70, 0.50, 0.45];
pub const SIEVES: [f64; 9] = [40., 20., 10., 5., 2.5, 1.25, 0.63, 0.08, 0.045];
pub const CLASSES: [&str; 10] = [
    ">40",
    "20–40",
    "10–20",
    "5–10",
    "2,5–5",
    "1,25–2,5",
    "0,63–1,25",
    "0,08–0,63",
    "0,045–0,08",
    "<0,045",
];
pub const PROFILES: [&str; 6] = [
    "ЦЕМ I 42,5Н",
    "ЦЕМ I 42,5Б",
    "ЦЕМ I 52,5Н",
    "ЦЕМ II/А-Ш 42,5Н",
    "ЦЕМ II/А-И 42,5Н",
    "Без технологических ограничений",
];
pub const MEASURED: &str = "Измеренная подача, т/ч";
pub const BY_MASS: &str = "Масса / время";
pub const PARAMETERS: [(&str, &str, f64, f64); 8] = [
    ("rpm", "Частота вращения, об/мин", 0.01, 40.),
    ("power_kw", "Мощность привода, кВт", 0., 30000.),
    ("diameter_m", "Диаметр барабана, м", 1., 10.),
    ("fresh_feed_tph", "Производительность, т/ч", 0.01, 20000.),
    ("recycle_ratio", "Возврат сепаратора, т/т", 0., 20.),
    (
        "material_hold_t",
        "Опорный запас материала, т",
        0.01,
        10000.,
    ),
    ("moisture_pct", "Влажность клинкера, %", 0., 50.),
    ("temperature_c", "Температура, °C", -50., 300.),
];

#[derive(Clone, Copy, PartialEq, Eq, Debug, Default, Serialize, Deserialize)]
pub enum Shape {
    #[default]
    #[serde(rename = "Шары")]
    Ball,
    #[serde(rename = "Цильпебс")]
    Cylpebs,
}
impl Shape {
    pub fn label(self) -> &'static str {
        match self {
            Self::Ball => "Шары",
            Self::Cylpebs => "Цильпебс",
        }
    }
}

#[derive(Clone, Copy, PartialEq, Eq, Debug, Default, Serialize, Deserialize)]
pub enum Material {
    #[default]
    #[serde(rename = "Сталь")]
    Steel,
    #[serde(rename = "Высокохромистый чугун")]
    Chrome,
    #[serde(rename = "Серый чугун")]
    CastIron,
}
impl Material {
    pub fn label(self) -> &'static str {
        match self {
            Self::Steel => "Сталь",
            Self::Chrome => "Высокохромистый чугун",
            Self::CastIron => "Серый чугун",
        }
    }
    pub fn properties(self) -> (f64, f64, f64) {
        match self {
            Self::Steel => (7850., 1., 1.),
            Self::Chrome => (7600., 0.67, 1.08),
            Self::CastIron => (7100., 1.33, 0.90),
        }
    }
}

fn one() -> f64 {
    1.
}
fn one_drum() -> usize {
    1
}

#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
pub struct Media {
    #[serde(default = "one_drum")]
    pub drum: usize,
    pub chamber: usize,
    #[serde(rename = "type")]
    pub shape: Shape,
    pub material: Material,
    pub diameter_mm: f64,
    #[serde(default = "one")]
    pub aspect: f64,
    #[serde(default)]
    pub initial_t: f64,
}
impl Media {
    pub fn new(chamber: usize, diameter_mm: f64, initial_t: f64, shape: Shape) -> Self {
        Self {
            drum: 1,
            chamber,
            shape,
            material: Material::Steel,
            diameter_mm,
            aspect: 1.,
            initial_t,
        }
    }
    pub fn piece_mass(&self, diameter_mm: f64) -> f64 {
        let volume = std::f64::consts::PI * (diameter_mm / 1000.).powi(3);
        volume
            * match self.shape {
                Shape::Ball => 1. / 6.,
                Shape::Cylpebs => self.aspect / 4.,
            }
            * self.material.properties().0
    }
    pub fn surface(&self, diameter_mm: f64) -> f64 {
        std::f64::consts::PI
            * (diameter_mm / 1000.).powi(2)
            * match self.shape {
                Shape::Ball => 1.,
                Shape::Cylpebs => self.aspect + 0.5,
            }
    }
    pub fn pieces(&self, tons: f64) -> Result<u64> {
        let count = (tons * 1000. / self.piece_mass(self.diameter_mm) + 0.5).floor();
        ensure!(
            (0. ..=1e15).contains(&count),
            "Недопустимое количество мелющих тел"
        );
        Ok(count as u64)
    }
    pub fn same_group(&self, other: &Self) -> bool {
        self.chamber == other.chamber
            && self.shape == other.shape
            && self.material == other.material
            && (self.diameter_mm - other.diameter_mm).abs() < 1e-6
            && (self.aspect - other.aspect).abs() < 1e-6
    }
    pub fn label(&self) -> String {
        format!(
            "К{} · {} · {} · Ø{} мм · L/D {}",
            self.chamber,
            self.shape.label(),
            self.material.label(),
            self.diameter_mm,
            self.aspect
        )
    }
    pub fn validate(&self, chambers: usize) -> Result<()> {
        ensure!(
            self.drum == 1 && (1..=chambers).contains(&self.chamber),
            "Фракция привязана к несуществующей камере"
        );
        ensure!(
            self.diameter_mm.is_finite()
                && self.diameter_mm > 0.
                && self.aspect.is_finite()
                && self.aspect > 0.
                && self.piece_mass(self.diameter_mm).is_finite()
                && self.piece_mass(self.diameter_mm) > 0.,
            "Проверьте диаметр и L/D"
        );
        self.pieces(self.initial_t)?;
        ensure!(
            self.initial_t >= 0.,
            "Масса загрузки должна быть неотрицательной"
        );
        Ok(())
    }
}

#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
pub struct Chamber {
    pub length_m: f64,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub diameter_m: Option<f64>,
}

#[derive(Clone, Debug, Serialize, Deserialize)]
pub struct Mill {
    #[serde(default)]
    pub name: String,
    pub diameter_m: f64,
    pub length_m: f64,
    pub rpm: f64,
    pub power_kw: f64,
    pub diaphragm_m: f64,
    pub chambers: Vec<Chamber>,
}

#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
pub struct FeedEvent {
    pub hour: f64,
    pub tph: f64,
}
#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
pub struct CementEvent {
    pub hour: f64,
    pub profile: String,
}
#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
pub struct ParameterEvent {
    pub hour: f64,
    pub parameter: String,
    pub value: f64,
}
#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
pub struct Reload {
    pub hour: f64,
    #[serde(flatten)]
    pub target: Media,
    pub tons: f64,
}
#[derive(Clone, Copy, Debug, PartialEq, Serialize, Deserialize)]
#[serde(rename_all = "lowercase")]
pub enum Direction {
    Add,
    Remove,
}
#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
pub struct MediaEvent {
    pub hour: f64,
    pub direction: Direction,
    pub target: Media,
    #[serde(default)]
    pub tons: f64,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub pieces: Option<u64>,
}

#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
pub enum Event {
    Reload(Reload),
    Feed(FeedEvent),
    Parameter(ParameterEvent),
    Cement(CementEvent),
    Media(MediaEvent),
}
impl Event {
    pub fn hour(&self) -> f64 {
        match self {
            Self::Reload(e) => e.hour,
            Self::Feed(e) => e.hour,
            Self::Parameter(e) => e.hour,
            Self::Cement(e) => e.hour,
            Self::Media(e) => e.hour,
        }
    }
    pub fn as_media(&self) -> Option<MediaEvent> {
        match self {
            Self::Reload(e) => Some(MediaEvent {
                hour: e.hour,
                direction: Direction::Add,
                target: e.target.clone(),
                tons: e.tons,
                pieces: None,
            }),
            Self::Media(e) => Some(e.clone()),
            _ => None,
        }
    }
}

#[derive(Clone, Debug, Serialize, Deserialize)]
pub struct BondTest {
    pub closing_sieve_um: f64,
    pub gpr_g_rev: f64,
    pub f80_um: f64,
    pub p80_um: f64,
}
impl BondTest {
    pub fn index(&self) -> Result<f64> {
        ensure!(
            [
                self.closing_sieve_um,
                self.gpr_g_rev,
                self.f80_um,
                self.p80_um
            ]
            .iter()
            .all(|v| v.is_finite() && *v > 0.)
                && self.p80_um < self.f80_um,
            "Протокол Бонда: значения > 0, F80 > P80"
        );
        let index = 44.5 * 1.10231131
            / (self.closing_sieve_um.powf(0.23)
                * self.gpr_g_rev.powf(0.82)
                * (10. / self.p80_um.sqrt() - 10. / self.f80_um.sqrt()));
        ensure!(
            index.is_finite() && index > 0.,
            "Не удалось рассчитать индекс Бонда"
        );
        Ok(index)
    }
}

#[derive(Clone, Debug, Serialize, Deserialize)]
#[serde(default)]
pub struct Config {
    pub mills: Vec<Mill>,
    pub media: Vec<Media>,
    pub throughput_mode: String,
    pub fresh_feed_tph: f64,
    pub measured_total_t: f64,
    pub measured_hours: f64,
    pub recycle_ratio: f64,
    pub material_hold_t: f64,
    pub abrasion_factor: f64,
    pub moisture_pct: f64,
    pub temperature_c: f64,
    pub grindability: f64,
    pub feed_fraction: [f64; 10],
    pub sieves_mm: Vec<f64>,
    pub wear_g_t: f64,
    pub delta: f64,
    pub wear_ref_rpm_fraction: f64,
    pub power_exponent: f64,
    pub speed_exponent: f64,
    pub loading_exponent: f64,
    pub feed_coarseness_exponent: f64,
    pub hardness_exponent: f64,
    pub retention_mm: f64,
    pub wear_reference_fill: f64,
    pub wear_contact_fraction: f64,
    pub wear_contact_reference_tph: f64,
    pub selection_rate_h: f64,
    pub fines_attrition_rate_h: f64,
    pub selection_alpha: f64,
    pub selection_lambda: f64,
    pub selection_mu: f64,
    pub selection_eta: f64,
    pub segregation_strength: f64,
    pub segregation_width: f64,
    pub segregation_tau_h: f64,
    pub screen_capacity_tph: f64,
    pub screen_clog_ratio: f64,
    pub screen_clear_h: f64,
    pub hold_limit_factor: f64,
    pub cement_density_kg_m3: f64,
    pub blaine_calibration: f64,
    pub cement_profile: String,
    pub cement_transition_h: f64,
    pub target_product_tph: Option<f64>,
    pub work_index_kwh_t: Option<f64>,
    pub bond_test: Option<BondTest>,
    pub step_h: f64,
    pub horizon_h: f64,
    pub simulation_days: u16,
    pub simulation_hours_per_day: f64,
    pub manual_reloads: Vec<Reload>,
    pub throughput_schedule: Vec<FeedEvent>,
    pub cement_events: Vec<CementEvent>,
    pub media_events: Vec<MediaEvent>,
    pub parameter_events: Vec<ParameterEvent>,
    #[serde(flatten)]
    pub extra: BTreeMap<String, serde_json::Value>,
}

impl Default for Config {
    fn default() -> Self {
        let mill = Mill {
            name: "Мельница №3".into(),
            diameter_m: 4.,
            length_m: 13.4,
            rpm: 16.,
            power_kw: 2400.,
            diaphragm_m: 0.5,
            chambers: vec![
                Chamber {
                    length_m: 6.265,
                    diameter_m: Some(4.),
                },
                Chamber {
                    length_m: 6.635,
                    diameter_m: Some(4.),
                },
            ],
        };
        let media = [
            (90., 3.),
            (80., 20.82),
            (70., 23.),
            (60., 25.175),
            (50., 18.),
        ]
        .into_iter()
        .map(|(d, m)| Media::new(1, d, m, Shape::Ball))
        .chain(
            [
                (50., 4.),
                (40., 18.),
                (30., 30.),
                (25., 30.),
                (20., 14.),
                (17., 9.),
            ]
            .into_iter()
            .map(|(d, m)| Media::new(2, d, m, Shape::Cylpebs)),
        )
        .collect();
        Self {
            mills: vec![mill],
            media,
            throughput_mode: MEASURED.into(),
            fresh_feed_tph: 72.,
            measured_total_t: 720.,
            measured_hours: 10.,
            recycle_ratio: 0.,
            material_hold_t: 18.,
            abrasion_factor: 1.,
            moisture_pct: 0.8,
            temperature_c: 95.,
            grindability: 1.,
            feed_fraction: FEED,
            sieves_mm: SIEVES.to_vec(),
            wear_g_t: 90.,
            delta: 0.,
            wear_ref_rpm_fraction: 0.76,
            power_exponent: 0.45,
            speed_exponent: 0.7,
            loading_exponent: 0.35,
            feed_coarseness_exponent: 0.2,
            hardness_exponent: 0.25,
            retention_mm: 7.,
            wear_reference_fill: 0.3,
            wear_contact_fraction: 0.1,
            wear_contact_reference_tph: 72.,
            selection_rate_h: 30.,
            fines_attrition_rate_h: 1.2,
            selection_alpha: 0.65,
            selection_lambda: 2.,
            selection_mu: 0.002,
            selection_eta: 1.,
            segregation_strength: 0.65,
            segregation_width: 0.22,
            segregation_tau_h: 12.,
            screen_capacity_tph: 100.,
            screen_clog_ratio: 1.,
            screen_clear_h: 0.5,
            hold_limit_factor: 2.,
            cement_density_kg_m3: 3150.,
            blaine_calibration: 1.,
            cement_profile: PROFILES[0].into(),
            cement_transition_h: 24.,
            target_product_tph: None,
            work_index_kwh_t: None,
            bond_test: None,
            step_h: 10.,
            horizon_h: 40.,
            simulation_days: 5,
            simulation_hours_per_day: 8.,
            manual_reloads: vec![],
            throughput_schedule: vec![],
            cement_events: vec![],
            media_events: vec![],
            parameter_events: vec![],
            extra: BTreeMap::from([
                ("feed_bulk_density".into(), 1200.into()),
                ("specific_energy_kwh_t".into(), 32.into()),
                ("reload_threshold_pct".into(), 3.into()),
            ]),
        }
    }
}
impl Config {
    pub fn end(&self) -> f64 {
        self.simulation_days as f64 * self.simulation_hours_per_day
    }
    pub fn requested(&self) -> f64 {
        if self.throughput_mode == BY_MASS {
            self.measured_total_t / self.measured_hours
        } else {
            self.fresh_feed_tph
        }
    }
    pub fn profile(&self) -> &'static str {
        PROFILES
            .into_iter()
            .find(|p| *p == self.cement_profile)
            .unwrap_or(PROFILES[0])
    }
    pub fn lab_index(&self) -> Result<Option<f64>> {
        match &self.bond_test {
            Some(test) => test.index().map(Some),
            None => Ok(self.work_index_kwh_t),
        }
    }
    pub fn events(&self) -> Vec<Event> {
        // Подача в расписании действует раньше явного изменения уставки.
        self.manual_reloads
            .iter()
            .cloned()
            .map(Event::Reload)
            .chain(self.throughput_schedule.iter().cloned().map(Event::Feed))
            .chain(self.parameter_events.iter().cloned().map(Event::Parameter))
            .chain(self.cement_events.iter().cloned().map(Event::Cement))
            .chain(self.media_events.iter().cloned().map(Event::Media))
            .collect()
    }
    pub fn validate(&self) -> Result<()> {
        ensure!(self.mills.len() == 1, "В модели предусмотрен один барабан");
        let m = &self.mills[0];
        let count = m.chambers.len();
        ensure!((1..=2).contains(&count), "Должна быть одна или две камеры");
        ensure!(
            (1. ..=10.).contains(&m.diameter_m)
                && (1. ..=50.).contains(&m.length_m)
                && (0. ..=30000.).contains(&m.power_kw)
                && m.rpm > 0.
                && m.rpm <= 40.
                && m.diaphragm_m.is_finite()
                && m.diaphragm_m >= 0.,
            "Проверьте геометрию, мощность и обороты барабана"
        );
        ensure!(!m.name.contains('\0'), "Название содержит нулевой символ");
        let active_length: f64 = m.chambers.iter().map(|ch| ch.length_m).sum();
        ensure!(
            (active_length + (count - 1) as f64 * m.diaphragm_m - m.length_m).abs() <= 0.011,
            "Сумма длин камер и перегородки должна равняться длине барабана"
        );
        for ch in &m.chambers {
            let diameter = ch.diameter_m.unwrap_or(m.diameter_m);
            ensure!(
                ch.length_m > 0.
                    && diameter > 0.
                    && diameter <= m.diameter_m
                    && (diameter * diameter * ch.length_m).is_normal(),
                "Проверьте внутренний диаметр и длину камеры"
            );
        }
        ensure!(
            (1..=365).contains(&self.simulation_days)
                && (0.5..=24.).contains(&self.simulation_hours_per_day),
            "Период работы: 1–365 дней по 0,5–24 часа"
        );
        ensure!(
            [MEASURED, BY_MASS].contains(&self.throughput_mode.as_str())
                && (self.throughput_mode != BY_MASS || self.measured_hours > 0.)
                && self.requested() > 0.
                && self.requested() <= 20000.,
            "Подача должна быть больше 0 и не выше 20 000 т/ч"
        );
        ensure!(
            self.feed_fraction.iter().all(|v| v.is_finite() && *v >= 0.)
                && self.feed_fraction.iter().sum::<f64>().is_normal()
                && self.feed_fraction.iter().sum::<f64>() > 0.,
            "Некорректный грансостав питания"
        );
        ensure!(
            (1..=20).contains(&self.sieves_mm.len())
                && self
                    .sieves_mm
                    .iter()
                    .enumerate()
                    .all(|(i, s)| (0.01..=80.).contains(s) && !self.sieves_mm[..i].contains(s)),
            "Выберите 1–20 разных сит в диапазоне 0,01–80 мм"
        );
        for row in &self.media {
            row.validate(count)?;
        }
        for (label, v, lo, hi) in [
            ("Шаг по времени", self.step_h, 0.01, 1000.),
            ("Коэффициент возврата", self.recycle_ratio, 0., f64::MAX),
            (
                "Опорный запас",
                self.material_hold_t,
                f64::MIN_POSITIVE,
                f64::MAX,
            ),
            (
                "Размолоспособность",
                self.grindability,
                f64::MIN_POSITIVE,
                f64::MAX,
            ),
            (
                "Абразивность",
                self.abrasion_factor,
                f64::MIN_POSITIVE,
                f64::MAX,
            ),
            ("Удельный расход", self.wear_g_t, 0., f64::MAX),
            ("Диаметр выбраковки", self.retention_mm, 0., f64::MAX),
            ("Степень диаметра", self.delta, -1., 3.),
            (
                "Опорное заполнение",
                self.wear_reference_fill,
                f64::MIN_POSITIVE,
                f64::MAX,
            ),
            (
                "Опорные обороты",
                self.wear_ref_rpm_fraction,
                f64::MIN_POSITIVE,
                f64::MAX,
            ),
            ("Контактная доля износа", self.wear_contact_fraction, 0., 1.),
            (
                "Опорный выпуск контактного износа",
                self.wear_contact_reference_tph,
                0.,
                20000.,
            ),
            ("Скорость разрушения", self.selection_rate_h, 0., 6000.),
            ("Скорость истирания", self.fines_attrition_rate_h, 0., 6000.),
            ("Степень размера частиц", self.selection_alpha, 0.05, 1.9),
            (
                "Степень подавления",
                self.selection_lambda,
                self.selection_alpha + 0.01,
                8.,
            ),
            ("Опорный размер разрушения", self.selection_mu, 1e-6, 1.),
            ("Степень размера тел", self.selection_eta, 0., 3.),
            (
                "Интенсивность сегрегации",
                self.segregation_strength,
                0.,
                1.,
            ),
            ("Ширина сегрегации", self.segregation_width, 0.03, 1.),
            (
                "Время релаксации сегрегации",
                self.segregation_tau_h,
                0.01,
                10000.,
            ),
            (
                "Чистая пропускная способность сита",
                self.screen_capacity_tph,
                0.001,
                1e6,
            ),
            ("Коэффициент засорения", self.screen_clog_ratio, 0., 100.),
            ("Скорость очистки сита", self.screen_clear_h, 0.001, 100.),
            ("Предел запаса", self.hold_limit_factor, 1., 20.),
            ("Плотность цемента", self.cement_density_kg_m3, 1000., 5000.),
            ("Коэффициент Блейна", self.blaine_calibration, 0.01, 10.),
            (
                "Длительность смены марки",
                self.cement_transition_h,
                0.,
                100000.,
            ),
        ] {
            ensure!((lo..=hi).contains(&v), "Проверьте параметр «{label}»");
        }
        ensure!(
            [
                self.moisture_pct,
                self.temperature_c,
                self.power_exponent,
                self.speed_exponent,
                self.loading_exponent,
                self.feed_coarseness_exponent,
                self.hardness_exponent
            ]
            .iter()
            .all(|v| v.is_finite()),
            "Коэффициенты режима должны быть конечными"
        );
        ensure!(
            self.target_product_tph
                .is_none_or(|v| v.is_finite() && v >= 0.),
            "Минимальный выпуск должен быть неотрицательным"
        );
        ensure!(
            self.work_index_kwh_t
                .is_none_or(|v| v.is_finite() && v > 0.),
            "Индекс Бонда должен быть положительным"
        );
        self.lab_index()?;
        Ok(())
    }
    pub fn validate_events(&self, events: &[Event], end: f64) -> Result<()> {
        let mut feed_hours = std::collections::BTreeSet::new();
        let mut changes = [0; 3];
        for e in events {
            ensure!(
                e.hour().is_finite()
                    && e.hour() >= 0.
                    && (e.hour() <= end || matches!(e, Event::Reload(_))),
                "Час операции должен попадать в период 0–{end:.2} ч"
            );
            match e {
                Event::Feed(e) => {
                    ensure!(
                        feed_hours.insert(hour_key(e.hour)) && feed_hours.len() <= 100,
                        "График подачи: максимум 100 разных часов"
                    );
                    ensure!(
                        e.tph > 0. && e.tph <= 20000.,
                        "Подача должна быть больше 0 и не выше 20 000 т/ч"
                    );
                }
                Event::Cement(e) => {
                    changes[0] += 1;
                    ensure!(
                        PROFILES.contains(&e.profile.as_str()),
                        "Неизвестная технологическая карта"
                    );
                }
                Event::Parameter(e) => {
                    changes[1] += 1;
                    let rule = PARAMETERS.iter().find(|p| p.0 == e.parameter);
                    ensure!(
                        rule.is_some_and(|p| (p.2..=p.3).contains(&e.value)),
                        "Недопустимое изменение параметра {}",
                        e.parameter
                    );
                }
                Event::Reload(_) | Event::Media(_) => {
                    if matches!(e, Event::Media(_)) {
                        changes[2] += 1;
                    }
                    let operation = e.as_media().expect("операция с телами");
                    operation.target.validate(self.mills[0].chambers.len())?;
                    ensure!(
                        operation
                            .pieces
                            .map_or(operation.tons.is_finite() && operation.tons > 0., |p| (1
                                ..=1_000_000_000_000_000)
                                .contains(&p)),
                        "Укажите положительную массу или целое число штук"
                    );
                    if operation.direction == Direction::Add && operation.pieces.is_none() {
                        ensure!(
                            operation.target.pieces(operation.tons)? > 0,
                            "Масса догрузки меньше массы одного тела"
                        );
                    }
                }
            }
        }
        ensure!(
            changes.iter().all(|n| *n <= 200) && changes.iter().sum::<usize>() <= 300,
            "Максимум 200 строк одного типа и 300 операций"
        );
        Ok(())
    }
}
pub fn hour_key(hour: f64) -> i64 {
    (hour * 1e9).round_ties_even() as i64
}
pub fn hour_value(key: i64) -> f64 {
    key as f64 / 1e9
}
