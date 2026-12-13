use crate::config::{
    self, BY_MASS, CLASSES, CementEvent, Chamber, Config, Direction, FeedEvent, Material, Media,
    MediaEvent, PROFILES, ParameterEvent, Shape,
};
use eframe::egui::{ComboBox, DragValue, Grid, ScrollArea, Slider, Ui};

fn decimal(text: &str) -> Option<f64> {
    text.trim()
        .replace(',', ".")
        .parse::<f64>()
        .ok()
        .filter(|v| v.is_finite())
}

pub fn number(
    ui: &mut Ui,
    label: &str,
    value: &mut f64,
    range: std::ops::RangeInclusive<f64>,
    speed: f64,
) -> bool {
    ui.horizontal_wrapped(|ui| {
        let hint = match label {
            "Диаметр барабана, м" => Some("Размер корпуса барабана. Для объёма и критической скорости используется внутренний диаметр камеры."),
            "Внутренний диаметр, м" => Some("Рабочий диаметр камеры по футеровке. Объём камеры: V = πD²L/4."),
            "Обороты, об/мин" => Some("Граничная скорость по модели 42,3/√D камеры. Доля от неё влияет на разрушение и износ."),
            "Опорный запас материала, т" => Some("Распределяется по зонам пропорционально их объёму. Скорость транспорта равна заданному потоку, делённому на опорный запас зоны."),
            "Возврат сепаратора, т/т" => Some("Поток через барабан равен свежей подаче, умноженной на (1 + возврат)."),
            "Удельный расход износа, г/т" => Some("Опорная потеря массы мелющих тел на тонну выпуска. Распределяется по партиям с учётом поверхности, режима и запаса материала."),
            "Диаметр выбраковки, мм" => Some("При достижении порога изношенная партия удаляется; остаточная масса учитывается отдельно от абразивной."),
            "Коэффициент Блейна" => Some("Множитель геометрической оценки удельной поверхности. Значение требует лабораторной калибровки."),
            "Минимальный выпуск, т/ч" => Some("Нижняя цель проверяется во всех контрольных точках, в том числе при смене марки."),
            "Переход между марками, ч" => Some("Доли марок меняются линейно по часам наработки. При нулевой длительности марка меняется сразу."),
            _ => None,
        };
        let name = if let Some(help) = hint {
            ui.menu_button(eframe::egui::RichText::new(label).color(eframe::egui::Color32::LIGHT_YELLOW), |ui| {
                ui.add(eframe::egui::Label::new(help).wrap().selectable(true));
            }).response
        } else { ui.label(label) };
        ui.add(
            DragValue::new(value)
                .speed(speed)
                .custom_parser(decimal)
                .range(range)
                .clamp_existing_to_range(false),
        )
        .labelled_by(name.id)
        .changed()
    })
    .inner
}
fn number_cell(
    ui: &mut Ui,
    value: &mut f64,
    range: std::ops::RangeInclusive<f64>,
    speed: f64,
) -> bool {
    ui.add(
        DragValue::new(value)
            .speed(speed)
            .custom_parser(decimal)
            .range(range)
            .clamp_existing_to_range(false),
    )
    .changed()
}
fn slider(
    ui: &mut Ui,
    label: &str,
    value: &mut f64,
    range: std::ops::RangeInclusive<f64>,
    speed: f64,
) -> bool {
    let a = number(ui, label, value, range.clone(), speed);
    let b = ui
        .add(
            Slider::new(value, range)
                .custom_parser(decimal)
                .show_value(false)
                .clamping(eframe::egui::SliderClamping::Edits),
        )
        .changed();
    a || b
}

pub fn profile(ui: &mut Ui, id: impl std::hash::Hash, name: &mut String) -> bool {
    ComboBox::from_id_salt(id)
        .selected_text(name.as_str())
        .show_ui(ui, |ui| {
            let mut changed = false;
            for p in PROFILES {
                changed |= ui.selectable_value(name, p.to_owned(), p).changed();
            }
            changed
        })
        .inner
        .unwrap_or(false)
}

