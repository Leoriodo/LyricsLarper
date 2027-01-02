/*! Provides the fonts, icons and controls that give the app its look. */

use eframe::egui::{self, *};
use eframe::epaint::RectShape;
use std::sync::Arc;

pub const TEXT: Color32 = Color32::from_rgb(244, 246, 250);

/** Returns white at a given strength. */
pub fn white(alpha: f32) -> Color32 {
    Color32::from_white_alpha((alpha.clamp(0.0, 1.0) * 255.0) as u8)
}

/** Returns a colour at a given strength. */
pub fn tint(c: Color32, alpha: f32) -> Color32 {
    c.gamma_multiply(alpha.clamp(0.0, 1.0))
}

pub fn slate(alpha: f32) -> Color32 {
    tint(Color32::from_rgb(203, 213, 225), alpha)
}

pub const RED: Color32 = Color32::from_rgb(239, 68, 68);
pub const PINK: Color32 = Color32::from_rgb(252, 165, 165);

pub fn regular(size: f32) -> FontId {
    FontId::new(size, FontFamily::Proportional)
}
pub fn semibold(size: f32) -> FontId {
    FontId::new(size, FontFamily::Name("semibold".into()))
}
pub fn bold(size: f32) -> FontId {
    FontId::new(size, FontFamily::Name("bold".into()))
}

/**
 * Names the scripts that the standard Windows font lacks. Their font files are large, so each is
 * loaded only when a song needs it.
 */
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash)]
pub enum Script {
    Chinese,
    Japanese,
    Korean,
    Indic,
    Thai,
}

impl Script {
    fn file(self) -> &'static str {
        match self {
            Script::Chinese => "msyh.ttc",
            Script::Japanese => "YuGothM.ttc",
            Script::Korean => "malgun.ttf",
            Script::Indic => "Nirmala.ttf",
            Script::Thai => "LeelawUI.ttf",
        }
    }

    pub fn needed_for(text: &str) -> Vec<Script> {
        let mut out = Vec::new();
        let mut han = false;
        for c in text.chars() {
            let s = match c as u32 {
                0x3040..=0x30FF | 0x31F0..=0x31FF => Script::Japanese,
                0x1100..=0x11FF | 0x3130..=0x318F | 0xAC00..=0xD7AF => Script::Korean,
                0x0900..=0x0DFF => Script::Indic,
                0x0E00..=0x0E7F => Script::Thai,
                0x3000..=0x303F | 0x3400..=0x4DBF | 0x4E00..=0x9FFF | 0xFF00..=0xFFEF => {
                    han = true;
                    continue;
                }
                _ => continue,
            };
            if !out.contains(&s) {
                out.push(s);
            }
        }
        // Japanese text uses its own shapes for shared characters
        if han && !out.contains(&Script::Japanese) {
            out.push(Script::Chinese);
        }
        out
    }
}

pub fn install_fonts(ctx: &Context, extra: &[Script]) {
    let dir = std::env::var("WINDIR").unwrap_or_else(|_| r"C:\Windows".into()) + r"\Fonts\";
    let mut fonts = FontDefinitions::default();
    let mut add = |file: &str| -> Option<String> {
        let data = std::fs::read(format!("{dir}{file}")).ok()?;
        fonts.font_data.insert(file.into(), Arc::new(FontData::from_owned(data)));
        Some(file.to_string())
    };
    let normal = add("segoeui.ttf");
    let semi = add("seguisb.ttf");
    let heavy = add("segoeuib.ttf");
    let mut shared: Vec<String> = extra.iter().filter_map(|s| add(s.file())).collect();
    shared.extend(add("seguisym.ttf"));
    let builtin = fonts.families[&FontFamily::Proportional].clone();
    for (family, first) in [
        (FontFamily::Proportional, normal),
        (FontFamily::Name("semibold".into()), semi),
        (FontFamily::Name("bold".into()), heavy),
    ] {
        let list = first.into_iter().chain(shared.clone()).chain(builtin.clone()).collect();
        fonts.families.insert(family, list);
    }
    ctx.set_fonts(fonts);
}

