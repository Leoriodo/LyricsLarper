//! Watches what Windows media players report (the same information as the volume flyout)
//! and sends them play, pause, skip and seek commands.

use crate::media_sync::{live_position, seek_delta, MediaId};
use crate::monotonic;
use std::collections::HashMap;
use std::sync::mpsc::{self, RecvTimeoutError};
use std::time::{Duration, Instant};
use windows::core::{Error, Result as WinResult, RuntimeType, HRESULT};
use windows::Foundation::{AsyncStatus, IAsyncOperation, TypedEventHandler};
use windows::Storage::Streams::DataReader;
use windows::Media::Control::{
    GlobalSystemMediaTransportControlsSession as WinSession,
    GlobalSystemMediaTransportControlsSessionManager as Manager,
    GlobalSystemMediaTransportControlsSessionPlaybackStatus as Status,
};
use windows::Win32::System::Com::{CoInitializeEx, COINIT_MULTITHREADED};

#[derive(Debug, Clone, PartialEq)]
pub struct Session {
    /// Identifies the player, for example "Spotify.exe".
    pub app: String,
    pub media: MediaId,
    pub album: String,
    pub playing: bool,
    pub position: Option<f64>,
    pub duration: f64,
    pub can_seek: bool,
    /// Monotonic time of this reading.
    pub read_at: f64,
    /// The one Windows shows in its own controls.
    pub current: bool,
}

impl Session {
    pub fn position_at(&self, now: f64) -> Option<f64> {
        let p = self.position? + if self.playing { now - self.read_at } else { 0.0 };
        Some(if self.duration > 0.0 { p.min(self.duration) } else { p })
    }

    /// "Spotify.exe" or "SpotifyAB.SpotifyMusic_x!Spotify" as "Spotify".
    pub fn app_name(&self) -> String {
        let name = self.app.rsplit(['!', '\\', '/']).next().unwrap_or("");
        let name = name.trim_end_matches(".exe").trim_end_matches(".EXE");
        let known = [("chrome", "Chrome"), ("msedge", "Edge"), ("firefox", "Firefox"),
            ("spotify", "Spotify")];
        match known.iter().find(|(k, _)| name.to_lowercase().starts_with(k)) {
            Some((_, nice)) => (*nice).into(),
            None if name.len() == 16 && name.bytes().all(|b| b.is_ascii_hexdigit()) => {
                "Browser".into() // Firefox registers under a random-looking id
            }
            None => name.into(),
        }
    }
}

#[derive(Debug, Clone, PartialEq)]
pub enum MediaEvent {
    Sessions(Vec<Session>),
    Playback { app: String, media: MediaId, playing: bool },
    TrackChanged { app: String, new: MediaId, prev: MediaId, playing: bool },
    Seeked { media: MediaId, delta: f64 },
}

#[derive(Debug, Clone)]
pub enum Command {
    PlayPause(String),
    Next(String),
    Previous(String),
    Seek(String, f64),
    /// Windows says something changed, so look now.
    Look,
}

/// Wait for Windows, but not forever: a player that hangs must not stop everything.
fn finish<T: RuntimeType + 'static>(op: IAsyncOperation<T>) -> WinResult<T> {
    let end = Instant::now() + Duration::from_millis(1500);
    while op.Status()? == AsyncStatus::Started {
        if Instant::now() > end {
            let _ = op.Cancel();
            return Err(Error::new(HRESULT(0x8007_05B4_u32 as i32), "the player did not answer"));
        }
        std::thread::sleep(Duration::from_millis(2));
    }
    op.GetResults()
}

/// Asks Windows to report changes at once. Regular looks still catch whatever it misses.
struct Alerts {
    tx: mpsc::Sender<Command>,
    /// Players are only reported on while their object is kept.
    players: HashMap<String, WinSession>,
}

impl Alerts {
    fn watch_manager(&self, manager: &Manager) -> WinResult<()> {
        let tx = self.tx.clone();
        manager.SessionsChanged(&TypedEventHandler::new(move |_, _| {
            let _ = tx.send(Command::Look);
            Ok(())
        }))?;
        Ok(())
    }

    fn watch(&mut self, app: &str, session: &WinSession) -> WinResult<()> {
        if self.players.contains_key(app) {
            return Ok(());
        }
        let (a, b, c) = (self.tx.clone(), self.tx.clone(), self.tx.clone());
        session.MediaPropertiesChanged(&TypedEventHandler::new(move |_, _| {
            let _ = a.send(Command::Look);
            Ok(())
        }))?;
        session.PlaybackInfoChanged(&TypedEventHandler::new(move |_, _| {
            let _ = b.send(Command::Look);
            Ok(())
        }))?;
        session.TimelinePropertiesChanged(&TypedEventHandler::new(move |_, _| {
            let _ = c.send(Command::Look);
            Ok(())
        }))?;
        self.players.insert(app.into(), session.clone());
        Ok(())
    }
}

