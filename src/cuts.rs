use crate::{config::Config, timeline::Row};
use eframe::egui::{self, Color32, Rect, Stroke, Ui, pos2, vec2};
use std::f64::consts::TAU;
use std::sync::{Arc, Mutex, mpsc};
use std::time::{Duration, Instant};

const FRAME_TIME: Duration = Duration::from_millis(32);
const GAP: f64 = 0.0004;
const SHELL: Color32 = Color32::from_rgb(145, 167, 245);
const MEDIA: Color32 = Color32::from_rgb(160, 181, 193);
const GRAINS: [Color32; 5] = [
    Color32::from_rgb(211, 157, 103),
    Color32::from_rgb(223, 190, 132),
    Color32::from_rgb(176, 202, 158),
    Color32::from_rgb(128, 207, 204),
    Color32::from_rgb(122, 184, 232),
];

#[derive(Clone, Debug, PartialEq)]
pub struct Input {
    length: f64,
    diameter: f64,
    rpm: f64,
    feed: f64,
    product: f64,
    chambers: Vec<Chamber>,
}

#[derive(Clone, Debug, PartialEq)]
struct Chamber {
    start: f64,
    end: f64,
    diameter: f64,
    fill: f64,
    radii: Vec<f64>,
    stock: f64,
}

impl Input {
    pub fn from_row(cfg: &Config, row: &Row) -> Option<Self> {
        cfg.validate().ok()?;
        let mill = row.machine.as_ref().unwrap_or(cfg.mills.first()?);
        if mill.chambers.len() != row.quality.chambers.len()
            || !mill.diameter_m.is_finite()
            || mill.diameter_m <= 0.
            || !mill.rpm.is_finite()
            || mill.rpm <= 0.
            || !mill.diaphragm_m.is_finite()
            || mill.diaphragm_m < 0.
            || !mill.chambers.iter().all(|ch| {
                ch.length_m.is_finite()
                    && ch.length_m > 0.
                    && ch
                        .diameter_m
                        .is_none_or(|d| d.is_finite() && d > 0. && d <= mill.diameter_m)
            })
        {
            return None;
        }
        let mut start = 0.;
        let mut chambers = Vec::new();
        for (i, ch) in mill.chambers.iter().enumerate() {
            let diameter = ch.diameter_m.unwrap_or(mill.diameter_m);
            let metrics = row.quality.chambers.get(i)?;
            let fill = metrics.fill.clamp(0., 1.);
            let radii = radii_for(row, i + 1, diameter, fill);
            let end = start + ch.length_m;
            chambers.push(Chamber {
                start,
                end,
                diameter,
                fill,
                radii,
                stock: metrics.stock_t,
            });
            start = end + mill.diaphragm_m;
        }
        let length = chambers.last()?.end;
        Some(Self {
            length,
            diameter: mill.diameter_m,
            rpm: mill.rpm,
            feed: row.quality.actual_feed_tph.max(0.),
            product: row.quality.product_tph.max(0.),
            chambers,
        })
    }
}

fn radii_for(row: &Row, chamber: usize, diameter: f64, fill: f64) -> Vec<f64> {
    let mut groups: Vec<_> = row
        .diameter_mass
        .iter()
        .filter(|(ch, d, m)| *ch == chamber && *d > 0. && *m > 0.)
        .map(|&(_, d, mass)| ((2.6 * d / (diameter * 1000.)).clamp(0.018, 0.075), mass / d))
        .filter(|(_, area)| area.is_finite() && *area > 0.)
        .collect();
    groups.sort_by(|a, b| a.0.total_cmp(&b.0));
    let area: f64 = groups.iter().map(|(_, area)| area).sum();
    if groups.is_empty() || !area.is_finite() || area <= 0. || fill <= 0. {
        return vec![];
    }
    let count = (fill * 165.).round().clamp(1., 62.) as usize;
    let mut index = 0;
    let mut cumulative = groups[0].1;
    (0..count)
        .map(|i| {
            let rank = (i as f64 + 0.5) * area / count as f64;
            while rank > cumulative && index + 1 < groups.len() {
                index += 1;
                cumulative += groups[index].1;
            }
            groups[index].0
        })
        .collect()
}