pub fn apply_style(ctx: &Context, accent: Color32) {
    ctx.set_theme(egui::Theme::Dark);
    ctx.all_styles_mut(|s| {
        let v = &mut s.visuals;
        v.override_text_color = Some(TEXT);
        v.window_fill = Color32::from_rgb(17, 24, 39);
        v.panel_fill = Color32::TRANSPARENT;
        v.window_stroke = Stroke::new(1.0, white(0.12));
        v.menu_corner_radius = 12.into();
        v.window_corner_radius = 12.into();
        v.popup_shadow = Shadow { offset: [0, 6], blur: 18, spread: 0, color: Color32::from_black_alpha(110) };
        v.selection.bg_fill = tint(accent, 0.35);
        v.selection.stroke = Stroke::new(1.0, accent);
        v.text_edit_bg_color = Some(white(0.07));
        v.button_frame = true;
        for (w, fill) in [
            (&mut v.widgets.inactive, 0.07),
            (&mut v.widgets.hovered, 0.15),
            (&mut v.widgets.active, 0.20),
            (&mut v.widgets.open, 0.15),
        ] {
            w.corner_radius = 8.into();
            w.bg_fill = white(fill);
            w.weak_bg_fill = white(fill);
            w.bg_stroke = Stroke::NONE;
            w.expansion = 0.0;
        }
        s.spacing.item_spacing = vec2(8.0, 6.0);
        s.spacing.button_padding = vec2(12.0, 6.0);
        s.spacing.menu_margin = Margin::same(6);
        s.spacing.scroll = style::ScrollStyle::floating();
        for (style, font) in &mut s.text_styles {
            *font = match style {
                TextStyle::Heading => bold(15.0),
                TextStyle::Small => regular(11.0),
                TextStyle::Monospace => FontId::monospace(12.0),
                _ => regular(12.5),
            };
        }
        s.interaction.selectable_labels = false;
        s.interaction.tooltip_delay = 0.4;
    });
}

#[derive(Debug, Clone, Copy, PartialEq)]
pub enum Icon {
    Play,
    Pause,
    Next,
    Previous,
    Minimize,
    Maximize,
    Restore,
    Close,
    Pin,
    Overlay,
    Expand,
    Ghost,
    Wave,
    History,
    Settings,
    More,
    Star,
    StarFilled,
    Back,
}

