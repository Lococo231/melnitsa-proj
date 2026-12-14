use super::{App, DataResult, analysis, charts, config, database, editor, files, tabs};
use anyhow::{Context, Result, ensure};
use eframe::egui::{self, RichText, ScrollArea, Ui};
use serde_json::{Value, json};

#[derive(Default)]
pub(super) struct DbPanel {
    pub connection: database::Connection,
    pub auto_sync: bool,
    pub catalog: Vec<database::Entry>,
    pub search: String,
    pub name: String,
    pub selected: Option<database::Entry>,
    pub workbook: Option<(i64, Vec<files::Sheet>)>,
    pub sheet: usize,
    pub sheet_page: usize,
    pub range: String,
    pub component: usize,
    pub layout: usize,
    pub kg: bool,
    pub proportions: bool,
    pub chamber: usize,
    pub component_preview: Option<Value>,
    pub partial: Option<([Option<f64>; 10], f64)>,
    pub fine: [f64; 3],
}

#[derive(Default)]
pub(super) struct ToolsPanel {
    pub diagrams: Vec<analysis::Diagram>,
    pub diagram: usize,
    pub fit: Option<analysis::Fit>,
    pub variants: Vec<analysis::ChargeVariant>,
    pub measured: String,
    pub history: Vec<Value>,
    pub gmcr: Option<f64>,
    pub history_source: String,
}

impl App {
    pub(super) fn apply_db(&mut self, data: database::Contents) {
        match data {
            database::Contents::Preset(cfg) => {
                self.other_chamber = None;
                self.cfg = *cfg;
                self.invalidate();
                self.status = "Пресет загружен из базы".into();
            }
            database::Contents::Workbook(id, sheets) => {
                self.db.workbook = Some((id, sheets));
                self.db.sheet = 0;
                self.db.sheet_page = 0;
                self.db.component_preview = None;
            }
            database::Contents::Table(sheet) => {
                self.db.workbook = Some((0, vec![sheet]));
                self.db.sheet = 0;
                self.db.sheet_page = 0;
                self.db.component_preview = None;
            }
            database::Contents::Journal(journal) => {
                if let Err(err) = self.import_journal(journal) {
                    self.error = Some(format!("{err:#}"));
                }
            }
            database::Contents::Clinker(data) => {
                let parts: Result<[Option<f64>; 10], _> =
                    serde_json::from_value(data["fractions"].clone());
                match parts {
                    Ok(parts) => self.install_clinker(parts, data["passing_063"].as_f64()),
                    Err(e) => self.error = Some(format!("Некорректный грансостав из базы: {e}")),
                }
            }
            database::Contents::Media(data) => {
                if let Err(e) = self.install_media(&data) {
                    self.error = Some(format!("{e:#}"));
                }
            }
        }
    }

    pub(super) fn install_clinker(&mut self, parts: [Option<f64>; 10], partial: Option<f64>) {
        if let Some(passing) = partial {
            self.db.partial = Some((parts, passing));
            self.db.fine = [0.; 3];
            self.navigate(super::Page::Database);
            return;
        }
        let mut feed = [0.; 10];
        for (i, part) in parts.into_iter().enumerate() {
            if let Some(v) = part {
                feed[i] = v;
            } else {
                self.error = Some("В исходном грансоставе отсутствует доля".into());
                return;
            }
        }
        if !feed.iter().all(|v| (0. ..=100.).contains(v))
            || !(99. ..=101.).contains(&feed.iter().sum::<f64>())
        {
            self.error = Some("Некорректные доли грансостава".into());
            return;
        }
        self.cfg.feed_fraction = feed;
        self.db.partial = None;
        self.invalidate();
        self.status = "Грансостав установлен".into();
    }

