/*! Defines the core data types and the timing of synced lyrics. */

#[derive(Debug, Clone, PartialEq)]
pub struct LyricLine {
    pub time_sec: f64,
    pub text: String,
}

impl LyricLine {
    pub fn new(time_sec: f64, text: impl Into<String>) -> Self {
        Self { time_sec, text: text.into() }
    }
}

#[derive(Debug, Clone, Default, PartialEq)]
pub struct LyricsResult {
    pub synced_lines: Vec<LyricLine>,
    pub plain_lyrics: String,
    pub source: String,
    pub instrumental: bool,
}

impl LyricsResult {
    pub fn is_synced(&self) -> bool {
        !self.synced_lines.is_empty()
    }
    pub fn has_lyrics(&self) -> bool {
        self.is_synced() || !self.plain_lyrics.trim().is_empty()
    }
}

#[derive(Debug, Clone, Default, PartialEq)]
pub struct TrackInfo {
    pub title: String,
    pub artist: String,
    pub album: String,
    pub cover_art_url: String,
    pub share_url: String,
    /** The song position, in seconds, at the moment the capture started. */
    pub match_offset: f64,
    pub duration_sec: Option<f64>,
    pub provider: String,
    pub embedded_lyrics: String,
}

impl TrackInfo {
    pub fn new(title: &str, artist: &str) -> Self {
        Self { title: title.into(), artist: artist.into(), ..Default::default() }
    }
    pub fn display_name(&self) -> String {
        display_name(&self.title, &self.artist)
    }
    /**
     * Returns the song's name in the cache, the nudges and the history. Returns None without a
     * title.
     */
    pub fn key(&self) -> Option<String> {
        crate::lyrics::song_key(&self.title, &self.artist)
    }
}

pub fn display_name(title: &str, artist: &str) -> String {
    match (artist.is_empty(), title.is_empty()) {
        (false, false) => format!("{artist} - {title}"),
        (true, false) => title.into(),
        (false, true) => artist.into(),
        (true, true) => "Unknown Track".into(),
    }
}

/** Returns the live playback position. All times are seconds on one monotonic clock. */
pub fn playback_time(match_offset: f64, started_at: f64, now: f64, nudge: f64) -> f64 {
    match_offset + (now - started_at) + nudge
}

/** Returns the nudge that puts the playback position exactly at `target`. */
pub fn nudge_for_target(target: f64, match_offset: f64, started_at: f64, now: f64) -> f64 {
    target - playback_time(match_offset, started_at, now, 0.0)
}

/**
 * Returns the index of the line being sung, or None before the first line. Lines that share a
 * timestamp resolve to the last of them.
 */
pub fn active_line_index(lines: &[LyricLine], now: f64) -> Option<usize> {
    lines.partition_point(|l| l.time_sec <= now).checked_sub(1)
}

pub fn format_timestamp(seconds: f64) -> String {
    let s = seconds.max(0.0) as u64;
    format!("{}:{:02}", s / 60, s % 60)
}

pub fn round_to(value: f64, places: i32) -> f64 {
    let m = 10f64.powi(places);
    (value * m).round() / m
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn playback_position_includes_elapsed_time_and_nudge() {
        assert!((playback_time(42.3, 1000.0, 1008.5, 0.5) - 51.3).abs() < 1e-9);
        assert!((playback_time(10.0, 500.0, 505.25, -1.5) - 13.75).abs() < 1e-9);
    }

    #[test]
    fn active_line_boundaries() {
        let l: Vec<_> = [5.0, 10.0, 10.0, 18.5].iter().map(|t| LyricLine::new(*t, "x")).collect();
        assert_eq!(active_line_index(&[], 5.0), None);
        for (t, want) in [
            (0.0, None),
            (4.999, None),
            (5.0, Some(0)),
            (9.99, Some(0)),
            (10.0, Some(2)),
            (18.49, Some(2)),
            (18.5, Some(3)),
            (999.0, Some(3)),
        ] {
            assert_eq!(active_line_index(&l, t), want, "at {t}");
        }
    }

    #[test]
    fn clicking_a_line_round_trips() {
        let n = nudge_for_target(41.0, 25.0, 200.0, 212.4);
        assert!((n - 3.6).abs() < 1e-9);
        assert!((playback_time(25.0, 200.0, 214.4, n) - 43.0).abs() < 1e-9);
    }

    #[test]
    fn timestamps() {
        for (s, want) in [(-5.0, "0:00"), (5.8, "0:05"), (65.2, "1:05"), (600.0, "10:00")] {
            assert_eq!(format_timestamp(s), want);
        }
    }
}
