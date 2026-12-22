//! LyricsLarper: live desktop song recognition and synced lyrics.
//! Rust port of https://github.com/Leoriodo/LyricsLarper (MIT, Copyright (c) 2026 Leoriodo).

pub mod app;
pub mod capture;
pub mod dsp;
pub mod fingerprint;
pub mod games;
pub mod hotkey;
pub mod identify;
pub mod logfile;
pub mod lyrics;
pub mod media;
pub mod media_sync;
pub mod models;
pub mod net;
pub mod processes;
pub mod shazam;
pub mod store;
pub mod text;
pub mod theme;
pub mod ui;
pub mod vocal_match;
pub mod whisper;
pub mod widgets;
pub mod win;

pub const APP_NAME: &str = "LyricsLarper";
pub const APP_VERSION: &str = env!("CARGO_PKG_VERSION");
pub const DEFAULT_HOTKEY: &str = "<ctrl>+<alt>+s";
pub const DEFAULT_CLICKTHROUGH_HOTKEY: &str = "<ctrl>+<alt>+t";
pub const DEFAULT_OVERLAY_HOTKEY: &str = "<ctrl>+<alt>+o";
pub const DEFAULT_CAPTURE_SECONDS: f64 = 8.0;

/// Seconds on a clock that never jumps.
pub fn monotonic() -> f64 {
    static START: std::sync::OnceLock<std::time::Instant> = std::sync::OnceLock::new();
    START.get_or_init(std::time::Instant::now).elapsed().as_secs_f64()
}