    fn install_media(&mut self, payload: &Value) -> Result<()> {
        let items = payload["loads"]
            .as_array()
            .context("В пресете нет загрузки")?;
        let chambers = self.cfg.mills[0].chambers.len();
        let mut rows = Vec::new();
        let mut replace = [false; 2];
        for item in items {
            let chamber = item["chamber"].as_u64().context("Не указана камера")? as usize;
            ensure!(
                (1..=chambers).contains(&chamber),
                "В мельнице нет камеры {chamber}"
            );
            let diameter = files::cell_number(&item["diameter_mm"])?;
            let mass = files::cell_number(&item["initial_t"])?;
            let base = self.cfg.media.iter().find(|r| r.chamber == chamber);
            let mut row = config::Media::new(
                chamber,
                diameter,
                mass,
                if chamber == 1 {
                    config::Shape::Ball
                } else {
                    config::Shape::Cylpebs
                },
            );
            if let Some(base) = base {
                row.shape = base.shape;
                row.aspect = base.aspect;
                row.material = base.material;
            }
            row.validate(chambers)?;
            replace[chamber - 1] = true;
            rows.push(row);
        }
        ensure!(
            !rows.is_empty()
                && (1..=chambers).all(|ch| !replace[ch - 1]
                    || rows
                        .iter()
                        .filter(|r| r.chamber == ch)
                        .map(|r| r.initial_t)
                        .sum::<f64>()
                        > 0.),
            "Для камеры нужна положительная загрузка"
        );
        self.cfg.media.retain(|r| !replace[r.chamber - 1]);
        self.cfg.media.extend(rows);
        self.invalidate();
        self.status = "Загрузка камер установлена".into();
        Ok(())
    }

    fn refresh_db(&mut self, ui: &Ui) {
        let connection = self.db.connection.clone();
        self.start_data(ui.ctx(), "Подключение PostgreSQL", move |_| {
            let mut db = connection.open()?;
            database::init(&mut db)?;
            Ok(DataResult::Catalog(
                database::catalog(&mut db)?,
                "Каталог PostgreSQL обновлён".into(),
            ))
        });
    }

