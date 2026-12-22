//! Everything drawn on screen.

use crate::app::{App, Backdrop, Lyrics, View, HOTKEYS};
use crate::identify::Job;
use crate::media::Command;
use crate::models::format_timestamp;
use crate::store::{local_now, stem};
use crate::theme::{parse_hex, ACCENT_SWATCHES, PRESETS};
use crate::widgets::*;
use crate::{games, hotkey, lyrics, monotonic, net, processes, whisper, win, APP_VERSION};
use eframe::egui::{self, *};
use std::time::Duration;

const PAD: f32 = 16.0;

// These draw inside a rectangle without moving where the parent puts its next widget.
fn area<R>(ui: &mut Ui, rect: Rect, add: impl FnOnce(&mut Ui) -> R) -> R {
    add(&mut ui.new_child(UiBuilder::new().max_rect(rect)))
}

fn row<R>(ui: &mut Ui, rect: Rect, add: impl FnOnce(&mut Ui) -> R) -> R {
    let layout = Layout::left_to_right(Align::Center);
    add(&mut ui.new_child(UiBuilder::new().max_rect(rect).layout(layout)))
}

fn row_right<R>(ui: &mut Ui, rect: Rect, add: impl FnOnce(&mut Ui) -> R) -> R {
    let layout = Layout::right_to_left(Align::Center);
    add(&mut ui.new_child(UiBuilder::new().max_rect(rect).layout(layout)))
}

fn menu_item(ui: &mut Ui, text: &str) -> bool {
    let resp = ui.add(Button::new(RichText::new(text).font(regular(12.5))).fill(Color32::TRANSPARENT));
    if resp.clicked() {
        ui.close();
    }
    resp.clicked()
}

fn heading(ui: &mut Ui, text: &str) {
    ui.add_space(8.0);
    ui.label(RichText::new(text).font(bold(11.0)).color(slate(0.6)));
}

fn hint(ui: &mut Ui, text: &str) {
    ui.add(Label::new(RichText::new(text).font(regular(11.0)).color(slate(0.65))).wrap());
}

fn soft_line(ui: &mut Ui) {
    let (r, _) = ui.allocate_exact_size(vec2(ui.available_width(), 9.0), Sense::hover());
    ui.painter().hline(r.x_range(), r.center().y, Stroke::new(1.0, white(0.07)));
}

impl App {
    pub fn draw(&mut self, ui: &mut Ui) {
        let full = ui.max_rect();
        let radius = match (self.maximized, self.overlay) {
            (true, _) => 0.0,
            (_, true) => 18.0,
            _ => 22.0,
        };
        self.draw_backdrop(ui, full, radius);
        if self.overlay {
            self.draw_overlay(ui, full);
        } else {
            self.draw_window(ui, full);
        }
        if !self.maximized && !self.overlay {
            resize_edges(ui, full);
        }
        if ui.input(|i| !i.raw.hovered_files.is_empty()) {
            let p = ui.ctx().layer_painter(LayerId::new(Order::Foreground, Id::unique("drop")));
            p.rect_filled(full, radius, Color32::from_black_alpha(170));
            p.text(full.center(), Align2::CENTER_CENTER, "Drop an .lrc file to use its lyrics", semibold(15.0), TEXT);
        }
        // Lyrics need a steady picture. Everything else redraws when something happens.
        let moving = self.is_listening() || self.model_job.as_ref().is_some_and(Job::is_running);
        if moving {
            ui.ctx().request_repaint_after(Duration::from_millis(33));
        } else if self.song.is_some() && self.paused_at.is_none() && self.view == View::Lyrics {
            ui.ctx().request_repaint_after(Duration::from_millis(50));
        } else if !self.status.is_empty() {
            ui.ctx().request_repaint_after(Duration::from_millis(500));
        }
    }

    fn draw_backdrop(&mut self, ui: &Ui, full: Rect, radius: f32) {
        let p = self.theme.preset();
        let f = |(r, g, b): (u8, u8, u8)| [r as f32, g as f32, b as f32];
        let (a, b) = match self.cover_colors {
            Some((a, b, _)) if self.theme.dynamic_cover_tint => (a, b),
            _ => (f(p.primary), f(p.secondary)),
        };
        let want = Backdrop { base: f(p.base), a, b, opacity: self.theme.background_opacity };
        if self.backdrop.as_ref().is_none_or(|(have, _)| *have != want) {
            let image = ambient_image(want.base, a, b, want.opacity as f32 / 100.0);
            let texture = ui.ctx().load_texture("backdrop", image, TextureOptions::LINEAR);
            self.backdrop = Some((want, texture));
        }
        let id = self.backdrop.as_ref().unwrap().1.id();
        rounded_image(ui.painter(), full, radius, id, Color32::WHITE);
        if radius > 0.0 {
            ui.painter().rect_stroke(full, radius, Stroke::new(1.0, white(0.10)), StrokeKind::Inside);
        }
    }

    fn draw_window(&mut self, ui: &mut Ui, full: Rect) {
        let inner = full.shrink2(vec2(PAD, 0.0));
        let title = Rect::from_min_size(inner.min + vec2(0.0, 6.0), vec2(inner.width(), 38.0));
        self.title_bar(ui, title);
        let card = Rect::from_min_size(pos2(inner.left(), title.bottom() + 4.0), vec2(inner.width(), 92.0));
        // Settings need the room more than the song does.
        let card = if matches!(self.view, View::Settings | View::Theme) {
            Rect::from_min_size(title.left_bottom(), Vec2::ZERO)
        } else {
            self.now_playing(ui, card);
            card
        };
        let dock_height = if self.song.is_some() { 78.0 } else { 46.0 };
        let dock = Rect::from_min_max(
            pos2(inner.left(), full.bottom() - dock_height - 14.0),
            pos2(inner.right(), full.bottom() - 14.0),
        );
        self.dock(ui, dock);
        let mut content = Rect::from_min_max(
            pos2(inner.left(), card.bottom() + 8.0),
            pos2(inner.right(), dock.top() - 8.0),
        );
        if let Some((done, total)) = self.download {
            let bar = Rect::from_min_size(content.min, vec2(content.width(), 40.0));
            self.download_bar(ui, bar, done, total);
            content.min.y += 46.0;
        }
        area(ui, content, |ui| match self.view {
            View::Lyrics => self.lyrics_view(ui),
            View::History => self.history_view(ui),
            View::Theme => self.theme_view(ui),
            View::Settings => self.settings_view(ui),
            View::Picker => self.picker_view(ui),
        });
    }

    // ---- top ----

    fn title_bar(&mut self, ui: &mut Ui, rect: Rect) {
        let ctx = ui.ctx().clone();
        let drag = ui.interact(rect, Id::unique("title"), Sense::click_and_drag());
        if drag.double_clicked() {
            ctx.send_viewport_cmd(ViewportCommand::Maximized(!self.maximized));
        } else if drag.drag_started_by(PointerButton::Primary) {
            ctx.send_viewport_cmd(ViewportCommand::StartDrag);
        }
        let highlight = self.highlight();
        row(ui, rect, |ui| {
            ui.spacing_mut().item_spacing.x = 5.0;
            let (dot, _) = ui.allocate_exact_size(vec2(14.0, 14.0), Sense::hover());
            let live = self.is_listening() || (self.song.is_some() && self.paused_at.is_none());
            let color = if self.is_listening() { RED } else if live { highlight } else { slate(0.4) };
            if self.is_listening() {
                let t = (ui.input(|i| i.time) * 3.0).sin() as f32 * 0.5 + 0.5;
                ui.painter().circle_filled(dot.center(), 4.0 + 3.0 * t, tint(color, 0.3 * (1.0 - t) + 0.1));
            }
            ui.painter().circle_filled(dot.center(), 3.5, color);
            ui.label(RichText::new("LyricsLarper").font(bold(13.0)).color(white(0.9)));
            ui.add_space(4.0);
            self.source_menu(ui);
        });
        row_right(ui, rect, |ui| {
            ui.spacing_mut().item_spacing.x = 2.0;
            const S: f32 = 27.0;
            if icon_button(ui, Icon::Close, S, "Close to tray", None).clicked() {
                self.hide(&ctx);
            }
            let (icon, tip) =
                if self.maximized { (Icon::Restore, "Restore") } else { (Icon::Maximize, "Maximize") };
            if icon_button(ui, icon, S, tip, None).clicked() {
                ctx.send_viewport_cmd(ViewportCommand::Maximized(!self.maximized));
            }
            if icon_button(ui, Icon::Minimize, S, "Minimize", None).clicked() {
                ctx.send_viewport_cmd(ViewportCommand::Minimized(true));
            }
            ui.add_space(4.0);
            if icon_button(ui, Icon::Overlay, S, "Overlay mode", None).clicked() {
                self.set_overlay(&ctx, true);
            }
            let on_top = self.settings.always_on_top;
            if icon_button(ui, Icon::Pin, S, "Keep on top", on_top.then_some(highlight)).clicked() {
                self.settings.always_on_top = !on_top;
                self.set_on_top(&ctx, !on_top);
                self.settings_changed();
            }
            let settings = matches!(self.view, View::Settings | View::Theme);
            if icon_button(ui, Icon::Settings, S, "Settings", settings.then_some(highlight)).clicked() {
                self.view = if settings { View::Lyrics } else { View::Settings };
            }
            let history = self.view == View::History;
            if icon_button(ui, Icon::History, S, "History", history.then_some(highlight)).clicked() {
                self.view = if history { View::Lyrics } else { View::History };
                self.confirm_clear = false;
            }
        });
    }