#[derive(Clone, Copy, Debug)]
struct Ball {
    x: f64,
    y: f64,
    vx: f64,
    vy: f64,
    radius: f64,
}

fn new_balls(radii: &[f64]) -> Vec<Ball> {
    let widest = radii.last().copied().unwrap_or(0.01);
    let pitch = widest * 2.025;
    let mut positions = Vec::new();
    let mut y = 1. - widest - GAP;
    let mut alternate = false;
    while y > -0.8 && positions.len() < radii.len() {
        let half = ((1. - widest - GAP).powi(2) - y * y).max(0.).sqrt();
        let stride = (half / pitch).floor() as isize;
        for i in -stride..=stride {
            let x = (i as f64 + if alternate { 0.5 } else { 0. }) * pitch;
            if x.abs() <= half && positions.len() < radii.len() {
                positions.push(Ball {
                    x,
                    y,
                    vx: 0.,
                    vy: 0.,
                    radius: radii[positions.len()],
                });
            }
        }
        y -= pitch * 0.89;
        alternate = !alternate;
    }
    positions
}

struct Charge {
    balls: Vec<Ball>,
    target: Vec<f64>,
    angle: f64,
}

impl Charge {
    fn new(radii: &[f64]) -> Self {
        Self {
            balls: new_balls(radii),
            target: radii.to_vec(),
            angle: 0.,
        }
    }

    fn set_sizes(&mut self, radii: &[f64]) {
        if self.target == radii {
            return;
        }
        self.target = radii.to_vec();
        self.balls.truncate(radii.len());
        self.adjust_charge();
    }

    fn adjust_charge(&mut self) {
        for i in 0..self.balls.len() {
            let ball = self.balls[i];
            if self.target[i] <= ball.radius {
                self.balls[i].radius = self.target[i];
                continue;
            }
            let room = self
                .balls
                .iter()
                .enumerate()
                .filter(|(j, _)| *j != i)
                .map(|(_, other)| (other.x - ball.x).hypot(other.y - ball.y) - other.radius)
                .fold(1. - ball.x.hypot(ball.y), f64::min);
            self.balls[i].radius = self.target[i].min(room.max(ball.radius));
        }
        if self.balls.len() < self.target.len() {
            for slot in new_balls(&[0.075; 90]) {
                let Some(&radius) = self.target.get(self.balls.len()) else {
                    break;
                };
                if self
                    .balls
                    .iter()
                    .all(|b| (b.x - slot.x).hypot(b.y - slot.y) >= b.radius + radius + GAP)
                {
                    self.balls.push(Ball { radius, ..slot });
                }
            }
        }
    }

    fn step(&mut self, seconds: f64, rpm: f64, chamber: usize) {
        let frame = seconds.clamp(0., 0.075);
        let omega = TAU * rpm / 60.;
        self.angle = (self.angle + omega * frame).rem_euclid(TAU);
        self.adjust_charge();
        let previous = self.balls.clone();
        let steps = ((frame * 170.).ceil() as usize).max(1);
        let dt = frame / steps as f64;
        let (gravity, friction, bounce) = if chamber == 0 {
            (7.6, 0.23, 0.14)
        } else {
            (6.8, 0.16, 0.10)
        };
        for _ in 0..steps {
            for b in &mut self.balls {
                b.vy += gravity * dt;
                b.x += b.vx * dt;
                b.y += b.vy * dt;
                wall(b, omega, friction);
            }
            for _ in 0..2 {
                contacts(&mut self.balls, bounce, true);
            }
        }
        for _ in 0..128 {
            for b in &mut self.balls {
                wall(b, 0., 0.);
            }
            if !contacts(&mut self.balls, 0., false) {
                return;
            }
        }
        // Keep the last clear positioning if a crowded frame hits the contact iteration limit.
        for (b, last) in self.balls.iter_mut().zip(previous) {
            b.x = last.x;
            b.y = last.y;
            b.vx *= 0.5;
            b.vy *= 0.5;
        }
    }
}