    pub(super) fn database_panel(&mut self, ui: &mut Ui) {
        crate::help::database_heading(ui);
        let ctx = ui.ctx().clone();
        ui.add_enabled_ui(self.data_job.is_none(), |ui| {
            ui.horizontal_wrapped(|ui| {
                ui.checkbox(
                    &mut self.db.auto_sync,
                    "Записывать отрезки также в PostgreSQL",
                );
                if ui
                    .add_enabled(
                        !self.journal.series.is_empty(),
                        egui::Button::new("Синхронизировать журнал"),
                    )
                    .clicked()
                {
                    let conn = self.db.connection.clone();
                    let journal = self.journal.clone();
                    self.start_data(
                        &ctx,
                        "Синхронизация журнала",
                        move |_| {
                            database::sync_journal(&conn, &journal)?;
                            let mut db = conn.open()?;
                            Ok(DataResult::Catalog(
                                database::catalog(&mut db)?,
                                "Журнал синхронизирован".into(),
                            ))
                        },
                    );
                }
            });
            ui.horizontal_wrapped(|ui| {
                let label = ui.label("Подключение");
                let dsn = ui.add(
                    egui::TextEdit::singleline(&mut self.db.connection.dsn)
                        .desired_width((ui.available_width() - 230.).clamp(130., 385.))
                        .password(true),
                );
                let password_changed = ui
                    .horizontal(|ui| {
                        let label = ui.label("Пароль");
                        ui.add(
                            egui::TextEdit::singleline(&mut self.db.connection.password)
                                .desired_width(115.)
                                .password(true),
                        )
                        .labelled_by(label.id)
                        .changed()
                    })
                    .inner;
                let changed = dsn.labelled_by(label.id).changed() || password_changed;
                if changed {
                    self.db.catalog.clear();
                    self.db.selected = None;
                    self.db.workbook = None;
                    self.db.component_preview = None;
                }
                if ui.button("Обновить каталог").clicked() {
                    self.refresh_db(ui);
                }
            })
        });
        ui.add_enabled_ui(self.data_job.is_none(), |ui| {
            ui.horizontal_wrapped(|ui| {
                ui.label("Имя записи");
                ui.text_edit_singleline(&mut self.db.name);
                let name = self.db.name.trim();
                if ui
                    .add_enabled(
                        !name.is_empty(),
                        egui::Button::new("Сохранить пресет в базе"),
                    )
                    .clicked()
                {
                    let (name, cfg, conn) = (
                        name.to_owned(),
                        self.cfg.clone(),
                        self.db.connection.clone(),
                    );
                    self.start_data(&ctx, "Запись пресета", move |_| {
                        let mut db = conn.open()?;
                        database::init(&mut db)?;
                        database::save_preset(&mut db, &name, &cfg)?;
                        Ok(DataResult::Catalog(
                            database::catalog(&mut db)?,
                            format!("Пресет «{name}» сохранён"),
                        ))
                    });
                }
                let name = self.db.name.trim();
                if ui
                    .add_enabled(
                        !name.is_empty()
                            && self.journal_writable
                            && !self.journal.series.is_empty(),
                        egui::Button::new("Сохранить журнал в базе"),
                    )
                    .clicked()
                {
                    let (name, journal, conn) = (
                        name.to_owned(),
                        self.journal.clone(),
                        self.db.connection.clone(),
                    );
                    self.start_data(&ctx, "Запись архива", move |_| {
                        let mut db = conn.open()?;
                        database::init(&mut db)?;
                        database::save_journal(&mut db, &name, &journal)?;
                        Ok(DataResult::Catalog(
                            database::catalog(&mut db)?,
                            format!("Журнал «{name}» сохранён"),
                        ))
                    });
                }
                if ui.button("Импорт XLSX / XLS / ZIP…").clicked()
                    && let Some(path) = rfd::FileDialog::new()
                        .add_filter("Книги и ZIP", &["xlsx", "xls", "zip"])
                        .pick_file()
                {
                    let conn = self.db.connection.clone();
                    self.start_data(&ctx, "Импорт книг", move |_| {
                        let books = files::read_books(&path)?;
                        let mut db = conn.open()?;
                        database::init(&mut db)?;
                        let imported = database::import(&mut db, &books)?;
                        Ok(DataResult::Catalog(
                            database::catalog(&mut db)?,
                            format!("Добавлено книг: {imported} из {}", books.len()),
                        ))
                    });
                }
            });
            if self.db.catalog.is_empty() {
                ui.label("Обновите каталог после подключения к базе.");
            } else {
                ui.horizontal(|ui| {
                    ui.label("Поиск по каталогу");
                    ui.text_edit_singleline(&mut self.db.search);
                });
                let search = self.db.search.trim().to_lowercase();
                let mut open = None;
                ScrollArea::vertical()
                    .id_salt("db_list")
                    .max_height(190.)
                    .show(ui, |ui| {
                        for entry in self.db.catalog.iter().filter(|e| {
                            format!("{} {}", e.kind, e.label)
                                .to_lowercase()
                                .contains(&search)
                        }) {
                            if ui
                                .selectable_label(
                                    self.db.selected.as_ref().is_some_and(|s| {
                                        s.key == entry.key && s.kind == entry.kind
                                    }),
                                    format!("{} · {}", entry.kind, entry.label),
                                )
                                .clicked()
                            {
                                open = Some(entry.clone());
                            }
                        }
                    });
                if let Some(entry) = open {
                    self.db.selected = Some(entry.clone());
                    let conn = self.db.connection.clone();
                    self.start_data(&ctx, "Загрузка записи", move |_| {
                        Ok(DataResult::DbContents(database::load(
                            &mut conn.open()?,
                            &entry,
                        )?))
                    });
                }
            }
        });
        if let Some((parts, pass)) = self.db.partial {
            ui.group(|ui| {
                ui.strong(format!("Измеренный проход через 0,63 мм: {pass:.3}%"));
                for (i, value) in self.db.fine.iter_mut().enumerate() {
                    editor::number(
                        ui,
                        &format!("{} мм, %", config::CLASSES[i + 7]),
                        value,
                        0. ..=100.,
                        0.1,
                    );
                }
                if ui
                    .add_enabled(
                        (self.db.fine.iter().sum::<f64>() - pass).abs() <= 0.001,
                        egui::Button::new("Установить грансостав"),
                    )
                    .clicked()
                {
                    let mut parts = parts;
                    for (i, v) in self.db.fine.into_iter().enumerate() {
                        parts[i + 7] = Some(v);
                    }
                    self.install_clinker(parts, None);
                }
            });
        }
        self.sheet_panel(ui);
    }

