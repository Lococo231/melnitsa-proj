use crate::{analysis_tools as analysis, charts, config, database, editor, files, timeline};
use anyhow::{Context, Result};
use eframe::egui::{self, RichText, Ui};
use serde_json::Value;
use std::path::PathBuf;
use std::sync::{
    Arc,
    atomic::{AtomicBool, Ordering},
    mpsc,
};
use std::time::{Duration, Instant};

mod data_ui;
mod report_ui;
use data_ui::{DbPanel, ToolsPanel};

const DEBOUNCE: Duration = Duration::from_secs(1);

#[derive(Clone, Copy, PartialEq, Eq)]
enum Page {
    Overview,
    Simulation,
    Journal,
    Settings,
    Database,
    Tools,
    Help,
}

struct Job<T> {
    rx: mpsc::Receiver<Result<T>>,
    cancel: Arc<AtomicBool>,
}
impl<T: Send + 'static> Job<T> {
    fn start(
        ctx: &egui::Context,
        task: impl FnOnce(&AtomicBool) -> Result<T> + Send + 'static,
    ) -> Self {
        let (tx, rx) = mpsc::channel();
        let cancel = Arc::new(AtomicBool::new(false));
        let flag = cancel.clone();
        let ctx = ctx.clone();
        std::thread::spawn(move || {
            let _ = tx.send(task(&flag));
            ctx.request_repaint();
        });
        Self { rx, cancel }
    }
    fn poll(&self) -> Option<Result<T>> {
        match self.rx.try_recv() {
            Ok(result) => Some(result),
            Err(mpsc::TryRecvError::Empty) => None,
            Err(mpsc::TryRecvError::Disconnected) => {
                Some(Err(anyhow::anyhow!("Фоновая задача завершилась аварийно")))
            }
        }
    }
}
impl<T> Drop for Job<T> {
    fn drop(&mut self) {
        self.cancel.store(true, Ordering::Relaxed);
    }
}

enum Calculation {
    Overview(Box<timeline::Row>),
    Run(Box<timeline::Segment>, bool),
    Plan(timeline::Recommendation),
}
enum DataResult {
    Status(String),
    Config(Box<config::Config>),
    Clinker([Option<f64>; 10]),
    Lab(Box<config::Config>),
    Catalog(Vec<database::Entry>, String),
    DbContents(database::Contents),
    Diagrams(Vec<analysis::Diagram>),
    Fit(analysis::Fit),
    Variants(Vec<analysis::ChargeVariant>),
    Journal(files::Journal),
    SavedRun(files::Journal, Option<String>),
    ResumedJournal(files::Journal, usize),
    History(Vec<Value>, f64, String),
}