fn media_cells(ui: &mut Ui, row: &mut Media, chambers: usize, editable_chamber: bool) -> bool {
    let mut changed = false;
    if editable_chamber {
        changed |= ComboBox::from_id_salt("камера")
            .selected_text(row.chamber.to_string())
            .show_ui(ui, |ui| {
                let mut selected = false;
                for ch in 1..=chambers {
                    selected |= ui
                        .selectable_value(&mut row.chamber, ch, ch.to_string())
                        .changed();
                }
                selected
            })
            .inner
            .unwrap_or(false);
    }
    changed |= ComboBox::from_id_salt("тип")
        .selected_text(row.shape.label())
        .show_ui(ui, |ui| {
            let mut selected = false;
            for shape in [Shape::Ball, Shape::Cylpebs] {
                selected |= ui
                    .selectable_value(&mut row.shape, shape, shape.label())
                    .changed();
            }
            selected
        })
        .inner
        .unwrap_or(false);
    changed |= ComboBox::from_id_salt("материал")
        .selected_text(row.material.label())
        .show_ui(ui, |ui| {
            let mut selected = false;
            for material in [Material::Steel, Material::Chrome, Material::CastIron] {
                selected |= ui
                    .selectable_value(&mut row.material, material, material.label())
                    .changed();
            }
            selected
        })
        .inner
        .unwrap_or(false);
    changed |= number_cell(ui, &mut row.diameter_mm, 0.001..=100_000., 0.5);
    changed |= number_cell(ui, &mut row.aspect, 0.001..=100_000., 0.01);
    changed
}

