use crate::config::Config;
use crate::model::{self, EDGES, N, Point};
use crate::timeline::{Row, Segment, TARGET_LABELS};
use eframe::egui::{self, Color32, RichText, Ui};
use egui_plot::{Bar, BarChart, Legend, Line, Plot, PlotPoints, Points};

pub const ACCENT: Color32 = Color32::from_rgb(99, 214, 201);
const COLORS: [Color32; 6] = [
    ACCENT,
    Color32::from_rgb(246, 184, 112),
    Color32::from_rgb(145, 167, 245),
    Color32::from_rgb(220, 152, 218),
    Color32::from_rgb(150, 214, 119),
    Color32::from_rgb(248, 125, 122),
];

pub fn num(value: Option<f64>, decimals: usize) -> String {
    value.map_or_else(|| "—".into(), |v| format!("{v:.decimals$}"))
}

pub fn kpis(ui: &mut Ui, row: &Row, sieves: &[f64]) {
    let q = &row.quality;
    ui.heading("На данный момент");
    ui.horizontal_wrapped(|ui| {
        ui.label(RichText::new(&row.cement.profile).color(ACCENT));
        if row.cement.remaining_h > 0. {
            ui.label(format!("Переход ещё {:.2} ч", row.cement.remaining_h));
        }
    });
    let items = [
        (
            "Выпуск, т/ч",
            Some(q.product_tph),
            "Фактический поток продукта, оценка с учётом возврата.",
        ),
        ("R0,08, %", q.r008, "Полный остаток на сите 0,08 мм."),
        ("R0,045, %", q.r0045, "Полный остаток на сите 0,045 мм."),
        (
            "Блейн расч., см²/г",
            q.blaine,
            "Оценка по геометрической поверхности частиц.",
        ),
        (
            "Запас материала, т",
            Some(q.material_t),
            "Суммарный запас материала во всех зонах.",
        ),
        (
            "Засорение, %",
            q.clog.map(|v| v * 100.),
            "Расчётное засорение межкамерного сита.",
        ),
        (
            "F80, мкм",
            Some(q.f80_um),
            "Размер для 80% прохода питания.",
        ),
        ("P80, мкм", q.p80_um, "Размер для 80% прохода продукта."),
        (
            "Wi лаб., кВт·ч/т",
            q.lab_wi,
            "Индекс Бонда по протоколу или введённому измерению.",
        ),
        (
            "Wi экспл., кВт·ч/т",
            q.operating_wi,
            "Оценка индекса по мощности и потоку модели.",
        ),
        (
            "Нарастающий износ, т",
            Some(row.wear_t),
            "Абразивная потеря массы с начала серии.",
        ),
    ];
    let available = ui.available_width();
    let columns = ((available + 9.) / 167.).floor().max(1.) as usize;
    let card_width = (available - 9. * (columns - 1) as f32) / columns as f32;
    for cards in items.chunks(columns) {
        ui.horizontal(|ui| {
            for &(name, value, help) in cards {
                ui.allocate_ui_with_layout(
                    egui::vec2(card_width, 62.),
                    egui::Layout::top_down(egui::Align::Min),
                    |ui| {
                        egui::Frame::group(ui.style())
                            .inner_margin(8)
                            .show(ui, |ui| {
                                ui.set_width((card_width - 18.).max(60.));
                                ui.label(RichText::new(name).color(COLORS[1]))
                                    .on_hover_text(help);
                                ui.label(RichText::new(num(value, 2)).size(20.).strong());
                            });
                    },
                );
            }
        });
    }
    ui.add_space(8.);
    ui.label(format!("Уставка {:.2} т/ч   •   Предел загрузки {:.2} т/ч   •   Фактический вход барабана {:.2} т/ч", q.requested_tph, q.charge_tph, q.actual_feed_tph));
    for chamber in &q.chambers {
        ui.label(format!(
            "Камера {}   •   {:.3} т   •   заполнение {:.2}%   •   Øср {} мм   •   {} шт.",
            chamber.chamber,
            chamber.mass_t,
            100. * chamber.fill,
            num(chamber.diameter_mm, 2),
            chamber.pieces
        ));
    }
    let violated: Vec<_> = row
        .violations
        .iter()
        .zip(TARGET_LABELS)
        .filter(|(v, _)| **v)
        .map(|(_, label)| label)
        .collect();
    if !violated.is_empty() {
        ui.colored_label(
            COLORS[1],
            format!(
                "Отклонения от технологической карты · {}",
                violated.join(", ")
            ),
        );
    }
    let targets = crate::timeline::bounds(&row.cement.profile);
    if row.cement.remaining_h == 0. {
        let formatted = targets
            .iter()
            .zip(TARGET_LABELS)
            .filter_map(|(&(min, max), title)| match (min, max) {
                (Some(l), Some(h)) => Some(format!("{title} {l}–{h}")),
                (None, Some(h)) => Some(format!("{title} ≤ {h}")),
                (Some(l), None) => Some(format!("{title} ≥ {l}")),
                _ => None,
            })
            .collect::<Vec<_>>();
        if !formatted.is_empty() {
            ui.label(format!(
                "Технологическая карта · {}",
                formatted.join("   •   ")
            ));
        }
    }
    let media_q = row.diameter_mass.iter().map(|(ch, d, t)| (*ch, *d, *t));
    ui.collapsing("Мелющие тела по камерам", |ui| {
        for ch in &q.chambers {
            let bars = media_q
                .clone()
                .filter(|(c, _, _)| *c == ch.chamber)
                .map(|(_, d, t)| Bar::new(d, t).width(0.7))
                .collect::<Vec<_>>();
            Plot::new(("тела обзор", ch.chamber))
                .height(180.)
                .x_axis_label("Текущий диаметр, мм")
                .y_axis_label("Масса, т")
                .show(ui, |p| {
                    p.bar_chart(
                        BarChart::new(format!("Камера {}", ch.chamber), bars)
                            .color(COLORS[ch.chamber - 1]),
                    )
                });
        }
    });
    if !q.points.is_empty() {
        spatial(ui, "обзор", &q.points, sieves, 0);
    }
}

