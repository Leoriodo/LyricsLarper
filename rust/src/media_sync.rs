/*! Decides when Windows media playback (play, pause, seek, skip) moves the lyrics. */

use crate::lyrics::{clean_artist_name, clean_track_title};
use crate::models::{round_to, TrackInfo};
use crate::media::Session;
use crate::store::{stem, AppSettings};
use crate::text::normalize_media;
use regex::Regex;
use std::sync::LazyLock;

static BADGE: LazyLock<Regex> = LazyLock::new(|| Regex::new(r"^\s*[(\[]\d+[)\]]\s*").unwrap());

/** Removes the notification count that browser tabs put before a title, such as "(1) ". */
fn norm_title(title: &str) -> String {
    normalize_media(&BADGE.replace(title, ""))
}

/** Removes spaces, so "M.A.I" and "MAI" are the same. */
fn squash(normal: &str) -> String {
    normal.replace(' ', "")
}

/** The names a browser may give as the artist when it knows none. */
const NOT_ARTISTS: &[&str] = &[
    "youtube", "youtube music", "chrome", "google chrome", "helium", "microsoft edge", "edge",
    "firefox", "brave", "opera", "opera gx", "vimeo", "twitch", "soundcloud",
];

#[derive(Debug, Clone, PartialEq, Default)]
pub struct MediaId {
    pub title: String,
    pub artist: String,
}

impl MediaId {
    pub fn new(title: &str, artist: &str) -> Self {
        Self { title: title.into(), artist: artist.into() }
    }

    /** Returns whether both name the same track. Accepts players that fill in the artist late. */
    pub fn same_as(&self, other: &MediaId) -> bool {
        let (ta, tb) = (norm_title(&self.title), norm_title(&other.title));
        let (aa, ab) = (normalize_media(&self.artist), normalize_media(&other.artist));
        !ta.is_empty()
            && squash(&ta) == squash(&tb)
            && (aa.is_empty() || ab.is_empty() || squash(&aa) == squash(&ab))
    }

    /** Returns whether this session is playing `track`, so unrelated videos are ignored. */
    pub fn matches(&self, track: &TrackInfo) -> bool {
        let media_title = norm_title(&self.title);
        let combined = format!("{media_title} {}", normalize_media(&self.artist));
        let title = normalize_media(&clean_track_title(&track.title));
        if combined.trim().is_empty() || title.is_empty() {
            return false;
        }
        let (short_media, short_title) = (squash(&media_title), squash(&title));
        let title_matches = media_title.contains(&title)
            || (media_title.len() >= 5 && title.contains(&media_title))
            || (short_title.len() >= 3 && short_title == short_media)
            || (short_title.len() >= 5 && short_media.contains(&short_title));
        if !title_matches {
            return false;
        }
        // short or one-word titles turn up in unrelated videos, so the artist must match too
        if title.len() < 6 || !title.contains(' ') {
            let artist = normalize_media(&clean_artist_name(&track.artist));
            let mut words = artist.split(' ').filter(|w| w.len() >= 3).peekable();
            return words.peek().is_none() || words.any(|w| combined.contains(w));
        }
        true
    }

    /**
     * Returns whether this session names the track's artist. This is a weaker sign than `matches`,
     * for uploads such as a whole album.
     */
    pub fn names_artist(&self, track: &TrackInfo) -> bool {
        let artist = normalize_media(&clean_artist_name(&track.artist));
        let text = format!(" {} {} ", norm_title(&self.title), normalize_media(&self.artist));
        artist.len() >= 3 && text.contains(&format!(" {artist} "))
    }
}

/**
 * Returns whether the player certainly names a studio recording. Music services give an album, and
 * YouTube marks songs from record labels with "- Topic".
 */
pub fn is_official(media: &MediaId, album: &str) -> bool {
    !media.artist.trim().is_empty()
        && (!album.trim().is_empty() || media.artist.trim().to_lowercase().ends_with("- topic"))
}

/**
 * Works out title and artist from what a player reports. Video sites put "Artist - Title (Official
 * Video)" in the title and the channel name in the artist.
 */
