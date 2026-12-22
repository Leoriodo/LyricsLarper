//! Application state and behaviour. Drawing is in `ui.rs`.

use crate::hotkey::{HotkeyEvent, Hotkeys};
use crate::identify::{self, Event, Job, Shared};
use crate::lyrics::{self, LyricsCandidate};
use crate::media::{Command, MediaEvent, Observer, Session};
use crate::games::Watcher;
use crate::media_sync::{
    is_official, player_to_ask, track_from_media, Action, Active, MediaId, SkipTracker,
};
use crate::models::{active_line_index, nudge_for_target, playback_time, LyricsResult, TrackInfo};
use crate::store::*;
use crate::theme::ThemeConfig;
use crate::widgets::{self, Script};
use crate::win::{self, Window};
use crate::{monotonic, net};
use eframe::egui::{self, *};
use std::path::PathBuf;
use std::sync::mpsc::{self, Receiver, Sender};
use std::sync::{Arc, Mutex};
use tray_icon::menu::{CheckMenuItem, Menu, MenuEvent, MenuItem, PredefinedMenuItem};
use tray_icon::{MouseButton, MouseButtonState, TrayIcon, TrayIconBuilder, TrayIconEvent};

pub const NORMAL_SIZE: [f32; 2] = [490.0, 620.0];
pub const MIN_SIZE: [f32; 2] = [420.0, 440.0];
pub const OVERLAY_SIZE: [f32; 2] = [540.0, 128.0];

const SPOT: i32 = 1;
const CLICK_THROUGH: i32 = 2;
const OVERLAY: i32 = 3;
const PAUSE: i32 = 4;
const EARLIER: i32 = 5;
const LATER: i32 = 6;
pub const HOTKEYS: [(i32, &str); 6] = [
    (SPOT, "Spot a song"),
    (OVERLAY, "Overlay on or off"),
    (CLICK_THROUGH, "Overlay click-through"),
    (PAUSE, "Play or pause"),
    (EARLIER, "Lyrics half a second back"),
    (LATER, "Lyrics half a second ahead"),
];

pub enum Msg {
    Job(u64, Event),
    /// Another program came to the front.
    Front(String),
    Media(MediaEvent),
    Hotkey(HotkeyEvent),
    /// A tray menu item, by id.
    Menu(String),
    ShowWindow,
    Toast(String),
    Candidates(u64, Result<Vec<LyricsCandidate>, String>),
    Release(Result<String, String>),
}

/// Sends messages to the window from any thread and wakes it up.
#[derive(Clone)]
pub struct Mailbox {
    tx: Sender<Msg>,
    ctx: Context,
}

impl Mailbox {
    pub fn send(&self, msg: Msg) {
        let _ = self.tx.send(msg);
        self.ctx.request_repaint();
    }
}

#[derive(Debug, Clone, PartialEq)]
pub enum Lyrics {
    Loading,
    Ready(LyricsResult),
    Failed(String),
}

pub struct Song {
    pub track: TrackInfo,
    pub lyrics: Lyrics,
    /// Monotonic time that `track.match_offset` refers to.
    pub started_at: f64,
    pub nudge: f64,
    pub art: Option<TextureHandle>,
    /// The player this song's position is read from, when it came from a media player.
    pub player: Option<String>,
    /// The details the player gave, to notice when it moves on.
    pub media: Option<MediaId>,
    /// Song position minus player position. Not 0 for a song heard inside a longer video.
    pub intro: f64,
    /// Recognized by listening, not named by the player.
    pub heard: bool,
    pub ended: bool,
}

impl Song {
    pub fn synced(&self) -> Option<&LyricsResult> {
        match &self.lyrics {
            Lyrics::Ready(l) if l.is_synced() => Some(l),
            _ => None,
        }
    }
}

#[derive(Debug, Clone, Copy, PartialEq)]
pub enum View {
    Lyrics,
    History,
    Theme,
    Settings,
    Picker,
}

#[derive(Default)]
pub struct Picker {
    /// Put the cursor in the search field on the next frame.
    pub focus: bool,
    /// Look for a different song instead of other lyrics for this one.
    pub new_song: bool,
    pub query: String,
    pub run: u64,
    pub busy: bool,
    pub error: String,
    pub results: Vec<LyricsCandidate>,
}

pub struct Banner {
    pub title: String,
    pub artist: String,
    pub until: f64,
}

/// What the background is drawn from. A change means a new picture.
#[derive(Clone, PartialEq)]
pub struct Backdrop {
    pub base: [f32; 3],
    pub a: [f32; 3],
    pub b: [f32; 3],
    pub opacity: i64,
}

/// What to go back to when the game is left.
struct Before {
    overlay: bool,
    visible: bool,
    click_through: bool,
}

pub struct Scroll {
    pub offset: f32,
    pub from: f32,
    pub to: f32,
    pub start: f64,
    /// Automatic scrolling is off until this time, after the wheel was used.
    pub manual_until: f64,
}

pub struct App {
    pub settings: AppSettings,
    pub theme: ThemeConfig,
    pub history: History,
    nudges: Nudges,
    /// The running job has named its song and is only fetching lyrics now.
    job_found: bool,
    /// The overlay hotkey was pressed while the app was in the tray.
    overlay_from_tray: bool,
    pub shared: Shared,
    mailbox: Mailbox,
    inbox: Receiver<Msg>,

    pub song: Option<Song>,
    pub paused_at: Option<f64>,
    job: Option<Job>,
    details: Option<Job>,
    pub model_job: Option<Job>,
    run: u64,
    pub listening_since: f64,
    pub level: f32,
    pub download: Option<(u64, u64)>,
    pub status: String,
    status_until: f64,
    pub problem: bool,

    observer: Observer,
    pub sessions: Vec<Session>,
    skips: SkipTracker,
    /// What was playing when auto-spot last started by itself.
    auto_looked: Option<MediaId>,
    follow_candidate: Option<MediaId>,
    /// Track the person dismissed by spotting something else, so following does not undo it.
    follow_ignore: Option<MediaId>,

    pub view: View,
    pub picker: Picker,
    pub history_query: String,
    pub favorites_only: bool,
    pub confirm_clear: bool,
    pub recording_hotkey: Option<i32>,
    pub hotkey_errors: Vec<(i32, String)>,
    pub release: Option<Result<String, String>>,
    pub checking_release: bool,
    pub scroll: Scroll,

    pub overlay: bool,
    pub click_through: bool,
    pub visible: bool,
    pub maximized: bool,
    pub window: Option<Window>,
    normal_rect: Option<Rect4>,
    place: Option<(Rect4, u8)>,
    pub banner: Option<Banner>,