fn line_group(
    ui: &mut Ui,
    id: impl std::hash::Hash,
    height: f32,
    end: f64,
    units: &str,
    data: Vec<(&str, Vec<[f64; 2]>)>,
) {
    Plot::new(id)
        .height(height)
        .legend(Legend::default())
        .x_axis_label("Наработка, ч")
        .y_axis_label(units)
        .include_x(0.)
        .include_x(end)
        .allow_scroll(false)
        .show(ui, |p| {
            for (i, (name, points)) in data.into_iter().enumerate() {
                for (j, part) in points.split(|r| !r[1].is_finite()).enumerate() {
                    let color = COLORS[i % COLORS.len()];
                    if part.len() == 1 {
                        p.points(
                            Points::new(name, PlotPoints::new(part.to_vec()))
                                .id(egui::Id::new((name, j)))
                                .color(color)
                                .radius(3_f32),
                        );
                    } else if !part.is_empty() {
                        p.line(
                            Line::new(name, PlotPoints::new(part.to_vec()))
                                .id(egui::Id::new((name, j)))
                                .color(color)
                                .width(1.8_f32),
                        );
                    }
                }
            }
        });
}

fn rows(segments: &[Segment]) -> impl Iterator<Item = (f64, &Row, f64, f64)> {
    let mut offset = 0.;
    let start_product = segments
        .first()
        .and_then(|s| s.rows.first())
        .map_or(0., |r| r.produced_t);
    let start_wear = segments
        .first()
        .and_then(|s| s.rows.first())
        .map_or(0., |r| r.wear_t);
    segments.iter().flat_map(move |s| {
        let base = offset;
        offset += s.hours();
        s.rows.iter().map(move |r| {
            (
                r.hour + base,
                r,
                r.produced_t - start_product,
                r.wear_t - start_wear,
            )
        })
    })
}