pub fn draw_icon(p: &Painter, center: Pos2, s: f32, icon: Icon, color: Color32) {
    let at = |x: f32, y: f32| center + vec2(x - 0.5, y - 0.5) * s;
    let stroke = Stroke::new((s * 0.09).max(1.2), color);
    let line = |points: &[(f32, f32)]| {
        let points: Vec<Pos2> = points.iter().map(|(x, y)| at(*x, *y)).collect();
        for q in &points {
            p.circle_filled(*q, stroke.width * 0.5, color); // rounds the ends
        }
        p.line(points, stroke);
    };
    let shape = |points: &[(f32, f32)]| {
        let points = points.iter().map(|(x, y)| at(*x, *y)).collect();
        p.add(Shape::convex_polygon(points, color, Stroke::NONE));
    };
    let frame = |x: f32, y: f32, w: f32, h: f32| {
        let r = Rect::from_min_size(at(x, y), vec2(w, h) * s);
        p.rect_stroke(r, s * 0.11, stroke, StrokeKind::Middle);
    };
    let block = |x: f32, y: f32, w: f32, h: f32| {
        p.rect_filled(Rect::from_min_size(at(x, y), vec2(w, h) * s), s * 0.06, color);
    };
    match icon {
        Icon::Play => shape(&[(0.32, 0.20), (0.80, 0.50), (0.32, 0.80)]),
        Icon::Pause => {
            block(0.26, 0.22, 0.18, 0.56);
            block(0.56, 0.22, 0.18, 0.56);
        }
        Icon::Next => {
            shape(&[(0.24, 0.24), (0.66, 0.50), (0.24, 0.76)]);
            block(0.68, 0.24, 0.10, 0.52);
        }
        Icon::Previous => {
            shape(&[(0.76, 0.24), (0.34, 0.50), (0.76, 0.76)]);
            block(0.22, 0.24, 0.10, 0.52);
        }
        Icon::Minimize => line(&[(0.24, 0.5), (0.76, 0.5)]),
        Icon::Maximize => frame(0.21, 0.21, 0.58, 0.58),
        Icon::Restore => {
            frame(0.17, 0.33, 0.48, 0.48);
            line(&[(0.35, 0.20), (0.80, 0.20), (0.80, 0.65)]);
        }
        Icon::Close => {
            line(&[(0.26, 0.26), (0.74, 0.74)]);
            line(&[(0.74, 0.26), (0.26, 0.74)]);
        }
        Icon::Pin => {
            line(&[(0.22, 0.78), (0.43, 0.57)]);
            line(&[
                (0.33, 0.44), (0.56, 0.67), (0.63, 0.54), (0.76, 0.42), (0.58, 0.24),
                (0.46, 0.37), (0.33, 0.44),
            ]);
        }
        Icon::Overlay => {
            frame(0.16, 0.23, 0.68, 0.54);
            block(0.46, 0.48, 0.28, 0.20);
        }
        Icon::Expand => {
            line(&[(0.57, 0.43), (0.78, 0.22)]);
            line(&[(0.59, 0.22), (0.78, 0.22), (0.78, 0.41)]);
            line(&[(0.43, 0.57), (0.22, 0.78)]);
            line(&[(0.41, 0.78), (0.22, 0.78), (0.22, 0.59)]);
        }
        Icon::Ghost => {
            let c = [(0.2, 0.2), (0.8, 0.2), (0.8, 0.8), (0.2, 0.8), (0.2, 0.2)];
            let points: Vec<Pos2> = c.iter().map(|(x, y)| at(*x, *y)).collect();
            p.extend(Shape::dashed_line(&points, stroke, s * 0.14, s * 0.10));
            p.circle_filled(center, s * 0.10, color);
        }
        Icon::Wave => {
            for (x, a, b) in [(0.22, 0.36, 0.64), (0.41, 0.2, 0.8), (0.6, 0.28, 0.72), (0.79, 0.4, 0.6)] {
                line(&[(x, a), (x, b)]);
            }
        }
        Icon::History => {
            p.circle_stroke(center, s * 0.33, stroke);
            line(&[(0.5, 0.31), (0.5, 0.5), (0.64, 0.58)]);
        }
        Icon::Settings => {
            // three sliders stay readable at a small size
            for (y, knob) in [(0.27, 0.64), (0.5, 0.36), (0.73, 0.58)] {
                line(&[(0.18, y), (0.82, y)]);
                p.circle_filled(at(knob, y), s * 0.10, color);
            }
        }
        Icon::More => {
            for x in [0.24, 0.5, 0.76] {
                p.circle_filled(at(x, 0.5), s * 0.075, color);
            }
        }
        Icon::Star | Icon::StarFilled => {
            let points: Vec<Pos2> = (0..10)
                .map(|i| {
                    let r = if i % 2 == 0 { 0.38 } else { 0.17 };
                    let a = std::f32::consts::PI * (i as f32 / 5.0 - 0.5);
                    at(0.5 + r * a.cos(), 0.52 + r * a.sin())
                })
                .collect();
            if icon == Icon::StarFilled {
                // a star is not convex, so it needs a fan of triangles
                let mut mesh = Mesh::default();
                mesh.colored_vertex(at(0.5, 0.52), color);
                points.iter().for_each(|q| mesh.colored_vertex(*q, color));
                (0..10).for_each(|i| mesh.add_triangle(0, i + 1, (i + 1) % 10 + 1));
                p.add(mesh);
            }
            p.add(Shape::closed_line(points, Stroke::new(stroke.width * 0.8, color)));
        }
        Icon::Back => line(&[(0.58, 0.26), (0.34, 0.5), (0.58, 0.74)]),
    }
}