    watcher: Watcher,
    /// File name of the program in front, other than this one.
    front: String,
    /// The game whose overlay is open, by file name.
    pub game: Option<String>,
    before_game: Option<Before>,
    pub new_game: String,
    pub picked_spot: Option<(usize, &'static str)>,

    hotkeys: Hotkeys,
    _tray: Option<TrayIcon>,
    tray_auto: CheckMenuItem,
    icons: [Arc<IconData>; 2],
    tray_listening: bool,

    pub backdrop: Option<(Backdrop, TextureHandle)>,
    pub cover_colors: Option<([f32; 3], [f32; 3], Color32)>,
    fonts: Vec<Script>,
    pub accent: Color32,
    save_at: Option<f64>,
    next_auto_spot: Option<f64>,
    last_auto_spot: f64,
    quitting: bool,
    pub starts_with_windows: bool,
}

type Rect4 = crate::store::Rect;

pub struct Options {
    pub demo: bool,
    pub minimized: bool,
    pub hotkey: Option<String>,
    pub clickthrough_hotkey: Option<String>,
    pub duration: Option<f64>,
}

pub fn icon_rgba(listening: bool) -> IconData {
    let png: &[u8] = if listening {
        include_bytes!("../assets/icon_listening.png")
    } else {
        include_bytes!("../assets/icon_idle.png")
    };
    let img = image::load_from_memory(png).expect("built-in icon").thumbnail(64, 64).to_rgba8();
    IconData { width: img.width(), height: img.height(), rgba: img.into_raw() }
}

fn file(name: &str) -> PathBuf {
    data_dir().join(name)
}

impl App {
    pub fn new(cc: &eframe::CreationContext<'_>, options: Options, instance: Option<win::Instance>) -> Self {
        let ctx = cc.egui_ctx.clone();
        let (tx, inbox) = mpsc::channel();
        let mailbox = Mailbox { tx, ctx: ctx.clone() };

        let mut settings: AppSettings = load_json::<AppSettings>(&file("settings.json")).normalized();
        if let Some(h) = options.hotkey {
            settings.identify_hotkey = h;
        }
        if let Some(h) = options.clickthrough_hotkey {
            settings.clickthrough_hotkey = h;
        }
        if let Some(d) = options.duration {
            settings.capture_duration = d;
        }
        let settings = settings.normalized();
        let theme = load_json::<ThemeConfig>(&file("theme.json")).normalized();
        let (r, g, b) = theme.accent();
        let accent = Color32::from_rgb(r, g, b);
        widgets::install_fonts(&ctx, &[]);
        widgets::apply_style(&ctx, accent);

        let icon_file = file("icon.png");
        let _ = std::fs::create_dir_all(data_dir());
        let _ = std::fs::write(&icon_file, include_bytes!("../assets/icon_idle.png"));
        win::register_app(&icon_file);
        if let Some(i) = instance {
            let m = mailbox.clone();
            i.on_wake(move || m.send(Msg::ShowWindow));
        }

        let m = mailbox.clone();
        let hotkeys = Hotkeys::start(move |e| m.send(Msg::Hotkey(e)));
        let m = mailbox.clone();
        let observer = Observer::start(move |e| m.send(Msg::Media(e)));

        let m = mailbox.clone();
        let watcher = Watcher::start(move |name| m.send(Msg::Front(name)));

        let icons = [Arc::new(icon_rgba(false)), Arc::new(icon_rgba(true))];
        let tray_auto =
            CheckMenuItem::with_id("auto", "Auto-spot next song", true, settings.auto_spot, None);
        let tray = Self::make_tray(&mailbox, &icons[0], &tray_auto);

        let window = {
            use raw_window_handle::{HasWindowHandle, RawWindowHandle};
            match cc.window_handle().map(|h| h.as_raw()) {
                Ok(RawWindowHandle::Win32(h)) => Some(Window(h.hwnd.get())),
                _ => None,
            }
        };
        let place = settings.normal_geometry.map(|r| (clamp_to_screens(r, &win::screens()), 1));

        let mut app = Self {
            history: History::open(file("history.json")),
            overlay_from_tray: false,
            job_found: false,
            nudges: Nudges::open(file("nudges.json")),
            shared: Shared {
                cache: Arc::new(Mutex::new(LyricsCache::open(file("lyrics_cache.json")))),
                transcriber: Arc::default(),
            },
            settings,
            theme,
            mailbox,
            inbox,
            song: None,
            paused_at: None,
            job: None,
            details: None,
            model_job: None,
            run: 0,
            listening_since: 0.0,
            level: 0.0,
            download: None,
            status: String::new(),
            status_until: 0.0,
            problem: false,
            observer,
            sessions: Vec::new(),
            skips: SkipTracker::default(),
            auto_looked: None,
            follow_candidate: None,
            follow_ignore: None,
            view: View::Lyrics,
            picker: Picker::default(),
            history_query: String::new(),
            favorites_only: false,
            confirm_clear: false,
            recording_hotkey: None,
            hotkey_errors: Vec::new(),
            release: None,
            checking_release: false,
            scroll: Scroll { offset: 0.0, from: 0.0, to: 0.0, start: 0.0, manual_until: 0.0 },
            overlay: false,
            click_through: false,
            visible: !options.minimized,
            maximized: false,
            window,
            normal_rect: None,
            place,
            banner: None,
            watcher,
            front: String::new(),
            game: None,
            before_game: None,
            new_game: String::new(),
            picked_spot: None,
            hotkeys,
            _tray: tray,
            tray_auto,
            icons,
            tray_listening: false,
            backdrop: None,
            cover_colors: None,
            fonts: Vec::new(),
            accent,
            save_at: None,
            next_auto_spot: None,
            last_auto_spot: -100.0,
            quitting: false,
            starts_with_windows: win::starts_with_windows(),
        };
        app.apply_hotkeys();
        app.watcher.switch(app.settings.auto_game_overlay);
        if app.settings.always_on_top {
            app.set_on_top(&ctx, true);
        }
        if options.demo {
            app.play_demo();
        }
        app
    }

    fn make_tray(mailbox: &Mailbox, icon: &IconData, auto: &CheckMenuItem) -> Option<TrayIcon> {
        let m = Mutex::new(mailbox.clone());
        MenuEvent::set_event_handler(Some(Arc::new(move |e: MenuEvent| {
            m.lock().unwrap().send(Msg::Menu(e.id.0.clone()));
        })));
        let m = Mutex::new(mailbox.clone());
        TrayIconEvent::set_event_handler(Some(move |e: TrayIconEvent| {
            let show = matches!(
                e,
                TrayIconEvent::Click {
                    button: MouseButton::Left,
                    button_state: MouseButtonState::Up,
                    ..
                }
            );
            if show {
                m.lock().unwrap().send(Msg::ShowWindow);
            }
        }));
        let menu = Menu::new();
        let item = |id: &str, text: &str| MenuItem::with_id(id, text, true, None);
        let built = menu.append_items(&[
            &item("show", "Open LyricsLarper"),
            &item("spot", "Spot song"),
            &item("overlay", "Overlay mode"),
            &item("unlock", "Turn off click-through"),
            &PredefinedMenuItem::separator(),
            auto,
            &item("copy", "Copy current song"),
            &PredefinedMenuItem::separator(),
            &item("quit", "Quit"),
        ]);
        if let Err(e) = built {
            crate::log!("tray menu: {e}");
        }
        let icon =
            tray_icon::Icon::from_rgba(icon.rgba.clone(), icon.width, icon.height).ok()?;
        TrayIconBuilder::new()
            .with_menu(Box::new(menu))
            .with_menu_on_left_click(false)
            .with_tooltip("LyricsLarper")
            .with_icon(icon)
            .build()
            .map_err(|e| crate::log!("tray icon: {e}"))
            .ok()
    }

    // ---- saving ----

    /// Save settings shortly, so dragging a slider does not write the file many times.
    pub fn settings_changed(&mut self) {
        self.save_at.get_or_insert(monotonic() + 0.6);
    }

    fn save_now(&mut self) {
        self.save_at = None;
        self.remember_place();
        for result in [
            save_json(&file("settings.json"), &self.settings),
            save_json(&file("theme.json"), &self.theme),
        ] {
            if let Err(e) = result {
                crate::log!("could not save settings: {e}");
            }
        }
    }

    pub fn theme_changed(&mut self, ctx: &Context) {
        self.theme = self.theme.clone().normalized();
        let (r, g, b) = self.theme.accent();
        self.accent = Color32::from_rgb(r, g, b);
        widgets::apply_style(ctx, self.accent);
        self.settings_changed();
    }

    /// The highlight colour: from the cover when tinting is on, otherwise from the theme.
    pub fn highlight(&self) -> Color32 {
        match self.cover_colors {
            Some((_, _, c)) if self.theme.dynamic_cover_tint => c,
            _ => self.accent,
        }
    }

    // ---- status line ----

    pub fn say(&mut self, text: impl Into<String>) {
        self.status = text.into();
        self.status_until = monotonic() + 5.0;
        self.problem = false;
    }

    fn say_problem(&mut self, text: impl Into<String>) {
        self.say(text);
        self.status_until = monotonic() + 9.0;
        self.problem = true;
    }

    fn attempt(&mut self, result: std::io::Result<()>) {
        if let Err(e) = result {
            self.say_problem(format!("Could not save: {e}"));
        }
    }

    // ---- identifying ----

    pub fn is_listening(&self) -> bool {
        !self.job_found && self.job.as_ref().is_some_and(Job::is_running)
    }

    fn emitter(&mut self) -> identify::Emit {
        self.run += 1;
        let (run, mailbox) = (self.run, Mutex::new(self.mailbox.clone()));
        Arc::new(move |e| mailbox.lock().unwrap().send(Msg::Job(run, e)))
    }

    pub fn spot(&mut self) {
        if self.is_listening() {
            return;
        }
        self.cancel_quietly();
        if let Some(d) = self.details.take() {
            d.cancel();
        }
        self.skips.due = None;
        self.next_auto_spot = None;
        let player =
            player_to_ask(&self.sessions, self.skips.app.as_deref(), &self.settings).cloned();
        self.follow_ignore = self.playing_session().map(|s| s.media.clone());
        self.level = 0.0;
        self.listening_since = monotonic();
        let emit = self.emitter();
        self.job_found = false;
        self.job = Some(Job::identify(&self.settings, player, self.shared.clone(), emit));
        self.view = View::Lyrics;
        self.say("Listening...");
    }