    fn source_menu(&mut self, ui: &mut Ui) {
        let per_app = self.settings.audio_source == "process";
        let name = if per_app {
            self.settings.target_process.trim_end_matches(".exe").to_string()
        } else {
            "System Audio".into()
        };
        let resp = Pill::new(&name).font(11.0).height(24.0).show(ui).on_hover_text("What to listen to");
        Popup::menu(&resp).show(|ui| {
            ui.set_min_width(190.0);
            if menu_item(ui, if per_app { "System Audio" } else { "✔ System Audio" }) {
                self.settings.audio_source = "system".into();
                self.settings_changed();
            }
            ui.separator();
            hint(ui, "Only one app");
            let apps = ui.data_mut(|d| {
                // Listing processes takes a few milliseconds, so not on every frame.
                let id = Id::unique("apps");
                let (at, list): (f64, Vec<String>) = d.get_temp(id).unwrap_or((-10.0, vec![]));
                if monotonic() - at < 3.0 {
                    return list;
                }
                let list = processes::media_apps();
                d.insert_temp(id, (monotonic(), list.clone()));
                list
            });
            let mut names = apps;
            let target = self.settings.target_process.clone();
            if !names.iter().any(|n| n.eq_ignore_ascii_case(&target)) {
                names.push(target.clone());
            }
            for n in names {
                let on = per_app && n.eq_ignore_ascii_case(&target);
                let text = format!("{}{}", if on { "✔ " } else { "" }, n.trim_end_matches(".exe"));
                if menu_item(ui, &text) {
                    self.settings.audio_source = "process".into();
                    self.settings.target_process = n;
                    self.settings_changed();
                }
            }
        });
    }

    fn now_playing(&mut self, ui: &mut Ui, rect: Rect) {
        ui.painter().rect_filled(rect, 16.0, white(0.045));
        let highlight = self.highlight();
        let art = Rect::from_min_size(rect.min + vec2(12.0, 12.0), Vec2::splat(68.0));
        match self.song.as_ref().and_then(|s| s.art.as_ref()) {
            Some(t) => {
                let [w, h] = t.resolution();
                // Fill the square, trimming a cover that is not square.
                let (w, h) = (w as f32, h as f32);
                let side = w.min(h);
                let uv = Rect::from_center_size(pos2(0.5, 0.5), vec2(side / w, side / h));
                ui.painter().add(
                    epaint::RectShape::filled(art, 12.0, Color32::WHITE).with_texture(t.id(), uv),
                );
            }
            None => {
                ui.painter().rect_filled(art, 12.0, white(0.07));
                draw_icon(ui.painter(), art.center(), 30.0, Icon::Wave, slate(0.45));
            }
        }

        let listening = self.is_listening();
        let label = if listening { "Cancel" } else { "Spot" };
        let button_width = 84.0;
        let buttons = Rect::from_min_max(
            pos2(rect.right() - 12.0 - button_width, rect.top()),
            pos2(rect.right() - 12.0, rect.bottom()),
        );
        let key = hotkey::pretty(&self.settings.identify_hotkey);
        let main = Rect::from_center_size(
            pos2(buttons.center().x, rect.center().y - if self.song.is_some() { 15.0 } else { 0.0 }),
            vec2(button_width, 34.0),
        );
        row_right(ui, main, |ui| {
            let mut pill = Pill::new(label).height(34.0).accent(if listening { RED } else { highlight });
            if !listening {
                pill = pill.icon(Icon::Wave);
            }
            let tip = if listening { "Stop listening (Esc)".into() } else { format!("Identify what is playing ({key})") };
            if pill.show(ui).on_hover_text(tip).clicked() {
                if listening { self.cancel() } else { self.spot() }
            }
        });
        if self.song.is_some() {
            let more = Rect::from_center_size(
                pos2(buttons.right() - 15.0, rect.center().y + 22.0),
                Vec2::splat(28.0),
            );
            let resp = row(ui, more, |ui| icon_button(ui, Icon::More, 28.0, "More", None));
            Popup::menu(&resp).show(|ui| self.song_menu(ui));
            let favorite = self.song_favorite();
            if let Some((index, on)) = favorite {
                let r = more.translate(vec2(-32.0, 0.0));
                let (icon, tip) =
                    if on { (Icon::StarFilled, "Remove from favorites") } else { (Icon::Star, "Add to favorites") };
                if row(ui, r, |ui| icon_button(ui, icon, 28.0, tip, on.then_some(highlight))).clicked() {
                    if let Err(e) = self.history.toggle_favorite(index) {
                        self.say(format!("Could not save: {e}"));
                    }
                }
            }
        }

        let text = Rect::from_min_max(
            pos2(art.right() + 12.0, rect.top() + 14.0),
            pos2(buttons.left() - 10.0, rect.bottom() - 10.0),
        );
        area(ui, text, |ui| {
            ui.spacing_mut().item_spacing.y = 2.0;
            if listening {
                self.listening_text(ui);
                return;
            }
            match &self.song {
                Some(s) => {
                    one_line(ui, &s.track.title, bold(16.0), Color32::WHITE);
                    one_line(ui, &s.track.artist, semibold(13.0), slate(0.9));
                    let mut detail = s.track.album.clone();
                    if s.track.provider == "Vocal AI" {
                        detail = format!("Matched by its words{}{detail}", if detail.is_empty() { "" } else { " • " });
                    }
                    if !detail.is_empty() {
                        one_line(ui, &detail, regular(11.0), slate(0.6));
                    }
                }
                None => {
                    one_line(ui, "Nothing spotted yet", bold(16.0), Color32::WHITE);
                    let text = if key == "Off" { "Play a song and press Spot".into() } else { format!("Play a song and press {key}") };
                    ui.add(Label::new(RichText::new(text).font(regular(12.5)).color(slate(0.75))).wrap());
                }
            }
        });
    }

    fn listening_text(&mut self, ui: &mut Ui) {
        one_line(ui, self.status_or("Listening..."), bold(16.0), Color32::WHITE);
        ui.add_space(6.0);
        let (r, _) = ui.allocate_exact_size(vec2(ui.available_width(), 26.0), Sense::hover());
        // Bars that dance with the level.
        let (n, t) = (26, ui.input(|i| i.time) as f32);
        let step = r.width() / n as f32;
        for i in 0..n {
            let wave = ((t * 7.0 + i as f32 * 0.9).sin() * 0.5 + 0.5) * ((t * 4.3 + i as f32 * 0.37).cos() * 0.35 + 0.65);
            let h = (3.0 + self.level * 23.0 * wave).clamp(3.0, r.height());
            let c = pos2(r.left() + step * (i as f32 + 0.5), r.center().y);
            let bar = Rect::from_center_size(c, vec2(step * 0.5, h));
            ui.painter().rect_filled(bar, 2.0, tint(self.highlight(), 0.45 + 0.55 * self.level));
        }
    }

    fn status_or<'a>(&'a self, other: &'a str) -> &'a str {
        if self.status.is_empty() { other } else { &self.status }
    }

    /// Where the current song sits in the history, and whether it is a favorite.
    fn song_favorite(&self) -> Option<(usize, bool)> {
        let t = &self.song.as_ref()?.track;
        let key = lyrics::song_key(&t.title, &t.artist);
        let i = self.history.entries.iter().position(|e| lyrics::song_key(&e.title, &e.artist) == key)?;
        Some((i, self.history.entries[i].favorite))
    }