/** Draws a round button with an icon. `on` lights it up in the accent colour. */
pub fn icon_button(ui: &mut Ui, icon: Icon, size: f32, tip: &str, on: Option<Color32>) -> Response {
    let (rect, resp) = ui.allocate_exact_size(Vec2::splat(size), Sense::click());
    let enabled = ui.is_enabled();
    resp.widget_info(|| WidgetInfo::labeled(Role::Button, enabled, tip));
    let hover = ui.ctx().animate_bool_with_time(resp.id, resp.hovered(), 0.12);
    let danger = icon == Icon::Close && tip.starts_with("Close");
    let back = if danger { tint(RED, 0.55) } else { white(0.13) };
    if let Some(accent) = on {
        ui.painter().circle_filled(rect.center(), size * 0.5, tint(accent, 0.20));
    }
    ui.painter().circle_filled(rect.center(), size * 0.5, tint(back, hover));
    let base = if enabled { 0.72 + 0.28 * hover } else { 0.25 };
    let color = on.unwrap_or(white(base));
    draw_icon(ui.painter(), rect.center(), size * 0.58, icon, color);
    focus_ring(ui, &resp, rect, size * 0.5);
    resp.on_hover_text(tip).on_hover_cursor(CursorIcon::PointingHand)
}

fn focus_ring(ui: &Ui, resp: &Response, rect: Rect, radius: f32) {
    if resp.has_focus() {
        let stroke = Stroke::new(1.5, white(0.7));
        ui.painter().rect_stroke(rect, radius, stroke, StrokeKind::Inside);
    }
}

pub struct Pill<'a> {
    pub text: &'a str,
    pub icon: Option<Icon>,
    pub fill: Color32,
    pub hover: Color32,
    pub color: Color32,
    pub height: f32,
    pub font: f32,
}

impl<'a> Pill<'a> {
    pub fn new(text: &'a str) -> Self {
        Self {
            text,
            icon: None,
            fill: white(0.09),
            hover: white(0.18),
            color: slate(1.0),
            height: 27.0,
            font: 12.0,
        }
    }
    pub fn accent(mut self, accent: Color32) -> Self {
        self.fill = tint(accent, 0.28);
        self.hover = tint(accent, 0.46);
        self.color = Color32::WHITE;
        self
    }
    /** Applies the accent colour when `on` is set. */
    pub fn lit(self, on: bool, accent: Color32) -> Self {
        if on { self.accent(accent) } else { self }
    }
    pub fn icon(mut self, icon: Icon) -> Self {
        self.icon = Some(icon);
        self
    }
    pub fn height(mut self, height: f32) -> Self {
        self.height = height;
        self
    }
    pub fn font(mut self, font: f32) -> Self {
        self.font = font;
        self
    }

    pub fn show(self, ui: &mut Ui) -> Response {
        let enabled = ui.is_enabled();
        let color = if enabled { self.color } else { tint(self.color, 0.4) };
        let galley = ui.painter().layout_no_wrap(self.text.into(), semibold(self.font), color);
        let icon_width = if self.icon.is_some() { self.font + 8.0 } else { 0.0 };
        let pad = self.height * 0.45;
        let size = vec2(galley.size().x + icon_width + pad * 2.0, self.height);
        let (rect, resp) = ui.allocate_exact_size(size, Sense::click());
        resp.widget_info(|| WidgetInfo::labeled(Role::Button, enabled, self.text));
        let t = ui.ctx().animate_bool_with_time(resp.id, resp.hovered(), 0.12);
        let radius = self.height / 2.0;
        ui.painter().rect_filled(rect, radius, self.fill.lerp_to_gamma(self.hover, t));
        let mut x = rect.left() + pad;
        if let Some(icon) = self.icon {
            let c = pos2(x + self.font * 0.5, rect.center().y);
            draw_icon(ui.painter(), c, self.font + 4.0, icon, color);
            x += icon_width;
        }
        ui.painter().galley(pos2(x, rect.center().y - galley.size().y / 2.0), galley, color);
        focus_ring(ui, &resp, rect, radius);
        resp.on_hover_cursor(CursorIcon::PointingHand)
    }
}