    pub fn cancel(&mut self) {
        if let Some(j) = self.job.take() {
            j.cancel();
            self.run += 1; // anything it still sends is ignored
            self.say("Cancelled");
        }
        self.level = 0.0;
        self.download = None;
        self.next_auto_spot = None;
    }

    pub fn download_model(&mut self) {
        let (run, mailbox) = (u64::MAX, Mutex::new(self.mailbox.clone()));
        let emit: identify::Emit = Arc::new(move |e| mailbox.lock().unwrap().send(Msg::Job(run, e)));
        let size = self.settings.vocal_model_size.clone();
        self.model_job = Some(Job::download_model(size, self.shared.clone(), emit));
        self.say("Downloading the speech model...");
    }

    pub fn play_demo(&mut self) {
        let (track, lyrics) = identify::demo();
        self.show_song(track, monotonic(), None);
        self.song.as_mut().unwrap().lyrics = Lyrics::Ready(lyrics);
        self.say("Demo song. Press Spot to try a real one");
    }

    /// Put a song on screen. Its lyrics follow separately.
    fn show_song(&mut self, track: TrackInfo, started_at: f64, player: Option<&Session>) {
        let same = self.song.as_ref().filter(|s| {
            lyrics::song_key(&s.track.title, &s.track.artist)
                == lyrics::song_key(&track.title, &track.artist)
        });
        let art = same.and_then(|s| s.art.clone());
        if art.is_none() {
            self.cover_colors = None;
        }
        crate::log!("on screen: {}", track.display_name());
        self.need_fonts(&format!("{} {} {}", track.title, track.artist, track.album));
        self.paused_at = None;
        self.scroll.manual_until = 0.0;
        self.song = Some(Song {
            nudge: self.nudges.get(&track),
            track,
            lyrics: Lyrics::Loading,
            started_at,
            art,
            player: player.map(|p| p.app.clone()),
            media: player.map(|p| p.media.clone()),
            intro: 0.0,
            heard: player.is_none(),
            ended: false,
        });
        self.view = View::Lyrics;
    }

    fn source_name(&self) -> String {
        match self.settings.audio_source.as_str() {
            "process" => self.settings.target_process.clone(),
            _ => "System Audio".into(),
        }
    }

    pub fn load_details(&mut self, use_cache: bool) {
        let Some(song) = &mut self.song else { return };
        song.lyrics = Lyrics::Loading;
        let track = song.track.clone();
        let app = song.player.clone().filter(|_| !song.heard);
        let session = self.sessions.iter().find(|s| app.as_ref() == Some(&s.app)).cloned();
        if let Some(d) = self.details.take() {
            d.cancel();
        }
        self.cancel_quietly(); // its lyrics would replace the chosen ones
        let emit = self.emitter();
        self.details = Some(Job::details(track, use_cache, session, self.shared.clone(), emit));
    }

    /// Show the lyrics of a song from history. It starts paused at the beginning.
    pub fn open_history(&mut self, index: usize) {
        let Some(track) = self.history.entries.get(index).map(HistoryEntry::to_track) else {
            return;
        };
        let key = |t: &TrackInfo| lyrics::song_key(&t.title, &t.artist);
        if self.song.as_ref().is_some_and(|s| key(&s.track) == key(&track)) {
            // Already on screen, so keep its place.
            self.view = View::Lyrics;
            return;
        }
        self.cancel_quietly();
        let session = self.sessions.iter().find(|s| s.media.matches(&track)).cloned();
        match session {
            Some(s) => self.show_from_player(&s, Some(track)),
            None => {
                self.show_song(track, monotonic(), None);
                self.paused_at = Some(monotonic());
                self.load_details(true);
                self.say("Press play when the song starts");
            }
        }
    }

    fn cancel_quietly(&mut self) {
        if let Some(j) = self.job.take() {
            j.cancel();
            self.run += 1;
        }
    }

    // ---- playback clock ----

    pub fn position(&self) -> f64 {
        let Some(s) = &self.song else { return 0.0 };
        let now = self.paused_at.unwrap_or_else(monotonic);
        playback_time(s.track.match_offset, s.started_at, now, s.nudge)
    }

    /// Position shown on the clock: never negative and never past the end.
    pub fn shown_position(&self) -> f64 {
        let end = self.duration().unwrap_or(f64::MAX);
        self.position().clamp(0.0, end)
    }

    pub fn duration(&self) -> Option<f64> {
        self.song.as_ref()?.track.duration_sec.filter(|d| *d > 0.0)
    }

    /// The duration, or a guess from the last line when no source knows it.
    pub fn likely_duration(&self) -> Option<f64> {
        let guess = || Some(self.song.as_ref()?.synced()?.synced_lines.last()?.time_sec + 8.0);
        self.duration().or_else(guess)
    }

    fn set_paused(&mut self, pause: bool) {
        match (pause, self.paused_at) {
            (true, None) => self.paused_at = Some(monotonic()),
            (false, Some(at)) => {
                if let Some(s) = &mut self.song {
                    s.started_at += monotonic() - at;
                }
                self.paused_at = None;
            }
            _ => {}
        }
    }

    pub fn toggle_pause(&mut self) {
        // Lyrics that follow a player pause together with it.
        if let Some(app) = self.song.as_ref().and_then(|s| s.player.clone()) {
            if self.sessions.iter().any(|s| s.app == app) {
                self.observer.send(Command::PlayPause(app));
                return;
            }
        }
        self.set_paused(self.paused_at.is_none());
    }

    pub fn player_command(&mut self, command: Command) {
        self.observer.send(command);
    }

    pub fn nudge(&mut self, delta: f64) {
        let Some(s) = &self.song else { return };
        self.set_nudge(s.nudge + delta);
    }

    pub fn set_nudge(&mut self, value: f64) {
        let Some(s) = &mut self.song else { return };
        s.nudge = crate::models::round_to(value.clamp(-30.0, 30.0), 2);
        let result = self.nudges.set(&s.track, s.nudge);
        self.attempt(result);
        self.scroll.manual_until = 0.0;
    }

    /// Move to a point in the song: in the player when possible, otherwise only the lyrics.
    pub fn jump_to(&mut self, target: f64) {
        let session = self.matching_session().filter(|s| s.can_seek).map(|s| s.app.clone());
        let Some(song) = &mut self.song else { return };
        self.scroll.manual_until = 0.0;
        if let (Some(app), true) = (session, song.player.is_some()) {
            self.observer.send(Command::Seek(app, (target - song.nudge - song.intro).max(0.0)));
            return;
        }
        // The same as lining the lyrics up by hand: a large jump moves the clock itself,
        // a small one is a timing correction worth remembering for this song.
        let now = self.paused_at.unwrap_or_else(monotonic);
        let nudge = nudge_for_target(target, song.track.match_offset, song.started_at, now);
        if nudge.abs() <= 6.0 {
            self.set_nudge(nudge);
        } else {
            song.started_at = now - (target - song.track.match_offset - song.nudge);
        }
    }

    // ---- media players ----

    /// The player session showing the current song.
    pub fn matching_session(&self) -> Option<&Session> {
        let song = self.song.as_ref()?;
        self.sessions.iter().find(|s| {
            song.player.as_ref() == Some(&s.app) && song.media.as_ref().is_some_and(|m| m.same_as(&s.media))
                || s.media.matches(&song.track)
        })
    }

    /// Something is playing that could be shown without listening.
    pub fn playing_session(&self) -> Option<&Session> {
        let playing = || self.sessions.iter().filter(|s| s.playing);
        playing()
            .find(|s| s.current)
            .or_else(|| playing().next())
            .filter(|s| track_from_media(&s.media, &s.album).is_some())
    }

    /// Show lyrics for what a player reports, at the player's own position.
    pub fn show_from_player(&mut self, session: &Session, known: Option<TrackInfo>) {
        let Some(track) = known.or_else(|| track_from_media(&session.media, &session.album)) else {
            return;
        };
        self.cancel_quietly();
        self.put_from_player(session, track);
        self.load_details(true);
    }

