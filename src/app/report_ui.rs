use super::{App, DataResult, Page, config, files, timeline};
use crate::report::{self, Data, Section};
use anyhow::{Result, ensure};
use eframe::egui;
use std::path::PathBuf;
use std::sync::Arc;

#[derive(Clone, Copy, PartialEq, Eq)]
enum Source {
    Overview,
    Forecast,
    Journal,
}
impl Source {
    fn label(self) -> &'static str {
        match self {
            Self::Overview => "Текущий срез",
            Self::Forecast => "Симуляция работы",
            Self::Journal => "Журнал",
        }
    }
}

pub(super) struct Dialog {
    source: Source,
    checks: [bool; Section::ALL.len()],
    json: bool,
    pub(super) error: Option<String>,
}
impl Dialog {
    pub(super) fn open(page: Page) -> Self {
        let source = match page {
            Page::Journal => Source::Journal,
            Page::Simulation => Source::Forecast,
            _ => Source::Overview,
        };
        Self {
            source,
            checks: [true; Section::ALL.len()],
            json: false,
            error: None,
        }
    }
}

#[derive(Clone)]
struct Archive {
    journal: Arc<files::Journal>,
    index: usize,
}

impl Archive {
    fn segments(&self) -> &[timeline::Segment] {
        &self.journal.series[self.index]
    }
}

struct Snapshot {
    source: Source,
    archive: Option<Archive>,
    forecast: Option<(timeline::Segment, bool)>,
    overview: Option<timeline::Row>,
    config: config::Config,
    recommendation: Option<timeline::Recommendation>,
    title: String,
    spatial_hour: f64,
}

impl Snapshot {
    fn report(&self) -> Data<'_> {
        let series = self
            .archive
            .as_ref()
            .map(Archive::segments)
            .unwrap_or_default();
        let forecast = match self.source {
            Source::Forecast => self
                .forecast
                .as_ref()
                .map(|(s, _)| s)
                .or_else(|| series.last()),
            _ => None,
        };
        let preceding = match self.source {
            Source::Forecast
                if self
                    .forecast
                    .as_ref()
                    .is_some_and(|(_, continues)| *continues) =>
            {
                series.last()
            }
            Source::Forecast if self.forecast.is_none() => {
                series.len().checked_sub(2).and_then(|i| series.get(i))
            }
            _ => None,
        };
        Data {
            cfg: match self.source {
                Source::Overview => Some(&self.config),
                Source::Forecast => forecast.map(|s| &s.config),
                Source::Journal => None,
            },
            current: match self.source {
                Source::Overview => self.overview.as_ref(),
                Source::Forecast => forecast.and_then(|s| spatial_row(s, self.spatial_hour)),
                Source::Journal => None,
            },
            segments: match self.source {
                Source::Overview => &[],
                Source::Forecast => forecast.map(std::slice::from_ref).unwrap_or_default(),
                Source::Journal => series,
            },
            predecessor: preceding,
            recommendation: self
                .recommendation
                .as_ref()
                .filter(|_| self.source == Source::Forecast),
            title: &self.title,
        }
    }
}

fn spatial_row(segment: &timeline::Segment, hour: f64) -> Option<&timeline::Row> {
    super::nearest_spatial(segment.rows.iter().map(|r| (r.hour, r)), hour).map(|(_, r)| r)
}

impl App {
    fn report_archive(&self, source: Source) -> Option<Archive> {
        let local = self.journal.series.len();
        let index = if source == Source::Journal {
            self.journal_view.or(self.journal.active)?
        } else {
            self.journal.active?
        };
        if index < local {
            return Some(Archive {
                journal: self.journal.clone(),
                index,
            });
        }
        let journal = self.archive_view.as_ref()?;
        let index = index - local;
        journal.series.get(index)?;
        Some(Archive {
            journal: journal.clone(),
            index,
        })
    }