/** Draws a labelled on/off switch that fills the row. Returns true when it changed. */
pub fn toggle(ui: &mut Ui, on: &mut bool, label: &str, hint: &str, accent: Color32) -> bool {
    let width = ui.available_width();
    let text_width = width - 48.0;
    let title = ui.painter().layout(label.into(), semibold(12.5), white(0.92), text_width);
    let note = (!hint.is_empty())
        .then(|| ui.painter().layout(hint.into(), regular(11.0), slate(0.65), text_width));
    let height = title.size().y + note.as_ref().map_or(0.0, |n| n.size().y + 1.0) + 8.0;
    let (rect, mut resp) = ui.allocate_exact_size(vec2(width, height), Sense::click());
    if resp.clicked() {
        *on = !*on;
        resp.mark_changed();
    }
    let state = *on;
    resp.widget_info(|| WidgetInfo::selected(Role::Switch, true, state, label));
    let t = ui.ctx().animate_bool_with_time(resp.id, state, 0.14);
    let p = ui.painter();
    let mut y = rect.top() + 4.0;
    let title_height = title.size().y;
    p.galley(pos2(rect.left(), y), title, TEXT);
    y += title_height + 1.0;
    if let Some(n) = note {
        p.galley(pos2(rect.left(), y), n, TEXT);
    }
    let track = Rect::from_center_size(
        pos2(rect.right() - 18.0, rect.top() + 4.0 + title_height / 2.0),
        vec2(34.0, 19.0),
    );
    p.rect_filled(track, 9.5, white(0.16).lerp_to_gamma(accent, t));
    let x = egui::lerp(track.left() + 9.5..=track.right() - 9.5, t);
    p.circle_filled(pos2(x, track.center().y), 7.0, Color32::WHITE);
    focus_ring(ui, &resp, track.expand(2.0), 11.0);
    let changed = resp.changed();
    resp.on_hover_cursor(CursorIcon::PointingHand);
    changed
}

/**
 * Draws a slider with its label on the left and its value on the right. Returns true while it
 * changes.
 */
pub fn slider(
    ui: &mut Ui,
    value: &mut f64,
    range: std::ops::RangeInclusive<f64>,
    step: f64,
    label: &str,
    show: impl Fn(f64) -> String,
    accent: Color32,
) -> bool {
    ui.horizontal(|ui| {
        ui.label(RichText::new(label).font(semibold(12.5)).color(white(0.92)));
        ui.with_layout(Layout::right_to_left(Align::Center), |ui| {
            ui.label(RichText::new(show(*value)).font(bold(12.0)).color(TEXT));
        });
    });
    let (rect, mut resp) =
        ui.allocate_exact_size(vec2(ui.available_width(), 20.0), Sense::click_and_drag());
    let (lo, hi) = (*range.start(), *range.end());
    let (left, right) = (rect.left() + 8.0, rect.right() - 8.0);
    let mut new = *value;
    if let Some(pos) = resp.interact_pointer_pos() {
        new = lo + ((pos.x - left) / (right - left)).clamp(0.0, 1.0) as f64 * (hi - lo);
    }
    if resp.has_focus() {
        ui.input(|i| {
            new += step * (i.num_presses(Key::ArrowRight) as f64 - i.num_presses(Key::ArrowLeft) as f64)
        });
    }
    new = ((new / step).round() * step).clamp(lo, hi);
    let changed = (new - *value).abs() > step * 0.01;
    if changed {
        *value = new;
        resp.mark_changed();
    }
    let v = *value;
    resp.widget_info(|| WidgetInfo::slider(true, v, label));
    let t = ((v - lo) / (hi - lo)) as f32;
    let (x, y) = (egui::lerp(left..=right, t), rect.center().y);
    let rail = |a: f32, b: f32| Rect::from_min_max(pos2(a, y - 3.0), pos2(b, y + 3.0));
    ui.painter().rect_filled(rail(left, right), 3.0, white(0.14));
    ui.painter().rect_filled(rail(left, x), 3.0, accent);
    let grow = if resp.hovered() || resp.dragged() { 8.5 } else { 7.5 };
    ui.painter().circle_filled(pos2(x, y), grow, Color32::WHITE);
    focus_ring(ui, &resp, rect, 8.0);
    changed
}