pub struct ChamberDraft {
    first_length: f64,
    mill_length: f64,
    second: Chamber,
    media: Vec<Media>,
    manual: Vec<config::Reload>,
    events: Vec<MediaEvent>,
}
pub fn inputs(ui: &mut Ui, cfg: &mut Config, inactive: &mut Option<ChamberDraft>) -> bool {
    let mut changed = false;
    ui.heading("Геометрия мельницы");
    let mill = &mut cfg.mills[0];
    changed |= ui
        .horizontal(|ui| {
            ui.label("Название");
            ui.text_edit_singleline(&mut mill.name).changed()
        })
        .inner;
    let initial_count = mill.chambers.len();
    let mut count = initial_count;
    ui.horizontal(|ui| {
        ui.label("Количество камер");
        ui.selectable_value(&mut count, 1, "Одна");
        ui.selectable_value(&mut count, 2, "Две");
    });
    if count != initial_count {
        if count == 1 {
            *inactive = Some(ChamberDraft {
                first_length: mill.chambers[0].length_m,
                mill_length: mill.length_m,
                second: mill.chambers.remove(1),
                media: cfg
                    .media
                    .iter()
                    .filter(|r| r.chamber == 2)
                    .cloned()
                    .collect(),
                manual: cfg
                    .manual_reloads
                    .iter()
                    .filter(|r| r.target.chamber == 2)
                    .cloned()
                    .collect(),
                events: cfg
                    .media_events
                    .iter()
                    .filter(|r| r.target.chamber == 2)
                    .cloned()
                    .collect(),
            });
            mill.chambers[0].length_m = mill.length_m;
            cfg.media.retain(|r| r.chamber == 1);
            cfg.manual_reloads.retain(|r| r.target.chamber == 1);
            cfg.media_events.retain(|r| r.target.chamber == 1);
        } else if let Some(mut draft) = inactive.take() {
            mill.length_m = draft.mill_length;
            mill.chambers[0].length_m = draft.first_length;
            draft.second.diameter_m = draft.second.diameter_m.map(|d| d.min(mill.diameter_m));
            mill.chambers.push(draft.second);
            cfg.media.extend(draft.media);
            cfg.manual_reloads.extend(draft.manual);
            cfg.media_events.extend(draft.events);
        } else {
            let length = (mill.length_m - mill.diaphragm_m.min(mill.length_m / 2.)) / 2.;
            mill.diaphragm_m = mill.length_m - 2. * length;
            mill.chambers[0].length_m = length;
            mill.chambers.push(Chamber {
                length_m: length,
                diameter_m: Some(mill.diameter_m),
            });
        }
        changed = true;
    }
    let old_d = mill.diameter_m;
    if slider(
        ui,
        "Диаметр барабана, м",
        &mut mill.diameter_m,
        1. ..=10.,
        0.02,
    ) {
        changed = true;
        for ch in &mut mill.chambers {
            if ch
                .diameter_m
                .is_some_and(|d| d == old_d || d > mill.diameter_m)
            {
                ch.diameter_m = Some(mill.diameter_m);
            }
        }
    }
    changed |= slider(ui, "Обороты, об/мин", &mut mill.rpm, 0.01..=40., 0.1);
    changed |= slider(
        ui,
        "Мощность привода, кВт",
        &mut mill.power_kw,
        0. ..=30000.,
        5.,
    );
    for (i, ch) in mill.chambers.iter_mut().enumerate() {
        ui.group(|ui| {
            ui.strong(format!("Камера {}", i + 1));
            changed |= number(ui, "Длина, м", &mut ch.length_m, 0.001..=50., 0.01);
            let mut diameter = ch.diameter_m.unwrap_or(mill.diameter_m);
            if number(
                ui,
                "Внутренний диаметр, м",
                &mut diameter,
                0.001..=mill.diameter_m,
                0.01,
            ) {
                ch.diameter_m = Some(diameter);
                changed = true;
            }
        });
    }
    if count == 2 {
        changed |= number(
            ui,
            "Толщина перегородки, м",
            &mut mill.diaphragm_m,
            0. ..=25.,
            0.01,
        );
    }
    let length: f64 = mill.chambers.iter().map(|ch| ch.length_m).sum::<f64>()
        + if count == 2 { mill.diaphragm_m } else { 0. };
    if (length - mill.length_m).abs() > 0.011 {
        ui.label(format!(
            "Длина барабана {:.3} м, сумма длин {:.3} м",
            mill.length_m, length
        ));
        if ui.button("Установить длину по камерам").clicked() {
            mill.length_m = length;
            changed = true;
        }
    }
    changed |= number(ui, "Длина барабана, м", &mut mill.length_m, 1. ..=50., 0.05);
    ui.separator();
    ui.heading("Подача и клинкер");
    ComboBox::from_id_salt("способ подачи")
        .selected_text(&cfg.throughput_mode)
        .show_ui(ui, |ui| {
            for mode in [config::MEASURED, config::BY_MASS] {
                changed |= ui
                    .selectable_value(&mut cfg.throughput_mode, mode.to_owned(), mode)
                    .changed();
            }
        });
    if cfg.throughput_mode == BY_MASS {
        changed |= number(
            ui,
            "Выпуск за период, т",
            &mut cfg.measured_total_t,
            0.001..=1e9,
            1.,
        );
        changed |= number(
            ui,
            "Длительность измерения, ч",
            &mut cfg.measured_hours,
            0.001..=1e6,
            0.1,
        );
    } else {
        changed |= slider(
            ui,
            "Заданная подача, т/ч",
            &mut cfg.fresh_feed_tph,
            0.01..=300.,
            0.25,
        );
    }
    changed |= number(
        ui,
        "Возврат сепаратора, т/т",
        &mut cfg.recycle_ratio,
        0. ..=20.,
        0.01,
    );
    changed |= number(
        ui,
        "Опорный запас материала, т",
        &mut cfg.material_hold_t,
        0.01..=10000.,
        0.1,
    );
    changed |= number(ui, "Влажность, %", &mut cfg.moisture_pct, 0. ..=50., 0.1);
    changed |= number(
        ui,
        "Температура, °C",
        &mut cfg.temperature_c,
        -50. ..=300.,
        0.5,
    );
    changed |= number(
        ui,
        "Размолоспособность",
        &mut cfg.grindability,
        0.01..=100.,
        0.01,
    );
    ui.collapsing("Грансостав питания", |ui| {
        ui.horizontal_wrapped(|ui| {
            for (name, value) in CLASSES.iter().zip(&mut cfg.feed_fraction) {
                ui.push_id(name, |ui| {
                    changed |= number(ui, &format!("{name} мм, %"), value, 0. ..=100., 0.1)
                });
            }
        });
        ui.label(format!(
            "Сумма долей {:.3}%",
            cfg.feed_fraction.iter().sum::<f64>()
        ));
    });
    ui.heading("Начальная загрузка");
    let mut delete = None;
    ScrollArea::horizontal().id_salt("партии").show(ui, |ui| {
        Grid::new("начальная загрузка")
            .striped(true)
            .show(ui, |ui| {
                for text in [
                    "Камера",
                    "Тип",
                    "Материал",
                    "Диаметр, мм",
                    "L/D",
                    "Масса, т",
                    "",
                ] {
                    ui.strong(text);
                }
                ui.end_row();
                for (i, row) in cfg.media.iter_mut().enumerate() {
                    ui.push_id(i, |ui| {
                        changed |= media_cells(ui, row, count, true);
                        changed |= number_cell(ui, &mut row.initial_t, 0. ..=100_000., 0.05);
                        if ui.button("Удалить").clicked() {
                            delete = Some(i);
                        }
                    });
                    ui.end_row();
                }
            });
    });
    if let Some(i) = delete {
        cfg.media.remove(i);
        changed = true;
    }
    if ui.button("Добавить фракцию").clicked() {
        cfg.media.push(Media::new(1, 50., 1., Shape::Ball));
        changed = true;
    }
    ui.collapsing("Коэффициенты модели", |ui| {
        for (label, v, lo, hi, speed) in [
            (
                "Удельный расход износа, г/т",
                &mut cfg.wear_g_t,
                0.,
                10000.,
                1.,
            ),
            (
                "Диаметр выбраковки, мм",
                &mut cfg.retention_mm,
                0.,
                100.,
                0.1,
            ),
            ("Абразивность", &mut cfg.abrasion_factor, 0.001, 100., 0.01),
            ("Степень диаметра в износе", &mut cfg.delta, -1., 3., 0.01),
            (
                "Доля контактного износа",
                &mut cfg.wear_contact_fraction,
                0.,
                1.,
                0.01,
            ),
            ("Предел запаса", &mut cfg.hold_limit_factor, 1., 20., 0.01),
            (
                "Интенсивность сегрегации",
                &mut cfg.segregation_strength,
                0.,
                1.,
                0.01,
            ),
            (
                "Ширина сегрегации",
                &mut cfg.segregation_width,
                0.03,
                1.,
                0.01,
            ),
            (
                "Релаксация сегрегации, ч",
                &mut cfg.segregation_tau_h,
                0.01,
                10000.,
                0.05,
            ),
            (
                "Скорость разрушения, 1/ч",
                &mut cfg.selection_rate_h,
                0.,
                6000.,
                0.1,
            ),
            (
                "Скорость истирания, 1/ч",
                &mut cfg.fines_attrition_rate_h,
                0.,
                6000.,
                0.1,
            ),
            (
                "Предел чистого сита, т/ч",
                &mut cfg.screen_capacity_tph,
                0.001,
                1e6,
                0.1,
            ),
            (
                "Коэффициент засорения",
                &mut cfg.screen_clog_ratio,
                0.,
                100.,
                0.01,
            ),
            (
                "Скорость очистки, 1/ч",
                &mut cfg.screen_clear_h,
                0.001,
                100.,
                0.01,
            ),
            (
                "Коэффициент Блейна",
                &mut cfg.blaine_calibration,
                0.01,
                10.,
                0.01,
            ),
        ] {
            changed |= number(ui, label, v, lo..=hi, speed);
        }
    });
    changed
}