    fn put_from_player(&mut self, session: &Session, mut track: TrackInfo) {
        self.skips.reset();
        self.follow_ignore = None;
        track.match_offset = session.position.unwrap_or(0.0);
        track.duration_sec = (session.duration > 0.0).then_some(session.duration);
        self.show_song(track, session.read_at, Some(session));
        if !session.playing {
            self.paused_at = Some(session.read_at);
        }
        self.say(format!("From {}", session.app_name()));
    }

    /// The running job found the song by asking the player.
    fn on_player_track(&mut self, ctx: &Context, track: TrackInfo, session: Session) {
        // It may have moved since it was asked.
        let session = match self.sessions.iter().find(|s| s.app == session.app) {
            Some(now) if now.media.same_as(&session.media) => now.clone(),
            Some(_) => {
                self.cancel_quietly();
                return self.spot();
            }
            None => session,
        };
        self.job_found = true;
        self.level = 0.0;
        self.download = None;
        self.put_from_player(&session, track.clone());
        self.announce(ctx, &track);
    }

    /// Tie a song that was recognized by listening to the player it comes from, so pausing,
    /// skipping and jumping keep working even when the player calls it something else.
    fn bind_to_player(&mut self) {
        if !self.settings.auto_media_sync {
            return;
        }
        let now = monotonic();
        let here = self.position();
        let Some(song) = &mut self.song else { return };
        let mut playing = self.sessions.iter().filter(|s| s.playing && s.position.is_some());
        let named = playing.clone().find(|s| s.media.matches(&song.track));
        let session = named.or_else(|| {
            // An album or a mix by this artist, when nothing else plays.
            let only = playing.next().filter(|_| playing.next().is_none());
            only.filter(|s| s.media.names_artist(&song.track))
        });
        let Some((s, at)) = session.and_then(|s| Some((s, s.position_at(now)?))) else { return };
        let intro = here - song.nudge - at;
        song.player = Some(s.app.clone());
        song.media = Some(s.media.clone());
        song.intro = if intro.abs() <= 0.5 { 0.0 } else { intro };
        crate::log!("tied to {} (intro {:.2} s)", s.app_name(), song.intro);
    }

    fn on_media(&mut self, event: MediaEvent) {
        let now = monotonic();
        match event {
            MediaEvent::Sessions(sessions) => {
                self.sessions = sessions;
                self.sync_to_player();
                if self.settings.follow_player && !self.is_listening() {
                    self.follow();
                } else {
                    self.look_by_itself(now);
                }
            }
            MediaEvent::Playback { app, media, playing } => {
                let active = active(&self.song);
                let action =
                    self.skips.on_playback(&app, &media, playing, active, &self.settings, now);
                // A song that follows a player is paused by that player only.
                let followed = matches!(action, Action::SetPaused(_)) && active.app.is_some();
                if !followed {
                    self.act(action);
                }
            }
            MediaEvent::TrackChanged { app, new, prev, playing } => {
                if self.settings.follow_player {
                    return;
                }
                let active = active(&self.song);
                let action = self.skips.on_track_changed(
                    &app,
                    [&new, &prev],
                    playing,
                    active,
                    &self.settings,
                    now,
                );
                self.act(action);
            }
            MediaEvent::Seeked { media, delta } => {
                let Some(song) = &mut self.song else { return };
                if self.settings.auto_media_sync && song.player.is_none() && media.matches(&song.track) {
                    song.started_at -= delta;
                    self.scroll.manual_until = 0.0;
                }
            }
        }
    }

    /// With auto-spot on, start with the music that is already playing. Only certain songs
    /// count, so an ordinary video does not make the app listen.
    fn look_by_itself(&mut self, now: f64) {
        if !self.settings.auto_spot || self.song.is_some() || self.job.is_some() {
            return;
        }
        if self.skips.pending.is_some() || self.next_auto_spot.is_some() {
            return;
        }
        let Some(s) = player_to_ask(&self.sessions, None, &self.settings) else { return };
        let looked = self.auto_looked.as_ref().is_some_and(|m| m.same_as(&s.media));
        if !looked && is_official(&s.media, &s.album) {
            self.auto_looked = Some(s.media.clone());
            self.skips.look_at(&s.app, &s.media, now + 0.5);
        }
    }

    /// Keep a song that came from a player exactly at the player's position.
    fn sync_to_player(&mut self) {
        let Some(song) = &self.song else { return };
        let (Some(app), Some(media)) = (&song.player, &song.media) else { return };
        if song.heard && !self.settings.auto_media_sync {
            return;
        }
        let intro = song.intro;
        let Some(s) = self.sessions.iter().find(|s| s.app == *app && s.media.same_as(media)) else {
            return;
        };
        let (playing, at) = (s.playing, s.position_at(monotonic()));
        self.set_paused(!playing);
        let error = at.map(|p| p + intro - (self.position() - self.song.as_ref().unwrap().nudge));
        if let (Some(e), Some(song)) = (error, &mut self.song) {
            if e.abs() > 0.3 {
                song.started_at -= e;
            }
        }
    }

    /// Switch to whatever is playing once its details have settled.
    fn follow(&mut self) {
        let Some(session) = self.playing_session().cloned() else { return };
        let settled = self.follow_candidate.as_ref().is_some_and(|m| *m == session.media);
        self.follow_candidate = Some(session.media.clone());
        let shown = self.song.as_ref().is_some_and(|s| {
            s.media.as_ref().is_some_and(|m| m.same_as(&session.media))
                || session.media.matches(&s.track)
        });
        let ignored = self.follow_ignore.as_ref().is_some_and(|m| m.same_as(&session.media));
        if settled && !shown && !ignored {
            self.show_from_player(&session, None);
        }
    }

    fn act(&mut self, action: Action) {
        match action {
            Action::None => {}
            Action::SetPaused(p) => self.set_paused(p),
            Action::Status(s) => self.say(s),
            Action::Identify => self.spot(),
            Action::Skipped { status } => {
                self.cancel_quietly();
                self.set_paused(true);
                self.say(status);
            }
        }
    }

    // ---- games ----

    pub fn set_game_overlay(&mut self, ctx: &Context, on: bool) {
        self.settings.auto_game_overlay = on;
        self.watcher.switch(on);
        self.settings_changed();
        self.update_game(ctx);
    }

    /// The profile of the game that is in front.
    fn game_profile(&mut self) -> Option<&mut GameProfile> {
        let game = self.game.as_ref()?;
        self.settings.game_profiles.iter_mut().find(|p| p.is_for(game))
    }

    pub fn add_game(&mut self, ctx: &Context, process: &str) {
        let mut name = process.trim().rsplit(['\\', '/']).next().unwrap_or("").to_string();
        if name.is_empty() {
            return;
        }
        if !name.to_lowercase().ends_with(".exe") {
            name += ".exe";
        }
        if self.settings.game_profiles.iter().any(|p| p.is_for(&name)) {
            return self.say_problem(format!("{} is already in the list", stem(&name)));
        }
        let [overlay_x, overlay_y] = self.overlay_spot(ctx, "top-center");
        self.say(format!("Added {}", stem(&name)));
        self.settings.game_profiles.push(GameProfile {
            process_name: name,
            overlay_x,
            overlay_y,
            ..Default::default()
        });
        self.settings_changed();
        self.update_game(ctx);
    }

    /// Where the overlay goes for one of the offered places, on the main screen.
    pub fn overlay_spot(&self, ctx: &Context, spot: &str) -> [i32; 2] {
        let size = self.overlay_size() * ctx.pixels_per_point();
        let screen = win::screens().first().copied().unwrap_or([0, 0, 1920, 1080]);
        crate::games::spot_position(spot, screen, [size.x as i32, size.y as i32])
    }

    /// Open the overlay when a known game comes to the front, and put everything back after it.
    pub fn update_game(&mut self, ctx: &Context) {
        let on = self.settings.auto_game_overlay;
        let front = self.front.clone();
        let mut profiles = self.settings.game_profiles.iter();
        let wanted = profiles.find(|p| on && p.enabled && p.is_for(&front)).cloned();
        match wanted {
            Some(p) if self.game.as_ref() == Some(&p.process_name) => {}
            Some(p) => {
                self.remember_place();
                self.before_game.get_or_insert(Before {
                    overlay: self.overlay,
                    visible: self.visible,
                    click_through: self.click_through,
                });
                crate::log!("game in front: {}", p.process_name);
                self.game = Some(p.process_name);
                self.recording_hotkey.is_some().then(|| self.record_hotkey(None));
                if self.overlay {
                    self.move_overlay(ctx, [p.overlay_x, p.overlay_y]);
                    self.show_quietly(ctx);
                } else {
                    self.set_overlay(ctx, true);
                }
                self.set_click_through(ctx, p.click_through);
            }
            None if self.game.is_some() => {
                self.remember_place();
                let before = self.before_game.take();
                if let Some(before) = before.filter(|_| self.overlay) {
                    if before.overlay {
                        self.set_click_through(ctx, before.click_through);
                        if let Some(at) = self.settings.overlay_position {
                            self.move_overlay(ctx, at);
                        }
                    } else {
                        self.set_overlay(ctx, false);
                    }
                    if !before.visible {
                        self.visible = false;
                        ctx.send_viewport_cmd(ViewportCommand::Visible(false));
                    }
                }
                self.game = None;
            }
            None => {}
        }
    }