pub fn history(ui: &mut Ui, id: &str, segments: &[Segment], chart: usize, revision: u64) {
    let horizon = segments.iter().map(Segment::hours).sum();
    let series = |f: fn(&Row) -> Option<f64>| {
        rows(segments)
            .map(|(h, r, _, _)| [h, f(r).unwrap_or(f64::NAN)])
            .collect()
    };
    match chart {
        0 => {
            if rows(segments).all(|(_, row, _, _)| row.quality.r008.is_none()) {
                ui.label("Показатели качества недоступны на этом интервале.");
                return;
            }
            line_group(
                ui,
                (id, "quality"),
                250.,
                horizon,
                "Полный остаток, %",
                vec![
                    ("R0,08", series(|r| r.quality.r008)),
                    ("R0,045", series(|r| r.quality.r0045)),
                ],
            );
            line_group(
                ui,
                (id, "blaine"),
                210.,
                horizon,
                "Блейн расч., см²/г",
                vec![("Блейн", series(|r| r.quality.blaine))],
            );
        }
        1 => {
            line_group(
                ui,
                (id, chart),
                280.,
                horizon,
                "Расход, т/ч",
                vec![
                    ("Заданная подача", series(|r| Some(r.quality.requested_tph))),
                    ("Предел загрузки", series(|r| Some(r.quality.charge_tph))),
                    ("Выпуск", series(|r| Some(r.quality.product_tph))),
                    ("Вход барабана", series(|r| Some(r.quality.actual_feed_tph))),
                    ("Межкамерный проход", series(|r| r.quality.screen_tph)),
                ],
            );
            line_group(
                ui,
                (id, "production"),
                210.,
                horizon,
                "Выпуск за период, т",
                vec![(
                    "Выпуск",
                    rows(segments).map(|(h, _, p, _)| [h, p]).collect(),
                )],
            );
        }
        2 => {
            line_group(
                ui,
                (id, chart),
                250.,
                horizon,
                "Масса, т",
                vec![
                    (
                        "Камера I",
                        series(|r| r.quality.chambers.first().map(|c| c.mass_t)),
                    ),
                    (
                        "Камера II",
                        series(|r| r.quality.chambers.get(1).map(|c| c.mass_t)),
                    ),
                ],
            );
            line_group(
                ui,
                (id, "wear"),
                210.,
                horizon,
                "Износ за период, т",
                vec![("Износ", rows(segments).map(|(h, _, _, w)| [h, w]).collect())],
            );
            line_group(
                ui,
                (id, "size"),
                210.,
                horizon,
                "Средний диаметр, мм",
                vec![
                    (
                        "Камера I",
                        series(|r| r.quality.chambers.first().and_then(|c| c.diameter_mm)),
                    ),
                    (
                        "Камера II",
                        series(|r| r.quality.chambers.get(1).and_then(|c| c.diameter_mm)),
                    ),
                ],
            );
        }
        3 => {
            line_group(
                ui,
                (id, chart),
                250.,
                horizon,
                "Запас, т",
                vec![
                    ("Общий", series(|r| Some(r.quality.material_t))),
                    (
                        "Камера I",
                        series(|r| r.quality.chambers.first().map(|c| c.stock_t)),
                    ),
                    (
                        "Камера II",
                        series(|r| r.quality.chambers.get(1).map(|c| c.stock_t)),
                    ),
                ],
            );
            line_group(
                ui,
                (id, "screen"),
                210.,
                horizon,
                "Засорение, %",
                vec![("Сито", series(|r| r.quality.clog.map(|v| v * 100.)))],
            );
        }
        4 => {
            let names: std::collections::BTreeSet<_> = rows(segments)
                .flat_map(|(_, r, _, _)| r.cement.shares.keys())
                .collect();
            let plots = names
                .into_iter()
                .map(|name| {
                    (
                        name.as_str(),
                        rows(segments)
                            .map(|(h, r, _, _)| {
                                [h, 100. * r.cement.shares.get(name).copied().unwrap_or(0.)]
                            })
                            .collect(),
                    )
                })
                .collect();
            line_group(ui, (id, chart), 300., horizon, "Доля марки, %", plots);
        }
        _ => diameter_heat(ui, id, segments, revision),
    }
}