pub fn period(ui: &mut Ui, cfg: &mut Config, continuing: &mut bool, available: bool) -> bool {
    let mut changed = false;
    ui.heading("Вводные данные");
    ui.horizontal(|ui| {
        ui.label("Дни работы");
        changed |= ui
            .add(DragValue::new(&mut cfg.simulation_days).range(1..=365))
            .changed();
    });
    changed |= number(
        ui,
        "Работа в день, ч",
        &mut cfg.simulation_hours_per_day,
        0.5..=24.,
        0.1,
    );
    ui.label(format!("Горизонт {:.2} ч", cfg.end()));
    changed |= number(ui, "Шаг по времени, ч", &mut cfg.step_h, 0.01..=1000., 0.05);
    ui.horizontal_wrapped(|ui| {
        ui.label("Технологическая карта");
        changed |= profile(ui, "профиль", &mut cfg.cement_profile);
    });
    changed |= number(
        ui,
        "Переход между марками, ч",
        &mut cfg.cement_transition_h,
        0. ..=100000.,
        0.1,
    );
    let mut target = cfg.target_product_tph.unwrap_or_else(|| cfg.requested());
    let mut custom = cfg.target_product_tph.is_some();
    changed |= ui
        .checkbox(&mut custom, "Задать минимальный выпуск")
        .changed();
    if custom {
        changed |= number(
            ui,
            "Минимальный выпуск, т/ч",
            &mut target,
            0. ..=20000.,
            0.1,
        );
    }
    cfg.target_product_tph = custom.then_some(target);
    changed |= ui
        .add_enabled(
            available,
            eframe::egui::Checkbox::new(continuing, "Продолжить последнюю серию"),
        )
        .changed();
    changed
}