fn wall(ball: &mut Ball, omega: f64, friction: f64) {
    let distance = ball.x.hypot(ball.y);
    let limit = 1. - ball.radius;
    if distance <= limit {
        return;
    }
    let (nx, ny) = (ball.x / distance, ball.y / distance);
    ball.x = limit * nx;
    ball.y = limit * ny;
    let normal = ball.vx * nx + ball.vy * ny;
    if normal > 0. {
        ball.vx -= 1.15 * normal * nx;
        ball.vy -= 1.15 * normal * ny;
    }
    let tangent = -ball.vx * ny + ball.vy * nx;
    let drag = (omega * limit - tangent) * friction;
    ball.vx -= drag * ny;
    ball.vy += drag * nx;
}

fn contacts(balls: &mut [Ball], bounce: f64, impulse: bool) -> bool {
    let mut adjusted = false;
    for i in 0..balls.len() {
        let (left, right) = balls.split_at_mut(i + 1);
        let a = &mut left[i];
        for b in right {
            let (dx, dy) = (b.x - a.x, b.y - a.y);
            let r = a.radius + b.radius;
            let squared = dx * dx + dy * dy;
            if squared >= (r - if impulse { 0. } else { GAP }).powi(2) {
                continue;
            }
            let distance = squared.sqrt();
            let (nx, ny) = if distance > 1e-10 {
                (dx / distance, dy / distance)
            } else {
                (1., 0.)
            };
            // A small clearance prevents neighbouring corrections undoing each other in a packed bed.
            let clearance = if impulse { 0. } else { GAP * 1.5 };
            let correction = (r - distance + clearance) * 0.5;
            a.x -= correction * nx;
            a.y -= correction * ny;
            b.x += correction * nx;
            b.y += correction * ny;
            if impulse {
                let relative = ((b.vx - a.vx) * nx + (b.vy - a.vy) * ny).min(0.);
                let transfer = relative * (1. + bounce) * 0.5;
                a.vx += transfer * nx;
                a.vy += transfer * ny;
                b.vx -= transfer * nx;
                b.vy -= transfer * ny;
            }
            adjusted = true;
        }
    }
    adjusted
}

#[derive(Clone, Copy, Debug)]
struct Grain {
    x: f64,
    y: f64,
    phase: f64,
}

struct Motion {
    axial_angle: f64,
    charges: Vec<Charge>,
    grains: Vec<Grain>,
}

impl Motion {
    fn new(input: &Input) -> Self {
        let charges = input
            .chambers
            .iter()
            .map(|ch| Charge::new(&ch.radii))
            .collect();
        let grains = (0..90)
            .map(|i| Grain {
                x: input.length * (i as f64 + 0.5) / 90.,
                y: 0.61 + 0.23 * ((i * 13 % 47) as f64 / 47.),
                phase: (i * 17 % 97) as f64 * TAU / 97.,
            })
            .collect();
        Self {
            axial_angle: 0.,
            charges,
            grains,
        }
    }

    fn step(&mut self, input: &Input, dt: f64, view: View) {
        if let View::Cross(chamber) = view {
            if let Some(charge) = self.charges.get_mut(chamber) {
                charge.step(dt, input.rpm, chamber);
            }
        } else {
            let dt = dt.clamp(0., 0.075);
            self.axial_angle = (self.axial_angle + TAU * input.rpm / 60. * dt).rem_euclid(TAU);
            let flow = (input.feed + input.product) * 0.5;
            let speed = input.length * 0.07 * (flow / 72.).clamp(0., 2.3);
            let split = input.chambers[0].end;
            for g in &mut self.grains {
                let factor = if g.x < split { 0.74 } else { 1.08 };
                g.x = (g.x + speed * dt * factor).rem_euclid(input.length);
                if flow > 0. {
                    g.phase = (g.phase + (1.4 + (g.y - 0.61) * 2.) * dt).rem_euclid(TAU);
                }
            }
        }
    }
}