pub struct App {
    page: Page,
    cfg: config::Config,
    journal: Arc<files::Journal>,
    journal_path: Option<PathBuf>,
    journal_writable: bool,
    _journal_lock: Option<std::fs::File>,
    continuing: bool,
    active_result: Option<(timeline::Segment, bool)>,
    overview: Option<timeline::Row>,
    recommendation: Option<timeline::Recommendation>,
    calc: Option<(Job<Calculation>, u64, &'static str)>,
    data_job: Option<(Job<DataResult>, u64, &'static str)>,
    cfg_revision: u64,
    overview_pending: Option<Instant>,
    forecast_pending: Option<Instant>,
    status: String,
    error: Option<String>,
    sim_tab: usize,
    sim_chart: usize,
    journal_tab: usize,
    journal_view: Option<usize>,
    archive_view: Option<Arc<files::Journal>>,
    journal_revision: u64,
    journal_chart: usize,
    journal_hour: f64,
    space_mode: usize,
    spatial_hour: f64,
    animation_chamber: usize,
    animation: Option<crate::cuts::Animation>,
    animation_input: Option<Arc<crate::cuts::Input>>,
    animation_cross: bool,
    animation_running: bool,
    show_cuts: bool,
    formula_page: usize,
    other_chamber: Option<editor::ChamberDraft>,
    db: DbPanel,
    tools: ToolsPanel,
    report: Option<report_ui::Dialog>,
    report_retry: Option<report_ui::Dialog>,
}

impl App {
    pub fn new(ctx: &eframe::CreationContext<'_>) -> Self {
        let mut visuals = egui::Visuals::dark();
        visuals.panel_fill = egui::Color32::from_rgb(19, 27, 38);
        visuals.window_fill = egui::Color32::from_rgb(25, 36, 48);
        visuals.selection.bg_fill = egui::Color32::from_rgb(34, 91, 94);
        visuals.hyperlink_color = charts::ACCENT;
        visuals.widgets.noninteractive.fg_stroke.color = egui::Color32::from_rgb(209, 220, 232);
        visuals.widgets.noninteractive.bg_stroke.color = egui::Color32::from_rgb(65, 85, 106);
        visuals.widgets.inactive.fg_stroke.color = egui::Color32::from_rgb(223, 233, 244);
        visuals.widgets.inactive.bg_fill = egui::Color32::from_rgb(43, 62, 82);
        visuals.widgets.inactive.weak_bg_fill = egui::Color32::from_rgb(43, 62, 82);
        visuals.widgets.hovered.weak_bg_fill = egui::Color32::from_rgb(50, 84, 106);
        visuals.extreme_bg_color = egui::Color32::from_rgb(12, 19, 29);
        ctx.egui_ctx.set_visuals(visuals);
        ctx.egui_ctx.enable_accesskit();
        ctx.egui_ctx.style_mut(|style| {
            style.spacing.item_spacing = egui::vec2(9., 7.);
            style.spacing.button_padding = egui::vec2(10., 5.);
            style.spacing.interact_size.y = 29.;
            style.spacing.slider_width = 205.;
            style.spacing.window_margin = egui::Margin::symmetric(16, 12);
            for (name, font) in &mut style.text_styles {
                font.size = match name {
                    egui::TextStyle::Heading => 21.,
                    egui::TextStyle::Small => 13.,
                    _ => 15.,
                };
            }
        });
        let journal_path = files::Journal::path();
        let lock = journal_path
            .as_ref()
            .map(|p| files::Journal::writer_lock(p))
            .transpose();
        let journal = journal_path.as_ref().filter(|p| p.exists()).map_or_else(
            || Ok(files::Journal::default()),
            |p| files::Journal::load(p),
        );
        let error = journal
            .as_ref()
            .err()
            .map(|e| format!("Журнал не открыт: {e:#}"))
            .or_else(|| {
                lock.as_ref()
                    .err()
                    .map(|e| format!("Журнал доступен для чтения: {e:#}"))
            });
        let journal_writable = journal.is_ok() && lock.is_ok();
        let journal = journal.unwrap_or_default();
        let mut cfg = journal
            .current()
            .last()
            .map_or_else(config::Config::default, |s| s.config.clone());
        if let Some(saved) = journal.current().last() {
            cfg.cement_profile
                .clone_from(&saved.final_state.cement.profile);
        }
        Self {
            page: Page::Overview,
            cfg,
            continuing: !journal.current().is_empty(),
            journal: Arc::new(journal),
            journal_path,
            journal_writable,
            _journal_lock: lock.ok().flatten(),
            active_result: None,
            overview: None,
            recommendation: None,
            calc: None,
            data_job: None,
            cfg_revision: 0,
            overview_pending: Some(Instant::now()),
            forecast_pending: None,
            status: String::new(),
            error,
            sim_tab: 0,
            sim_chart: 0,
            journal_tab: 0,
            journal_view: None,
            archive_view: None,
            journal_revision: 0,
            journal_chart: 0,
            journal_hour: 0.,
            space_mode: 0,
            spatial_hour: 0.,
            animation_chamber: 1,
            animation: None,
            animation_input: None,
            animation_cross: false,
            animation_running: true,
            show_cuts: false,
            formula_page: 0,
            other_chamber: None,
            db: DbPanel::default(),
            tools: ToolsPanel::default(),
            report: None,
            report_retry: None,
        }
    }

    fn invalidate(&mut self) {
        self.cfg_revision += 1;
        if let Some((job, _, _)) = &self.calc {
            job.cancel.store(true, Ordering::Relaxed);
        }
        self.active_result = None;
        self.overview = None;
        self.animation_input = None;
        self.recommendation = None;
        self.tools.fit = None;
        self.tools.variants.clear();
        let after = Instant::now() + DEBOUNCE;
        self.overview_pending = Some(after);
        self.forecast_pending = (self.page == Page::Simulation).then_some(after);
        self.error = None;
    }

    fn start_calc(&mut self, ctx: &egui::Context, action: &'static str) {
        if self.calc.is_some() {
            return;
        }
        let cfg = self.cfg.clone();
        let journal = self.journal.clone();
        let continuing = self.continuing && !journal.current().is_empty();
        let active = if action == "Подбор плана" {
            self.active_result.as_ref().map(|(s, _)| s.clone())
        } else {
            None
        };
        self.error = None;
        self.calc = Some((
            Job::start(ctx, move |cancel| {
                let previous = continuing.then(|| journal.current().last()).flatten();
                Ok(match action {
                    "Симуляция" => Calculation::Run(
                        Box::new(timeline::simulate(&cfg, previous, cancel)?),
                        continuing,
                    ),
                    "Подбор плана" => {
                        let baseline = active.context("Сначала рассчитайте базовую траекторию")?;
                        Calculation::Plan(timeline::recommend(&cfg, previous, &baseline, cancel)?)
                    }
                    _ => {
                        let mut row = timeline::overview(&cfg, previous)?;
                        if row.machine.is_none()
                            && let Some(segment) =
                                previous.filter(|s| timeline::compatible(&cfg, s))
                        {
                            let prior = journal.current().iter().rev().nth(1);
                            row.machine = Some(segment.mill_at(row.hour, prior));
                        }
                        Calculation::Overview(Box::new(row))
                    }
                })
            }),
            self.cfg_revision,
            action,
        ));
    }

    fn start_data(
        &mut self,
        ctx: &egui::Context,
        title: &'static str,
        f: impl FnOnce(&AtomicBool) -> Result<DataResult> + Send + 'static,
    ) {
        if self.data_job.is_none() {
            self.error = None;
            self.data_job = Some((Job::start(ctx, f), self.cfg_revision, title));
        }
    }

    fn import_journal(&mut self, journal: files::Journal) -> Result<()> {
        journal.validate()?;
        let selected = journal
            .active
            .or_else(|| journal.series.len().checked_sub(1));
        self.journal_view = selected.map(|i| self.journal.series.len() + i);
        self.archive_view = Some(Arc::new(journal));
        self.journal_hour = 0.;
        self.journal_revision += 1;
        self.navigate(Page::Journal);
        self.status =
            "Архив открыт для просмотра. Для продолжения выберите команду под списком серий."
                .into();
        Ok(())
    }

    fn viewed_series(&self, index: usize) -> Option<&[timeline::Segment]> {
        self.journal
            .series
            .get(index)
            .or_else(|| {
                let i = index.checked_sub(self.journal.series.len())?;
                self.archive_view.as_ref()?.series.get(i)
            })
            .map(Vec::as_slice)
    }

    fn activate_series(&mut self, ctx: &egui::Context, index: usize) -> Result<()> {
        let local = self.journal.series.len();
        if index < local {
            self.resume_series(index);
        } else {
            let archive = self
                .archive_view
                .clone()
                .context("Серия архива не найдена")?;
            let journal = self.journal.clone();
            self.start_data(
                ctx,
                "Подготовка архивной серии",
                move |_| {
                    let series = archive
                        .series
                        .get(index - local)
                        .context("Серия архива не найдена")?
                        .clone();
                    let mut journal = (*journal).clone();
                    let index = journal
                        .merge(files::Journal {
                            series: vec![series],
                            active: Some(0),
                            ..files::Journal::default()
                        })?
                        .context("Серия архива пуста")?;
                    Ok(DataResult::ResumedJournal(journal, index))
                },
            );
        }
        Ok(())
    }

    fn resume_series(&mut self, index: usize) {
        Arc::make_mut(&mut self.journal).active = Some(index);
        self.journal_view = None;
        self.journal_revision += 1;
        if let Some(s) = self.journal.current().last() {
            self.other_chamber = None;
            self.cfg = s.config.clone();
            self.cfg
                .cement_profile
                .clone_from(&s.final_state.cement.profile);
        }
        self.continuing = true;
        self.invalidate();
        self.navigate(Page::Simulation);
        self.sim_tab = 0;
    }

    fn handle_jobs(&mut self, ctx: &egui::Context) {
        if let Some((job, revision, _)) = &self.calc
            && let Some(result) = job.poll()
        {
            let current = *revision == self.cfg_revision;
            self.calc = None;
            if current {
                match result {
                    Ok(Calculation::Overview(row)) => {
                        self.animation_input =
                            crate::cuts::Input::from_row(&self.cfg, &row).map(Arc::new);
                        self.overview = Some(*row);
                    }
                    Ok(Calculation::Run(segment, continuing)) => {
                        self.status = format!(
                            "Прогноз готов · {:.2} ч · {} контрольных точек",
                            segment.hours(),
                            segment.rows.len()
                        );
                        self.spatial_hour = segment.hours();
                        self.active_result = Some((*segment, continuing));
                    }
                    Ok(Calculation::Plan(plan)) => {
                        self.recommendation = Some(plan);
                        self.sim_tab = 3;
                    }
                    Err(e) => self.error = Some(format!("{e:#}")),
                }
            }
        }
        if let Some((job, revision, title)) = &self.data_job
            && let Some(result) = job.poll()
        {
            let current = *revision == self.cfg_revision;
            let retry = (*title == "Экспорт разделов")
                .then(|| self.report_retry.take())
                .flatten();
            self.data_job = None;
            if let (Err(error), Some(mut dialog)) = (&result, retry) {
                dialog.error = Some(format!("{error:#}"));
                self.report = Some(dialog);
            }
            match result {
                Ok(DataResult::Status(s)) => self.status = s,
                Ok(DataResult::Config(cfg)) => {
                    self.other_chamber = None;
                    self.cfg = *cfg;
                    self.invalidate();
                    self.status = "Пресет загружен".into();
                }
                Ok(DataResult::Clinker(parts)) => self.install_clinker(parts, None),
                Ok(DataResult::Lab(cfg)) if current => {
                    self.cfg = *cfg;
                    self.invalidate();
                    self.status = "Лабораторный протокол загружен".into();
                }
                Ok(DataResult::Catalog(entries, status)) => {
                    self.db.catalog = entries;
                    self.status = status;
                }
                Ok(DataResult::DbContents(contents)) => self.apply_db(contents),
                Ok(DataResult::Diagrams(diagrams)) => {
                    self.tools.diagrams = diagrams;
                    self.tools.diagram = 0;
                    self.tools.fit = None;
                }
                Ok(DataResult::Fit(fit)) if current => self.tools.fit = Some(fit),
                Ok(DataResult::Variants(variants)) if current => self.tools.variants = variants,
                Ok(DataResult::SavedRun(journal, sync)) => {
                    self.journal = Arc::new(journal);
                    self.journal_view = None;
                    self.journal_revision += 1;
                    self.continuing = true;
                    self.cfg_revision += 1;
                    if let Some((job, _, _)) = &self.calc {
                        job.cancel.store(true, Ordering::Relaxed);
                    }
                    if let Some(saved) = self.journal.current().last() {
                        self.cfg
                            .cement_profile
                            .clone_from(&saved.final_state.cement.profile);
                    }
                    self.overview = self
                        .journal
                        .current()
                        .last()
                        .and_then(|s| s.rows.last())
                        .cloned();
                    self.animation_input = self
                        .overview
                        .as_ref()
                        .and_then(|row| crate::cuts::Input::from_row(&self.cfg, row))
                        .map(Arc::new);
                    self.recommendation = None;
                    self.status =
                        sync.unwrap_or_else(|| "Отрезок записан в локальный журнал".into());
                    self.active_result = None;
                    self.overview_pending = None;
                    self.forecast_pending = None;
                }
                Ok(DataResult::ResumedJournal(journal, index)) if current => {
                    self.journal = Arc::new(journal);
                    self.resume_series(index);
                }
                Ok(DataResult::ResumedJournal(_, _)) => {
                    self.status = "Исходные данные изменились. Повторите выбор серии.".into();
                }
                Ok(DataResult::Journal(journal)) => {
                    if let Err(e) = self.import_journal(journal) {
                        self.error = Some(format!("{e:#}"));
                    }
                }
                Ok(DataResult::History(data, gmcr, file)) => {
                    self.tools.history = data;
                    self.tools.gmcr = Some(gmcr);
                    self.tools.history_source = file;
                }
                Ok(_) => {}
                Err(e) => self.error = Some(format!("{e:#}")),
            }
        }
        if self.calc.is_none()
            && !self.data_job.as_ref().is_some_and(|(_, _, title)| {
                matches!(*title, "Запись отрезка" | "Подготовка архивной серии")
            })
            && !ctx.input(|i| i.pointer.any_down())
        {
            let now = Instant::now();
            let forecast = self
                .forecast_pending
                .filter(|_| self.page == Page::Simulation);
            let wait = self.overview_pending.into_iter().chain(forecast).min();
            if let Some(wait) = wait {
                if now >= wait {
                    if self.overview_pending.is_some_and(|t| t <= now) {
                        self.overview_pending = None;
                        self.start_calc(ctx, "Обзор");
                    } else {
                        self.forecast_pending = None;
                        self.start_calc(ctx, "Симуляция");
                    }
                } else {
                    ctx.request_repaint_after(wait - now);
                }
            }
        }
    }

    fn navigate(&mut self, page: Page) {
        if self.page != page {
            if page != Page::Help
                && let Some(animation) = &mut self.animation
            {
                animation.pause();
            }
            self.page = page;
            if page == Page::Simulation && self.active_result.is_none() {
                self.forecast_pending = Some(Instant::now() + DEBOUNCE);
            }
        }
    }

    fn cut_panel(&mut self, ui: &mut Ui) {
        use crate::cuts::{Animation, View};

        let chambers = self.cfg.mills[0].chambers.len();
        self.animation_chamber = self.animation_chamber.clamp(1, chambers);
        ui.horizontal_wrapped(|ui| {
            ui.selectable_value(&mut self.animation_cross, false, "Продольный разрез");
            ui.selectable_value(&mut self.animation_cross, true, "Поперечный разрез");
            if self.animation_cross && chambers > 1 {
                for i in 1..=chambers {
                    ui.selectable_value(&mut self.animation_chamber, i, format!("Камера {i}"));
                }
            }
            ui.separator();
            if ui
                .button(if self.animation_running {
                    "Пауза"
                } else {
                    "Продолжить"
                })
                .clicked()
            {
                self.animation_running = !self.animation_running;
            }
        });
        ui.label("Движение показано схематично. Тела и частицы увеличены.");
        if self.animation.is_none() {
            match Animation::new(ui.ctx().clone()) {
                Ok(animation) => self.animation = Some(animation),
                Err(e) => {
                    self.error = Some(format!("Не удалось открыть анимацию: {e}"));
                    return;
                }
            }
        }
        let view = if self.animation_cross {
            View::Cross(self.animation_chamber - 1)
        } else {
            View::Axial
        };
        if let Some(animation) = &mut self.animation {
            if let Some(input) = self.animation_input.clone() {
                animation.update(Some(input), view, self.animation_running);
                animation.show(ui);
            } else {
                animation.pause();
                if self.calc.is_some() || self.overview_pending.is_some() {
                    ui.label("Подготовка текущего среза…");
                } else {
                    ui.label("Разрез недоступен. Проверьте геометрию и параметры текущего среза.");
                }
            }
        }
    }

    fn file_menu(&mut self, ui: &mut Ui) {
        let ctx = ui.ctx().clone();
        ui.menu_button("Файл", |ui| {
            ui.add_enabled_ui(self.data_job.is_none(), |ui| {
                if ui.button("Открыть пресет JSON…").clicked() {
                    ui.close();
                    if let Some(path) = rfd::FileDialog::new()
                        .add_filter("JSON", &["json"])
                        .pick_file()
                    {
                        self.start_data(&ctx, "Загрузка пресета", move |_| {
                            Ok(DataResult::Config(Box::new(files::read_preset(&path)?)))
                        });
                    }
                }
                if ui.button("Сохранить пресет JSON…").clicked() {
                    ui.close();
                    if let Some(path) = rfd::FileDialog::new()
                        .add_filter("JSON", &["json"])
                        .set_file_name("melnitsa.json")
                        .save_file()
                    {
                        let mut cfg = self.cfg.clone();
                        cfg.horizon_h = cfg.end();
                        self.start_data(&ctx, "Сохранение пресета", move |_| {
                            files::preset(serde_json::to_value(&cfg)?)?;
                            files::write_json(&path, &cfg)?;
                            Ok(DataResult::Status(format!(
                                "Пресет сохранён в {}",
                                path.display()
                            )))
                        });
                    }
                }
                ui.separator();
                if ui.button("Импорт грансостава клинкера CSV…").clicked()
                {
                    ui.close();
                    if let Some(path) = rfd::FileDialog::new()
                        .add_filter("CSV", &["csv"])
                        .pick_file()
                    {
                        self.start_data(
                            &ctx,
                            "Загрузка грансостава",
                            move |_| Ok(DataResult::Clinker(files::clinker_csv(&path)?)),
                        );
                    }
                }
                if ui.button("Импорт лабораторного протокола JSON…").clicked()
                {
                    ui.close();
                    if let Some(path) = rfd::FileDialog::new()
                        .add_filter("JSON", &["json"])
                        .pick_file()
                    {
                        let cfg = self.cfg.clone();
                        self.start_data(
                            &ctx,
                            "Загрузка лабораторного протокола",
                            move |_| Ok(DataResult::Lab(Box::new(files::lab_json(&path, cfg)?))),
                        );
                    }
                }
                ui.separator();
                if ui.button("Экспорт выбранных данных…").clicked() {
                    ui.close();
                    self.report = Some(report_ui::Dialog::open(self.page));
                }
                let in_journal = self.page == Page::Journal;
                let viewed = if in_journal {
                    self.journal_view.or(self.journal.active)
                } else {
                    self.journal.active
                };
                let archived = viewed
                    .and_then(|i| self.viewed_series(i))
                    .is_some_and(|s| !s.is_empty());
                let can_export = archived || self.active_result.is_some();
                if ui
                    .add_enabled(can_export, egui::Button::new("Экспорт XLSX…"))
                    .clicked()
                {
                    ui.close();
                    if let Some(path) = rfd::FileDialog::new()
                        .add_filter("Excel", &["xlsx"])
                        .set_file_name("melnitsa.xlsx")
                        .save_file()
                    {
                        let journal = self.journal.clone();
                        let external = self.archive_view.clone();
                        let forecast = (!in_journal || !archived)
                            .then(|| self.active_result.as_ref().map(|(r, _)| r.clone()))
                            .flatten();
                        self.start_data(&ctx, "Экспорт XLSX", move |_| {
                            let archived = viewed.and_then(|i| {
                                journal.series.get(i).or_else(|| {
                                    external
                                        .as_ref()?
                                        .series
                                        .get(i.checked_sub(journal.series.len())?)
                                })
                            });
                            let segments = forecast
                                .as_ref()
                                .map(std::slice::from_ref)
                                .or_else(|| archived.map(Vec::as_slice))
                                .unwrap_or_else(|| journal.current());
                            files::export_xlsx(&path, segments)?;
                            Ok(DataResult::Status(format!(
                                "XLSX сохранён в {}",
                                path.display()
                            )))
                        });
                    }
                }
                ui.separator();
                if ui.button("Добавить архив журнала JSON…").clicked() {
                    ui.close();
                    if let Some(path) = rfd::FileDialog::new()
                        .add_filter("JSON", &["json"])
                        .pick_file()
                    {
                        self.start_data(&ctx, "Загрузка журнала", move |_| {
                            Ok(DataResult::Journal(files::Journal::load(&path)?))
                        });
                    }
                }
                if ui
                    .add_enabled(
                        !self.journal.series.is_empty(),
                        egui::Button::new("Сохранить журнал JSON…"),
                    )
                    .clicked()
                {
                    ui.close();
                    if let Some(path) = rfd::FileDialog::new()
                        .add_filter("JSON", &["json"])
                        .set_file_name("melnitsa-journal.json")
                        .save_file()
                    {
                        let journal = self.journal.clone();
                        self.start_data(&ctx, "Сохранение журнала", move |_| {
                            journal.save(&path)?;
                            Ok(DataResult::Status(format!(
                                "Архив сохранён в {}",
                                path.display()
                            )))
                        });
                    }
                }
            });
        });
    }

    fn simulation(&mut self, ui: &mut Ui) {
        let ctx = ui.ctx().clone();
        let busy = self.calc.is_some();
        let saving = self.data_job.as_ref().is_some_and(|(_, _, title)| {
            matches!(*title, "Запись отрезка" | "Подготовка архивной серии")
        });
        ui.horizontal_wrapped(|ui| {
            if ui
                .add_enabled(
                    !busy && !saving,
                    egui::Button::new(RichText::new("Пуск").strong().color(charts::ACCENT)),
                )
                .clicked()
            {
                self.forecast_pending = None;
                self.sim_tab = 2;
                self.start_calc(&ctx, "Симуляция");
            }
            if ui
                .add_enabled(
                    !busy && self.active_result.is_some(),
                    egui::Button::new("Подобрать план"),
                )
                .clicked()
            {
                self.start_calc(&ctx, "Подбор плана");
            }
            if ui
                .add_enabled(
                    !busy
                        && self.data_job.is_none()
                        && self.active_result.is_some()
                        && self.journal_writable
                        && self.journal_path.is_some(),
                    egui::Button::new("Записать в журнал"),
                )
                .clicked()
            {
                let (segment, continuing) = self.active_result.as_ref().unwrap().clone();
                let path = self.journal_path.clone().unwrap();
                let journal = self.journal.clone();
                let connection = self.db.auto_sync.then(|| self.db.connection.clone());
                self.start_data(&ctx, "Запись отрезка", move |_| {
                    let mut journal = (*journal).clone();
                    journal.commit(segment, continuing, &path)?;
                    let status = connection.map(|connection| {
                        match database::sync_journal(&connection, &journal) {
                            Ok(()) => "Отрезок записан локально и в PostgreSQL".into(),
                            Err(e) => format!("Отрезок записан локально. PostgreSQL: {e:#}. Повторите синхронизацию в каталоге."),
                        }
                    });
                    Ok(DataResult::SavedRun(journal, status))
                });
            }
            if let Some((job, _, action)) = &self.calc {
                ui.spinner();
                ui.label(*action);
                if ui.button("Отменить").clicked() {
                    job.cancel.store(true, Ordering::Relaxed);
                    self.forecast_pending = None;
                }
            }
        });
        tabs(
            ui,
            &mut self.sim_tab,
            &[
                "Вводные данные",
                "План изменений",
                "Графики",
                "Рекомендации",
            ],
        );
        ui.separator();
        ScrollArea::vertical().id_salt(("simulation", self.sim_tab)).show(ui, |ui| {
            let changed = match self.sim_tab {
                0 => editor::period(ui, &mut self.cfg, &mut self.continuing, !self.journal.current().is_empty()),
                1 => editor::plan(ui, &mut self.cfg),
                2 => {
                    let forecast = self.active_result.as_ref().map(|(segment, _)| segment);
                    if let Some(segment) = forecast.or_else(|| self.journal.current().last()) {
                        let slices = std::slice::from_ref(segment);
                        ui.label(format!("{} · 0–{:.2} ч", if forecast.is_some() { "Прогноз" } else { "Последний подтверждённый отрезок" }, segment.hours()));
                        tabs(ui, &mut self.sim_chart, &["Качество", "Подача и выпуск", "Тела и износ", "Запас и сито", "Доли марок", "Карта диаметров", "Срез"]);
                        if self.sim_chart == 6 { space_plot(ui, "forecast", slices, &|_| 0., &mut self.spatial_hour, &mut self.space_mode, &self.cfg.sieves_mm); }
                        else { charts::history(ui, "forecast", slices, self.sim_chart, self.cfg_revision); }
                    } else { ui.label("Пуск рассчитывает графики для заданного отрезка."); }
                    false
                }
                _ => {
                    let mut apply = None;
                    if let Some(plan) = &self.recommendation {
                        ui.label(format!("Проверено сценариев: {}", plan.evaluated));
                        if let Some(valid) = plan.valid_from {
                            ui.label(format!("Соответствие целям в контрольных точках с {valid:.2} ч, период {:.2} ч", plan.duration));
                            for action in &plan.actions {
                                ui.label(format!("Час {:.2} · {} · {} · {} шт.", action.hour, action.target.label(),
                                    if action.direction == config::Direction::Add { "догрузка" } else { "выгрузка" }, action.pieces.unwrap_or(0)));
                            }
                            if ui.button("Добавить операции в план").clicked() { apply = Some(plan.actions.clone()); }
                        } else {
                            ui.label(plan.empty_status(self.active_result.as_ref().map(|(segment, _)| segment)));
                        }
                    } else { ui.label("Команда «Подобрать план» проверяет до трёх операций с мелющими телами."); }
                    if let Some(events) = apply { self.cfg.media_events.extend(events); self.sim_tab = 1; true } else { false }
                }
            };
            if changed { self.invalidate(); }
        });
    }

    fn journal(&mut self, ui: &mut Ui) {
        let before = self.journal_view.or(self.journal.active);
        let mut active = before;
        let selected =
            active.map_or_else(|| "Выберите серию".into(), |i| format!("Серия {}", i + 1));
        egui::ComboBox::from_id_salt("серии")
            .selected_text(selected)
            .show_ui(ui, |ui| {
                for (i, series) in self
                    .journal
                    .series
                    .iter()
                    .chain(self.archive_view.iter().flat_map(|journal| &journal.series))
                    .enumerate()
                {
                    ui.selectable_value(
                        &mut active,
                        Some(i),
                        format!(
                            "{} · {} · {:.2} ч",
                            i + 1,
                            series
                                .first()
                                .map_or("", |s| s.config.mills[0].name.as_str()),
                            series.iter().map(timeline::Segment::hours).sum::<f64>()
                        ),
                    );
                }
            });
        if before != active {
            self.journal_view = active;
            self.journal_hour = 0.;
            self.journal_revision += 1;
            // Журнал и графики прогноза пользуются независимыми ключами кэша.
            ui.ctx().request_repaint();
        }
        if let Some(index) = active
            && ui
                .add_enabled(
                    self.data_job.is_none() && self.calc.is_none(),
                    egui::Button::new("Продолжить эту серию"),
                )
                .clicked()
        {
            if let Err(e) = self.activate_series(ui.ctx(), index) {
                self.error = Some(format!("{e:#}"));
            }
            return;
        }
        let attached = self.archive_view.clone();
        let local = self.journal.clone();
        let Some(segments) = active
            .and_then(|i| {
                local.series.get(i).or_else(|| {
                    attached
                        .as_ref()?
                        .series
                        .get(i.checked_sub(local.series.len())?)
                })
            })
            .map(Vec::as_slice)
        else {
            ui.label("Подтверждённые отрезки появятся после записи из симуляции.");
            return;
        };
        if segments.is_empty() {
            ui.label("Подтверждённые отрезки появятся после записи из симуляции.");
            return;
        }
        ui.label(format!(
            "Отрезки: {}   •   Наработка серии: {:.2} ч",
            segments.len(),
            segments.iter().map(timeline::Segment::hours).sum::<f64>()
        ));
        tabs(
            ui,
            &mut self.journal_tab,
            &["Таблицы", "Графики", "Операции", "Срез"],
        );
        if self.journal_tab == 0 {
            charts::table(ui, "journal", segments);
            return;
        }
        ScrollArea::vertical()
            .id_salt(("journal", self.journal_tab))
            .show(ui, |ui| match self.journal_tab {
                1 => {
                    tabs(
                        ui,
                        &mut self.journal_chart,
                        &[
                            "Качество",
                            "Подача и выпуск",
                            "Тела и износ",
                            "Запас и сито",
                            "Доли марок",
                            "Карта диаметров",
                        ],
                    );
                    charts::history(
                        ui,
                        "journal",
                        segments,
                        self.journal_chart,
                        self.journal_revision,
                    );
                }
                2 => charts::changes(ui, "journal", segments),
                _ => {
                    let mut offset = 0.;
                    let offsets: Vec<_> = segments
                        .iter()
                        .map(|s| {
                            let at = offset;
                            offset += s.hours();
                            at
                        })
                        .collect();
                    space_plot(
                        ui,
                        "journal-space",
                        segments,
                        &|i| offsets[i],
                        &mut self.journal_hour,
                        &mut self.space_mode,
                        &self.cfg.sieves_mm,
                    );
                }
            });
    }
}

fn tabs(ui: &mut Ui, current: &mut usize, names: &[&str]) {
    ui.horizontal_wrapped(|ui| {
        for (i, &name) in names.iter().enumerate() {
            ui.selectable_value(current, i, name);
        }
    });
}

fn space_plot(
    ui: &mut Ui,
    id: &str,
    segments: &[timeline::Segment],
    offset: &dyn Fn(usize) -> f64,
    hour: &mut f64,
    mode: &mut usize,
    sieves: &[f64],
) {
    let end = segments
        .last()
        .map_or(0., |s| s.hours() + offset(segments.len() - 1));
    ui.add(
        egui::Slider::new(hour, 0. ..=end)
            .text("Час среза")
            .fixed_decimals(2),
    );
    tabs(ui, mode, &["Остатки", "Тепловая карта", "Таблица фракций"]);
    let rows = segments
        .iter()
        .enumerate()
        .flat_map(|(i, s)| s.rows.iter().map(move |r| (r.hour + offset(i), r)));
    let selected = nearest_spatial(rows, *hour);
    if let Some((at, row)) = selected {
        ui.label(format!("Расчётная точка {at:.2} ч"));
        charts::spatial(ui, id, &row.quality.points, sieves, *mode);
    }
}

fn nearest_spatial<'a>(
    rows: impl Iterator<Item = (f64, &'a timeline::Row)>,
    hour: f64,
) -> Option<(f64, &'a timeline::Row)> {
    rows.filter(|(_, r)| !r.quality.points.is_empty())
        .min_by(|(a, _), (b, _)| (a - hour).abs().total_cmp(&(b - hour).abs()))
}

use egui::ScrollArea;
impl eframe::App for App {
    fn update(&mut self, ctx: &egui::Context, _: &mut eframe::Frame) {
        self.handle_jobs(ctx);
        egui::TopBottomPanel::top("navigation").show(ctx, |ui| {
            ui.horizontal_wrapped(|ui| {
                ui.label(
                    RichText::new("Цементная мельница")
                        .size(21.)
                        .strong()
                        .color(charts::ACCENT),
                );
                ui.separator();
                self.file_menu(ui);
                if ui
                    .selectable_label(self.page == Page::Database, "База данных")
                    .clicked()
                {
                    self.navigate(Page::Database);
                }
            });
            ui.horizontal_wrapped(|ui| {
                for (page, label) in [
                    (Page::Overview, "Обзор"),
                    (Page::Settings, "Настройки"),
                    (Page::Simulation, "Симуляция работы"),
                    (Page::Journal, "Журнал"),
                    (Page::Tools, "Измерения"),
                    (Page::Help, "Справка"),
                ] {
                    if ui.selectable_label(page == self.page, label).clicked() {
                        self.navigate(page);
                    }
                }
            });
        });
        egui::TopBottomPanel::bottom("status").show(ctx, |ui| {
            ui.horizontal_wrapped(|ui| {
                if let Some(err) = &self.error {
                    ui.colored_label(egui::Color32::LIGHT_RED, err);
                    if ui.button("Закрыть сообщение").clicked() {
                        self.error = None;
                    }
                } else if let Some((job, _, title)) = &self.data_job {
                    ui.spinner();
                    ui.label(*title);
                    if matches!(
                        *title,
                        "Калибровка" | "Обратная оценка" | "Экспорт разделов"
                    ) && ui.button("Отменить").clicked()
                    {
                        job.cancel.store(true, Ordering::Relaxed);
                    }
                } else if let Some((_, _, title)) = &self.calc {
                    ui.spinner();
                    ui.label(*title);
                } else if self.status.is_empty() {
                    ui.label("Нажмите на жёлтую подпись, чтобы открыть пояснение и формулы.");
                } else {
                    ui.label(&self.status);
                }
            });
        });
        let saving = self.data_job.as_ref().is_some_and(|(_, _, title)| {
            matches!(*title, "Запись отрезка" | "Подготовка архивной серии")
        });
        egui::CentralPanel::default()
            .frame(
                egui::Frame::central_panel(&ctx.style())
                    .inner_margin(egui::Margin::symmetric(18, 12)),
            )
            .show(ctx, |ui| {
                ui.add_enabled_ui(!saving, |ui| match self.page {
                    Page::Simulation => self.simulation(ui),
                    Page::Journal => self.journal(ui),
                    Page::Help => {
                        ui.horizontal_wrapped(|ui| {
                            ui.selectable_value(&mut self.show_cuts, false, "Формулы модели");
                            ui.selectable_value(&mut self.show_cuts, true, "Разрезы мельницы");
                        });
                        ui.separator();
                        if self.show_cuts {
                            self.cut_panel(ui);
                        } else {
                            if let Some(animation) = &mut self.animation {
                                animation.pause();
                            }
                            crate::help::reference(ui, &mut self.formula_page);
                        }
                    }
                    _ => {
                        ScrollArea::vertical().id_salt(self.page as usize).show(
                            ui,
                            |ui| match self.page {
                                Page::Overview => {
                                    if let Some(row) = &self.overview {
                                        charts::kpis(ui, row, &self.cfg.sieves_mm);
                                        ui.collapsing(
                                            "Массовые доли по метражам",
                                            |ui| {
                                                let mut mode = self.space_mode.clamp(1, 2);
                                                if ui
                                                    .radio_value(&mut mode, 1, "Тепловая карта")
                                                    .changed()
                                                {
                                                    self.space_mode = mode;
                                                }
                                                if ui.radio_value(&mut mode, 2, "Таблица").changed()
                                                {
                                                    self.space_mode = mode;
                                                }
                                                charts::spatial(
                                                    ui,
                                                    "overview-psd",
                                                    &row.quality.points,
                                                    &self.cfg.sieves_mm,
                                                    mode,
                                                );
                                            },
                                        );
                                    } else {
                                        ui.heading("На данный момент");
                                        ui.label(
                                        "Текущий срез появится после расчёта входных параметров.",
                                    );
                                    }
                                }
                                Page::Settings => {
                                    if editor::inputs(ui, &mut self.cfg, &mut self.other_chamber) {
                                        self.invalidate();
                                    }
                                }
                                Page::Database => self.database_panel(ui),
                                Page::Tools => self.tools_panel(ui),
                                _ => {}
                            },
                        );
                    }
                });
            });
        self.report_dialog(ctx);
        crate::help::dialog(ctx);
    }
}