pub fn track_from_media(media: &MediaId, album: &str) -> Option<TrackInfo> {
    static CHANNEL: LazyLock<Regex> =
        LazyLock::new(|| Regex::new(r"(?i)\s*(?:-\s*topic|vevo|official|music)\s*$").unwrap());
    let title = BADGE.replace(media.title.trim(), "").trim().to_string();
    let mut channel = media.artist.trim();
    if NOT_ARTISTS.contains(&channel.to_lowercase().as_str()) {
        channel = "";
    }
    let name = CHANNEL.replace(channel, "").trim().to_string();
    if title.is_empty() || (channel.is_empty() && !title.contains(" - ")) {
        return None;
    }
    let squash = |s: &str| squash(&normalize_media(s));
    let mut parts = title.splitn(2, " - ");
    let (left, right) = (parts.next().unwrap_or("").trim(), parts.next().unwrap_or("").trim());
    // a dash can also be part of the title, such as "Song - Remastered 2011"
    let suffix_only = clean_track_title(&title) == left;
    let (title, artist) = if right.is_empty() || suffix_only {
        (title.as_str(), if name.is_empty() { channel } else { &name })
    } else if !name.is_empty() && squash(right) == squash(&name) {
        (left, right)
    } else if album.is_empty() {
        (right, left)
    } else {
        (title.as_str(), channel)
    };
    Some(TrackInfo {
        album: album.trim().into(),
        provider: "Media player".into(),
        ..TrackInfo::new(&clean_track_title(title), artist)
    })
}

/**
 * Returns the live position. `age` is the seconds since the player last reported it. Returns None
 * when the player gives no usable timeline.
 */
pub fn live_position(position: f64, end: f64, age: Option<f64>, playing: bool) -> Option<f64> {
    if end <= 0.0 && position <= 0.0 {
        return None;
    }
    let mut pos = position.max(0.0);
    if playing {
        pos += age.filter(|a| (-2.0..=7200.0).contains(a))?.max(0.0);
    }
    Some(if end > 0.0 { pos.min(end) } else { pos })
}

/**
 * Returns the signed jump in seconds when the user seeks, or None for normal playback. A relative
 * jump keeps video intros and manual nudges intact.
 */
pub fn seek_delta(prev: f64, cur: f64, dt: f64, was_playing: bool, playing: bool) -> Option<f64> {
    let dt = dt.max(0.0);
    // catches a return to the start, even from the first seconds
    if cur <= 0.6 && prev >= 1.4 {
        return Some(round_to(cur - prev, 2));
    }
    let if_playing = cur - (prev + dt);
    let if_paused = cur - prev;
    let delta = match (was_playing, playing) {
        (true, true) => if_playing,
        (false, false) => if_paused,
        _ if if_playing <= 0.0 && if_paused >= 0.0 => return None,
        _ if if_paused.abs() < if_playing.abs() => if_paused,
        _ => if_playing,
    };
    (delta.abs() >= 2.0).then(|| round_to(delta, 2))
}

/** Tells the app what to do after a media event. */
#[derive(Debug, PartialEq)]
pub enum Action {
    None,
    SetPaused(bool),
    /** Cancels any running identification and pauses the old lyrics. */
    Skipped { status: &'static str },
    Status(&'static str),
    Identify,
}

pub const SPOTTING: &str = "Track skipped → spotting new song...";
pub const SKIPPED_PAUSED: &str = "Track skipped (paused)";

const BROWSERS: &[&str] = &[
    "chrome", "msedge", "edge", "firefox", "brave", "opera", "vivaldi", "helium", "zen", "arc",
    "chromium", "librewolf", "waterfox", "thorium",
];

/**
 * Returns whether a session belongs to a program such as "chrome.exe". Chromium browsers share
 * that file name, and Firefox names its sessions with 16 hex digits.
 */
fn belongs(session: &str, process: &str) -> bool {
    let (session, name) = (session.to_lowercase(), stem(process).to_lowercase());
    if name.is_empty() {
        return false;
    }
    let browser = |s: &str| {
        s.split(|c: char| !c.is_alphanumeric()).any(|w| BROWSERS.contains(&w))
            || (s.len() == 16 && s.chars().all(|c| c.is_ascii_hexdigit()))
    };
    session.contains(&name) || (browser(&name) && browser(&session))
}

/**
 * Returns the player that can name the song being listened to. This is the one that just skipped,
 * or the only one playing. Returns None when several play.
 */
pub fn player_to_ask<'a>(
    sessions: &'a [Session],
    skipped: Option<&str>,
    settings: &AppSettings,
) -> Option<&'a Session> {
    if !settings.auto_media_sync {
        return None;
    }
    let playing = || {
        sessions.iter().filter(|s| {
            s.playing
                && (settings.audio_source != "process" || belongs(&s.app, &settings.target_process))
        })
    };
    playing()
        .find(|s| skipped == Some(s.app.as_str()))
        .or_else(|| playing().next().filter(|_| playing().count() == 1))
        .filter(|s| s.position.is_some() && s.duration >= 45.0)
}