    fn move_overlay(&mut self, ctx: &Context, [x, y]: [i32; 2]) {
        let size = self.overlay_size() * ctx.pixels_per_point();
        let rect = [x, y, size.x as i32, size.y as i32];
        self.place = Some((clamp_to_screens(rect, &win::screens()), 1));
        ctx.request_repaint();
    }

    /// After a change to a profile, move the overlay if its game is in front now.
    pub fn profile_changed(&mut self, ctx: &Context, index: usize) {
        self.settings_changed();
        let Some(p) = self.settings.game_profiles.get(index).cloned() else { return };
        if self.game.as_ref() == Some(&p.process_name) && self.overlay {
            self.move_overlay(ctx, [p.overlay_x, p.overlay_y]);
        }
    }

    // ---- results ----

    fn on_job(&mut self, ctx: &Context, run: u64, event: Event) {
        if run != self.run && run != u64::MAX {
            return;
        }
        match event {
            Event::Status(s) => self.say(s),
            Event::Level(l) => self.level = l,
            Event::Download(done, total) => {
                self.download = Some((done, total));
                self.status_until = monotonic() + 5.0;
            }
            Event::Track(track, started) => {
                self.job_found = true;
                self.level = 0.0;
                self.download = None;
                self.on_track(ctx, *track, started);
            }
            Event::Player(track, session) => self.on_player_track(ctx, *track, *session),
            Event::Lyrics(result, duration) => self.on_lyrics(result, duration),
            Event::LyricsFailed(e) => {
                if let Some(s) = &mut self.song {
                    s.lyrics = Lyrics::Failed(e.clone());
                }
                self.say_problem(e);
            }
            Event::Cover(pixels, size) => {
                self.cover_colors = widgets::palette(&pixels);
                let image = ColorImage::from_rgba_unmultiplied(size, &pixels);
                let texture = ctx.load_texture("cover", image, TextureOptions::LINEAR);
                if let Some(s) = &mut self.song {
                    s.art = Some(texture);
                }
            }
            Event::Failed(text, silent) => {
                self.download = None;
                self.level = 0.0;
                self.say_problem(text.clone());
                if self.settings.auto_spot && run != u64::MAX {
                    // Keep trying, less often while nothing plays.
                    let wait = if silent { 30.0 } else { 20.0 };
                    self.next_auto_spot = Some(monotonic() + wait);
                } else if !self.visible {
                    self.notify("No match", &text, false);
                }
            }
            Event::Done => {
                self.download = None;
                self.level = 0.0;
            }
        }
    }

    fn on_track(&mut self, ctx: &Context, mut track: TrackInfo, started: f64) {
        let mut started = started;
        self.skips.reset();
        // Matching by words only gives a rough position. A player knows the exact one.
        if track.provider == "Vocal AI" {
            let session = self.sessions.iter().find(|s| s.media.matches(&track));
            if let Some((s, p)) = session.and_then(|s| Some((s, s.position?))) {
                (track.match_offset, started) = (p, s.read_at);
            }
        }
        let source = self.source_name();
        let result = self.history.add(&track, &source, local_now());
        self.attempt(result);
        let shown = track.clone();
        self.show_song(track, started, None);
        self.bind_to_player();
        self.say("Fetching lyrics...");
        self.announce(ctx, &shown);
    }

    /// Say which song was found when the window is out of sight.
    fn announce(&mut self, ctx: &Context, track: &TrackInfo) {
        let hidden = !self.visible;
        let covered = self.window.is_some_and(Window::is_covered);
        if self.settings.notifications && !self.overlay && (hidden || covered) {
            self.notify(&track.title, &track.artist, true);
        }
        ctx.request_repaint();
    }

    fn on_lyrics(&mut self, result: LyricsResult, duration: Option<f64>) {
        let source = self.source_name();
        let Some(song) = &mut self.song else { return };
        if let Some(d) = duration {
            song.track.duration_sec.get_or_insert(d);
        }
        let status = if result.is_synced() {
            "Synced lyrics"
        } else if result.instrumental {
            "Instrumental"
        } else if result.has_lyrics() {
            "Lyrics without timing"
        } else {
            "No lyrics found"
        };
        let found = result.has_lyrics() || result.instrumental;
        let text = match result.synced_lines.is_empty() {
            true => result.plain_lyrics.clone(),
            false => result.synced_lines.iter().map(|l| l.text.as_str()).collect(),
        };
        song.lyrics = Lyrics::Ready(result);
        // Player titles can be any video, so only real songs go into the history.
        let from_player = !song.heard;
        let track = song.track.clone();
        if from_player && found {
            let source = self.playing_session().map_or(source, Session::app_name);
            let result = self.history.add(&track, &source, local_now());
            self.attempt(result);
        }
        self.need_fonts(&text);
        self.say(status);
    }

    fn need_fonts(&mut self, text: &str) {
        let new: Vec<Script> =
            Script::needed_for(text).into_iter().filter(|s| !self.fonts.contains(s)).collect();
        if !new.is_empty() {
            self.fonts.extend(new);
            widgets::install_fonts(&self.mailbox.ctx, &self.fonts);
        }
    }

    pub fn use_candidate(&mut self, index: usize) {
        let Some(c) = self.picker.results.get(index).cloned() else { return };
        let Some(song) = self.song.as_mut().filter(|_| !self.picker.new_song) else {
            self.cancel_quietly();
            let track = TrackInfo {
                album: c.album,
                duration_sec: c.duration_sec,
                provider: "Search".into(),
                ..TrackInfo::new(&c.title, &c.artist)
            };
            let _ = self.shared.cache.lock().unwrap().put(&track, &c.result);
            self.show_song(track, monotonic(), None);
            self.paused_at = Some(monotonic());
            self.load_details(true);
            self.say("Press play when the song starts");
            return;
        };
        if c.duration_sec.is_some() && song.heard {
            song.track.duration_sec = c.duration_sec;
        }
        let track = song.track.clone();
        if let Some(d) = self.details.take() {
            d.cancel();
        }
        self.cancel_quietly(); // its lyrics would replace the chosen ones
        let result = self.shared.cache.lock().unwrap().put(&track, &c.result);
        self.attempt(result);
        self.on_lyrics(c.result, c.duration_sec);
        self.view = View::Lyrics;
    }

    pub fn search_lyrics(&mut self) {
        let query = self.picker.query.trim().to_string();
        if query.is_empty() {
            return;
        }
        self.picker.run += 1;
        self.picker.busy = true;
        self.picker.error.clear();
        let (run, mailbox) = (self.picker.run, self.mailbox.clone());
        std::thread::spawn(move || {
            mailbox.send(Msg::Candidates(run, net::search_candidates(&query)));
        });
    }

    pub fn open_picker(&mut self, new_song: bool) {
        let new_song = new_song || self.song.is_none();
        self.view = View::Picker;
        self.picker.new_song = new_song;
        self.picker.run += 1; // answers to an older search no longer matter
        self.picker.busy = false;
        self.picker.error.clear();
        self.picker.results.clear();
        self.picker.focus = true;
        self.picker.query = self.song.as_ref().filter(|_| !new_song).map_or(String::new(), |s| {
            let artist = lyrics::clean_artist_name(&s.track.artist);
            format!("{artist} {}", lyrics::clean_track_title(&s.track.title))
        });
        self.search_lyrics();
    }

    // ---- copying and exporting ----

    pub fn copy_track(&mut self, ctx: &Context) {
        if let Some(s) = &self.song {
            let text = s.track.display_name();
            ctx.copy_text(text.clone());
            // Copying through the window needs a frame, so the tray uses the clipboard directly.
            if !self.visible {
                let _ = arboard::Clipboard::new().and_then(|mut c| c.set_text(text));
            }
            self.say("Copied");
        }
    }