    fn song_menu(&mut self, ui: &mut Ui) {
        ui.set_min_width(200.0);
        let Some(track) = self.song.as_ref().map(|s| s.track.clone()) else { return };
        let ctx = ui.ctx().clone();
        if menu_item(ui, "Copy song name") {
            self.copy_track(&ctx);
        }
        if let Some(text) = self.lyrics_text() {
            if menu_item(ui, "Copy lyrics") {
                ctx.copy_text(text);
                self.say("Lyrics copied");
            }
            if menu_item(ui, "Save lyrics to a file") {
                self.export_lrc();
            }
        }
        ui.separator();
        if menu_item(ui, "Choose other lyrics...") {
            self.open_picker(false);
        }
        if menu_item(ui, "Search for another song...") {
            self.open_picker(true);
        }
        if menu_item(ui, "Fetch lyrics again") {
            self.load_details(false);
        }
        ui.separator();
        if track.share_url.starts_with("https://") && menu_item(ui, "Open on Shazam") {
            win::open(&track.share_url);
        }
        if menu_item(ui, "Find on Spotify") {
            win::open(&lyrics::spotify_search_url(&track));
        }
        if menu_item(ui, "Find on YouTube") {
            win::open(&lyrics::youtube_search_url(&track));
        }
    }

    fn download_bar(&self, ui: &mut Ui, rect: Rect, done: u64, total: u64) {
        let t = done as f32 / total.max(1) as f32;
        let mb = |b: u64| b / 1_000_000;
        let text = format!("Speech model: {} of {} MB ({:.0}%)", mb(done), mb(total), t * 100.0);
        ui.painter().text(rect.min + vec2(4.0, 2.0), Align2::LEFT_TOP, text, semibold(11.0), slate(0.9));
        let bar = Rect::from_min_size(rect.min + vec2(0.0, 22.0), vec2(rect.width(), 8.0));
        ui.painter().rect_filled(bar, 4.0, white(0.08));
        let fill = Rect::from_min_size(bar.min, vec2((bar.width() * t).max(8.0), 8.0));
        ui.painter().rect_filled(fill, 4.0, self.highlight());
    }

    // ---- bottom ----

    fn dock(&mut self, ui: &mut Ui, rect: Rect) {
        ui.painter().rect_filled(rect, 21.0, white(0.065));
        let highlight = self.highlight();
        if self.song.is_none() {
            return row(ui, rect.shrink2(vec2(16.0, 0.0)), |ui| {
                let text = self.status_or("Ready").to_string();
                let color = if self.problem { Color32::from_rgb(252, 165, 165) } else { slate(0.75) };
                one_line(ui, &text, semibold(11.5), color);
            });
        }
        let bar = Rect::from_min_max(rect.min + vec2(16.0, 10.0), pos2(rect.right() - 16.0, rect.top() + 26.0));
        self.progress_bar(ui, bar);

        let buttons = Rect::from_min_max(pos2(rect.left() + 10.0, bar.bottom() + 4.0), rect.max - vec2(10.0, 6.0));
        let session = self.matching_session().cloned();
        let has_lyrics = self.song.as_ref().is_some_and(|s| s.synced().is_some());
        let capsule = row_right(ui, buttons, |ui| {
            ui.spacing_mut().item_spacing.x = 1.0;
            ui.add_enabled_ui(has_lyrics, |ui| {
                let quiet = |t| Pill { fill: Color32::TRANSPARENT, hover: white(0.14), ..Pill::new(t) }.font(11.0).height(24.0);
                if quiet("+0.5s").show(ui).on_hover_text("Lyrics are late: show them sooner (→)").clicked() {
                    self.nudge(0.5);
                }
                let nudge = self.song.as_ref().map_or(0.0, |s| s.nudge);
                let text = if nudge == 0.0 { "0.0s".to_string() } else { format!("{nudge:+.1}s") };
                let mut badge = quiet(&text);
                badge.color = highlight;
                if badge.show(ui).on_hover_text("Timing correction for this song. Click to reset").clicked() {
                    self.set_nudge(0.0);
                }
                if quiet("-0.5s").show(ui).on_hover_text("Lyrics are early: show them later (←)").clicked() {
                    self.nudge(-0.5);
                }
            });
            ui.min_rect()
        });
        let left = Rect::from_min_max(buttons.min, pos2(capsule.left() - 8.0, buttons.bottom()));
        row(ui, left, |ui| {
            ui.spacing_mut().item_spacing.x = 3.0;
            let paused = self.paused_at.is_some();
            let follows = self.song.as_ref().is_some_and(|s| s.player.is_some());
            if let Some(s) = &session {
                let tip = format!("Previous song in {}", s.app_name());
                if icon_button(ui, Icon::Previous, 26.0, &tip, None).clicked() {
                    self.player_command(Command::Previous(s.app.clone()));
                }
            }
            let what = if follows { "" } else { " the lyrics" };
            let (icon, tip) = if paused { (Icon::Play, "Play") } else { (Icon::Pause, "Pause") };
            if icon_button(ui, icon, 30.0, &format!("{tip}{what} (Space)"), None).clicked() {
                self.toggle_pause();
            }
            if let Some(s) = &session {
                let tip = format!("Next song in {}", s.app_name());
                if icon_button(ui, Icon::Next, 26.0, &tip, None).clicked() {
                    self.player_command(Command::Next(s.app.clone()));
                }
            }
            ui.add_space(5.0);
            let color = if self.problem { Color32::from_rgb(252, 165, 165) } else { slate(0.72) };
            let text = self.status.clone();
            one_line(ui, &text, semibold(11.0), color).on_hover_text(text);
        });
    }

    fn progress_bar(&mut self, ui: &mut Ui, rect: Rect) {
        let now = self.shown_position();
        let time = |t: f64| format_timestamp(t);
        let font = semibold(10.5);
        let p = ui.painter().clone();
        let left = p.text(rect.left_center(), Align2::LEFT_CENTER, time(now), font.clone(), slate(0.9));
        let Some(total) = self.duration() else { return };
        let right = p.text(rect.right_center(), Align2::RIGHT_CENTER, time(total), font, slate(0.6));
        let bar = Rect::from_min_max(
            pos2(rect.left() + left.width().max(28.0) + 8.0, rect.center().y - 2.0),
            pos2(right.left() - 8.0, rect.center().y + 2.0),
        );
        let hit = ui.interact(bar.expand2(vec2(0.0, 7.0)), Id::unique("seek"), Sense::click_and_drag());
        let label = "Song position";
        hit.widget_info(|| WidgetInfo::slider(true, now, label));
        let at = |x: f32| ((x - bar.left()) / bar.width()).clamp(0.0, 1.0) as f64 * total;
        let mut shown = now;
        if let Some(pos) = hit.interact_pointer_pos().filter(|_| hit.dragged() || hit.clicked()) {
            shown = at(pos.x);
            ui.data_mut(|d| d.insert_temp(hit.id, shown));
        }
        if hit.clicked() || hit.drag_stopped() {
            let target = ui.data_mut(|d| d.get_temp::<f64>(hit.id)).unwrap_or(now);
            self.jump_to(target);
        }
        let x = bar.left() + bar.width() * (shown / total).clamp(0.0, 1.0) as f32;
        p.rect_filled(bar, 2.0, white(0.14));
        p.rect_filled(Rect::from_min_max(bar.min, pos2(x, bar.bottom())), 2.0, self.highlight());
        if hit.hovered() || hit.dragged() {
            p.circle_filled(pos2(x, bar.center().y), 6.0, Color32::WHITE);
            if let Some(pos) = hit.hover_pos() {
                let moves_player = self.song.as_ref().is_some_and(|s| s.player.is_some());
                let what = if moves_player { "" } else { "Lyrics to " };
                hit.on_hover_cursor(CursorIcon::PointingHand)
                    .on_hover_text_at_pointer(format!("{what}{}", time(at(pos.x))));
            }
        }
    }

    // ---- lyrics ----

    fn lyrics_view(&mut self, ui: &mut Ui) {
        let rect = ui.max_rect();
        let Some(song) = &self.song else { return self.welcome(ui) };
        match &song.lyrics {
            Lyrics::Loading => {
                ui.ctx().request_repaint();
                let c = rect.center();
                ui.put(Rect::from_center_size(c - vec2(0.0, 14.0), Vec2::splat(26.0)), Spinner::new().size(24.0).color(self.highlight()));
                ui.painter().text(c + vec2(0.0, 18.0), Align2::CENTER_CENTER, "Fetching lyrics...", semibold(13.0), slate(0.8));
            }
            Lyrics::Failed(e) => {
                let e = e.clone();
                self.notice(ui, &e, "Check your connection, then try again.", true);
            }
            Lyrics::Ready(l) if l.is_synced() => self.synced_lyrics(ui, rect),
            Lyrics::Ready(l) if l.instrumental => {
                self.notice(ui, "♪  Instrumental", "This song has no words.", false);
            }
            Lyrics::Ready(l) if l.has_lyrics() => {
                let text = l.plain_lyrics.clone();
                let size = self.theme.lyric_font_size as f32 - 3.0;
                ScrollArea::vertical().auto_shrink(false).show(ui, |ui| {
                    hint(ui, "These lyrics have no timing, so they do not scroll by themselves.");
                    ui.add_space(6.0);
                    let text = RichText::new(text).font(semibold(size)).color(white(0.88)).line_height(Some(size * 1.6));
                    ui.add(Label::new(text).wrap().selectable(true));
                    ui.add_space(20.0);
                });
            }
            Lyrics::Ready(_) => {
                self.notice(ui, "No lyrics found", "You can search for another version of the song.", true);
            }
        }
    }