#[derive(Clone, Copy, Debug, PartialEq)]
pub enum View {
    Axial,
    Cross(usize),
}

struct Update {
    input: Option<Arc<Input>>,
    view: View,
    animate: bool,
}

#[derive(Clone)]
struct Frame {
    input: Arc<Input>,
    view: View,
    angle: f64,
    balls: Vec<Ball>,
    grains: Vec<Grain>,
}

pub struct Animation {
    tx: mpsc::Sender<Update>,
    next_input: Option<Arc<Input>>,
    view: View,
    animate: bool,
    image: Arc<Mutex<Option<Frame>>>,
}

impl Animation {
    pub fn new(ctx: egui::Context) -> std::io::Result<Self> {
        let (tx, rx) = mpsc::channel();
        let image = Arc::new(Mutex::new(None));
        let target = image.clone();
        std::thread::Builder::new()
            .name("mill-cut".into())
            .spawn(move || {
                run(rx, target, ctx);
            })?;
        Ok(Self {
            tx,
            next_input: None,
            view: View::Axial,
            animate: false,
            image,
        })
    }

    pub fn update(&mut self, input: Option<Arc<Input>>, view: View, animate: bool) {
        let new_input = input.filter(|value| {
            self.next_input
                .as_ref()
                .is_none_or(|old| !Arc::ptr_eq(value, old) && **value != **old)
        });
        if new_input.is_none() && self.view == view && self.animate == animate {
            return;
        }
        if let Some(input) = &new_input {
            self.next_input = Some(input.clone());
        }
        self.view = view;
        self.animate = animate;
        let _ = self.tx.send(Update {
            input: new_input,
            view,
            animate,
        });
    }

    pub fn pause(&mut self) {
        self.update(None, self.view, false);
    }

    pub fn show(&self, ui: &mut Ui) {
        let frame = self.image.lock().ok().and_then(|image| image.clone());
        if let Some(frame) = frame.filter(|f| {
            f.view == self.view
                && self
                    .next_input
                    .as_ref()
                    .is_some_and(|input| Arc::ptr_eq(input, &f.input))
        }) {
            match frame.view {
                View::Axial => draw_axial(ui, &frame),
                View::Cross(chamber) => draw_cross(ui, &frame, chamber),
            }
        } else {
            ui.label("Текущий разрез появится после расчёта.");
        }
    }
}

fn run(rx: mpsc::Receiver<Update>, image: Arc<Mutex<Option<Frame>>>, ctx: egui::Context) {
    let mut input: Option<Arc<Input>> = None;
    let mut motion: Option<Motion> = None;
    let mut previous = Instant::now();
    let mut animate = false;
    let mut view = View::Axial;
    loop {
        let message = if animate && input.is_some() {
            rx.recv_timeout(FRAME_TIME)
        } else {
            rx.recv().map_err(|_| mpsc::RecvTimeoutError::Disconnected)
        };
        let now = Instant::now();
        match message {
            Ok(Update {
                input: new_input,
                view: new_view,
                animate: enabled,
            }) => {
                if let Some(new) = new_input {
                    let geometry_changed = input.as_ref().is_none_or(|old| {
                        !old.chambers
                            .iter()
                            .map(|ch| (ch.start, ch.end, ch.diameter))
                            .eq(new
                                .chambers
                                .iter()
                                .map(|ch| (ch.start, ch.end, ch.diameter)))
                    });
                    if geometry_changed {
                        motion = Some(Motion::new(&new));
                    } else if let Some(motion) = &mut motion {
                        for (charge, chamber) in motion.charges.iter_mut().zip(&new.chambers) {
                            charge.set_sizes(&chamber.radii);
                        }
                    }
                    input = Some(new);
                }
                view = new_view;
                animate = enabled;
            }
            Err(mpsc::RecvTimeoutError::Timeout) => {
                if let (Some(motion), Some(input)) = (&mut motion, &input) {
                    motion.step(input, (now - previous).as_secs_f64(), view);
                }
            }
            Err(mpsc::RecvTimeoutError::Disconnected) => return,
        }
        previous = now;
        if let (Some(motion), Some(input)) = (&motion, &input) {
            let (angle, balls, grains) = match view {
                View::Axial => (motion.axial_angle, vec![], motion.grains.clone()),
                View::Cross(chamber) => {
                    let Some(charge) = motion.charges.get(chamber) else {
                        continue;
                    };
                    (charge.angle, charge.balls.clone(), vec![])
                }
            };
            if let Ok(mut frame) = image.lock() {
                *frame = Some(Frame {
                    input: input.clone(),
                    view,
                    angle,
                    balls,
                    grains,
                });
            }
            ctx.request_repaint();
        }
    }
}