pub fn plan(ui: &mut Ui, cfg: &mut Config) -> bool {
    let mut changed = false;
    let end = cfg.end();
    let chambers = cfg.mills[0].chambers.len();
    ui.heading("План изменений");
    if !cfg.manual_reloads.is_empty() {
        ui.collapsing("Догрузки из пресета", |ui| {
            let mut remove = None;
            for (i, r) in cfg.manual_reloads.iter_mut().enumerate() {
                ui.push_id(("догрузка", i), |ui| {
                    ui.horizontal_wrapped(|ui| {
                        changed |= number_cell(ui, &mut r.hour, 0. ..=end, 0.1);
                        ui.label(format!("ч · {} · {} т", r.target.label(), r.tons));
                        if ui.button("Удалить").clicked() {
                            remove = Some(i);
                        }
                    })
                });
            }
            if let Some(i) = remove {
                cfg.manual_reloads.remove(i);
                changed = true;
            }
        });
    }
    ui.group(|ui| {
        ui.strong("Подача");
        let mut remove = None;
        for (i, event) in cfg.throughput_schedule.iter_mut().enumerate() {
            ui.push_id(("подача", i), |ui| {
                ui.horizontal_wrapped(|ui| {
                    changed |= number_cell(ui, &mut event.hour, 0. ..=end, 0.1);
                    ui.label("ч");
                    changed |= number_cell(ui, &mut event.tph, 0.01..=20000., 0.2);
                    ui.label("т/ч");
                    if ui.button("Удалить").clicked() {
                        remove = Some(i);
                    }
                })
            });
        }
        if let Some(i) = remove {
            cfg.throughput_schedule.remove(i);
            changed = true;
        }
        if ui.button("Добавить изменение подачи").clicked() {
            cfg.throughput_schedule.push(FeedEvent {
                hour: 0.,
                tph: cfg.requested(),
            });
            changed = true;
        }
    });
    ui.group(|ui| {
        ui.strong("Марка цемента");
        let mut remove = None;
        for (i, event) in cfg.cement_events.iter_mut().enumerate() {
            ui.push_id(("марка", i), |ui| {
                ui.horizontal_wrapped(|ui| {
                    changed |= number_cell(ui, &mut event.hour, 0. ..=end, 0.1);
                    ui.label("ч");
                    changed |= profile(ui, "марка", &mut event.profile);
                    if ui.button("Удалить").clicked() {
                        remove = Some(i);
                    }
                })
            });
        }
        if let Some(i) = remove {
            cfg.cement_events.remove(i);
            changed = true;
        }
        if ui.button("Добавить смену марки").clicked() {
            cfg.cement_events.push(CementEvent {
                hour: 0.,
                profile: cfg.profile().into(),
            });
            changed = true;
        }
    });
    ui.group(|ui| {
        ui.strong("Уставки режима");
        let mut remove = None;
        for (i, event) in cfg.parameter_events.iter_mut().enumerate() {
            ui.push_id(("уставка", i), |ui| {
                ui.horizontal_wrapped(|ui| {
                    changed |= number_cell(ui, &mut event.hour, 0. ..=end, 0.1);
                    ui.label("ч");
                    let rule = config::PARAMETERS
                        .iter()
                        .find(|p| p.0 == event.parameter)
                        .unwrap_or(&config::PARAMETERS[0]);
                    ComboBox::from_id_salt("параметр")
                        .selected_text(rule.1)
                        .show_ui(ui, |ui| {
                            for (key, label, _, _) in config::PARAMETERS {
                                changed |= ui
                                    .selectable_value(&mut event.parameter, key.to_owned(), label)
                                    .changed();
                            }
                        });
                    changed |= number_cell(ui, &mut event.value, rule.2..=rule.3, 0.1);
                    if ui.button("Удалить").clicked() {
                        remove = Some(i);
                    }
                })
            });
        }
        if let Some(i) = remove {
            cfg.parameter_events.remove(i);
            changed = true;
        }
        if ui.button("Добавить изменение уставки").clicked() {
            cfg.parameter_events.push(ParameterEvent {
                hour: 0.,
                parameter: "rpm".into(),
                value: cfg.mills[0].rpm,
            });
            changed = true;
        }
    });
    ui.group(|ui| {
        ui.strong("Догрузка и выгрузка");
        let mut remove = None;
        for (i, event) in cfg.media_events.iter_mut().enumerate() {
            ui.push_id(("операция", i), |ui| {
                ui.group(|ui| {
                    ui.horizontal_wrapped(|ui| {
                        changed |= number_cell(ui, &mut event.hour, 0. ..=end, 0.1);
                        ui.label("ч");
                        changed |= ui
                            .selectable_value(&mut event.direction, Direction::Add, "Догрузка")
                            .changed();
                        changed |= ui
                            .selectable_value(&mut event.direction, Direction::Remove, "Выгрузка")
                            .changed();
                        if ui.button("Удалить").clicked() {
                            remove = Some(i);
                        }
                    });
                    ui.horizontal_wrapped(|ui| {
                        changed |= media_cells(ui, &mut event.target, chambers, true);
                        ui.label("мм и L/D");
                        let mut by_pieces = event.pieces.is_some();
                        changed |= ui.checkbox(&mut by_pieces, "В штуках").changed();
                        if by_pieces {
                            let n = event.pieces.get_or_insert(1);
                            changed |= ui
                                .add(DragValue::new(n).range(1..=1_000_000_000_u64))
                                .changed();
                            ui.label("шт.");
                        } else {
                            event.pieces = None;
                            changed |= number_cell(ui, &mut event.tons, 0.001..=100000., 0.02);
                            ui.label("т");
                        }
                    });
                })
            });
        }
        if let Some(i) = remove {
            cfg.media_events.remove(i);
            changed = true;
        }
        if ui.button("Добавить операцию с телами").clicked() {
            let target = cfg
                .media
                .first()
                .cloned()
                .unwrap_or(Media::new(1, 50., 0., Shape::Ball));
            cfg.media_events.push(MediaEvent {
                hour: 0.,
                direction: Direction::Add,
                target,
                tons: 1.,
                pieces: None,
            });
            changed = true;
        }
    });
    changed
}