    fn notice(&mut self, ui: &mut Ui, title: &str, text: &str, search: bool) {
        ui.vertical_centered(|ui| {
            ui.add_space((ui.available_height() * 0.5 - 60.0).max(10.0));
            ui.label(RichText::new(title).font(bold(17.0)));
            ui.label(RichText::new(text).font(regular(12.5)).color(slate(0.75)));
            if search {
                ui.add_space(10.0);
                if Pill::new("Try again").show(ui).clicked() {
                    self.load_details(false);
                }
                ui.add_space(2.0);
                if Pill::new("Search lyrics").accent(self.highlight()).show(ui).clicked() {
                    self.open_picker(false);
                }
            }
        });
    }

    fn welcome(&mut self, ui: &mut Ui) {
        let playing = self.playing_session().cloned();
        ui.vertical_centered(|ui| {
            ui.add_space((ui.available_height() * 0.5 - 110.0).max(10.0));
            let (r, _) = ui.allocate_exact_size(Vec2::splat(64.0), Sense::hover());
            ui.painter().circle_filled(r.center(), 32.0, tint(self.highlight(), 0.18));
            draw_icon(ui.painter(), r.center(), 34.0, Icon::Wave, self.highlight());
            ui.add_space(8.0);
            ui.label(RichText::new("Hear a song? See its lyrics.").font(bold(18.0)));
            let text = "Spot listens to your PC's sound, not your microphone.";
            ui.label(RichText::new(text).font(regular(12.5)).color(slate(0.75)));
            ui.add_space(14.0);
            if self.is_listening() {
                return;
            }
            if let Some(s) = playing {
                let mut title = s.media.title.clone();
                if title.chars().count() > 42 {
                    title = title.chars().take(41).collect::<String>() + "…";
                }
                let label = format!("Show lyrics for \"{title}\"");
                let resp = Pill::new(&label).accent(self.highlight()).height(32.0).show(ui);
                if resp.on_hover_text(format!("Use the song {} reports, without listening", s.app_name())).clicked() {
                    self.show_from_player(&s, None);
                }
                ui.add_space(4.0);
            }
            if Pill::new("Search for a song").show(ui).clicked() {
                self.open_picker(false);
            }
            ui.add_space(2.0);
            if Pill::new("Try the demo").show(ui).clicked() {
                self.play_demo();
            }
        });
    }

    fn synced_lyrics(&mut self, ui: &mut Ui, rect: Rect) {
        let active = self.active_line();
        let position = self.position();
        // Bigger words in a bigger window, so they can be read from across the room.
        let room = (rect.width() / 640.0).min(rect.height() / 480.0).clamp(1.0, 1.9);
        let size = (self.theme.lyric_font_size as f32 * room).round();
        let highlight = self.highlight();
        let lines = match self.song.as_ref().and_then(|s| s.synced()) {
            Some(l) => l.synced_lines.clone(),
            None => return,
        };
        let painter = ui.painter().with_clip_rect(rect);
        let width = rect.width() - 20.0;
        let gap = size * 0.72;
        let mut tops = Vec::with_capacity(lines.len());
        let mut y = 0.0;
        let galleys: Vec<_> = lines
            .iter()
            .map(|l| {
                let text = if l.text.is_empty() { "♪" } else { &l.text };
                let g = painter.layout(text.into(), bold(size), Color32::PLACEHOLDER, width);
                tops.push(y);
                y += g.size().y + gap;
                g
            })
            .collect();
        let total = y;

        // Scrolling: the wheel takes over for three seconds, then the song leads again.
        let now = ui.input(|i| i.time);
        let anchor = rect.height() * 0.40;
        let centre = |i: usize| tops[i] + galleys[i].size().y / 2.0 - anchor;
        let target = active.map_or(-anchor + size, centre);
        let hovered = ui.rect_contains_pointer(rect);
        let wheel = if hovered { ui.input(|i| i.smooth_scroll_delta.y) } else { 0.0 };
        let s = &mut self.scroll;
        if wheel != 0.0 {
            s.offset = (s.offset - wheel).clamp(-anchor, (total - anchor).max(0.0));
            s.manual_until = monotonic() + 3.0;
            s.to = f32::NAN;
        } else if monotonic() >= s.manual_until {
            if s.to != target {
                // Glide from where it is now. A new song starts in place.
                (s.from, s.to, s.start) = (s.offset, target, now);
            }
            let t = ((now - s.start) / 0.32).clamp(0.0, 1.0) as f32;
            let ease = 1.0 - (1.0 - t).powi(3);
            s.offset = egui::lerp(s.from..=s.to, ease);
            if t < 1.0 {
                ui.ctx().request_repaint();
            }
        }
        let offset = self.scroll.offset;
        let browsing = monotonic() < self.scroll.manual_until;

        let mut jump = None;
        for (i, galley) in galleys.into_iter().enumerate() {
            let top = rect.top() + tops[i] - offset;
            let h = galley.size().y;
            if top + h < rect.top() || top > rect.bottom() {
                continue;
            }
            let area = Rect::from_min_size(pos2(rect.left(), top - gap / 2.0), vec2(rect.width(), h + gap));
            let resp = ui.interact(area.intersect(rect), Id::unique(("line", i)), Sense::click());
            let label = &lines[i].text;
            resp.widget_info(|| WidgetInfo::labeled(Role::Button, true, label));
            let is_active = active == Some(i);
            let distance = active.map_or(i as f32 + 1.0, |a| (i as f32 - a as f32).abs());
            let mut alpha = match is_active {
                true => 1.0,
                _ if browsing => 0.62,
                _ => (0.50 - 0.05 * distance).max(0.24),
            };
            if resp.hovered() {
                alpha = alpha.max(0.8);
                ui.painter().with_clip_rect(rect).rect_filled(area.shrink2(vec2(0.0, 2.0)), 10.0, white(0.05));
            }
            // Fade out towards the top and bottom edge.
            let middle = top + h / 2.0;
            let edge = (middle - rect.top()).min(rect.bottom() - middle);
            alpha *= (edge / 42.0).clamp(0.0, 1.0);
            let glow = ui.ctx().animate_bool_with_time(Id::unique(("on", i)), is_active, 0.18);
            let color = white(alpha).lerp_to_gamma(white(alpha.max(0.98 * (edge / 30.0).clamp(0.0, 1.0))), glow);
            painter.galley(pos2(rect.left() + 10.0, top), galley, color);
            if is_active && !browsing {
                // A thin line shows how far through the line the song is.
                let end = lines.get(i + 1).map(|n| n.time_sec).or(self.duration()).unwrap_or(lines[i].time_sec + 5.0);
                let length = (end - lines[i].time_sec).clamp(0.5, 60.0);
                let t = ((position - lines[i].time_sec) / length).clamp(0.0, 1.0) as f32;
                let y = top + h + 4.0;
                let bar = |w: f32| Rect::from_min_size(pos2(rect.left() + 10.0, y), vec2(w, 2.5));
                painter.rect_filled(bar(64.0), 1.2, white(0.12));
                painter.rect_filled(bar(64.0 * t), 1.2, highlight);
            }
            if resp.clicked() {
                jump = Some(lines[i].time_sec);
            }
            let moves_player = self.song.as_ref().is_some_and(|s| s.player.is_some());
            resp.context_menu(|ui| {
                if menu_item(ui, "Copy this line") {
                    ui.ctx().copy_text(lines[i].text.clone());
                    self.say("Line copied");
                }
                let text = if moves_player { "Play from here" } else { "This line is playing now" };
                if menu_item(ui, text) {
                    jump = Some(lines[i].time_sec);
                }
            });
        }
        if let Some(t) = jump {
            self.jump_to(t + 0.01);
        }
    }

    // ---- history ----