    pub fn lyrics_text(&self) -> Option<String> {
        let Lyrics::Ready(l) = &self.song.as_ref()?.lyrics else { return None };
        if l.is_synced() {
            return Some(l.synced_lines.iter().map(|l| l.text.as_str()).collect::<Vec<_>>().join("\n"));
        }
        l.has_lyrics().then(|| l.plain_lyrics.clone())
    }

    pub fn export_lrc(&mut self) {
        let Some(song) = &self.song else { return };
        let name = song.track.display_name();
        let (text, extension) = match (song.synced(), self.lyrics_text()) {
            // A positive nudge means the lyrics had to come sooner.
            (Some(l), _) => (lyrics::to_lrc(&song.track, &l.synced_lines, -song.nudge), "lrc"),
            (None, Some(t)) => (t, "txt"),
            _ => return,
        };
        self.report_saved(win::save_to_downloads(&name, extension, &text));
    }

    pub fn export_history(&mut self) {
        let name = format!("LyricsLarper history {}", local_now().format("%Y-%m-%d"));
        let text = self.history.to_csv();
        self.report_saved(win::save_to_downloads(&name, "csv", &text));
    }

    fn report_saved(&mut self, result: Result<PathBuf, String>) {
        match result {
            Ok(p) => {
                let name = p.file_name().unwrap_or_default().to_string_lossy().into_owned();
                self.say(format!("Saved to Downloads: {name}"));
            }
            Err(e) => self.say_problem(format!("Could not save the file: {e}")),
        }
    }

    /// Use an .lrc file dropped on the window for the current song.
    fn import_lrc(&mut self, text: &str, file_name: &str) {
        let lines = lyrics::parse_lrc(text);
        if lines.is_empty() {
            return self.say_problem("That file has no timed lyrics");
        }
        let result = LyricsResult { synced_lines: lines, source: "file".into(), ..Default::default() };
        if self.song.is_none() {
            let Some((title, artist)) = lyrics::lrc_song(text, file_name) else {
                return self.say_problem("Spot a song first, then drop its lyrics here");
            };
            let track = TrackInfo { provider: "Search".into(), ..TrackInfo::new(&title, &artist) };
            self.show_song(track, monotonic(), None);
            self.paused_at = Some(monotonic());
        }
        let Some(song) = &self.song else { return };
        let track = song.track.clone();
        let saved = self.shared.cache.lock().unwrap().put(&track, &result);
        self.attempt(saved);
        self.on_lyrics(result, None);
        if self.song.as_ref().is_some_and(|s| s.art.is_none()) {
            self.load_details(true); // finds these lyrics again, and the cover
        }
        self.say("Using lyrics from your file");
    }

    // ---- notifications ----

    fn notify(&mut self, title: &str, body: &str, song: bool) {
        if !self.settings.notifications {
            return;
        }
        let hidden = !self.visible || self.window.is_some_and(Window::is_minimized);
        let banner = Banner { title: title.into(), artist: body.into(), until: monotonic() + 4.5 };
        if win::toasts_are_blocked() || (!hidden && song) {
            self.banner = Some(banner);
            return;
        }
        let buttons: &[(&str, &str)] =
            if song { &[("lyrics", "Open lyrics"), ("copy", "Copy"), ("link", "Open link")] } else { &[] };
        let m = Mutex::new(self.mailbox.clone());
        let shown = win::toast(title, body, buttons, move |choice| {
            m.lock().unwrap().send(Msg::Toast(choice));
        });
        if let Err(e) = shown {
            crate::log!("notification failed: {e}");
            self.banner = Some(banner);
        }
    }

    pub fn open_link(&mut self) {
        if let Some(s) = &self.song {
            let url = &s.track.share_url;
            if url.starts_with("https://") || url.starts_with("http://") {
                win::open(url);
            } else {
                win::open(&lyrics::youtube_search_url(&s.track));
            }
        }
    }

    // ---- window ----

    pub fn hide(&mut self, ctx: &Context) {
        self.visible = false;
        ctx.send_viewport_cmd(ViewportCommand::Visible(false));
        if !self.settings.tray_hint_shown {
            self.settings.tray_hint_shown = true;
            self.settings_changed();
            let key = crate::hotkey::pretty(&self.settings.identify_hotkey);
            self.notify("Still running in the tray", &format!("Press {key} to spot a song"), false);
        }
    }

    pub fn show(&mut self, ctx: &Context) {
        self.visible = true;
        self.banner = None;
        ctx.send_viewport_cmd(ViewportCommand::Visible(true));
        ctx.send_viewport_cmd(ViewportCommand::Minimized(false));
        ctx.send_viewport_cmd(ViewportCommand::Focus);
        if let Some(w) = self.window {
            w.bring_to_front();
        }
        ctx.request_repaint();
    }

    /// Show the overlay without taking the keyboard away from a game.
    fn show_quietly(&mut self, ctx: &Context) {
        if self.visible && !self.window.is_some_and(Window::is_minimized) {
            return;
        }
        self.visible = true;
        self.banner = None;
        if let Some(w) = self.window {
            w.show_without_focus();
        }
        ctx.send_viewport_cmd(ViewportCommand::Visible(true));
        ctx.request_repaint();
    }

    pub fn set_on_top(&mut self, ctx: &Context, on: bool) {
        let level = if on { WindowLevel::AlwaysOnTop } else { WindowLevel::Normal };
        ctx.send_viewport_cmd(ViewportCommand::WindowLevel(level));
    }

    pub fn quit(&mut self, ctx: &Context) {
        self.quitting = true;
        ctx.send_viewport_cmd(ViewportCommand::Close);
        ctx.request_repaint();
    }

    fn remember_place(&mut self) {
        let Some(rect) = self.window.filter(|w| !w.is_minimized()).and_then(Window::rect) else { return };
        if self.place.is_some() || !self.visible {
            return;
        }
        if self.overlay {
            match self.game_profile() {
                Some(p) => (p.overlay_x, p.overlay_y) = (rect[0], rect[1]),
                None => self.settings.overlay_position = Some([rect[0], rect[1]]),
            }
        } else if !self.maximized {
            self.settings.normal_geometry = Some(rect);
        }
    }

    pub fn overlay_size(&self) -> Vec2 {
        Vec2::from(OVERLAY_SIZE) * self.settings.overlay_scale
    }

    pub fn set_overlay(&mut self, ctx: &Context, on: bool) {
        if on == self.overlay {
            return;
        }
        self.remember_place();
        let scale = ctx.pixels_per_point();
        let pixels = |v: Vec2| [(v.x * scale) as i32, (v.y * scale) as i32];
        let screens = win::screens();
        if on {
            if self.maximized {
                ctx.send_viewport_cmd(ViewportCommand::Maximized(false));
            } else {
                self.normal_rect = self.window.and_then(Window::rect);
            }
            let [w, h] = pixels(self.overlay_size());
            let game = self.game_profile().map(|p| [p.overlay_x, p.overlay_y]);
            let [x, y] = game.or(self.settings.overlay_position).unwrap_or_else(|| {
                let s = screens.first().copied().unwrap_or([0, 0, 1920, 1080]);
                [s[0] + (s[2] - w) / 2, s[1] + s[3] - h - s[3] / 16]
            });
            self.place = Some((clamp_to_screens([x, y, w, h], &screens), 2));
            ctx.send_viewport_cmd(ViewportCommand::MinInnerSize(vec2(200.0, 60.0)));
            self.view = View::Lyrics;
        } else {
            self.set_click_through(ctx, false);
            let normal = self.normal_rect.or(self.settings.normal_geometry).unwrap_or_else(|| {
                let [w, h] = pixels(NORMAL_SIZE.into());
                let s = screens.first().copied().unwrap_or([0, 0, 1920, 1080]);
                [s[0] + (s[2] - w) / 2, s[1] + (s[3] - h) / 2, w, h]
            });
            self.place = Some((clamp_to_screens(normal, &screens), 2));
        }
        self.overlay = on;
        self.set_on_top(ctx, on || self.settings.always_on_top);
        if self.game.is_some() {
            self.show_quietly(ctx);
        } else if !self.visible {
            self.show(ctx);
        }
        self.settings_changed();
        ctx.request_repaint();
    }

    pub fn resize_overlay(&mut self, ctx: &Context) {
        let Some(r) = self.window.filter(|_| self.overlay).and_then(Window::rect) else { return };
        let size = self.overlay_size() * ctx.pixels_per_point();
        self.place = Some((clamp_to_screens([r[0], r[1], size.x as i32, size.y as i32], &win::screens()), 1));
    }

