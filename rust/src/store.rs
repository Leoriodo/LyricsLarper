//! Settings, theme, history, nudges and lyrics cache, kept as JSON files that
//! use the same names and fields as the original app.

use crate::lyrics::{self, song_key};
use crate::models::{display_name, round_to, LyricLine, LyricsResult, TrackInfo};
use crate::{
    DEFAULT_CAPTURE_SECONDS, DEFAULT_CLICKTHROUGH_HOTKEY, DEFAULT_HOTKEY, DEFAULT_OVERLAY_HOTKEY,
};
use chrono::{Datelike, Local, NaiveDateTime};
use serde::{de::DeserializeOwned, Deserialize, Serialize};
use std::collections::HashMap;
use std::path::{Path, PathBuf};
use std::time::{SystemTime, UNIX_EPOCH};
use std::{fs, io};

/// Where settings live. LYRICSLARPER_DATA overrides it, for a portable copy or testing.
pub fn data_dir() -> PathBuf {
    if let Some(dir) = std::env::var_os("LYRICSLARPER_DATA").filter(|d| !d.is_empty()) {
        return dir.into();
    }
    let base = std::env::var_os("LOCALAPPDATA").map(PathBuf::from);
    base.unwrap_or_else(std::env::temp_dir).join(crate::APP_NAME)
}

fn unix_now() -> f64 {
    SystemTime::now().duration_since(UNIX_EPOCH).map_or(0.0, |d| d.as_secs_f64())
}

/// A missing or damaged file gives the default value.
pub fn load_json<T: DeserializeOwned + Default>(path: &Path) -> T {
    fs::read(path).ok().and_then(|b| serde_json::from_slice(&b).ok()).unwrap_or_default()
}

/// Write to a temporary file first, so a crash never leaves a half-written one.
pub fn save_json<T: Serialize>(path: &Path, value: &T) -> io::Result<()> {
    if let Some(dir) = path.parent() {
        fs::create_dir_all(dir)?;
    }
    let tmp = path.with_extension("json.tmp");
    fs::write(&tmp, serde_json::to_vec_pretty(value)?)?;
    fs::rename(tmp, path)
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(default)]
pub struct AppSettings {
    pub identify_hotkey: String,
    pub clickthrough_hotkey: String,
    pub capture_duration: f64,
    /// "system" or "process".
    pub audio_source: String,
    pub target_process: String,
    pub always_on_top: bool,
    pub auto_spot: bool,
    pub auto_media_sync: bool,
    pub vocal_fallback_enabled: bool,
    pub vocal_model_size: String,
    pub normal_geometry: Option<[i32; 4]>,
    pub overlay_position: Option<[i32; 2]>,
    // Settings below are new in the Rust version.
    pub overlay_hotkey: String,
    /// Show lyrics for whatever the media player reports, without listening.
    pub follow_player: bool,
    pub notifications: bool,
    pub overlay_scale: f32,
    pub tray_hint_shown: bool,
    // These have the same names as in the original.
    pub pause_hotkey: String,
    pub nudge_back_hotkey: String,
    pub nudge_fwd_hotkey: String,
    pub auto_game_overlay: bool,
    pub game_profiles: Vec<GameProfile>,
}

/// Where the overlay goes while a game is in front.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(default)]
pub struct GameProfile {
    pub process_name: String,
    pub display_name: String,
    pub overlay_x: i32,
    pub overlay_y: i32,
    pub click_through: bool,
    pub enabled: bool,
}

impl Default for GameProfile {
    fn default() -> Self {
        Self {
            process_name: String::new(),
            display_name: String::new(),
            overlay_x: 80,
            overlay_y: 40,
            click_through: true,
            enabled: true,
        }
    }
}

impl GameProfile {
    pub fn label(&self) -> &str {
        let name = self.display_name.trim();
        if name.is_empty() { stem(&self.process_name) } else { name }
    }

    pub fn is_for(&self, process: &str) -> bool {
        let want = stem(&self.process_name);
        !want.is_empty() && want.eq_ignore_ascii_case(stem(process))
    }
}

/// "Game.exe" as "Game".
pub fn stem(process: &str) -> &str {
    let p = process.trim();
    match p.len().checked_sub(4).and_then(|i| Some((p.get(..i)?, p.get(i..)?))) {
        Some((name, end)) if end.eq_ignore_ascii_case(".exe") => name,
        _ => p,
    }
}