    fn panel_head(&mut self, ui: &mut Ui, title: &str, add: impl FnOnce(&mut Self, &mut Ui)) {
        ui.horizontal(|ui| {
            if icon_button(ui, Icon::Back, 26.0, "Back to the lyrics (Esc)", None).clicked() {
                self.view = View::Lyrics;
            }
            ui.label(RichText::new(title).font(bold(15.0)));
            ui.with_layout(Layout::right_to_left(Align::Center), |ui| add(self, ui));
        });
        ui.add_space(2.0);
    }

    fn history_view(&mut self, ui: &mut Ui) {
        let highlight = self.highlight();
        self.panel_head(ui, "History", |app, ui| {
            if app.history.entries.is_empty() {
                return;
            }
            if app.confirm_clear {
                if Pill::new("Clear all").accent(RED).show(ui).on_hover_text("Favorites are kept").clicked() {
                    app.confirm_clear = false;
                    match app.history.clear() {
                        Ok(()) => app.say("History cleared. Favorites are kept"),
                        Err(e) => app.say(format!("Could not save: {e}")),
                    }
                }
                if Pill::new("Keep").show(ui).clicked() {
                    app.confirm_clear = false;
                }
            } else {
                if Pill::new("Clear").show(ui).clicked() {
                    app.confirm_clear = true;
                }
                if Pill::new("Export").show(ui).on_hover_text("Save as a spreadsheet file in Downloads").clicked() {
                    app.export_history();
                }
            }
        });
        ui.horizontal(|ui| {
            let star = if self.favorites_only { Icon::StarFilled } else { Icon::Star };
            let width = ui.available_width() - 36.0;
            ui.add(
                TextEdit::singleline(&mut self.history_query)
                    .hint_text("Search songs, artists, albums")
                    .margin(vec2(12.0, 7.0))
                    .desired_width(width),
            );
            if icon_button(ui, star, 28.0, "Only favorites", self.favorites_only.then_some(highlight)).clicked() {
                self.favorites_only = !self.favorites_only;
            }
        });
        ui.add_space(4.0);
        let now = local_now();
        let shown: Vec<usize> = (0..self.history.entries.len())
            .filter(|i| {
                let e = &self.history.entries[*i];
                e.matches(&self.history_query) && (!self.favorites_only || e.favorite)
            })
            .collect();
        if shown.is_empty() {
            let text = match (self.history.entries.is_empty(), self.favorites_only) {
                (true, _) => "Songs you spot will be listed here.",
                (_, true) => "No favorites here. Press the star on a song to add one.",
                _ => "No songs match your search.",
            };
            ui.vertical_centered(|ui| {
                ui.add_space(60.0);
                ui.label(RichText::new(text).font(regular(13.0)).color(slate(0.7)));
            });
            return;
        }
        let (mut open, mut star, mut remove) = (None, None, None);
        let mut copy = None;
        ScrollArea::vertical().auto_shrink(false).show_rows(ui, 58.0, shown.len(), |ui, range| {
            for i in &shown[range] {
                let e = &self.history.entries[*i];
                let (rect, resp) = ui.allocate_exact_size(vec2(ui.available_width() - 8.0, 58.0), Sense::click());
                let name = e.display_name();
                resp.widget_info(|| WidgetInfo::labeled(Role::Button, true, &name));
                let hover = ui.rect_contains_pointer(rect);
                ui.painter().rect_filled(rect, 14.0, white(if hover { 0.095 } else { 0.055 }));
                let right = rect.shrink2(vec2(8.0, 0.0));
                let buttons = row_right(ui, right, |ui| {
                    ui.spacing_mut().item_spacing.x = 1.0;
                    if hover && icon_button(ui, Icon::Close, 26.0, "Remove", None).clicked() {
                        remove = Some(*i);
                    }
                    if hover || e.favorite {
                        let (icon, tip) = if e.favorite { (Icon::StarFilled, "Remove from favorites") } else { (Icon::Star, "Add to favorites") };
                        if icon_button(ui, icon, 26.0, tip, e.favorite.then_some(highlight)).clicked() {
                            star = Some(*i);
                        }
                    }
                    ui.min_rect()
                });
                let text = Rect::from_min_max(rect.min + vec2(14.0, 9.0), pos2(buttons.left() - 8.0, rect.bottom()));
                area(ui, text, |ui| {
                    ui.spacing_mut().item_spacing.y = 1.0;
                    one_line(ui, &e.title, bold(13.0), Color32::WHITE);
                    let detail = format!("{}  •  {}", e.artist, e.formatted_time(now));
                    one_line(ui, &detail, regular(11.5), slate(0.75));
                });
                let resp = resp.on_hover_cursor(CursorIcon::PointingHand);
                if resp.clicked() {
                    open = Some(*i);
                }
                let track = e.to_track();
                resp.context_menu(|ui| {
                    if menu_item(ui, "Show lyrics") {
                        open = Some(*i);
                    }
                    if menu_item(ui, "Copy song name") {
                        copy = Some(name.clone());
                    }
                    if menu_item(ui, "Find on Spotify") {
                        win::open(&lyrics::spotify_search_url(&track));
                    }
                    if menu_item(ui, "Find on YouTube") {
                        win::open(&lyrics::youtube_search_url(&track));
                    }
                });
            }
        });
        let saved = match (star, remove) {
            (Some(i), _) => self.history.toggle_favorite(i),
            (_, Some(i)) => self.history.remove(i),
            _ => Ok(()),
        };
        if let Err(e) = saved {
            self.say(format!("Could not save: {e}"));
        }
        if let Some(text) = copy {
            ui.ctx().copy_text(text);
            self.say("Copied");
        }
        if let Some(i) = open.filter(|_| star.is_none() && remove.is_none()) {
            self.open_history(i);
        }
    }

    // ---- lyrics search ----

    fn picker_view(&mut self, ui: &mut Ui) {
        let title = if self.picker.new_song { "Search for a song" } else { "Choose other lyrics" };
        self.panel_head(ui, title, |_, _| {});
        ui.horizontal(|ui| {
            let width = ui.available_width() - 74.0;
            let edit = ui.add(
                TextEdit::singleline(&mut self.picker.query)
                    .hint_text("Artist and song")
                    .margin(vec2(12.0, 7.0))
                    .desired_width(width),
            );
            if std::mem::take(&mut self.picker.focus) {
                edit.request_focus();
            }
            let enter = edit.lost_focus() && ui.input(|i| i.key_pressed(Key::Enter));
            if Pill::new("Search").accent(self.highlight()).show(ui).clicked() || enter {
                self.search_lyrics();
            }
        });
        ui.add_space(4.0);
        if self.picker.busy {
            ui.vertical_centered(|ui| {
                ui.add_space(50.0);
                ui.add(Spinner::new().size(24.0));
            });
            return;
        }
        if !self.picker.error.is_empty() {
            hint(ui, &self.picker.error.clone());
        } else if self.picker.results.is_empty() && self.picker.run > 0 && !self.picker.query.is_empty() {
            hint(ui, "Nothing found. Try fewer words.");
        }
        let mut pick = None;
        let count = self.picker.results.len();
        ScrollArea::vertical().auto_shrink(false).show_rows(ui, 52.0, count, |ui, range| {
            for i in range {
                let c = &self.picker.results[i];
                let (rect, resp) = ui.allocate_exact_size(vec2(ui.available_width() - 8.0, 52.0), Sense::click());
                resp.widget_info(|| WidgetInfo::labeled(Role::Button, true, c.summary()));
                ui.painter().rect_filled(rect, 14.0, white(if resp.hovered() { 0.11 } else { 0.055 }));
                let synced = c.result.is_synced();
                let kind = if synced { "Synced" } else if c.result.instrumental { "Instrumental" } else { "Plain" };
                let color = if synced { self.highlight() } else { slate(0.6) };
                let tag = ui.painter().text(rect.right_center() - vec2(14.0, 0.0), Align2::RIGHT_CENTER, kind, semibold(11.0), color);
                area(ui, Rect::from_min_max(rect.min + vec2(14.0, 7.0), pos2(tag.left() - 8.0, rect.bottom())), |ui| {
                    ui.spacing_mut().item_spacing.y = 1.0;
                    one_line(ui, &c.title, bold(13.0), Color32::WHITE);
                    let mut detail = c.artist.clone();
                    if let Some(d) = c.duration_sec {
                        detail += &format!("  •  {}", format_timestamp(d));
                    }
                    if !c.album.is_empty() {
                        detail += &format!("  •  {}", c.album);
                    }
                    one_line(ui, &detail, regular(11.5), slate(0.75));
                });
                if resp.on_hover_cursor(CursorIcon::PointingHand).clicked() {
                    pick = Some(i);
                }
            }
        });
        if let Some(i) = pick {
            self.use_candidate(i);
        }
    }