/** Draws a soft rounded box around some content. */
pub fn card<R>(ui: &mut Ui, radius: u8, fill: Color32, pad: f32, add: impl FnOnce(&mut Ui) -> R) -> InnerResponse<R> {
    Frame::new().fill(fill).corner_radius(radius).inner_margin(pad).show(ui, add)
}

/** Draws a plain text button. Returns true when it is clicked. */
pub fn button(ui: &mut Ui, text: &str) -> bool {
    Pill::new(text).show(ui).clicked()
}

/** Draws a slider for a whole number. Returns true while it changes. */
pub fn whole_slider(
    ui: &mut Ui, value: &mut i64, range: std::ops::RangeInclusive<f64>, label: &str, unit: &str, accent: Color32,
) -> bool {
    let mut v = *value as f64;
    let changed = slider(ui, &mut v, range, 1.0, label, |v| format!("{v:.0}{unit}"), accent);
    *value = v as i64;
    changed
}

/** Reserves a clickable swatch that acts as one choice of several. */
pub fn swatch(ui: &mut Ui, size: Vec2, on: bool, name: &str) -> (Rect, bool) {
    let (rect, resp) = ui.allocate_exact_size(size, Sense::click());
    resp.widget_info(|| WidgetInfo::selected(Role::RadioButton, true, on, name));
    (rect, resp.on_hover_cursor(CursorIcon::PointingHand).clicked())
}

/** Draws a label in one font and colour. */
pub fn label(ui: &mut Ui, text: &str, font: FontId, color: Color32) -> Response {
    ui.label(RichText::new(text).font(font).color(color))
}

/** Draws a star that is filled in for a favorite. Returns true when it is clicked. */
pub fn star_button(ui: &mut Ui, size: f32, on: bool, accent: Color32) -> bool {
    let (icon, tip) = if on { (Icon::StarFilled, "Remove from favorites") } else { (Icon::Star, "Add to favorites") };
    icon_button(ui, icon, size, tip, on.then_some(accent)).clicked()
}

/** Draws a search field with the app's margins. */
pub fn search_field(ui: &mut Ui, query: &mut String, hint: &str, width: f32) -> Response {
    ui.add(TextEdit::singleline(query).hint_text(hint).margin(vec2(12.0, 7.0)).desired_width(width))
}

/** Reserves one clickable row of a list. The caller draws its background. */
pub fn list_row(ui: &mut Ui, height: f32, label: &str) -> (Rect, Response) {
    let (rect, resp) = ui.allocate_exact_size(vec2(ui.available_width() - 8.0, height), Sense::click());
    resp.widget_info(|| WidgetInfo::labeled(Role::Button, true, label));
    (rect, resp)
}

/** Draws text on one line, cut with "…" when it is too long. */
pub fn one_line(ui: &mut Ui, text: &str, font: FontId, color: Color32) -> Response {
    ui.add(Label::new(RichText::new(text).font(font).color(color)).truncate())
}

/** Paints the window background, with the theme colours glowing out of two corners. */
pub fn ambient_image(base: [f32; 3], a: [f32; 3], b: [f32; 3], opacity: f32) -> ColorImage {
    let (w, h) = (48usize, 60usize);
    let mut pixels = Vec::with_capacity(w * h);
    for y in 0..h {
        for x in 0..w {
            let (u, v) = (x as f32 / (w - 1) as f32, y as f32 / (h - 1) as f32);
            let glow = |cx: f32, cy: f32, r: f32| {
                let d = ((u - cx).powi(2) + (v - cy).powi(2)).sqrt() / r;
                let t = (1.0 - d).max(0.0);
                t * t * (3.0 - 2.0 * t)
            };
            let (ga, gb) = (glow(0.1, 0.0, 1.05) * 0.85, glow(1.0, 1.0, 1.0) * 0.75);
            let c = |i: usize| {
                let v = base[i] + (a[i] - base[i]) * ga;
                (v + (b[i] - v) * gb).clamp(0.0, 255.0) as u8
            };
            let alpha = (opacity * 255.0) as u8;
            pixels.push(Color32::from_rgba_unmultiplied(c(0), c(1), c(2), alpha));
        }
    }
    ColorImage::new([w, h], pixels)
}