    pub fn set_click_through(&mut self, ctx: &Context, on: bool) {
        if on == self.click_through {
            return;
        }
        if on && !self.overlay {
            self.set_overlay(ctx, true);
        }
        self.click_through = on;
        ctx.send_viewport_cmd(ViewportCommand::MousePassthrough(on));
        let key = crate::hotkey::pretty(&self.settings.clickthrough_hotkey);
        self.say(match (on, key.as_str()) {
            (false, _) => "Click-through off".to_string(),
            (true, "Off") => "Click-through on. Turn it off from the tray icon".into(),
            (true, k) => format!("Click-through on. {k} turns it off"),
        });
    }

    // ---- hotkeys ----

    pub fn hotkey_text(&self, id: i32) -> &str {
        match id {
            SPOT => &self.settings.identify_hotkey,
            CLICK_THROUGH => &self.settings.clickthrough_hotkey,
            PAUSE => &self.settings.pause_hotkey,
            EARLIER => &self.settings.nudge_back_hotkey,
            LATER => &self.settings.nudge_fwd_hotkey,
            _ => &self.settings.overlay_hotkey,
        }
    }

    pub fn set_hotkey(&mut self, id: i32, text: String) {
        let taken = HOTKEYS
            .into_iter()
            .any(|(other, _)| other != id && !text.is_empty() && self.hotkey_text(other) == text);
        if taken {
            self.record_hotkey(None);
            return self.say_problem("That combination already does something else here");
        }
        match id {
            SPOT => self.settings.identify_hotkey = text,
            CLICK_THROUGH => self.settings.clickthrough_hotkey = text,
            PAUSE => self.settings.pause_hotkey = text,
            EARLIER => self.settings.nudge_back_hotkey = text,
            LATER => self.settings.nudge_fwd_hotkey = text,
            _ => self.settings.overlay_hotkey = text,
        }
        self.recording_hotkey = None;
        self.apply_hotkeys();
        self.settings_changed();
        let key = crate::hotkey::pretty(self.hotkey_text(id));
        self.say(format!("Hotkey set: {key}"));
    }

    pub fn record_hotkey(&mut self, id: Option<i32>) {
        self.recording_hotkey = id;
        // The current combinations must reach the window while a new one is recorded.
        match id {
            Some(_) => self.hotkeys.set(vec![]),
            None => self.apply_hotkeys(),
        }
    }

    fn apply_hotkeys(&mut self) {
        self.hotkey_errors.clear();
        self.hotkeys.set(HOTKEYS.map(|(id, _)| (id, self.hotkey_text(id).to_string())).to_vec());
    }

    fn on_hotkey(&mut self, ctx: &Context, event: HotkeyEvent) {
        match event {
            HotkeyEvent::Pressed(SPOT) if self.is_listening() => self.cancel(),
            HotkeyEvent::Pressed(SPOT) => self.spot(),
            HotkeyEvent::Pressed(CLICK_THROUGH) => {
                let on = !self.click_through;
                self.set_click_through(ctx, on);
            }
            HotkeyEvent::Pressed(PAUSE) => {
                if self.song.is_some() {
                    self.toggle_pause();
                }
            }
            HotkeyEvent::Pressed(id @ (EARLIER | LATER)) => {
                self.nudge(if id == LATER { 0.5 } else { -0.5 });
                if let Some(s) = &self.song {
                    let text = format!("Lyrics shifted by {:+.1} s", s.nudge);
                    self.say(text);
                }
            }
            HotkeyEvent::Pressed(_) => {
                let was_hidden = !self.visible;
                let on = !self.overlay || was_hidden;
                self.set_overlay(ctx, on);
                if on {
                    self.show(ctx);
                    self.overlay_from_tray = was_hidden;
                } else if std::mem::take(&mut self.overlay_from_tray) {
                    // It was only opened for a look, so go back to the tray.
                    self.hide(ctx);
                }
            }
            HotkeyEvent::Rejected(id, why) => {
                let key = crate::hotkey::pretty(self.hotkey_text(id));
                self.say_problem(format!("{key} does not work: {why}"));
                self.hotkey_errors.push((id, why));
            }
        }
    }

    // ---- updates of the original app ----

    pub fn check_release(&mut self) {
        self.checking_release = true;
        let mailbox = self.mailbox.clone();
        std::thread::spawn(move || {
            mailbox.send(Msg::Release(net::latest_original_release()));
        });
    }

    // ---- once per frame ----

    fn on_message(&mut self, ctx: &Context, msg: Msg) {
        match msg {
            Msg::Job(run, e) => self.on_job(ctx, run, e),
            Msg::Media(e) => self.on_media(e),
            Msg::Hotkey(e) => self.on_hotkey(ctx, e),
            Msg::Front(name) => {
                self.front = name;
                self.update_game(ctx);
            }
            Msg::ShowWindow => self.show(ctx),
            Msg::Release(r) => {
                self.checking_release = false;
                self.release = Some(r);
            }
            Msg::Candidates(run, result) if run == self.picker.run => {
                self.picker.busy = false;
                match result {
                    Ok(list) => {
                        let text: String = list.iter().map(LyricsCandidate::summary).collect();
                        self.need_fonts(&text);
                        self.picker.results = list;
                    }
                    Err(e) => {
                        crate::log!("lyrics search failed: {e}");
                        self.picker.error = "Could not reach the lyrics service".into();
                    }
                }
            }
            Msg::Candidates(..) => {}
            Msg::Toast(choice) => match choice.as_str() {
                "copy" => self.copy_track(ctx),
                "link" => self.open_link(),
                _ => {
                    self.view = View::Lyrics;
                    self.show(ctx);
                }
            },
            Msg::Menu(id) => match id.as_str() {
                "show" => self.show(ctx),
                "spot" => self.spot(),
                "overlay" => {
                    let on = !(self.overlay && self.visible);
                    self.set_overlay(ctx, on);
                    self.show(ctx);
                }
                "unlock" => self.set_click_through(ctx, false),
                "auto" => {
                    let on = !self.settings.auto_spot;
                    self.set_auto_spot(on);
                }
                "copy" => self.copy_track(ctx),
                "quit" => self.quit(ctx),
                _ => {}
            },
        }
    }

    pub fn set_auto_spot(&mut self, on: bool) {
        self.settings.auto_spot = on;
        self.tray_auto.set_checked(on);
        self.next_auto_spot = None;
        self.settings_changed();
        self.say(if on { "Auto-spot on: the next song is found by itself" } else { "Auto-spot off" });
    }

    /// Notice the end of a song, and look for the next one when auto-spot is on.
    fn check_song_end(&mut self) {
        if self.paused_at.is_some() || self.is_listening() {
            return;
        }
        let position = self.position();
        let Some(song) = &mut self.song else { return };
        let last_line = match &song.lyrics {
            Lyrics::Ready(l) => l.synced_lines.last().map(|l| l.time_sec + 12.0),
            _ => None,
        };
        let Some(end) = song.track.duration_sec.map(|d| d + 3.0).or(last_line) else { return };
        if song.ended || position < end {
            return;
        }
        song.ended = true;
        // The player says when the next song starts, except inside a mix.
        let follows = song.player.is_some()
            && !song.heard
            && (self.settings.auto_media_sync || self.settings.follow_player);
        if self.settings.auto_spot && !follows {
            let now = monotonic();
            self.next_auto_spot = Some((now + 1.2).max(self.last_auto_spot + 12.0));
            self.say("Song ended → spotting the next one...");
        } else if !follows {
            self.say("Song ended");
        }
    }

    pub fn active_line(&self) -> Option<usize> {
        let lines = &self.song.as_ref()?.synced()?.synced_lines;
        active_line_index(lines, self.position())
    }