    // ---- theme and settings ----

    fn settings_tabs(&mut self, ui: &mut Ui) {
        self.panel_head(ui, "Settings", |app, ui| {
            for (view, name) in [(View::Theme, "Look"), (View::Settings, "General")] {
                let mut pill = Pill::new(name);
                if app.view == view {
                    pill = pill.accent(app.highlight());
                }
                if pill.show(ui).clicked() {
                    app.view = view;
                }
            }
        });
    }

    fn theme_view(&mut self, ui: &mut Ui) {
        self.settings_tabs(ui);
        let ctx = ui.ctx().clone();
        let mut changed = false;
        ScrollArea::vertical().auto_shrink(false).show(ui, |ui| {
            ui.set_width(ui.available_width() - 10.0);
            heading(ui, "THEME");
            let width = (ui.available_width() - 16.0) / 3.0;
            Grid::new("presets").spacing(vec2(8.0, 8.0)).show(ui, |ui| {
                for (i, p) in PRESETS.iter().enumerate() {
                    let (r, resp) = ui.allocate_exact_size(vec2(width, 52.0), Sense::click());
                    let on = self.theme.preset == p.key;
                    resp.widget_info(|| WidgetInfo::selected(Role::RadioButton, true, on, p.name));
                    let c = |(r, g, b): (u8, u8, u8)| Color32::from_rgb(r, g, b);
                    let mut mesh = Mesh::default();
                    for (corner, color) in [(r.left_top(), p.primary), (r.right_top(), p.base), (r.right_bottom(), p.secondary), (r.left_bottom(), p.base)] {
                        mesh.colored_vertex(corner, c(color));
                    }
                    mesh.add_triangle(0, 1, 2);
                    mesh.add_triangle(0, 2, 3);
                    ui.painter().add(mesh);
                    let accent = parse_hex(p.accent).map_or(Color32::WHITE, c);
                    ui.painter().circle_filled(r.left_top() + vec2(13.0, 14.0), 4.5, accent);
                    ui.painter().text(r.left_bottom() + vec2(9.0, -7.0), Align2::LEFT_BOTTOM, p.name, semibold(10.5), TEXT);
                    let border = if on { Stroke::new(2.0, accent) } else { Stroke::new(1.0, white(0.12)) };
                    ui.painter().rect_stroke(r, 0.0, border, StrokeKind::Inside);
                    if resp.on_hover_cursor(CursorIcon::PointingHand).clicked() {
                        self.theme.preset = p.key.into();
                        self.theme.accent_color = p.accent.into();
                        changed = true;
                    }
                    if i % 3 == 2 {
                        ui.end_row();
                    }
                }
            });
            heading(ui, "ACCENT");
            ui.horizontal(|ui| {
                for hex in ACCENT_SWATCHES {
                    let (r, g, b) = parse_hex(hex).unwrap();
                    let (rect, resp) = ui.allocate_exact_size(Vec2::splat(28.0), Sense::click());
                    let on = self.theme.accent_color.eq_ignore_ascii_case(hex);
                    resp.widget_info(|| WidgetInfo::selected(Role::RadioButton, true, on, hex));
                    ui.painter().circle_filled(rect.center(), 10.0, Color32::from_rgb(r, g, b));
                    if on {
                        ui.painter().circle_stroke(rect.center(), 13.0, Stroke::new(2.0, Color32::WHITE));
                    }
                    if resp.on_hover_cursor(CursorIcon::PointingHand).clicked() {
                        self.theme.accent_color = hex.into();
                        changed = true;
                    }
                }
                let (r, g, b) = self.theme.accent();
                let mut rgb = [r, g, b];
                if ui.color_edit_button_srgb(&mut rgb).on_hover_text("Any color").changed() {
                    self.theme.accent_color = format!("#{:02X}{:02X}{:02X}", rgb[0], rgb[1], rgb[2]);
                    changed = true;
                }
            });
            heading(ui, "WINDOW");
            let accent = self.accent;
            changed |= toggle(ui, &mut self.theme.dynamic_cover_tint, "Match the cover art", "Colors follow the song that is playing", accent);
            let mut v = self.theme.background_opacity as f64;
            if slider(ui, &mut v, 55.0..=100.0, 1.0, "Background opacity", |v| format!("{v:.0}%"), accent) {
                self.theme.background_opacity = v as i64;
                changed = true;
            }
            let mut v = self.theme.lyric_font_size as f64;
            if slider(ui, &mut v, 15.0..=26.0, 1.0, "Lyrics size", |v| format!("{v:.0}"), accent) {
                self.theme.lyric_font_size = v as i64;
                changed = true;
            }
            let mut v = self.settings.overlay_scale as f64;
            if slider(ui, &mut v, 0.8..=2.0, 0.05, "Overlay size", |v| format!("{:.0}%", v * 100.0), accent) {
                self.settings.overlay_scale = v as f32;
                self.settings_changed();
            }
            ui.add_space(16.0);
        });
        if changed {
            self.theme_changed(&ctx);
        }
    }

    fn settings_view(&mut self, ui: &mut Ui) {
        self.settings_tabs(ui);
        let ctx = ui.ctx().clone();
        let accent = self.accent;
        ScrollArea::vertical().auto_shrink(false).show(ui, |ui| {
            ui.set_width(ui.available_width() - 10.0);
            heading(ui, "HOTKEYS");
            for (id, name) in HOTKEYS {
                self.hotkey_row(ui, id, name);
            }
            soft_line(ui);
            heading(ui, "FINDING SONGS");
            let mut changed = false;
            changed |= slider(ui, &mut self.settings.capture_duration, 4.0..=12.0, 0.5, "Listening time", |v| format!("{v:.1} s"), accent);
            hint(ui, "Most songs are found after 4 seconds. The full time is only used when that fails.");
            let mut auto = self.settings.auto_spot;
            if toggle(ui, &mut auto, "Auto-spot", "When a song ends, find the next one", accent) {
                self.set_auto_spot(auto);
            }
            changed |= toggle(ui, &mut self.settings.follow_player, "Follow the media player", "Show lyrics for whatever Spotify, a browser or another player reports, without listening", accent);
            changed |= toggle(ui, &mut self.settings.auto_media_sync, "Keep in step with the player", "Pause, skip and jump together with it, and ask it for the song before listening", accent);
            changed |= toggle(ui, &mut self.settings.vocal_fallback_enabled, "Match by sung words", "When Shazam does not know a song, listen to its words instead. Runs on your PC", accent);
            if self.settings.vocal_fallback_enabled {
                changed |= self.model_row(ui);
            }
            soft_line(ui);
            heading(ui, "GAMES");
            let mut on = self.settings.auto_game_overlay;
            if toggle(ui, &mut on, "Overlay in games", "Opens by itself when a game below is in front, and closes after it", accent) {
                self.set_game_overlay(&ctx, on);
            }
            if self.settings.auto_game_overlay || !self.settings.game_profiles.is_empty() {
                self.game_rows(ui);
            }
            soft_line(ui);
            heading(ui, "WINDOWS");
            changed |= toggle(ui, &mut self.settings.notifications, "Notifications", "Show the song when this window is hidden or covered", accent);
            let mut start = self.starts_with_windows;
            if toggle(ui, &mut start, "Start with Windows", "Opens quietly in the tray", accent) {
                match win::set_start_with_windows(start) {
                    Ok(()) => self.starts_with_windows = start,
                    Err(e) => self.say(format!("Windows did not allow it: {e}")),
                }
            }
            ui.add_space(6.0);
            ui.horizontal_wrapped(|ui| {
                for (desktop, name) in [(true, "Add desktop shortcut"), (false, "Add to Start menu")] {
                    if Pill::new(name).show(ui).clicked() {
                        match win::create_shortcut(desktop) {
                            Ok(()) => self.say("Shortcut added"),
                            Err(e) => self.say(format!("Could not add the shortcut: {e}")),
                        }
                    }
                }
                if Pill::new("Open data folder").show(ui).clicked() {
                    win::open(&crate::store::data_dir().to_string_lossy());
                }
            });
            soft_line(ui);
            heading(ui, "KEYS IN THIS WINDOW");
            for (key, what) in [
                ("Space", "Play or pause"),
                ("← and →", "Shift the lyrics by half a second"),
                ("Click a line", "Jump there, or mark it as playing now"),
                ("Esc", "Go back or stop listening"),
                ("Drop an .lrc file", "Use your own lyrics"),
            ] {
                ui.horizontal(|ui| {
                    ui.add_sized([130.0, 16.0], Label::new(RichText::new(key).font(semibold(11.5)).color(white(0.9))).halign(Align::LEFT));
                    ui.label(RichText::new(what).font(regular(11.5)).color(slate(0.75)));
                });
            }
            soft_line(ui);
            heading(ui, "ABOUT");
            hint(ui, &format!("LyricsLarper {APP_VERSION} for Rust. A rewrite of the original LyricsLarper by Leoriodo, used under the MIT License. Lyrics come from LRCLIB and other public services."));
            ui.add_space(4.0);
            ui.horizontal_wrapped(|ui| {
                let label = if self.checking_release { "Checking..." } else { "Check the original for news" };
                if Pill::new(label).show(ui).clicked() && !self.checking_release {
                    self.check_release();
                }
                if Pill::new("Original project").show(ui).clicked() {
                    win::open(net::RELEASES_URL);
                }
                if Pill::new("Quit").accent(RED).show(ui).clicked() {
                    self.quit(&ctx);
                }
            });
            match &self.release {
                Some(Ok(v)) if win::is_newer(v, APP_VERSION) => {
                    hint(ui, &format!("The original app has a newer version, {v}. It does not update this one."));
                }
                Some(Ok(v)) => hint(ui, &format!("The original app is at version {v}. This one matches it.")),
                Some(Err(_)) => hint(ui, "Could not check right now."),
                None => {}
            }
            ui.add_space(16.0);
            if changed {
                self.settings_changed();
            }
        });
    }