/** Paints a picture inside a rounded rectangle. */
pub fn rounded_image(p: &Painter, rect: Rect, radius: f32, id: TextureId, color: Color32) {
    let uv = Rect::from_min_max(pos2(0.0, 0.0), pos2(1.0, 1.0));
    p.add(RectShape::filled(rect, radius, color).with_texture(id, uv));
}

/** Picks two dark background colours and one bright accent from cover art. */
pub fn palette(rgba: &[u8]) -> Option<([f32; 3], [f32; 3], Color32)> {
    let mut bins = vec![(0f32, [0f32; 3]); 512];
    for px in rgba.as_chunks::<4>().0.iter().step_by(7) {
        let c = [px[0] as f32, px[1] as f32, px[2] as f32];
        let (max, min) = (c[0].max(c[1]).max(c[2]), c[0].min(c[1]).min(c[2]));
        let saturation = if max > 0.0 { (max - min) / max } else { 0.0 };
        // colourful, mid-bright areas say more about a cover than black or white ones
        let weight = 0.05 + saturation * (max / 255.0);
        let i = (px[0] as usize >> 5) << 6 | (px[1] as usize >> 5) << 3 | px[2] as usize >> 5;
        bins[i].0 += weight;
        (0..3).for_each(|k| bins[i].1[k] += c[k] * weight);
    }
    bins.retain(|b| b.0 > 0.0);
    bins.sort_by(|a, b| b.0.total_cmp(&a.0));
    let mean = |b: &(f32, [f32; 3])| b.1.map(|v| v / b.0);
    let first = mean(bins.first()?);
    let far = |c: &[f32; 3]| (0..3).map(|k| (c[k] - first[k]).powi(2)).sum::<f32>() > 4500.0;
    let second = bins.iter().take(24).map(mean).find(far).unwrap_or(first);
    let brightness = |c: [f32; 3]| (0.299 * c[0] + 0.587 * c[1] + 0.114 * c[2]).max(1.0);
    let to = |c: [f32; 3], level: f32| {
        let k = level / brightness(c);
        c.map(|v| (v * k).min(level * 2.3))
    };
    let spread = |c: [f32; 3]| c.iter().fold(0f32, |m, v| m.max(*v)) - c.iter().fold(255f32, |m, v| m.min(*v));
    let vivid = if spread(second) > spread(first) * 1.3 { second } else { first };
    let bright = {
        let k = 165.0 / brightness(vivid);
        vivid.map(|v| (v * k + 18.0).min(255.0) as u8)
    };
    Some((to(first, 62.0), to(second, 46.0), Color32::from_rgb(bright[0], bright[1], bright[2])))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn scripts_are_detected() {
        assert!(Script::needed_for("Héllo Wörld Привет").is_empty());
        assert_eq!(Script::needed_for("夜に駆ける"), [Script::Japanese]);
        assert_eq!(Script::needed_for("月亮代表我的心"), [Script::Chinese]);
        assert_eq!(Script::needed_for("봄날"), [Script::Korean]);
    }

    #[test]
    fn palette_follows_the_cover() {
        let mut px = vec![[200u8, 30, 30, 255]; 3000];
        px.extend(vec![[20u8, 40, 190, 255]; 2000]);
        let (a, b, accent) = palette(px.as_flattened()).unwrap();
        assert!(a[0] > a[2] * 2.0 && b[2] > b[0] * 2.0, "{a:?} {b:?}");
        assert!(accent.r() > accent.b());
        assert!(palette(&[]).is_none());
    }
}