pub fn table(ui: &mut Ui, id: &str, segments: &[Segment]) {
    let rows: Vec<_> = rows(segments).collect();
    let table_height = ui.available_height().max(120.);
    let headers = [
        "Наработка, ч",
        "Выпуск, т/ч",
        "R0,08, %",
        "R0,045, %",
        "Блейн, см²/г",
        "Запас, т",
        "Засорение, %",
        "Выпуск за период, т",
        "Износ за период, т",
        "Карта",
    ];
    let sizes = [97., 80., 76., 77., 110., 78., 90., 135., 124., 185.];
    let row_height = 22.;
    egui::ScrollArea::horizontal()
        .id_salt((id, "table"))
        .show(ui, |ui| {
            ui.set_min_width(
                sizes.iter().sum::<f32>() + (sizes.len() - 1) as f32 * ui.spacing().item_spacing.x,
            );
            ui.horizontal(|ui| {
                for (name, width) in headers.into_iter().zip(sizes) {
                    ui.add_sized(
                        [width, row_height],
                        egui::Label::new(RichText::new(name).strong()).truncate(),
                    );
                }
            });
            egui::ScrollArea::vertical()
                .id_salt((id, "virtual-rows"))
                .max_height((table_height - 40.).max(60.))
                .show_rows(ui, row_height, rows.len(), |ui, range| {
                    for i in range {
                        let (h, r, p, w) = rows[i];
                        let content = |ui: &mut Ui| {
                            ui.horizontal(|ui| {
                                let numbers = [
                                    (Some(h), 2),
                                    (Some(r.quality.product_tph), 2),
                                    (r.quality.r008, 2),
                                    (r.quality.r0045, 2),
                                    (r.quality.blaine, 0),
                                    (Some(r.quality.material_t), 2),
                                    (r.quality.clog.map(|z| 100. * z), 2),
                                    (Some(p), 2),
                                    (Some(w), 4),
                                ];
                                for (width, (value, places)) in sizes.into_iter().zip(numbers) {
                                    ui.add_sized(
                                        [width, row_height],
                                        egui::Label::new(num(value, places)).truncate(),
                                    );
                                }
                                ui.add_sized(
                                    [sizes[9], row_height],
                                    egui::Label::new(&r.cement.profile).truncate(),
                                );
                            })
                        };
                        if i % 2 == 0 {
                            egui::Frame::new()
                                .fill(ui.visuals().faint_bg_color)
                                .show(ui, content);
                        } else {
                            content(ui);
                        }
                    }
                });
        });
}

pub fn changes(ui: &mut Ui, id: &str, segments: &[Segment]) {
    let mut offset = 0.;
    ui.push_id(id, |ui| {
        for s in segments {
            for e in &s.changes {
                ui.label(format!(
                    "{:.3} ч  ·  {}  ·  {}",
                    offset + e.hour,
                    e.operation,
                    e.detail
                ));
            }
            offset += s.hours();
        }
    });
}

fn heat(volume: f64, max: f64) -> Color32 {
    let scale = (volume / max.max(1e-12)).clamp(0., 1.).sqrt();
    Color32::from_rgb(
        (20. + 186. * scale) as u8,
        (35. + 178. * scale) as u8,
        (62. + 41. * scale) as u8,
    )
}