pub struct Observer {
    commands: mpsc::Sender<Command>,
}

impl Observer {
    pub fn start(emit: impl Fn(MediaEvent) + Send + 'static) -> Self {
        let (tx, rx) = mpsc::channel::<Command>();
        let alert = tx.clone();
        std::thread::spawn(move || {
            unsafe {
                let _ = CoInitializeEx(None, COINIT_MULTITHREADED);
            }
            let mut manager: Option<Manager> = None;
            let mut tracker = Tracker::default();
            let mut alerts = Alerts { tx: alert, players: HashMap::new() };
            loop {
                if manager.is_none() {
                    manager = Manager::RequestAsync().and_then(finish).ok();
                    alerts.players.clear();
                    if let Some(m) = &manager {
                        let _ = alerts.watch_manager(m);
                    }
                }
                let wait = Duration::from_millis(if manager.is_some() { 500 } else { 5000 });
                if let Some(m) = &manager {
                    match read(m, &mut alerts) {
                        Ok(sessions) => tracker.update(sessions).into_iter().for_each(&emit),
                        Err(_) => manager = None,
                    }
                }
                match rx.recv_timeout(wait) {
                    Ok(Command::Look) => {
                        // One change arrives as several reports. Take them together.
                        std::thread::sleep(Duration::from_millis(40));
                        let waiting: Vec<Command> = rx.try_iter().collect();
                        for command in waiting {
                            if let (Some(m), false) = (&manager, matches!(command, Command::Look)) {
                                if let Err(e) = run(m, &command) {
                                    crate::log!("media command failed: {e}");
                                }
                            }
                        }
                    }
                    Ok(command) => {
                        if let Some(m) = &manager {
                            if let Err(e) = run(m, &command) {
                                crate::log!("media command failed: {e}");
                            }
                        }
                    }
                    Err(RecvTimeoutError::Timeout) => {}
                    Err(RecvTimeoutError::Disconnected) => return,
                }
            }
        });
        Self { commands: tx }
    }

    pub fn send(&self, command: Command) {
        let _ = self.commands.send(command);
    }
}

fn read(manager: &Manager, alerts: &mut Alerts) -> WinResult<Vec<Session>> {
    let current = manager.GetCurrentSession().and_then(|s| s.SourceAppUserModelId()).ok();
    let mut out = Vec::new();
    for s in manager.GetSessions()? {
        if let Ok(mut session) = read_session(&s) {
            let _ = alerts.watch(&session.app, &s);
            session.current = current.as_ref().is_some_and(|c| *c == *session.app);
            out.push(session);
        }
    }
    alerts.players.retain(|app, _| out.iter().any(|s| s.app == *app));
    Ok(out)
}

/// The picture a player shows for its song, as image file bytes.
pub fn picture(app: &str) -> WinResult<Vec<u8>> {
    let manager = finish(Manager::RequestAsync()?)?;
    for s in manager.GetSessions()? {
        if s.SourceAppUserModelId()?.to_string_lossy() != *app {
            continue;
        }
        let stream = finish(finish(s.TryGetMediaPropertiesAsync()?)?.Thumbnail()?.OpenReadAsync()?)?;
        let size = stream.Size()?.min(8_000_000) as u32;
        let reader = DataReader::CreateDataReader(&stream)?;
        reader.LoadAsync(size)?.join()?;
        let mut bytes = vec![0; reader.UnconsumedBufferLength()? as usize];
        reader.ReadBytes(&mut bytes)?;
        return Ok(bytes);
    }
    Ok(Vec::new())
}

fn read_session(s: &WinSession) -> WinResult<Session> {
    let props = finish(s.TryGetMediaPropertiesAsync()?)?;
    let info = s.GetPlaybackInfo()?;
    let playing = info.PlaybackStatus()? == Status::Playing;
    let can_seek =
        info.Controls().and_then(|c| c.IsPlaybackPositionEnabled()).unwrap_or(false);
    let line = s.GetTimelineProperties()?;
    let seconds = |ticks: i64| ticks as f64 / 1e7;
    let start = seconds(line.StartTime()?.duration);
    let duration = (seconds(line.EndTime()?.duration) - start).max(0.0);
    let updated = line.LastUpdatedTime()?.universal_time;
    // Windows counts these ticks from the year 1601.
    let now = chrono::Utc::now().timestamp_micros() as f64 / 1e6 + 11_644_473_600.0;
    let age = (updated > 0).then(|| now - seconds(updated));
    let raw = seconds(line.Position()?.duration) - start;
    Ok(Session {
        app: s.SourceAppUserModelId()?.to_string_lossy(),
        media: MediaId::new(&props.Title()?.to_string_lossy(), &props.Artist()?.to_string_lossy()),
        album: props.AlbumTitle()?.to_string_lossy(),
        playing,
        position: live_position(raw, duration, age, playing),
        duration,
        can_seek,
        read_at: monotonic(),
        current: false,
    })
}