fn steel(p: &egui::Painter, xy: egui::Pos2, radius: f32) {
    p.circle_filled(xy, radius, Color32::from_rgb(83, 110, 136));
    p.circle_filled(xy - vec2(0.10, 0.12) * radius, radius * 0.81, MEDIA);
    if radius >= 4. {
        p.circle_filled(
            xy - vec2(0.28, 0.32) * radius,
            radius * 0.31,
            Color32::from_rgb(205, 221, 231),
        );
    }
}

fn draw_cross(ui: &mut Ui, frame: &Frame, index: usize) {
    let ch = &frame.input.chambers[index];
    ui.label(format!(
        "Камера {} · Ø {:.3} м · {:.1}% заполнения · {:.2} об/мин",
        index + 1,
        ch.diameter,
        ch.fill * 100.,
        frame.input.rpm
    ));
    let width = ui.available_width();
    let height = ui.available_height().max(0.);
    let (area, p) = ui.allocate_painter(vec2(width, height), egui::Sense::hover());
    let center = area.rect.center();
    let size = width.min(height) * 0.44;
    if size < 12. {
        return;
    }
    p.circle_stroke(
        center,
        size + 4.,
        Stroke::new(6_f32, Color32::from_rgb(49, 71, 94)),
    );
    p.circle_filled(center, size, Color32::from_rgb(26, 40, 54));
    p.circle_stroke(center, size, Stroke::new(1.6_f32, SHELL));
    for n in 0..24 {
        let angle = frame.angle + f64::from(n) * TAU / 24.;
        let direction = vec2(angle.cos() as f32, angle.sin() as f32);
        p.line_segment(
            [
                center + direction * (size + 1.),
                center + direction * (size + 6.),
            ],
            Stroke::new(1.5_f32, SHELL),
        );
        if n == 0 {
            p.circle_filled(center + direction * (size + 3.5), 4.5, GRAINS[1]);
        }
    }
    for b in &frame.balls {
        let xy = center + vec2(b.x as f32, b.y as f32) * size;
        let radius = b.radius as f32 * size;
        steel(&p, xy, radius);
    }
}