    fn sheet_panel(&mut self, ui: &mut Ui) {
        let Some((id, sheets)) = &self.db.workbook else {
            return;
        };
        let id = *id;
        if sheets.is_empty() {
            ui.label("В книге нет листов");
            return;
        }
        ui.separator();
        let old_sheet = self.db.sheet;
        egui::ComboBox::from_id_salt("лист Excel")
            .selected_text(&sheets[self.db.sheet].title)
            .show_ui(ui, |ui| {
                for (i, sheet) in sheets.iter().enumerate() {
                    ui.selectable_value(&mut self.db.sheet, i, &sheet.title);
                }
            });
        if old_sheet != self.db.sheet {
            self.db.sheet_page = 0;
            self.db.component_preview = None;
        }
        let sheet = &sheets[self.db.sheet];
        let count = sheet.cells.len();
        ui.horizontal_wrapped(|ui| {
            let width = sheet.cells.iter().map(Vec::len).max().unwrap_or_default();
            ui.label(format!("{count} строк × {width} столбцов"));
            let page = &mut self.db.sheet_page;
            if ui
                .add_enabled(*page > 0, egui::Button::new("Предыдущие 30 строк"))
                .clicked()
            {
                *page -= 1;
            }
            if ui
                .add_enabled(
                    (*page + 1) * 30 < count,
                    egui::Button::new("Следующие 30 строк"),
                )
                .clicked()
            {
                *page += 1;
            }
        });
        let start = self.db.sheet_page * 30;
        ScrollArea::horizontal()
            .id_salt("лист область")
            .show(ui, |ui| {
                egui::Grid::new("ячейки листа")
                    .striped(true)
                    .show(ui, |ui| {
                        for (i, row) in sheet.cells.iter().enumerate().skip(start).take(30) {
                            ui.strong((i + 1).to_string());
                            for v in row {
                                let value = cell_text(v);
                                ui.label(value.chars().take(80).collect::<String>())
                                    .on_hover_text(value);
                            }
                            ui.end_row();
                        }
                    });
            });
        if id == 0 {
            return;
        }
        let ctx = ui.ctx().clone();
        let save_original = ui
            .add_enabled(
                self.data_job.is_none(),
                egui::Button::new("Выгрузить оригинал…"),
            )
            .clicked();
        let mut preview = None;
        ui.group(|ui| {
            ui.strong("Пресет из диапазона");
            let old_component = self.db.component;
            tabs(ui, &mut self.db.component, &["Грансостав", "Мелющие тела"]);
            if old_component != self.db.component {
                self.db.layout = 0;
                self.db.component_preview = None;
            }
            let mut changed = ui
                .horizontal(|ui| {
                    ui.label("Диапазон Excel");
                    ui.text_edit_singleline(&mut self.db.range).changed()
                })
                .inner;
            let old_layout = self.db.layout;
            if self.db.component == 0 {
                tabs(
                    ui,
                    &mut self.db.layout,
                    &["Доли по порядку", "Частные остатки", "Полные остатки"],
                );
                changed |= ui
                    .checkbox(
                        &mut self.db.proportions,
                        "Доли записаны как числа от 0 до 1",
                    )
                    .changed();
            } else {
                tabs(
                    ui,
                    &mut self.db.layout,
                    &["Столбцы", "Строки", "Текстовые пары"],
                );
                changed |= ui
                    .checkbox(&mut self.db.kg, "Масса в килограммах")
                    .changed();
                self.db.chamber = self.db.chamber.max(1);
                ui.horizontal(|ui| {
                    ui.label("Камера");
                    for ch in 1..=self.cfg.mills[0].chambers.len() {
                        changed |= ui
                            .selectable_value(&mut self.db.chamber, ch, ch.to_string())
                            .changed();
                    }
                });
            }
            if changed || old_layout != self.db.layout {
                self.db.component_preview = None;
            }
            if ui.button("Прочитать диапазон").clicked() {
                let result = files::cell_range(&sheet.cells, &self.db.range).and_then(|block| {
                    if self.db.component == 0 {
                        let (fractions, passing) =
                            files::clinker_block(&block, self.db.layout, self.db.proportions)?;
                        Ok(json!({"fractions": fractions, "passing_063": passing}))
                    } else {
                        media_block(&block, self.db.chamber, self.db.layout, self.db.kg)
                    }
                });
                preview = Some(result);
            }
        });
        if let Some(preview) = preview {
            match preview {
                Ok(data) => self.db.component_preview = Some(data),
                Err(e) => self.error = Some(format!("{e:#}")),
            }
        }
        if save_original && let Some(path) = rfd::FileDialog::new().save_file() {
            let connection = self.db.connection.clone();
            self.start_data(&ctx, "Выгрузка оригинала", move |_| {
                database::original(&mut connection.open()?, id, &path)?;
                Ok(DataResult::Status(format!(
                    "Оригинал сохранён в {}",
                    path.display()
                )))
            });
        }
        if let Some(data) = self.db.component_preview.clone() {
            ui.label(RichText::new(data.to_string()).monospace().small());
            ui.horizontal_wrapped(|ui| {
                if ui.button("Установить в исходные данные").clicked() {
                    self.apply_db(if self.db.component == 0 {
                        database::Contents::Clinker(data.clone())
                    } else {
                        database::Contents::Media(data.clone())
                    });
                }
                let name = self.db.name.trim();
                if ui
                    .add_enabled(
                        !name.is_empty() && self.data_job.is_none(),
                        egui::Button::new("Сохранить компонент в базе"),
                    )
                    .clicked()
                {
                    let (name, conn, sheet, range) = (
                        name.to_owned(),
                        self.db.connection.clone(),
                        self.db.sheet as i32,
                        self.db.range.clone(),
                    );
                    let kind = if self.db.component == 0 {
                        "clinker"
                    } else {
                        "media"
                    };
                    self.start_data(&ctx, "Запись компонента", move |_| {
                        let mut db = conn.open()?;
                        database::save_component(&mut db, kind, &name, &data, id, sheet, &[range])?;
                        Ok(DataResult::Catalog(
                            database::catalog(&mut db)?,
                            format!("Компонент «{name}» сохранён"),
                        ))
                    });
                }
            });
        }
    }