impl Default for AppSettings {
    fn default() -> Self {
        Self {
            identify_hotkey: DEFAULT_HOTKEY.into(),
            clickthrough_hotkey: DEFAULT_CLICKTHROUGH_HOTKEY.into(),
            capture_duration: DEFAULT_CAPTURE_SECONDS,
            audio_source: "system".into(),
            target_process: "Discord.exe".into(),
            always_on_top: false,
            auto_spot: false,
            auto_media_sync: true,
            vocal_fallback_enabled: true,
            vocal_model_size: "small".into(),
            normal_geometry: None,
            overlay_position: None,
            overlay_hotkey: DEFAULT_OVERLAY_HOTKEY.into(),
            follow_player: false,
            notifications: true,
            overlay_scale: 1.0,
            tray_hint_shown: false,
            pause_hotkey: String::new(),
            nudge_back_hotkey: String::new(),
            nudge_fwd_hotkey: String::new(),
            auto_game_overlay: false,
            game_profiles: Vec::new(),
        }
    }
}

impl AppSettings {
    pub fn normalized(mut self) -> Self {
        let or = |s: &str, default: &str| {
            let s = s.trim();
            if s.is_empty() { default.to_string() } else { s.to_string() }
        };
        self.identify_hotkey = or(&self.identify_hotkey, DEFAULT_HOTKEY);
        self.clickthrough_hotkey = self.clickthrough_hotkey.trim().into(); // empty turns it off
        for key in [
            &mut self.overlay_hotkey,
            &mut self.pause_hotkey,
            &mut self.nudge_back_hotkey,
            &mut self.nudge_fwd_hotkey,
        ] {
            *key = key.trim().into();
        }
        let mut seen = Vec::new();
        self.game_profiles.retain(|p| {
            let name = stem(&p.process_name).to_lowercase();
            let new = !name.is_empty() && !seen.contains(&name);
            seen.push(name);
            new
        });
        self.overlay_scale = if self.overlay_scale.is_finite() {
            self.overlay_scale.clamp(0.8, 2.0)
        } else {
            1.0
        };
        self.target_process = or(&self.target_process, "Discord.exe");
        self.audio_source = match self.audio_source.trim().to_lowercase().as_str() {
            "process" | "discord" => "process",
            _ => "system",
        }
        .into();
        let size = self.vocal_model_size.trim().to_lowercase();
        self.vocal_model_size =
            if ["tiny", "base", "small"].contains(&size.as_str()) { size } else { "small".into() };
        self.capture_duration = if self.capture_duration.is_finite() {
            round_to(self.capture_duration.clamp(4.0, 12.0), 1)
        } else {
            DEFAULT_CAPTURE_SECONDS
        };
        self
    }
}

pub type Rect = [i32; 4]; // x, y, width, height

/// Keep a saved window on a connected screen, e.g. after a monitor is unplugged.
pub fn clamp_to_screens(rect: Rect, screens: &[Rect]) -> Rect {
    let [x, y, w, h] = [rect[0], rect[1], rect[2].max(200), rect[3].max(90)];
    let overlap = |s: &Rect| {
        let dx = (x + w).min(s[0] + s[2]) - x.max(s[0]);
        let dy = (y + h).min(s[1] + s[3]) - y.max(s[1]);
        dx.max(0) as i64 * dy.max(0) as i64
    };
    let distance = |s: &Rect| {
        let dx = (2 * s[0] + s[2] - 2 * x - w) as i64;
        let dy = (2 * s[1] + s[3] - 2 * y - h) as i64;
        dx * dx + dy * dy
    };
    let Some(s) = screens.iter().min_by_key(|s| (-overlap(s), distance(s))) else {
        return [x, y, w, h];
    };
    let (w, h) = (w.min(s[2]), h.min(s[3]));
    [x.clamp(s[0], s[0] + s[2] - w), y.clamp(s[1], s[1] + s[3] - h), w, h]
}

#[derive(Debug, Clone, Default, PartialEq, Serialize, Deserialize)]
#[serde(default)]
pub struct HistoryEntry {
    pub title: String,
    pub artist: String,
    pub album: String,
    pub cover_art_url: String,
    pub share_url: String,
    pub identified_at: String,
    pub source: String,
    pub favorite: bool,
}