/** Holds the song on screen and the player it is tied to. */
#[derive(Default, Clone, Copy)]
pub struct Active<'a> {
    pub track: Option<&'a TrackInfo>,
    pub app: Option<&'a str>,
    pub media: Option<&'a MediaId>,
}

impl Active<'_> {
    fn is_from(&self, app: &str) -> bool {
        self.track.is_some() && self.app == Some(app)
    }

    fn shows(&self, app: &str, media: &MediaId) -> bool {
        self.track.is_some_and(|t| media.matches(t))
            || (self.is_from(app) && self.media.is_some_and(|m| m.same_as(media)))
    }
}

/**
 * The wait after a skip, in seconds. It absorbs quick repeated skips and lets the player report
 * the new position.
 */
const AFTER_SKIP: f64 = 0.55;

/** Tracks skips, so quick A -> B -> C presses cause one identification. */
#[derive(Default)]
pub struct SkipTracker {
    pub pending: Option<MediaId>,
    /** The player that skipped. */
    pub app: Option<String>,
    waiting_play: bool,
    retries: u32,
    /** The monotonic time at which to identify the new song. */
    pub due: Option<f64>,
}

impl SkipTracker {
    pub fn reset(&mut self) {
        *self = Self::default();
    }

    /** Schedules a look at what this player is playing. */
    pub fn look_at(&mut self, app: &str, media: &MediaId, due: f64) {
        *self = Self {
            pending: Some(media.clone()),
            app: Some(app.into()),
            due: Some(due),
            ..Self::default()
        };
    }

    pub fn on_playback(
        &mut self,
        app: &str,
        media: &MediaId,
        playing: bool,
        active: Active,
        settings: &AppSettings,
        now: f64,
    ) -> Action {
        if !settings.auto_media_sync {
            return Action::None;
        }
        if self.pending.as_ref().is_some_and(|p| media.same_as(p)) {
            if !playing {
                self.due = None;
                self.waiting_play = true;
                return Action::Status(SKIPPED_PAUSED);
            }
            if self.waiting_play {
                self.waiting_play = false;
                self.due = Some(now + AFTER_SKIP);
                return Action::Status(SPOTTING);
            }
            return Action::None;
        }
        if active.shows(app, media) { Action::SetPaused(!playing) } else { Action::None }
    }

    pub fn on_track_changed(
        &mut self,
        app: &str,
        [new, prev]: [&MediaId; 2],
        playing: bool,
        active: Active,
        settings: &AppSettings,
        now: f64,
    ) -> Action {
        if !settings.auto_media_sync && !settings.auto_spot {
            return Action::None;
        }
        let from_pending = self.pending.as_ref().is_some_and(|p| prev.same_as(p))
            || self.app.as_deref() == Some(app);
        if !from_pending {
            if active.shows(app, new) {
                return Action::None;
            }
            let related = if active.track.is_some() || self.pending.is_some() {
                active.shows(app, prev) || active.is_from(app)
            } else {
                settings.auto_spot
            };
            if !related {
                return Action::None;
            }
        }
        self.pending = Some(new.clone());
        self.app = Some(app.into());
        self.retries = 0;
        self.waiting_play = !playing;
        self.due = playing.then_some(now + AFTER_SKIP);
        Action::Skipped { status: if playing { SPOTTING } else { SKIPPED_PAUSED } }
    }