    pub(super) fn tools_panel(&mut self, ui: &mut Ui) {
        let ctx = ui.ctx().clone();
        let ready = self.data_job.is_none();
        let mut changed = false;
        ui.heading("Измерения и оценка модели");
        ui.separator();
        crate::help::heading(ui, "Сравнение заводских диаграмм");
        ui.vertical(|ui| {
            if ui
                .add_enabled(
                    ready,
                    egui::Button::new("Открыть диаграммы XLS, XLSX или ZIP…"),
                )
                .clicked()
                && let Some(path) = rfd::FileDialog::new()
                    .add_filter("Диаграммы", &["xlsx", "xls", "zip"])
                    .pick_file()
            {
                self.start_data(&ctx, "Импорт диаграмм", move |_| {
                    Ok(DataResult::Diagrams(analysis::diagrams(&path)?))
                });
            }
            let Some(selected) = self.tools.diagrams.get(self.tools.diagram) else {
                return;
            };
            let mut index = self.tools.diagram;
            ui.add_enabled_ui(ready, |ui| {
                egui::ComboBox::from_id_salt("диаграммы")
                    .width(ui.available_width().min(630.) - 8.)
                    .truncate()
                    .selected_text(&selected.title)
                    .show_ui(ui, |ui| {
                        for (i, d) in self.tools.diagrams.iter().enumerate() {
                            ui.selectable_value(&mut index, i, &d.title);
                        }
                    })
            });
            if self.tools.diagram != index {
                self.tools.diagram = index;
                self.tools.fit = None;
            }
            let diagram = &self.tools.diagrams[self.tools.diagram];
            let line_height = ui.spacing().interact_size.y;
            if !diagram.warnings.is_empty() {
                ScrollArea::vertical()
                    .id_salt(("warnings", index))
                    .max_height(105.)
                    .show_rows(ui, line_height, diagram.warnings.len(), |ui, range| {
                        for warning in &diagram.warnings[range] {
                            ui.add_sized(
                                [ui.available_width(), line_height],
                                egui::Label::new(
                                    RichText::new(warning).color(egui::Color32::LIGHT_YELLOW),
                                )
                                .truncate(),
                            )
                            .on_hover_text(warning);
                        }
                    });
            }
            if let Some(current) = &self.overview {
                let count = diagram.samples.iter().map(|s| s.residues.len()).sum();
                let widths = [72., 72., 96., 88., 113., 101.];
                ScrollArea::horizontal()
                    .id_salt("comparison-columns")
                    .show(ui, |ui| {
                        ui.horizontal(|ui| {
                            for (title, width) in [
                                "Проба",
                                "Камера",
                                "Метраж, м",
                                "Сито, мм",
                                "Измерено, %",
                                "Модель, %",
                            ]
                            .into_iter()
                            .zip(widths)
                            {
                                ui.add_sized(
                                    [width, line_height],
                                    egui::Label::new(RichText::new(title).strong()),
                                );
                            }
                        });
                        ScrollArea::vertical()
                            .id_salt(("comparison", index))
                            .max_height(220.)
                            .show_rows(ui, line_height, count, |ui, range| {
                                for (n, ch, pos, s, measured, model) in
                                    analysis::compare_rows(&current.quality, diagram, range)
                                {
                                    ui.horizontal(|ui| {
                                        for (value, width) in [
                                            n.to_string(),
                                            ch.to_string(),
                                            format!("{pos:.3}"),
                                            s.to_string(),
                                            format!("{measured:.3}"),
                                            charts::num(model, 3),
                                        ]
                                        .into_iter()
                                        .zip(widths)
                                        {
                                            ui.add_sized(
                                                [width, line_height],
                                                egui::Label::new(value).truncate(),
                                            );
                                        }
                                    });
                                }
                            });
                    });
            }
            if ui
                .add_enabled(ready, egui::Button::new("Оценить коэффициенты измельчения"))
                .clicked()
            {
                let (cfg, diagram) = (self.cfg.clone(), diagram.clone());
                self.start_data(&ctx, "Калибровка", move |cancel| {
                    Ok(DataResult::Fit(analysis::fit(&cfg, &diagram, cancel)?))
                });
            }
            if let Some(fit) = &self.tools.fit {
                ui.label(format!(
                    "RMSE {:.3} → {:.3} п.п. · разрушение {:.3} 1/ч · истирание {:.3} 1/ч",
                    fit.before, fit.after, fit.selection, fit.fines
                ));
                if ui.button("Установить оценённые коэффициенты").clicked()
                {
                    self.cfg.selection_rate_h = fit.selection;
                    self.cfg.fines_attrition_rate_h = fit.fines;
                    changed = true;
                }
            }
        });
        ui.separator();
        crate::help::heading(ui, "Обратная оценка загрузки");
        ui.vertical(|ui| {
            ui.label("Введите данные хотя бы для двух сит. В каждой строке разделите размер сита (мм) и полный остаток (%) точкой с запятой.");
            if ui.add_enabled(ready, egui::TextEdit::multiline(&mut self.tools.measured).hint_text("0,08;15\n0,045;35").desired_rows(3).desired_width(380.)).changed() {
                    self.tools.variants.clear();
                }
            if ui.add_enabled(ready, egui::Button::new("Оценить варианты загрузки")).clicked() {
                let (cfg, text) = (self.cfg.clone(), self.tools.measured.clone());
                self.start_data(&ctx, "Обратная оценка", move |cancel| {
                    let mut measured = Vec::new();
                    for line in text.lines().filter(|s| !s.trim().is_empty()) {
                        let (s, r) = line.split_once(';').context("Укажите размер сита и полный остаток через «;»")?;
                        measured.push((s.trim().replace(',', ".").parse()?, r.trim().replace(',', ".").parse()?));
                    }
                    Ok(DataResult::Variants(analysis::inverse(&cfg, &measured, cancel)?))
                });
            }
            for (i, variant) in self.tools.variants.iter().enumerate() {
                ui.collapsing(format!("Вариант {} · RMSE {:.3} п.п.", i + 1, variant.rmse), |ui| {
                    for row in &variant.media { ui.label(format!("{} · {:.3} т", row.label(), row.initial_t)); }
                    if ui.button("Установить вариант").clicked() { self.cfg.media = variant.media.clone(); changed = true; }
                });
            }
        });
        ui.separator();
        crate::help::heading(ui, "Наблюдаемый расход мелющих тел");
        ui.vertical(|ui| {
            if ui
                .add_enabled(ready, egui::Button::new("Открыть производственный CSV…"))
                .clicked()
                && let Some(path) = rfd::FileDialog::new()
                    .add_filter("CSV", &["csv"])
                    .pick_file()
            {
                self.start_data(&ctx, "Чтение журнала CSV", move |_| {
                    let (rows, gmcr) = analysis::history_csv(&path)?;
                    Ok(DataResult::History(
                        rows,
                        gmcr,
                        path.file_name()
                            .unwrap_or_default()
                            .to_string_lossy()
                            .into_owned(),
                    ))
                });
            }
            if let Some(gmcr) = self.tools.gmcr {
                ui.label(format!(
                    "Расход {:.3} г/т · {} периодов",
                    gmcr,
                    self.tools.history.len()
                ));
                if ui
                    .add_enabled(gmcr >= 0., egui::Button::new("Установить расход"))
                    .clicked()
                {
                    self.cfg.wear_g_t = gmcr;
                    changed = true;
                }
                if ui
                    .add_enabled(ready, egui::Button::new("Сохранить журнал в PostgreSQL"))
                    .clicked()
                {
                    let (mill, source, records, conn) = (
                        self.cfg.mills[0].name.clone(),
                        self.tools.history_source.clone(),
                        self.tools.history.clone(),
                        self.db.connection.clone(),
                    );
                    self.start_data(&ctx, "Сохранение CSV", move |_| {
                        let mut db = conn.open()?;
                        database::init(&mut db)?;
                        database::save_history(&mut db, &mill, &source, &records)?;
                        Ok(DataResult::Status(
                            "Производственный журнал сохранён".into(),
                        ))
                    });
                }
            }
        });
        ui.separator();
        crate::help::heading(ui, "Лабораторный индекс Бонда");
        ui.vertical(|ui| {
            if let Some(test) = &mut self.cfg.bond_test {
                changed |= editor::number(
                    ui,
                    "Замыкающее сито, мкм",
                    &mut test.closing_sieve_um,
                    0.01..=100_000.,
                    0.5,
                );
                changed |= editor::number(
                    ui,
                    "Новый проход, г/оборот",
                    &mut test.gpr_g_rev,
                    0.001..=1000.,
                    0.01,
                );
                changed |= editor::number(ui, "F80, мкм", &mut test.f80_um, 0.01..=100_000., 0.5);
                changed |= editor::number(ui, "P80, мкм", &mut test.p80_um, 0.01..=100_000., 0.5);
                match test.index() {
                    Ok(wi) => {
                        ui.label(format!("Wi = {wi:.3} кВт·ч/т"));
                    }
                    Err(err) => {
                        ui.label(err.to_string());
                    }
                }
                if ui.button("Убрать протокол").clicked() {
                    self.cfg.bond_test = None;
                    changed = true;
                }
            } else {
                let mut set = self.cfg.work_index_kwh_t.is_some();
                changed |= crate::help::checkbox(ui, &mut set, "Ввести измеренный Wi", true);
                if set {
                    changed |= editor::number(
                        ui,
                        "Wi, кВт·ч/т",
                        self.cfg.work_index_kwh_t.get_or_insert(10.),
                        0.01..=1000.,
                        0.1,
                    );
                } else {
                    self.cfg.work_index_kwh_t = None;
                }
                if ui.button("Ввести лабораторный протокол").clicked() {
                    self.cfg.bond_test = Some(config::BondTest {
                        closing_sieve_um: 90.,
                        gpr_g_rev: 1.,
                        f80_um: 2500.,
                        p80_um: 80.,
                    });
                    changed = true;
                }
            }
        });
        if changed {
            self.invalidate();
        }
    }
}