const TIME_FORMAT: &str = "%Y-%m-%dT%H:%M:%S";

impl HistoryEntry {
    pub fn display_name(&self) -> String {
        display_name(&self.title, &self.artist)
    }

    pub fn formatted_time(&self, now: NaiveDateTime) -> String {
        let Ok(t) = NaiveDateTime::parse_from_str(&self.identified_at, TIME_FORMAT) else {
            return self.identified_at.clone();
        };
        let clock = t.format("%-I:%M %p");
        if t.date() == now.date() {
            format!("Today, {clock}")
        } else if t.year() == now.year() {
            format!("{}, {clock}", t.format("%b %d"))
        } else {
            format!("{}, {clock}", t.format("%b %d %Y"))
        }
    }

    pub fn to_track(&self) -> TrackInfo {
        TrackInfo {
            album: self.album.clone(),
            cover_art_url: self.cover_art_url.clone(),
            share_url: self.share_url.clone(),
            ..TrackInfo::new(&self.title, &self.artist)
        }
    }

    pub fn matches(&self, query: &str) -> bool {
        let q = query.trim().to_lowercase();
        [&self.title, &self.artist, &self.album, &self.source]
            .iter()
            .any(|f| f.to_lowercase().contains(&q))
    }
}

/// Song history, newest first.
pub struct History {
    path: PathBuf,
    pub entries: Vec<HistoryEntry>,
}

impl History {
    const MAX: usize = 200;

    pub fn open(path: PathBuf) -> Self {
        let mut entries: Vec<HistoryEntry> = load_json(&path);
        entries.retain(|e| !e.title.trim().is_empty() || !e.artist.trim().is_empty());
        Self { path, entries }
    }

    /// Add a song. The same song again within 20 seconds replaces the newest entry.
    pub fn add(&mut self, track: &TrackInfo, source: &str, now: NaiveDateTime) -> io::Result<()> {
        let repeat = self.entries.first().is_some_and(|e| {
            e.title.to_lowercase() == track.title.to_lowercase()
                && e.artist.to_lowercase() == track.artist.to_lowercase()
                && NaiveDateTime::parse_from_str(&e.identified_at, TIME_FORMAT)
                    .is_ok_and(|t| (now - t).num_seconds().abs() <= 20)
        });
        // A favorite song stays a favorite when it is heard again.
        let same = |e: &&HistoryEntry| {
            song_key(&e.title, &e.artist) == song_key(&track.title, &track.artist)
        };
        let favorite = self.entries.iter().find(same).is_some_and(|e| e.favorite);
        if repeat {
            self.entries.remove(0);
        }
        self.entries.insert(
            0,
            HistoryEntry {
                title: track.title.clone(),
                artist: track.artist.clone(),
                album: track.album.clone(),
                cover_art_url: track.cover_art_url.clone(),
                share_url: track.share_url.clone(),
                identified_at: now.format(TIME_FORMAT).to_string(),
                source: source.into(),
                favorite,
            },
        );
        // Drop the oldest songs first, but never favorites.
        while self.entries.len() > Self::MAX {
            let Some(oldest) = self.entries.iter().rposition(|e| !e.favorite) else { break };
            self.entries.remove(oldest);
        }
        self.save()
    }

    pub fn remove(&mut self, index: usize) -> io::Result<()> {
        if index < self.entries.len() {
            self.entries.remove(index);
        }
        self.save()
    }

    /// Remove everything except favorites.
    pub fn clear(&mut self) -> io::Result<()> {
        self.entries.retain(|e| e.favorite);
        self.save()
    }

    /// Star or unstar a song, on every entry it has.
    pub fn toggle_favorite(&mut self, index: usize) -> io::Result<()> {
        let Some(e) = self.entries.get(index) else { return Ok(()) };
        let (key, on) = (song_key(&e.title, &e.artist), !e.favorite);
        for e in &mut self.entries {
            if song_key(&e.title, &e.artist) == key {
                e.favorite = on;
            }
        }
        self.save()
    }