#[derive(Clone)]
struct DiameterHeat {
    revision: u64,
    width: usize,
    maps: Vec<(usize, egui::TextureHandle, String)>,
}
fn diameter_heat(ui: &mut Ui, id: &str, segments: &[Segment], revision: u64) {
    let cache_id = ui.make_persistent_id((id, "heatmap_cache"));
    let width = (ui.available_width() as usize).clamp(128, 820);
    let cached = ui.data_mut(|d| d.get_temp::<DiameterHeat>(cache_id));
    let heatmap = cached
        .filter(|h| h.revision == revision && h.width == width)
        .unwrap_or_else(|| {
            let data: Vec<_> = rows(segments).collect();
            let chambers = data
                .iter()
                .map(|(_, r, _, _)| r.quality.chambers.len())
                .max()
                .unwrap_or(0);
            let end = data.last().map_or(0., |r| r.0).max(0.5);
            let mut maps = Vec::new();
            for ch in 1..=chambers {
                let (lo, hi) = data
                    .iter()
                    .flat_map(|(_, r, _, _)| &r.diameter_mass)
                    .filter(|m| m.0 == ch)
                    .fold((f64::INFINITY, f64::NEG_INFINITY), |(lo, hi), m| {
                        (lo.min(m.1), hi.max(m.1))
                    });
                if !lo.is_finite() {
                    continue;
                }
                let lo = (lo * 4.).floor() / 4.;
                let hi = ((hi * 4.).ceil() / 4.).max(lo + 0.25);
                let bins = (((hi - lo) / 0.25).ceil() as usize).clamp(1, 480) + 1;
                let dbin = (hi - lo) / (bins - 1) as f64;
                let mut image = vec![0.0_f64; width * bins];
                for (i, (hour, r, _, _)) in data.iter().enumerate() {
                    let previous = i.checked_sub(1).map_or(0., |j| (hour + data[j].0) / 2.);
                    let next = data.get(i + 1).map_or(end, |r| (hour + r.0) / 2.);
                    let x = |t: f64| (t / end * width as f64).round() as usize;
                    let start = x(previous).min(width - 1);
                    let stop = x(next).min(width).max(start + 1);
                    let mut current = vec![0.0_f64; bins];
                    for &(_, d, t) in r.diameter_mass.iter().filter(|p| p.0 == ch) {
                        let bin = ((d - lo) / dbin).clamp(0., (bins - 1) as f64);
                        let j = bin.floor() as usize;
                        current[j] += t * (1. - bin.fract());
                        if j + 1 < bins {
                            current[j + 1] += t * bin.fract();
                        }
                    }
                    for (j, t) in current.into_iter().enumerate().filter(|(_, t)| *t > 0.) {
                        let index = (bins - 1 - j) * width;
                        for pixel in &mut image[index + start..index + stop] {
                            *pixel = pixel.max(t);
                        }
                    }
                }
                let max = image.iter().copied().fold(0., f64::max);
                let pixels = image.into_iter().map(|v| heat(v, max)).collect();
                let texture = ui.ctx().load_texture(
                    format!("{id} · K{ch}"),
                    egui::ColorImage::new([width, bins], pixels),
                    egui::TextureOptions::NEAREST,
                );
                maps.push((
                    ch,
                    texture,
                    format!(
                        "Ø {lo:.2}–{hi:.2} мм  ·  масса до {max:.2} т на интервал  ·  0–{end:.2} ч"
                    ),
                ));
            }
            let result = DiameterHeat {
                revision,
                width,
                maps,
            };
            ui.data_mut(|d| d.insert_temp(cache_id, result.clone()));
            result
        });
    for (ch, texture, label) in heatmap.maps {
        ui.label(format!("Камера {ch}  ·  {label}"));
        ui.add(
            egui::Image::new(&texture)
                .fit_to_exact_size(egui::vec2(ui.available_width(), 170.))
                .maintain_aspect_ratio(false),
        );
    }
}

pub fn spatial(ui: &mut Ui, id: &str, points: &[Point], sieves: &[f64], mode: usize) {
    if points.is_empty() {
        ui.label("Пространственный срез недоступен");
        return;
    }
    match mode {
        1 => {
            ui.heading("Грансостав по метражам");
            let (response, p) =
                ui.allocate_painter(egui::vec2(ui.available_width(), 162.), egui::Sense::hover());
            let rect = response.rect;
            let w = rect.width() / points.len() as f32;
            let h = rect.height() / N as f32;
            for (j, a) in points
                .iter()
                .enumerate()
                .filter_map(|(j, row)| row.fractions.map(|a| (j, a)))
            {
                for (i, value) in a.into_iter().enumerate() {
                    let cell = egui::Rect::from_min_size(
                        egui::pos2(rect.left() + j as f32 * w, rect.top() + i as f32 * h),
                        egui::vec2(w, h),
                    );
                    p.rect_filled(cell, 0., heat(value, 1.));
                }
            }
            ui.label(
                "Фракции сверху вниз от 40–80 до 0,001–0,005 мм. Колонки идут от входа к выходу.",
            );
        }
        2 => {
            egui::ScrollArea::horizontal()
                .id_salt((id, "psd"))
                .show(ui, |ui| {
                    egui::Grid::new((id, "grid")).striped(true).show(ui, |ui| {
                        ui.strong("Камера");
                        ui.strong("Метраж, м");
                        for w in EDGES.windows(2) {
                            ui.strong(format!("{}–{} мм, %", w[1], w[0]));
                        }
                        ui.end_row();
                        for p in points {
                            ui.label(p.chamber.to_string());
                            ui.label(format!("{:.3}", p.position_m));
                            for i in 0..N {
                                ui.label(num(p.fractions.map(|a| a[i] * 100.), 2));
                            }
                            ui.end_row();
                        }
                    });
                });
        }
        _ => {
            ui.heading("Контроль помола по метражам");
            Plot::new((id, "residues"))
                .height(255.)
                .legend(Legend::default())
                .x_axis_label("Расстояние от входа, м")
                .y_axis_label("Полный остаток, %")
                .show(ui, |plot| {
                    for (i, &sieve) in sieves.iter().enumerate() {
                        for chamber in 1..=2 {
                            let samples: Vec<_> = points
                                .iter()
                                .filter(|p| p.chamber == chamber)
                                .filter_map(|p| {
                                    p.fractions
                                        .map(|a| [p.position_m, model::residue(&a, sieve)])
                                })
                                .collect();
                            if !samples.is_empty() {
                                plot.line(
                                    Line::new(format!("R{sieve}, К{chamber}"), samples)
                                        .color(COLORS[i % COLORS.len()]),
                                );
                            }
                        }
                    }
                });
        }
    }
}