    /**
     * Returns `Identify` once the delay has passed and no worker is running. Must be called
     * regularly.
     */
    pub fn poll(&mut self, settings: &AppSettings, worker_running: bool, now: f64) -> Action {
        if !self.due.is_some_and(|d| now >= d) {
            return Action::None;
        }
        self.due = None;
        if !settings.auto_media_sync && !settings.auto_spot {
            self.reset();
            return Action::None;
        }
        if worker_running {
            if self.retries < 12 {
                self.retries += 1;
                self.due = Some(now + 0.25);
            }
            return Action::None;
        }
        self.retries = 0;
        Action::Identify
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn id(t: &str, a: &str) -> MediaId {
        MediaId::new(t, a)
    }

    #[test]
    fn recognizes_the_same_song_across_players() {
        let t = TrackInfo::new("7 Years", "Lukas Graham");
        assert!(id("7 Years", "Lukas Graham").matches(&t));
        assert!(id("Lukas Graham - 7 Years [Official Music Video]", "Lukas Graham").matches(&t));
        assert!(!id("I Built a Mega Base in Minecraft", "SomeYouTuber").matches(&t));
        assert!(!id("", "").matches(&t));
        let es = TrackInfo::new("Un Siglo Sin Ti", "Chayanne");
        assert!(id("Chayanne - Un Siglo Sin Ti (Vídeo Oficial)", "ChayanneVEVO").matches(&es));
        let short = TrackInfo::new("Nights", "Frank Ocean");
        assert!(!id("100 Nights in Survival Mode", "GamerChannel").matches(&short));
        assert!(id("Frank Ocean - Nights (Audio)", "YouTube").matches(&short));
    }

    #[test]
    fn same_media_ignores_badges_and_late_artists() {
        assert!(id("(1) A - Song", "YouTube").same_as(&id("(2) A - Song", "YouTube")));
        assert!(id("7 Years", "").same_as(&id("7 Years", "Lukas Graham")));
        assert!(!id("7 Years", "X").same_as(&id("Mama Said", "X")));
        assert!(!id("Intro", "Artist A").same_as(&id("Intro", "Artist B")));
    }

    #[test]
    fn positions_and_seeks() {
        assert_eq!(live_position(30.0, 240.0, Some(12.5), true), Some(42.5));
        assert_eq!(live_position(30.0, 240.0, Some(12.5), false), Some(30.0));
        assert_eq!(live_position(235.0, 240.0, Some(12.5), true), Some(240.0));
        assert_eq!(live_position(0.0, 0.0, Some(1.0), true), None);
        assert_eq!(live_position(30.0, 240.0, None, true), None);
        assert_eq!(seek_delta(30.0, 30.7, 0.5, true, true), None);
        assert_eq!(seek_delta(30.0, 75.5, 0.5, true, true), Some(45.0));
        assert_eq!(seek_delta(60.0, 45.5, 0.5, true, true), Some(-15.0));
        assert_eq!(seek_delta(30.0, 30.3, 0.5, true, false), None);
        assert_eq!(seek_delta(30.0, 120.0, 0.5, false, false), Some(90.0));
        assert_eq!(seek_delta(1.6, 0.0, 0.1, true, true), Some(-1.6));
    }

    #[test]
    fn reads_songs_from_player_details() {
        let track = |t: &str, a: &str, album: &str| {
            track_from_media(&id(t, a), album).map(|t| (t.artist, t.title))
        };
        let pair = |a: &str, t: &str| Some((a.to_string(), t.to_string()));
        let want = pair("Rick Astley", "Never Gonna Give You Up");
        assert_eq!(
            track("(3) Rick Astley - Never Gonna Give You Up (Official Music Video)", "RickAstleyVEVO", ""),
            want
        );
        assert_eq!(track("Never Gonna Give You Up", "Rick Astley - Topic", ""), want);
        assert_eq!(track("Never Gonna Give You Up - Rick Astley", "Rick Astley", ""), want);
        assert_eq!(track("Here Comes The Sun - Remastered 2009", "The Beatles", "Abbey Road"),
            pair("The Beatles", "Here Comes The Sun"));
        assert_eq!(track("Podcast 12", "", ""), None);
    }

    fn on(track: &TrackInfo) -> Active<'_> {
        Active { track: Some(track), ..Default::default() }
    }

    #[test]
    fn a_song_heard_under_another_title_still_follows_its_player() {
        let (mut s, t, cfg) = setup();
        let video = id("Siete A\u{f1}os (letra)", "Canal");
        let next = id("Otra", "Canal");
        let tied = Active { track: Some(&t), app: Some("P"), media: Some(&video) };
        assert_eq!(s.on_playback("P", &video, false, tied, &cfg, 0.0), Action::SetPaused(true));
        assert_eq!(s.on_playback("Q", &video, false, tied, &cfg, 0.0), Action::None);
        let skip = |s: &mut SkipTracker, app| s.on_track_changed(app, [&next, &video], true, tied, &cfg, 0.0);
        assert_eq!(skip(&mut s, "Q"), Action::None);
        assert_eq!(skip(&mut s, "P"), Action::Skipped { status: SPOTTING });
    }

    #[test]
    fn knows_official_songs_and_odd_spellings() {
        assert!(is_official(&id("TELEKINESIS", "Travis Scott - Topic"), ""));
        assert!(is_official(&id("7 Years", "Lukas Graham"), "Lukas Graham"));
        assert!(!is_official(&id("Lukas Graham - 7 Years", "Lukas Graham"), ""));
        assert!(!is_official(&id("7 Years", ""), "Album"));
        assert!(id("MAI", "Milo J").matches(&TrackInfo::new("M.A.I", "Milo j")));
        assert!(id("M.A.I", "").same_as(&id("MAI", "Milo J")));
        assert_eq!(track_from_media(&id("Podcast", "YouTube"), ""), None);
        let t = track_from_media(&id("Queen - Bohemian Rhapsody", "YouTube"), "").unwrap();
        assert_eq!((t.artist.as_str(), t.title.as_str()), ("Queen", "Bohemian Rhapsody"));
        let t = TrackInfo::new("Save Your Tears", "The Weeknd");
        assert!(id("After Hours (Full Album)", "The Weeknd").names_artist(&t));
        assert!(!id("The best goals of the year", "Football").names_artist(&t));
    }