    /// The history as a spreadsheet file.
    pub fn to_csv(&self) -> String {
        // A leading = + - @ would run as a formula in Excel, so it gets a quote mark.
        let cell = |s: &str| {
            let risky = s.starts_with(['=', '+', '-', '@', '\t']);
            format!("\"{}{}\"", if risky { "'" } else { "" }, s.replace('"', "\"\""))
        };
        let mut out = String::from("\u{feff}Title,Artist,Album,Heard at,Source,Favorite,Link\r\n");
        for e in &self.entries {
            let favorite = if e.favorite { "yes" } else { "" };
            let row = [&e.title, &e.artist, &e.album, &e.identified_at, &e.source, favorite, &e.share_url];
            out += &row.map(cell).join(",");
            out += "\r\n";
        }
        out
    }

    fn save(&self) -> io::Result<()> {
        save_json(&self.path, &self.entries)
    }
}

pub fn local_now() -> NaiveDateTime {
    Local::now().naive_local()
}

trait Stamped {
    fn stamp(&self) -> f64;
}

/// Entries from before duets had one spelling.
fn with_new_keys<T>(map: HashMap<String, T>) -> HashMap<String, T> {
    map.into_iter().map(|(key, value)| (lyrics::duet_key(&key), value)).collect()
}

fn drop_oldest<T: Stamped>(map: &mut HashMap<String, T>, max: usize) {
    while map.len() > max {
        let oldest = map.iter().min_by(|a, b| a.1.stamp().total_cmp(&b.1.stamp()));
        let Some(key) = oldest.map(|(k, _)| k.clone()) else { return };
        map.remove(&key);
    }
}

#[derive(Serialize, Deserialize)]
struct Nudge {
    nudge: f64,
    ts: f64,
}

impl Stamped for Nudge {
    fn stamp(&self) -> f64 {
        self.ts
    }
}

/// Manual lyric timing corrections, remembered per song.
pub struct Nudges {
    path: PathBuf,
    map: HashMap<String, Nudge>,
}

impl Nudges {
    pub fn open(path: PathBuf) -> Self {
        Self { map: with_new_keys(load_json(&path)), path }
    }

    pub fn get(&self, track: &TrackInfo) -> f64 {
        song_key(&track.title, &track.artist)
            .and_then(|k| self.map.get(&k))
            .map_or(0.0, |n| round_to(n.nudge.clamp(-30.0, 30.0), 2))
    }

    pub fn set(&mut self, track: &TrackInfo, seconds: f64) -> io::Result<()> {
        let Some(key) = song_key(&track.title, &track.artist) else { return Ok(()) };
        let nudge = round_to(seconds.clamp(-30.0, 30.0), 2);
        if nudge.abs() < 0.05 {
            if self.map.remove(&key).is_none() {
                return Ok(());
            }
        } else {
            self.map.insert(key, Nudge { nudge, ts: unix_now() });
            drop_oldest(&mut self.map, 300);
        }
        save_json(&self.path, &self.map)
    }
}

// Missing fields get a default: the original leaves most out for songs without lyrics, and one
// unreadable entry would lose the whole file.
#[derive(Default, Serialize, Deserialize)]
#[serde(default)]
struct CachedLyrics {
    ts: f64,
    source: String,
    instrumental: bool,
    plain_lyrics: String,
    synced_lines: Vec<(f64, String)>,
    duration_sec: Option<f64>,
    /// Every source was asked and none had lyrics.
    miss: bool,
}

impl Stamped for CachedLyrics {
    fn stamp(&self) -> f64 {
        self.ts
    }
}

/// Lyrics already fetched, kept for 30 days.
pub struct LyricsCache {
    path: PathBuf,
    map: HashMap<String, CachedLyrics>,
}

impl LyricsCache {
    const TTL: f64 = 30.0 * 24.0 * 3600.0;
    const MISS_TTL: f64 = 24.0 * 3600.0;

    pub fn open(path: PathBuf) -> Self {
        Self { map: with_new_keys(load_json(&path)), path }
    }

    /// Cached lyrics and the song's duration. Empty lyrics mean there are none to be found.
    pub fn get(&self, track: &TrackInfo) -> Option<(LyricsResult, Option<f64>)> {
        let c = self.map.get(&song_key(&track.title, &track.artist)?)?;
        if unix_now() - c.ts > if c.miss { Self::MISS_TTL } else { Self::TTL } {
            return None;
        }
        let synced_lines =
            c.synced_lines.iter().map(|(t, s)| LyricLine::new(*t, s.as_str())).collect();
        let result = LyricsResult {
            synced_lines,
            plain_lyrics: c.plain_lyrics.clone(),
            source: c.source.clone(),
            instrumental: c.instrumental,
        };
        Some((result, c.duration_sec))
    }