    fn game_rows(&mut self, ui: &mut Ui) {
        let ctx = ui.ctx().clone();
        let accent = self.accent;
        let (mut changed, mut remove) = (None, None);
        for i in 0..self.settings.game_profiles.len() {
            let p = &mut self.settings.game_profiles[i];
            ui.add_space(4.0);
            card(ui, 12, white(0.04), 10.0, |ui| {
                let name = p.label().to_string();
                let note = if self.game.as_ref() == Some(&p.process_name) { "In front now" } else { "" };
                if toggle(ui, &mut p.enabled, &name, note, accent) {
                    changed = Some(i);
                }
                ui.horizontal_wrapped(|ui| {
                    let resp = Pill::new("Position").show(ui).on_hover_text("Where the overlay goes. In the game you can also drag it when click-through is off");
                    Popup::menu(&resp).show(|ui| {
                        ui.set_min_width(150.0);
                        for (spot, text) in games::SPOTS {
                            if menu_item(ui, text) {
                                changed = Some(i);
                                self.picked_spot = Some((i, spot));
                            }
                        }
                    });
                    let mut ghost = Pill::new("Click-through");
                    if p.click_through {
                        ghost = ghost.accent(accent);
                    }
                    if ghost.show(ui).on_hover_text("Mouse clicks go to the game").clicked() {
                        p.click_through = !p.click_through;
                        changed = Some(i);
                    }
                    if Pill::new("Remove").show(ui).clicked() {
                        remove = Some(i);
                    }
                });
            });
        }
        if let Some((i, spot)) = self.picked_spot.take() {
            let [x, y] = self.overlay_spot(&ctx, spot);
            let p = &mut self.settings.game_profiles[i];
            (p.overlay_x, p.overlay_y) = (x, y);
            let text = format!("Overlay position saved for {}", p.label());
            self.say(text);
        }
        if let Some(i) = remove {
            self.settings.game_profiles.remove(i);
            self.settings_changed();
        } else if let Some(i) = changed {
            self.profile_changed(&ctx, i);
        }
        if changed.is_some() || remove.is_some() {
            self.update_game(&ctx);
        }

        ui.add_space(6.0);
        let mut add = None;
        ui.horizontal(|ui| {
            let resp = Pill::new("Add a running game").show(ui);
            Popup::menu(&resp).show(|ui| {
                ui.set_min_width(230.0);
                let programs = ui.data_mut(|d| {
                    let id = Id::unique("programs");
                    let (at, list): (f64, Vec<(String, String)>) = d.get_temp(id).unwrap_or((-10.0, vec![]));
                    if monotonic() - at < 3.0 {
                        return list;
                    }
                    let list = games::open_programs();
                    d.insert_temp(id, (monotonic(), list.clone()));
                    list
                });
                if programs.is_empty() {
                    hint(ui, "Start the game first");
                }
                ScrollArea::vertical().max_height(260.0).show(ui, |ui| {
                    for (name, title) in programs {
                        let title: String = title.chars().take(34).collect();
                        if menu_item(ui, &format!("{} · {title}", stem(&name))) {
                            add = Some(name);
                        }
                    }
                });
            });
            let field = TextEdit::singleline(&mut self.new_game).hint_text("or type game.exe").desired_width(140.0);
            let entered = ui.add(field).lost_focus() && ui.input(|i| i.key_pressed(Key::Enter));
            if entered || Pill::new("Add").show(ui).clicked() {
                add = Some(std::mem::take(&mut self.new_game));
            }
        });
        if let Some(name) = add {
            self.add_game(&ctx, &name);
        }
        hint(ui, "Works with games in a window or borderless window. Exclusive full screen hides other windows.");
    }

    fn hotkey_row(&mut self, ui: &mut Ui, id: i32, name: &str) {
        let recording = self.recording_hotkey == Some(id);
        ui.horizontal(|ui| {
            ui.set_min_height(27.0);
            ui.label(RichText::new(name).font(semibold(12.5)).color(white(0.92)));
            ui.with_layout(Layout::right_to_left(Align::Center), |ui| {
                let text = if recording { "Press the keys...".into() } else { hotkey::pretty(self.hotkey_text(id)) };
                let mut pill = Pill::new(&text);
                if recording {
                    pill = pill.accent(self.accent);
                }
                if pill.show(ui).on_hover_text("Click, then press the new keys. Esc cancels").clicked() {
                    self.record_hotkey((!recording).then_some(id));
                }
            });
        });
        if recording && id != 1 {
            hint(ui, "Backspace turns this hotkey off.");
        }
        if let Some((_, why)) = self.hotkey_errors.iter().find(|(i, _)| *i == id) {
            ui.label(RichText::new(why).font(regular(11.0)).color(Color32::from_rgb(252, 165, 165)));
        }
    }

    fn model_row(&mut self, ui: &mut Ui) -> bool {
        let mut changed = false;
        ui.horizontal(|ui| {
            for (size, name) in [("tiny", "Fast"), ("base", "Balanced"), ("small", "Best")] {
                let mut pill = Pill::new(name);
                if self.settings.vocal_model_size == size {
                    pill = pill.accent(self.accent);
                }
                let tip = format!("{} MB", whisper::download_megabytes(size));
                if pill.show(ui).on_hover_text(tip).clicked() {
                    self.settings.vocal_model_size = size.into();
                    changed = true;
                }
            }
            let size = self.settings.vocal_model_size.clone();
            ui.with_layout(Layout::right_to_left(Align::Center), |ui| {
                if self.model_job.as_ref().is_some_and(Job::is_running) {
                    if Pill::new("Cancel download").show(ui).clicked() {
                        if let Some(j) = &self.model_job {
                            j.cancel();
                        }
                        self.download = None;
                    }
                } else if whisper::is_downloaded(&size) {
                    ui.label(RichText::new("Ready").font(semibold(11.5)).color(self.accent));
                } else {
                    let label = format!("Download {} MB", whisper::download_megabytes(&size));
                    if Pill::new(&label).show(ui).clicked() {
                        self.download_model();
                    }
                }
            });
        });
        changed
    }

    // ---- overlay ----