pub fn schematic(
    ui: &mut Ui,
    cfg: &Config,
    quality: &crate::model::Quality,
    time: f64,
    chamber: usize,
) {
    let mill = &cfg.mills[0];
    let inlet = ui.available_width();
    let (a, painter) = ui.allocate_painter(egui::vec2(inlet, 210.), egui::Sense::hover());
    let r = a.rect.shrink(8.);
    let height = (r.width() / mill.length_m as f32 * mill.diameter_m as f32).min(r.height() * 0.85);
    let width = height / mill.diameter_m as f32 * mill.length_m as f32;
    let drum = egui::Rect::from_center_size(r.center(), egui::vec2(width, height));
    painter.rect_stroke(
        drum,
        2.,
        egui::Stroke::new(1.5_f32, COLORS[2]),
        egui::StrokeKind::Inside,
    );
    for point in quality.points.iter().filter(|p| p.fill.is_some()) {
        let x = drum.left() + drum.width() * (point.position_m / mill.length_m) as f32;
        let fill = point.fill.unwrap_or_default().clamp(0., 1.) as f32;
        let bin = egui::Rect::from_min_max(
            egui::pos2(
                (x - drum.width() * 0.24 / mill.length_m as f32).max(drum.left()),
                drum.bottom() - fill * drum.height(),
            ),
            egui::pos2(x.min(drum.right()), drum.bottom()),
        );
        painter.rect_filled(bin, 0., COLORS[(point.chamber - 1) % COLORS.len()]);
    }
    if mill.chambers.len() == 2 {
        let first = mill.chambers[0].length_m;
        for position in [first, first + mill.diaphragm_m] {
            let x = drum.left() + drum.width() * (position / mill.length_m) as f32;
            painter.line_segment(
                [egui::pos2(x, drum.top()), egui::pos2(x, drum.bottom())],
                egui::Stroke::new(1.3_f32, COLORS[2]),
            );
        }
    }
    let (a, painter) = ui.allocate_painter(egui::vec2(inlet, 240.), egui::Sense::hover());
    let center = a.rect.center();
    let radius = a.rect.width().min(a.rect.height()) * 0.45;
    painter.circle_stroke(center, radius, egui::Stroke::new(1.5_f32, COLORS[2]));
    if let Some(ch) = quality.chambers.get(chamber - 1) {
        let angle = (time * mill.rpm * std::f64::consts::TAU / 60.) as f32;
        let position = |x: f32, y: f32| {
            center
                + egui::vec2(
                    x * angle.cos() - y * angle.sin(),
                    x * angle.sin() + y * angle.cos(),
                )
        };
        let target = ch.fill.clamp(0., 1.);
        let pitch = radius * 0.17;
        for x in -5..=5 {
            for y in -5..=5 {
                let point = egui::vec2(x as f32 * pitch, y as f32 * pitch);
                if point.length() < radius - pitch / 2.
                    && point.y > radius * (1. - 2. * target as f32)
                {
                    painter.circle_filled(
                        position(point.x, point.y),
                        pitch * 0.43,
                        COLORS[chamber - 1],
                    );
                }
            }
        }
    }
}