    pub fn put(&mut self, track: &TrackInfo, lyrics: &LyricsResult) -> io::Result<()> {
        let Some(key) = song_key(&track.title, &track.artist) else { return Ok(()) };
        if !lyrics.has_lyrics() && !lyrics.instrumental {
            return Ok(());
        }
        let synced_lines =
            lyrics.synced_lines.iter().map(|l| (l.time_sec, l.text.clone())).collect();
        self.map.insert(
            key,
            CachedLyrics {
                ts: unix_now(),
                source: lyrics.source.clone(),
                instrumental: lyrics.instrumental,
                plain_lyrics: lyrics.plain_lyrics.clone(),
                synced_lines,
                duration_sec: track.duration_sec,
                miss: false,
            },
        );
        drop_oldest(&mut self.map, 250);
        save_json(&self.path, &self.map)
    }

    /// Remember for a day that a song has no lyrics, so it is not searched for every time.
    pub fn put_miss(&mut self, track: &TrackInfo) -> io::Result<()> {
        let Some(key) = song_key(&track.title, &track.artist) else { return Ok(()) };
        self.map.insert(
            key,
            CachedLyrics {
                ts: unix_now(),
                source: "none".into(),
                instrumental: false,
                plain_lyrics: String::new(),
                synced_lines: Vec::new(),
                duration_sec: None,
                miss: true,
            },
        );
        drop_oldest(&mut self.map, 250);
        save_json(&self.path, &self.map)
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    struct TempFile(PathBuf);
    impl TempFile {
        fn new(name: &str) -> Self {
            Self(std::env::temp_dir().join(format!("ll_{}_{name}.json", std::process::id())))
        }
    }
    impl Drop for TempFile {
        fn drop(&mut self) {
            let _ = fs::remove_file(&self.0);
        }
    }

    #[test]
    fn settings_round_trip_and_repair() {
        let f = TempFile::new("settings");
        let s = AppSettings {
            capture_duration: 20.0,
            audio_source: "discord".into(),
            vocal_model_size: "huge".into(),
            normal_geometry: Some([120, 140, 500, 620]),
            ..Default::default()
        }
        .normalized();
        save_json(&f.0, &s).unwrap();
        let back: AppSettings = load_json(&f.0);
        assert_eq!(back, s);
        assert_eq!((back.capture_duration, back.audio_source.as_str()), (12.0, "process"));
        assert_eq!(back.vocal_model_size, "small");
        fs::write(&f.0, "{broken").unwrap();
        assert_eq!(load_json::<AppSettings>(&f.0), AppSettings::default());
    }

    #[test]
    fn reads_game_profiles_written_by_the_original() {
        let s: AppSettings = serde_json::from_str(
            r#"{"auto_game_overlay":true,"game_profiles":[{"process_name":"cs2.exe","display_name":"",
            "overlay_x":5,"overlay_y":6,"click_through":false,"enabled":true},{"process_name":"CS2.EXE"},{}]}"#,
        )
        .unwrap();
        let s = s.normalized();
        assert_eq!(s.game_profiles.len(), 1);
        let p = &s.game_profiles[0];
        assert!(p.is_for("CS2.exe") && p.is_for("cs2") && !p.is_for("cs.exe"));
        assert_eq!((p.label(), p.overlay_x, p.click_through), ("cs2", 5, false));
    }

    #[test]
    fn keeps_a_lyrics_cache_written_by_the_original() {
        let f = TempFile::new("python_cache");
        let now = unix_now();
        let text = format!(
            r#"{{"lukas graham||7 years": {{"ts": {now}, "source": "LRCLIB", "instrumental": false,
            "plain_lyrics": "", "synced_lines": [[1.5, "Once"]], "duration_sec": 237.0}},
            "nobody||nothing": {{"ts": {now}, "miss": true}}}}"#
        );
        fs::write(&f.0, text).unwrap();
        let mut c = LyricsCache::open(f.0.clone());
        let lyrics = LyricsResult { plain_lyrics: "La".into(), ..Default::default() };
        c.put(&TrackInfo::new("New", "Someone"), &lyrics).unwrap();
        let c = LyricsCache::open(f.0.clone());
        let (old, length) = c.get(&TrackInfo::new("7 Years", "Lukas Graham")).unwrap();
        assert_eq!((old.synced_lines.len(), length), (1, Some(237.0)));
        assert!(!c.get(&TrackInfo::new("Nothing", "Nobody")).unwrap().0.has_lyrics());
        assert!(c.get(&TrackInfo::new("New", "Someone")).is_some());
    }

    #[test]
    fn windows_return_to_a_connected_screen() {
        let screens = [[0, 0, 1920, 1080]];
        assert_eq!(clamp_to_screens([2400, 200, 460, 600], &screens), [1460, 200, 460, 600]);
        assert_eq!(clamp_to_screens([-100, -100, 3000, 2000], &screens), [0, 0, 1920, 1080]);
        let two = [[0, 0, 1920, 1080], [1920, 0, 1920, 1080]];
        assert_eq!(clamp_to_screens([2000, 50, 460, 600], &two), [2000, 50, 460, 600]);
    }

    #[test]
    fn history_merges_quick_repeats() {
        let f = TempFile::new("history");
        let mut h = History::open(f.0.clone());
        let t0 = NaiveDateTime::parse_from_str("2026-12-18T16:05:00", TIME_FORMAT).unwrap();
        let sec = chrono::Duration::seconds;
        h.add(&TrackInfo::new("A", "X"), "system", t0).unwrap();
        h.add(&TrackInfo::new("a", "x"), "system", t0 + sec(10)).unwrap();
        h.add(&TrackInfo::new("A", "X"), "system", t0 + sec(60)).unwrap();
        let h = History::open(f.0.clone());
        assert_eq!(h.entries.len(), 2);
        assert_eq!(h.entries[0].formatted_time(t0), "Today, 4:06 PM");
        assert!(h.entries[0].matches("SYS") && !h.entries[0].matches("zzz"));
    }

    #[test]
    fn favorites_stay() {
        let f = TempFile::new("favorites");
        let mut h = History::open(f.0.clone());
        let t0 = NaiveDateTime::parse_from_str("2026-12-18T16:05:00", TIME_FORMAT).unwrap();
        h.add(&TrackInfo::new("=A", "X"), "system", t0).unwrap();
        h.toggle_favorite(0).unwrap();
        for i in 1..=History::MAX as i64 {
            let track = TrackInfo::new(&format!("song {i}"), "Y");
            h.add(&track, "system", t0 + chrono::Duration::minutes(i)).unwrap();
        }
        assert_eq!(h.entries.len(), History::MAX);
        assert_eq!(h.entries.last().unwrap().title, "=A");
        assert!(h.to_csv().contains("\"'=A\",\"X\""));
        h.clear().unwrap();
        assert_eq!(h.entries.len(), 1);
    }

    #[test]
    fn nudges_and_cache_share_a_key_across_title_variants() {
        let f = TempFile::new("nudges");
        let long = TrackInfo::new("Luv (Sic) (2023 Remaster)", "Shing02 feat. Nujabes");
        let short = TrackInfo::new("Luv (Sic)", "Shing02");
        Nudges::open(f.0.clone()).set(&long, -1.5).unwrap();
        let mut n = Nudges::open(f.0.clone());
        assert_eq!(n.get(&short), -1.5);
        n.set(&short, 0.0).unwrap();
        assert_eq!(Nudges::open(f.0.clone()).get(&long), 0.0);

        let duet = TrackInfo::new("Song", "Bizarrap y Milo J");
        n.set(&duet, 0.7).unwrap();
        assert_eq!(n.get(&TrackInfo::new("Song", "Bizarrap & Milo J")), 0.7);

        let c = TempFile::new("cache");
        LyricsCache::open(c.0.clone()).put_miss(&duet).unwrap();
        assert_eq!(LyricsCache::open(c.0.clone()).get(&duet).map(|h| h.0.has_lyrics()), Some(false));
        let lyrics = LyricsResult {
            synced_lines: vec![LyricLine::new(1.5, "Hello world")],
            source: "lrclib".into(),
            ..Default::default()
        };
        let track = TrackInfo { duration_sec: Some(234.0), ..long };
        LyricsCache::open(c.0.clone()).put(&track, &lyrics).unwrap();
        let hit = LyricsCache::open(c.0.clone()).get(&short);
        assert_eq!(hit, Some((lyrics, Some(234.0))));
    }
}