    fn draw_overlay(&mut self, ui: &mut Ui, full: Rect) {
        let ctx = ui.ctx().clone();
        let k = self.settings.overlay_scale;
        let highlight = self.highlight();
        let drag = ui.interact(full, Id::unique("overlay"), Sense::click_and_drag());
        if drag.drag_started_by(PointerButton::Primary) {
            ctx.send_viewport_cmd(ViewportCommand::StartDrag);
        }
        if drag.double_clicked() {
            self.set_overlay(&ctx, false);
            return;
        }
        let hover = ui.rect_contains_pointer(full) && !self.click_through;
        let inner = full.shrink2(vec2(20.0 * k, 12.0 * k));
        let p = ui.painter().with_clip_rect(full);

        let name = self.song.as_ref().map_or("LyricsLarper".into(), |s| s.track.display_name());
        let meta = if self.is_listening() || self.problem || self.song.is_none() {
            self.status_or(&name).to_string()
        } else {
            name
        };
        let controls = if hover { 210.0 } else { 0.0 };
        let clip = |text: &str, font: FontId, color: Color32, width: f32| {
            let mut job = text::LayoutJob::simple_singleline(text.into(), font, color);
            job.wrap = text::TextWrapping::truncate_at_width(width);
            p.layout_job(job)
        };
        let g = clip(&meta, semibold(11.0 * k), tint(highlight, 0.9), inner.width() - controls);
        p.galley(inner.min, g, TEXT);

        let lines = self.song.as_ref().and_then(|s| s.synced()).map(|l| &l.synced_lines);
        let (current, next) = match (lines, self.active_line()) {
            (Some(l), Some(i)) => (
                l[i].text.clone(),
                l[i + 1..].iter().find(|n| !n.text.is_empty()).map_or(String::new(), |n| n.text.clone()),
            ),
            (Some(l), None) => ("♪".into(), l.first().map_or(String::new(), |n| n.text.clone())),
            _ => {
                let text = match self.song.as_ref().map(|s| &s.lyrics) {
                    None => format!("Press {} to spot a song", hotkey::pretty(&self.settings.identify_hotkey)),
                    Some(Lyrics::Loading) => "Fetching lyrics...".into(),
                    Some(Lyrics::Ready(l)) if l.instrumental => "♪  Instrumental".into(),
                    Some(Lyrics::Ready(l)) if l.has_lyrics() => "Open the window to read the lyrics".into(),
                    _ => "No lyrics found".into(),
                };
                (text, String::new())
            }
        };
        let current = if current.is_empty() { "♪".into() } else { current };
        // Long lines shrink a little before they are cut.
        let mut size = 21.0 * k;
        while size > 15.0 * k && p.layout_no_wrap(current.clone(), bold(size), TEXT).size().x > inner.width() {
            size -= k;
        }
        let mut job = text::LayoutJob::simple(current, bold(size), Color32::WHITE, inner.width());
        job.wrap.max_rows = 2;
        let g = p.layout_job(job);
        // A line that needs two rows takes the place of the next line.
        let two_rows = g.rows.len() > 1;
        let y = inner.top() + if two_rows { 52.0 } else { 42.0 } * k - g.size().y / 2.0;
        // A soft shadow keeps the words readable on a see-through background.
        p.galley_with_override_text_color(pos2(inner.left() + 1.0, y + 1.5), g.clone(), Color32::from_black_alpha(130));
        p.galley(pos2(inner.left(), y), g, TEXT);
        if !two_rows {
            let g = clip(&next, semibold(14.0 * k), white(0.58), inner.width());
            p.galley(pos2(inner.left(), inner.top() + 66.0 * k), g, TEXT);
        }

        if let Some(total) = self.likely_duration() {
            let t = (self.shown_position() / total).min(1.0) as f32;
            let bar = Rect::from_min_max(pos2(inner.left(), inner.bottom() - 2.0), pos2(inner.right(), inner.bottom() + 1.0));
            p.rect_filled(bar, 1.5, white(0.10));
            p.rect_filled(Rect::from_min_size(bar.min, vec2(bar.width() * t, 3.0)), 1.5, tint(highlight, 0.9));
        }
        if self.is_listening() {
            let w = inner.width() * self.level;
            p.rect_filled(Rect::from_min_size(pos2(inner.left(), inner.bottom() - 2.0), vec2(w, 3.0)), 1.5, RED);
        }
        if hover {
            let rect = Rect::from_min_size(pos2(full.left(), full.top() + 6.0), vec2(full.width() - 12.0, 28.0));
            row_right(ui, rect, |ui| {
                ui.spacing_mut().item_spacing.x = 2.0;
                if icon_button(ui, Icon::Expand, 25.0, "Back to the full window", None).clicked() {
                    self.set_overlay(&ctx, false);
                }
                if icon_button(ui, Icon::Ghost, 25.0, "Click-through: the mouse ignores the overlay", None).clicked() {
                    self.set_click_through(&ctx, true);
                }
                let (icon, tip) = if self.is_listening() { (Icon::Close, "Cancel") } else { (Icon::Wave, "Spot song") };
                if icon_button(ui, icon, 25.0, tip, None).clicked() {
                    if self.is_listening() { self.cancel() } else { self.spot() }
                }
                if self.song.is_some() {
                    let (icon, tip) = if self.paused_at.is_some() { (Icon::Play, "Play") } else { (Icon::Pause, "Pause") };
                    if icon_button(ui, icon, 25.0, tip, None).clicked() {
                        self.toggle_pause();
                    }
                    for (text, by) in [("+0.5", 0.5), ("-0.5", -0.5)] {
                        if Pill::new(text).font(10.0).height(20.0).show(ui).clicked() {
                            self.nudge(by);
                        }
                    }
                }
            });
        }
    }

    // ---- banner ----

    /// A small window in the corner, for when Windows would hide a notification.
    pub fn draw_banner(&mut self, ctx: &Context) {
        let Some(b) = &self.banner else { return };
        let size = vec2(348.0, 86.0);
        let scale = ctx.pixels_per_point();
        let s = win::screens().first().copied().unwrap_or([0, 0, 1920, 1080]);
        let corner = pos2((s[0] + s[2]) as f32 / scale, (s[1] + s[3]) as f32 / scale);
        let builder = ViewportBuilder::default()
            .with_title("LyricsLarper song")
            .with_inner_size(size)
            .with_position(corner - size - vec2(16.0, 16.0))
            .with_decorations(false)
            .with_transparent(true)
            .with_resizable(false)
            .with_taskbar(false)
            .with_active(false)
            .with_window_level(WindowLevel::AlwaysOnTop);
        let (title, artist) = (b.title.clone(), b.artist.clone());
        let highlight = self.highlight();
        let art = self.song.as_ref().and_then(|s| s.art.as_ref()).map(|t| t.id());
        let backdrop = self.backdrop.as_ref().map(|(_, t)| t.id());
        let clicked = ctx.show_viewport_immediate(ViewportId::from_hash_of("banner"), builder, |ui, _| {
            let rect = ui.max_rect();
            let p = ui.painter();
            match backdrop {
                Some(id) => rounded_image(p, rect, 18.0, id, Color32::WHITE),
                None => {
                    p.rect_filled(rect, 18.0, Color32::from_rgb(17, 24, 39));
                }
            }
            p.rect_stroke(rect, 18.0, Stroke::new(1.0, white(0.14)), StrokeKind::Inside);
            let square = Rect::from_min_size(rect.min + vec2(13.0, 13.0), Vec2::splat(60.0));
            match art {
                Some(id) => rounded_image(p, square, 11.0, id, Color32::WHITE),
                None => {
                    p.rect_filled(square, 11.0, white(0.08));
                    draw_icon(p, square.center(), 28.0, Icon::Wave, highlight);
                }
            }
            let text = Rect::from_min_max(pos2(square.right() + 12.0, rect.top() + 18.0), rect.max - vec2(14.0, 0.0));
            area(ui, text, |ui| {
                one_line(ui, &title, bold(15.0), Color32::WHITE);
                one_line(ui, &artist, semibold(12.5), slate(0.9));
            });
            ui.interact(rect, Id::unique("banner"), Sense::click()).clicked()
        });
        if clicked {
            self.view = View::Lyrics;
            self.show(ctx);
        }
    }
}

/// Invisible handles along the window's edges.
fn resize_edges(ui: &mut Ui, full: Rect) {
    use viewport::ResizeDirection as D;
    const E: f32 = 6.0;
    const C: f32 = 14.0;
    let r = |x0: f32, y0: f32, x1: f32, y1: f32| Rect::from_min_max(pos2(x0, y0), pos2(x1, y1));
    let (l, t, rt, b) = (full.left(), full.top(), full.right(), full.bottom());
    for (rect, direction, cursor) in [
        (r(l + C, t, rt - C, t + 4.0), D::North, CursorIcon::ResizeNorth),
        (r(l + C, b - E, rt - C, b), D::South, CursorIcon::ResizeSouth),
        (r(l, t + C, l + E, b - C), D::West, CursorIcon::ResizeWest),
        (r(rt - E, t + C, rt, b - C), D::East, CursorIcon::ResizeEast),
        (r(l, t, l + C, t + C), D::NorthWest, CursorIcon::ResizeNorthWest),
        (r(rt - C, t, rt, t + C), D::NorthEast, CursorIcon::ResizeNorthEast),
        (r(l, b - C, l + C, b), D::SouthWest, CursorIcon::ResizeSouthWest),
        (r(rt - C, b - C, rt, b), D::SouthEast, CursorIcon::ResizeSouthEast),
    ] {
        let resp = ui.interact(rect, Id::unique(("edge", format!("{cursor:?}"))), Sense::drag()).on_hover_cursor(cursor);
        if resp.drag_started() {
            ui.ctx().send_viewport_cmd(ViewportCommand::BeginResize(direction));
        }
    }
}