    pub fn tick(&mut self, ctx: &Context) {
        while let Ok(msg) = self.inbox.try_recv() {
            self.on_message(ctx, msg);
        }
        let now = monotonic();
        if !self.status.is_empty() && now > self.status_until && !self.is_listening() {
            self.status.clear();
            self.problem = false;
        }
        let action = self.skips.poll(&self.settings, self.is_listening(), now);
        self.act(action);
        self.check_song_end();
        if self.next_auto_spot.is_some_and(|t| now >= t) {
            self.next_auto_spot = None;
            self.last_auto_spot = now;
            if self.settings.auto_spot {
                self.spot();
            }
        }
        if self.save_at.is_some_and(|t| now >= t) {
            self.save_now();
        }
        if self.banner.as_ref().is_some_and(|b| now >= b.until) {
            self.banner = None;
        }
        if self.banner.is_some() && !self.visible {
            ctx.send_viewport_cmd(ViewportCommand::RequestPaintWhileHidden);
        }
        if let Some((rect, wait)) = self.place.take() {
            if wait == 0 {
                if let Some(w) = self.window {
                    w.place(rect);
                }
                if !self.overlay {
                    ctx.send_viewport_cmd(ViewportCommand::MinInnerSize(MIN_SIZE.into()));
                }
            } else {
                self.place = Some((rect, wait - 1));
            }
            ctx.request_repaint();
        }
        let listening = self.is_listening();
        if listening != self.tray_listening {
            self.tray_listening = listening;
            let icon = &self.icons[listening as usize];
            ctx.send_viewport_cmd(ViewportCommand::Icon(Some(icon.clone())));
            if let Some(t) = &self._tray {
                let _ = t.set_icon(
                    tray_icon::Icon::from_rgba(icon.rgba.clone(), icon.width, icon.height).ok(),
                );
            }
        }
        if let Some(t) = self._tray.as_ref().filter(|_| !self.visible) {
            let name = self.song.as_ref().map(|s| s.track.display_name());
            let tip: String = name.unwrap_or_else(|| "LyricsLarper".into()).chars().take(100).collect();
            let _ = t.set_tooltip(Some(tip));
        }
        // Timed work continues while the window is hidden.
        let waiting = self.next_auto_spot.is_some()
            || self.skips.due.is_some()
            || self.save_at.is_some()
            || self.banner.is_some()
            || (self.settings.auto_spot && self.song.is_some() && self.paused_at.is_none());
        if waiting {
            ctx.request_repaint_after(std::time::Duration::from_millis(250));
        }
    }

    fn keyboard(&mut self, ctx: &Context) {
        if let Some(id) = self.recording_hotkey {
            let pressed = ctx.input_mut(|i| {
                let found = i.events.iter().find_map(|e| match e {
                    egui::Event::Key { key, physical_key, pressed: true, modifiers, .. } => {
                        let key = physical_key.unwrap_or(*key);
                        // Ctrl, Alt, Shift and Windows arrive as keys too, before the real one.
                        let held = ["Alt", "Control", "Ctrl", "Shift", "Super", "Meta"];
                        let only_held = held.iter().any(|h| key.name().starts_with(h));
                        (!only_held).then_some((key, *modifiers))
                    }
                    _ => None,
                });
                i.events.retain(|e| !matches!(e, egui::Event::Key { .. } | egui::Event::Text(_)));
                found
            });
            match pressed {
                Some((Key::Escape, _)) => self.record_hotkey(None),
                Some((Key::Backspace | Key::Delete, m)) if m.is_none() && id != SPOT => {
                    self.set_hotkey(id, String::new())
                }
                Some((key, m)) => match combo_text(key, m).and_then(|t| crate::hotkey::parse(&t).map(|_| t)) {
                    Ok(text) => self.set_hotkey(id, text),
                    Err(e) => self.say_problem(e),
                },
                None => {}
            }
            return;
        }
        if ctx.egui_wants_keyboard_input() {
            return;
        }
        let shift = ctx.input(|i| i.modifiers.shift);
        let step = if shift { 0.1 } else { 0.5 };
        let hit = |k: Key| ctx.input_mut(|i| i.consume_key(Modifiers::NONE, k) || i.consume_key(Modifiers::SHIFT, k));
        if self.view == View::Lyrics && self.song.is_some() && ctx.memory(|m| m.focused().is_none()) {
            if hit(Key::Space) {
                self.toggle_pause();
            }
            if hit(Key::ArrowLeft) {
                self.nudge(-step);
            }
            if hit(Key::ArrowRight) {
                self.nudge(step);
            }
        }
        if hit(Key::Escape) {
            if self.is_listening() {
                self.cancel();
            } else {
                self.view = View::Lyrics;
            }
        }
        if ctx.input(|i| i.events.iter().any(|e| matches!(e, egui::Event::Copy))) {
            self.copy_track(ctx);
        }
    }

    fn dropped_files(&mut self, ctx: &Context) {
        let files = ctx.input(|i| i.raw.dropped_files.clone());
        for f in files {
            let is_lrc = f.path().extension().is_some_and(|e| e.eq_ignore_ascii_case("lrc"));
            match f.bytes() {
                Ok(b) if is_lrc && b.len() < 2_000_000 => {
                    let name = f.path().file_stem().unwrap_or_default().to_string_lossy().into_owned();
                    self.import_lrc(&String::from_utf8_lossy(&b), &name);
                }
                _ => self.say_problem("Drop an .lrc lyrics file here"),
            }
        }
    }
}

/// The song on screen as the skip tracker sees it.
fn active(song: &Option<Song>) -> Active<'_> {
    song.as_ref().map_or(Active::default(), |s| Active {
        track: Some(&s.track),
        app: s.player.as_deref(),
        media: s.media.as_ref(),
    })
}

/// Write a key press the way hotkeys are stored.
fn combo_text(key: Key, m: Modifiers) -> Result<String, String> {
    let name = match key {
        Key::Space => "<space>".to_string(),
        Key::PageUp => "<page_up>".into(),
        Key::PageDown => "<page_down>".into(),
        Key::ArrowLeft => "<left>".into(),
        Key::ArrowRight => "<right>".into(),
        Key::ArrowUp => "<up>".into(),
        Key::ArrowDown => "<down>".into(),
        Key::Home | Key::End | Key::Insert | Key::Delete | Key::Tab | Key::Enter | Key::Backspace => {
            format!("<{}>", key.name().to_lowercase())
        }
        Key::Semicolon => ";".into(),
        Key::Equals | Key::Plus => "=".into(),
        Key::Comma => ",".into(),
        Key::Minus => "-".into(),
        Key::Period => ".".into(),
        Key::Slash => "/".into(),
        Key::Backtick => "`".into(),
        Key::OpenBracket => "[".into(),
        Key::CloseBracket => "]".into(),
        Key::Backslash => "\\".into(),
        Key::Quote => "'".into(),
        k => {
            let n = k.name().to_lowercase();
            let function = n.len() > 1 && n.starts_with('f') && n[1..].parse::<u8>().is_ok();
            if n.len() == 1 {
                n
            } else if function {
                format!("<{n}>")
            } else {
                return Err(format!("{} cannot be used in a hotkey", k.name()));
            }
        }
    };
    let mut out = String::new();
    for (on, text) in [(m.ctrl, "<ctrl>+"), (m.alt, "<alt>+"), (m.shift, "<shift>+")] {
        if on {
            out += text;
        }
    }
    Ok(out + &name)
}

impl eframe::App for App {
    fn logic(&mut self, ctx: &Context, _: &mut eframe::Frame) {
        let closing = ctx.input(|i| i.viewport().close_requested());
        if closing && !self.quitting {
            // Alt+F4 and the taskbar close button go to the tray too.
            ctx.send_viewport_cmd(ViewportCommand::CancelClose);
            self.hide(ctx);
        }
        self.maximized = ctx.input(|i| i.viewport().maximized.unwrap_or(false));
        self.tick(ctx);
    }

    fn ui(&mut self, ui: &mut Ui, _: &mut eframe::Frame) {
        let ctx = ui.ctx().clone();
        if self.visible {
            self.keyboard(&ctx);
            self.dropped_files(&ctx);
            self.draw(ui);
        }
        self.draw_banner(&ctx);
    }

    fn clear_color(&self, _: &Visuals) -> [f32; 4] {
        [0.0; 4]
    }

    fn on_exit(&mut self, _: Option<&eframe::glow::Context>) {
        self.cancel_quietly();
        self.save_now();
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn pressed_keys_become_valid_hotkeys() {
        let ctrl_alt = Modifiers { ctrl: true, alt: true, ..Default::default() };
        assert_eq!(combo_text(Key::S, ctrl_alt).unwrap(), "<ctrl>+<alt>+s");
        for key in [Key::F9, Key::Num1, Key::PageUp, Key::Home, Key::Semicolon, Key::Space] {
            let text = combo_text(key, ctrl_alt).unwrap();
            assert!(crate::hotkey::parse(&text).is_ok(), "{text}");
        }
    }
}