    pub(super) fn report_dialog(&mut self, ctx: &egui::Context) {
        let Some(mut dialog) = self.report.take() else {
            return;
        };
        let mut path = None;
        let mut chosen = Vec::new();
        let mut cancel = false;
        let window = egui::Modal::new(egui::Id::new("экспорт разделов")).show(ctx, |ui| {
            ui.set_width((ctx.content_rect().width() - 64.).clamp(265., 490.));
            ui.heading("Экспорт данных");
            let top = ui.cursor().top();
            if let Some(error) = &dialog.error {
                egui::ScrollArea::vertical()
                    .id_salt("report-error")
                    .max_height(72.)
                    .show(ui, |ui| {
                        ui.colored_label(egui::Color32::LIGHT_RED, error);
                    });
            }
            let error_height = ui.cursor().top() - top;
            egui::ScrollArea::vertical()
                .id_salt("report-sections")
                .max_height((ctx.content_rect().height() - 148. - error_height).max(95.))
                .show(ui, |ui| {
                    ui.horizontal_wrapped(|ui| {
                        for source in [Source::Overview, Source::Forecast, Source::Journal] {
                            if ui
                                .selectable_value(&mut dialog.source, source, source.label())
                                .changed()
                            {
                                dialog.checks.fill(true);
                            }
                        }
                    });
                    let archive = self.report_archive(dialog.source);
                    let series = archive.as_ref().map(Archive::segments).unwrap_or_default();
                    let forecast = self
                        .active_result
                        .as_ref()
                        .map(|(s, _)| s)
                        .or_else(|| series.last());
                    if dialog.source == Source::Forecast {
                        if let Some(segment) = forecast {
                            let title = if self.active_result.is_some() {
                                "Прогноз"
                            } else {
                                "Последний подтверждённый отрезок"
                            };
                            ui.label(format!("{title} · 0–{:.2} ч", segment.hours()));
                            if let Some(row) = spatial_row(segment, self.spatial_hour) {
                                ui.label(format!("Пространственный срез на {:.2} ч", row.hour));
                            }
                        } else {
                            ui.label("Рассчитайте отрезок во вкладке симуляции.");
                        }
                    } else if dialog.source == Source::Journal
                        && let Some(s) = series.first()
                    {
                        ui.label(format!(
                            "{} · {} отрезков",
                            s.config.mills[0].name,
                            series.len()
                        ));
                    }
                    ui.separator();
                    for (i, section) in Section::ALL.into_iter().enumerate() {
                        let enabled = match dialog.source {
                            Source::Overview => match section {
                                Section::Samples => self
                                    .overview
                                    .as_ref()
                                    .is_some_and(|r| !r.quality.points.is_empty()),
                                Section::InitialMedia | Section::Configuration => true,
                                _ => continue,
                            },
                            Source::Forecast => match section {
                                Section::Recommendations => {
                                    self.recommendation.is_some() && self.active_result.is_some()
                                }
                                Section::Samples => forecast
                                    .and_then(|s| spatial_row(s, self.spatial_hour))
                                    .is_some(),
                                _ => forecast.is_some(),
                            },
                            Source::Journal => match section {
                                Section::Segments | Section::Details | Section::History => {
                                    !series.is_empty()
                                }
                                _ => continue,
                            },
                        };
                        let mut value = dialog.checks[i] && enabled;
                        if ui
                            .add_enabled(enabled, egui::Checkbox::new(&mut value, section.label()))
                            .changed()
                        {
                            dialog.checks[i] = value;
                        }
                        if enabled && dialog.checks[i] {
                            chosen.push(section);
                        }
                    }
                });
            ui.separator();
            ui.horizontal_wrapped(|ui| {
                ui.selectable_value(&mut dialog.json, false, "Excel (.xlsx)");
                ui.selectable_value(&mut dialog.json, true, "JSON (.json)");
                ui.separator();
                if ui.button("Отмена").clicked() {
                    cancel = true;
                }
                if ui
                    .add_enabled(
                        !chosen.is_empty() && self.data_job.is_none(),
                        egui::Button::new("Сохранить…"),
                    )
                    .clicked()
                {
                    let extension = if dialog.json { "json" } else { "xlsx" };
                    let suggested = format!("melnitsa-export.{extension}");
                    path = rfd::FileDialog::new()
                        .add_filter(if dialog.json { "JSON" } else { "Excel" }, &[extension])
                        .set_file_name(&suggested)
                        .save_file();
                }
            });
        });
        if let Some(path) = path {
            let extension = if dialog.json { "json" } else { "xlsx" };
            if path
                .extension()
                .and_then(|s| s.to_str())
                .is_some_and(|s| s.eq_ignore_ascii_case(extension))
            {
                let source = dialog.source;
                dialog.error = None;
                self.report_retry = Some(dialog);
                self.start_report(ctx, source, chosen, path);
            } else {
                dialog.error = Some(format!("Для выбранного формата укажите .{extension}."));
                self.report = Some(dialog);
            }
        } else if !cancel && !window.should_close() {
            self.report = Some(dialog);
        }
    }

    fn start_report(
        &mut self,
        ctx: &egui::Context,
        source: Source,
        sections: Vec<Section>,
        path: PathBuf,
    ) {
        let archive = self.report_archive(source);
        let forecast = if source == Source::Forecast {
            self.active_result.clone()
        } else {
            None
        };
        let overview = if source == Source::Overview && sections.contains(&Section::Samples) {
            self.overview.clone()
        } else {
            None
        };
        let title = match source {
            Source::Overview => "Текущий срез".into(),
            Source::Forecast if forecast.is_some() => "Прогноз отрезка".into(),
            Source::Forecast => "Последний подтверждённый отрезок".into(),
            Source::Journal => archive
                .as_ref()
                .and_then(|a| a.segments().first())
                .map_or_else(
                    || "Журнал".into(),
                    |s| format!("Журнал · {}", s.config.mills[0].name),
                ),
        };
        let snapshot = Snapshot {
            source,
            archive,
            forecast,
            overview,
            config: self.cfg.clone(),
            recommendation: self.recommendation.clone(),
            title,
            spatial_hour: self.spatial_hour,
        };
        let reserved = self.journal_path.clone();
        self.start_data(
            ctx,
            "Экспорт разделов",
            move |cancel| -> Result<DataResult> {
                if let Some(reserved) = reserved {
                    ensure!(
                        !same_destination(&path, &reserved),
                        "Выберите отдельный файл для отчёта. Этот путь занят рабочим журналом."
                    );
                }
                report::save(&path, &sections, &snapshot.report(), cancel)?;
                Ok(DataResult::Status(format!(
                    "Отчёт сохранён в {}",
                    path.display()
                )))
            },
        );
    }
}

fn same_destination(path: &std::path::Path, reserved: &std::path::Path) -> bool {
    if path == reserved
        || std::fs::canonicalize(path)
            .ok()
            .zip(std::fs::canonicalize(reserved).ok())
            .is_some_and(|(a, b)| a == b)
    {
        return true;
    }
    let parents_match = path
        .parent()
        .and_then(|p| std::fs::canonicalize(p).ok())
        .zip(
            reserved
                .parent()
                .and_then(|p| std::fs::canonicalize(p).ok()),
        )
        .is_some_and(|(a, b)| a == b);
    parents_match
        && path
            .file_name()
            .zip(reserved.file_name())
            .is_some_and(|(a, b)| {
                if cfg!(windows) {
                    a.to_string_lossy()
                        .trim_end_matches(['.', ' '])
                        .eq_ignore_ascii_case(&b.to_string_lossy())
                } else {
                    a == b
                }
            })
}