fn draw_axial(ui: &mut Ui, frame: &Frame) {
    let input = &frame.input;
    ui.label(format!(
        "Вход {:.2} т/ч  ·  Выпуск {:.2} т/ч  ·  {:.2} об/мин",
        input.feed, input.product, input.rpm
    ));
    ui.horizontal_wrapped(|ui| {
        for (i, ch) in input.chambers.iter().enumerate() {
            ui.label(format!(
                "Камера {} · {:.2} м · Ø {:.2} м",
                i + 1,
                ch.end - ch.start,
                ch.diameter
            ));
        }
        if let Some(second) = input.chambers.get(1) {
            ui.label(format!(
                "Перегородка · {:.2} м",
                second.start - input.chambers[0].end
            ));
        }
    });
    let width = ui.available_width();
    let height = ui.available_height().max(0.);
    let (area, p) = ui.allocate_painter(vec2(width, height), egui::Sense::hover());
    if height < 12. {
        return;
    }
    let span = area
        .rect
        .shrink2(vec2(20_f32.min(width * 0.1), 18_f32.min(height * 0.1)));
    let scale = (span.width() / input.length as f32).min(span.height() / input.diameter as f32);
    let center = span.center();
    let x = |meter: f64| center.x + (meter - input.length * 0.5) as f32 * scale;
    let radius = input.diameter as f32 * scale * 0.5;
    let shell = Rect::from_min_max(
        pos2(x(0.), center.y - radius),
        pos2(x(input.length), center.y + radius),
    );
    p.rect_stroke(
        shell,
        2.,
        Stroke::new(1.4_f32, SHELL),
        egui::StrokeKind::Inside,
    );
    for ch in &input.chambers {
        let half = ch.diameter as f32 * scale * 0.5;
        let chamber = Rect::from_min_max(
            pos2(x(ch.start), center.y - half),
            pos2(x(ch.end), center.y + half),
        );
        p.rect_filled(chamber, 1., Color32::from_rgb(26, 40, 54));
        p.rect_stroke(
            chamber,
            1.,
            Stroke::new(0.8_f32, SHELL),
            egui::StrokeKind::Inside,
        );
        let bed = chamber.height() * ch.fill.clamp(0., 0.65) as f32;
        let base = chamber.bottom();
        let nominal = ch.radii.get(ch.radii.len() / 2).copied().unwrap_or(0.) as f32;
        let r = (nominal * half).min(bed * 0.41);
        if r >= 0.9 {
            let rows = ((bed / (2.35 * r)).floor() as usize).clamp(1, 16);
            let columns = ((chamber.width() / (2.1 * r)) as usize).min(90);
            // Each column lifts independently. Wider pitches keep the steel bodies apart.
            for col in 0..columns {
                let px = chamber.left() + chamber.width() * (col as f32 + 0.5) / columns as f32;
                let phase = frame.angle * 3. + col as f64 * 2.4;
                let lift = (0.5 - 0.5 * phase.cos()) as f32;
                let pitch = (bed / rows as f32).min(3. * r);
                for row in 0..rows {
                    let py = base
                        - r * 1.05
                        - row as f32 * pitch
                        - lift * (0.45 * r + 0.08 * row as f32 * pitch);
                    steel(&p, pos2(px, py), r);
                }
            }
        }
        if ch.stock <= 0. || chamber.height() < 5. {
            continue;
        }
        for g in frame
            .grains
            .iter()
            .filter(|g| g.x >= ch.start && g.x < ch.end)
        {
            let fraction = (g.x / input.length).clamp(0., 1.);
            let grade = ((fraction * 5.) as usize).min(GRAINS.len() - 1);
            let grain = (4.6 - grade as f32 * 0.65)
                .min((chamber.width().min(chamber.height()) * 0.1).max(0.));
            if grain < 0.5 {
                continue;
            }
            let height = chamber.height();
            let y = (base - bed - height * (0.85 - g.y + 0.055 * g.phase.sin()) as f32)
                .clamp(chamber.top() + grain, base - grain);
            let particle = pos2(
                x(g.x).clamp(chamber.left() + grain, chamber.right() - grain),
                y,
            );
            p.circle_filled(particle, grain, GRAINS[grade]);
        }
    }
    if let Some(right) = input.chambers.get(1) {
        let leading = x(input.chambers[0].end);
        let trailing = x(right.start);
        let middle = leading.midpoint(trailing);
        if trailing - leading < 1. {
            p.line_segment(
                [pos2(middle, shell.top()), pos2(middle, shell.bottom())],
                Stroke::new(1.2_f32, SHELL),
            );
        } else {
            p.rect_filled(
                Rect::from_min_max(pos2(leading, shell.top()), pos2(trailing, shell.bottom())),
                0.,
                SHELL,
            );
        }
    }
}