fn run(manager: &Manager, command: &Command) -> WinResult<()> {
    let app = match command {
        Command::PlayPause(a) | Command::Next(a) | Command::Previous(a) | Command::Seek(a, _) => a,
        Command::Look => return Ok(()),
    };
    for s in manager.GetSessions()? {
        if s.SourceAppUserModelId()?.to_string_lossy() != *app {
            continue;
        }
        let done = match command {
            Command::Look => break,
            Command::PlayPause(_) => s.TryTogglePlayPauseAsync()?,
            Command::Next(_) => s.TrySkipNextAsync()?,
            Command::Previous(_) => s.TrySkipPreviousAsync()?,
            Command::Seek(_, to) => s.TryChangePlaybackPositionAsync((to * 1e7) as i64)?,
        };
        finish(done)?;
        break;
    }
    Ok(())
}

/// Turns successive readings into events.
#[derive(Default)]
struct Tracker {
    last: HashMap<String, Session>,
    now: f64,
}

impl Tracker {
    fn update(&mut self, sessions: Vec<Session>) -> Vec<MediaEvent> {
        let mut events = Vec::new();
        let mut next = HashMap::new();
        for s in &sessions {
            let mut keep = s.clone();
            if let Some(old) = self.last.get(&s.app) {
                if s.media.title.trim().is_empty() {
                    // Players clear the title for a moment between songs.
                    keep.media = old.media.clone();
                } else if !old.media.title.is_empty() && !s.media.same_as(&old.media) {
                    events.push(MediaEvent::TrackChanged {
                        app: s.app.clone(),
                        new: s.media.clone(),
                        prev: old.media.clone(),
                        playing: s.playing,
                    });
                } else {
                    if s.playing != old.playing {
                        events.push(MediaEvent::Playback {
                            app: s.app.clone(),
                            media: s.media.clone(),
                            playing: s.playing,
                        });
                    }
                    let dt = s.read_at - old.read_at;
                    let jump = old
                        .position
                        .zip(s.position)
                        .and_then(|(a, b)| seek_delta(a, b, dt, old.playing, s.playing));
                    if let Some(delta) = jump {
                        events.push(MediaEvent::Seeked { media: s.media.clone(), delta });
                    }
                }
            }
            next.insert(s.app.clone(), keep);
        }
        // Browsers drop out for a moment now and then, also between two songs.
        let now = sessions.iter().map(|s| s.read_at).fold(self.now, f64::max);
        for (app, old) in self.last.drain() {
            if now - old.read_at < 15.0 {
                next.entry(app).or_insert(old);
            }
        }
        self.now = now;
        self.last = next;
        events.insert(0, MediaEvent::Sessions(sessions));
        events
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn at(title: &str, playing: bool, position: f64, read_at: f64) -> Session {
        Session {
            app: "Spotify.exe".into(),
            media: MediaId::new(title, "A"),
            album: String::new(),
            playing,
            position: Some(position),
            duration: 200.0,
            can_seek: true,
            read_at,
            current: true,
        }
    }

    #[test]
    fn readings_become_events() {
        let mut t = Tracker::default();
        assert_eq!(t.update(vec![at("One", true, 10.0, 0.0)]).len(), 1);
        assert_eq!(t.update(vec![at("One", true, 10.5, 0.5)]).len(), 1);
        let e = t.update(vec![at("One", true, 60.0, 1.0)]);
        assert!(matches!(e[1], MediaEvent::Seeked { delta, .. } if (delta - 49.0).abs() < 0.01));
        let e = t.update(vec![at("One", false, 60.2, 1.5)]);
        assert!(matches!(e[1], MediaEvent::Playback { playing: false, .. }));
        assert_eq!(t.update(vec![at("", false, 0.0, 2.0)]).len(), 1);
        let e = t.update(vec![at("Two", true, 0.0, 2.5)]);
        assert!(matches!(&e[1], MediaEvent::TrackChanged { prev, .. } if prev.title == "One"));
        // Gone for a moment between two songs.
        assert_eq!(t.update(vec![]).len(), 1);
        let e = t.update(vec![at("Three", true, 0.0, 4.0)]);
        assert!(matches!(&e[1], MediaEvent::TrackChanged { prev, .. } if prev.title == "Two"));
    }

    #[test]
    fn app_names() {
        let mut s = at("x", true, 1.0, 0.0);
        assert_eq!(s.app_name(), "Spotify");
        s.app = "SpotifyAB.SpotifyMusic_zpdnekdrzrea0!Spotify".into();
        assert_eq!(s.app_name(), "Spotify");
        s.app = "308046B0AF4A39CB".into();
        assert_eq!(s.app_name(), "Browser");
        assert_eq!(s.position_at(4.0), Some(5.0));
    }
}