fn cell_text(cell: &Value) -> String {
    if cell.is_null() {
        return String::new();
    }
    cell.as_str().map_or_else(
        || {
            if let Some(formula) = cell.get("value") {
                cell_text(formula)
            } else {
                cell.to_string()
            }
        },
        str::to_owned,
    )
}

fn media_block(block: &[&[Value]], chamber: usize, layout: usize, kg: bool) -> Result<Value> {
    let factor = if kg { 0.001 } else { 1. };
    let rows = match layout {
        0 => {
            ensure!(block[0].len() >= 2, "Нужны столбцы диаметров и масс");
            block
                .iter()
                .map(|row| {
                    Ok((
                        files::cell_number(&row[0])?,
                        files::cell_number(row.last().unwrap())?,
                    ))
                })
                .collect::<Result<Vec<_>>>()?
        }
        1 => {
            ensure!(block.len() == 2, "Нужны две строки: диаметры и массы");
            block[0]
                .iter()
                .zip(block[1])
                .map(|(d, m)| Ok((files::cell_number(d)?, files::cell_number(m)?)))
                .collect::<Result<Vec<_>>>()?
        }
        _ => {
            ensure!(
                block[0].len() == 1,
                "Нужен столбец с парами «диаметр – масса»"
            );
            block
                .iter()
                .map(|row| {
                    let value = row[0]
                        .as_str()
                        .context("В ячейке ожидается пара «диаметр – масса»")?;
                    let (d, m) = value
                        .split_once(['–', '—', '-'])
                        .context("Ожидается пара «диаметр – масса»")?;
                    ensure!(
                        !(m.trim().ends_with("кг") && !kg
                            || m.trim().trim_end_matches('.').ends_with(['т', 'н']) && kg),
                        "Единицы массы в диапазоне не совпадают с настройкой"
                    );
                    Ok((
                        files::cell_number(&json!(d))?,
                        files::cell_number(&json!(m))?,
                    ))
                })
                .collect::<Result<Vec<_>>>()?
        }
    };
    ensure!(
        rows.iter().all(
            |&(d, t)| (0.001..=100000.).contains(&d) && (0. ..=100000.).contains(&(t * factor))
        ) && rows.iter().map(|(_, m)| m * factor).sum::<f64>() > 0.,
        "Проверьте диаметры и массы загрузки"
    );
    Ok(
        json!({"loads": rows.into_iter().map(|(d, m)| json!({"chamber": chamber, "diameter_mm": d, "initial_t": m * factor})).collect::<Vec<_>>()}),
    )
}