    #[test]
    fn asks_the_right_player() {
        let session = |app: &str, playing| Session {
            app: app.into(),
            media: id("Song", "Artist"),
            album: String::new(),
            playing,
            position: Some(5.0),
            duration: 200.0,
            can_seek: true,
            read_at: 0.0,
            current: false,
        };
        let mut cfg = AppSettings::default();
        let asked = |s: &[Session], skipped, cfg: &AppSettings| {
            player_to_ask(s, skipped, cfg).map(|s| s.app.clone())
        };
        let one = [session("Helium", true), session("Spotify.exe", false)];
        assert_eq!(asked(&one, None, &cfg).as_deref(), Some("Helium"));
        let two = [session("Helium", true), session("Spotify.exe", true)];
        assert_eq!(asked(&two, None, &cfg), None);
        assert_eq!(asked(&two, Some("Spotify.exe"), &cfg).as_deref(), Some("Spotify.exe"));
        cfg.audio_source = "process".into();
        cfg.target_process = "chrome.exe".into();
        assert_eq!(asked(&two, None, &cfg).as_deref(), Some("Helium"));
        cfg.target_process = "discord.exe".into();
        assert_eq!(asked(&two, None, &cfg), None);
        cfg.target_process = "firefox.exe".into();
        assert_eq!(asked(&[session("308046B0AF4A39CB", true)], None, &cfg).as_deref(), Some("308046B0AF4A39CB"));
        cfg.auto_media_sync = false;
        assert_eq!(asked(&two, None, &cfg), None);
        let live = Session { duration: 0.0, ..session("Helium", true) };
        assert_eq!(asked(&[live], None, &AppSettings::default()), None);
    }

    fn setup() -> (SkipTracker, TrackInfo, AppSettings) {
        (SkipTracker::default(), TrackInfo::new("7 Years", "Lukas Graham"), AppSettings::default())
    }

    #[test]
    fn a_skip_identifies_once_after_the_delay() {
        let (mut s, t, cfg) = setup();
        let (a, b, c) = (id("7 Years", "Lukas Graham"), id("Song B", "B"), id("Song C", "C"));
        assert_eq!(
            s.on_track_changed("P", [&b, &a], true, on(&t), &cfg, 10.0),
            Action::Skipped { status: SPOTTING }
        );
        s.on_track_changed("P", [&c, &b], true, on(&t), &cfg, 10.4);
        assert_eq!((s.pending.clone(), s.app.as_deref()), (Some(c), Some("P")));
        assert_eq!(s.poll(&cfg, false, 10.7), Action::None);
        assert_eq!(s.poll(&cfg, true, 11.0), Action::None); // the old worker is still stopping
        assert_eq!(s.poll(&cfg, false, 11.3), Action::Identify);
        assert_eq!(s.poll(&cfg, false, 11.4), Action::None);
    }

    #[test]
    fn unrelated_or_disabled_skips_are_ignored() {
        let (mut s, t, mut cfg) = setup();
        let (x, y) = (id("Minecraft 2", "G"), id("Minecraft 1", "G"));
        assert_eq!(s.on_track_changed("P", [&x, &y], true, on(&t), &cfg, 0.0), Action::None);
        cfg.auto_media_sync = false;
        let a = id("7 Years", "Lukas Graham");
        assert_eq!(s.on_track_changed("P", [&x, &a], true, on(&t), &cfg, 0.0), Action::None);
        assert_eq!(s.pending, None);
    }

    #[test]
    fn a_skip_while_paused_waits_for_play() {
        let (mut s, t, cfg) = setup();
        let (a, b) = (id("7 Years", "Lukas Graham"), id("Mama Said", "Lukas Graham"));
        s.on_track_changed("P", [&b, &a], false, on(&t), &cfg, 0.0);
        assert_eq!(s.due, None);
        assert_eq!(s.on_playback("P", &b, true, on(&t), &cfg, 5.0), Action::Status(SPOTTING));
        assert_eq!(s.poll(&cfg, false, 6.3), Action::Identify);
    }
}
