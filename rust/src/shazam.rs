/*! Parses Shazam responses, rejects false matches and paces the requests. */

use crate::models::TrackInfo;
use regex::Regex;
use serde_json::Value;
use std::sync::LazyLock;

static SUSPECT_VARIANT: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(concat!(
        r"(?i)[(\[](?:acoustic|cover|karaoke|tribute|instrumental|medley|piano\s*version|stripped)",
        r"[^)\]]*[)\]]|\b(?:medley|karaoke|tribute)\b"
    ))
    .unwrap()
});

pub fn parse_response(resp: &Value) -> Option<TrackInfo> {
    let track = resp.get("track")?.as_object()?;
    let get = |k: &str| track.get(k).and_then(Value::as_str).unwrap_or("").trim().to_string();
    let (title, artist) = (get("title"), get("subtitle"));
    if title.is_empty() && artist.is_empty() {
        return None;
    }
    let images = &resp["track"]["images"];
    let first = |options: [&Value; 2]| {
        options.iter().filter_map(|v| v.as_str()).find(|s| !s.is_empty()).unwrap_or("").to_string()
    };

    let (mut album, mut embedded_lyrics) = (String::new(), String::new());
    for section in resp["track"]["sections"].as_array().into_iter().flatten() {
        for item in section["metadata"].as_array().into_iter().flatten() {
            let is_album =
                item["title"].as_str().is_some_and(|t| t.trim().eq_ignore_ascii_case("album"));
            if album.is_empty() && is_album {
                album = item["text"].as_str().unwrap_or("").trim().into();
            }
        }
        let is_lyrics = section["type"].as_str().is_some_and(|t| t.eq_ignore_ascii_case("lyrics"));
        if embedded_lyrics.is_empty() && is_lyrics {
            let lines = section["text"].as_array().into_iter().flatten();
            embedded_lyrics = lines.filter_map(Value::as_str).collect::<Vec<_>>().join("\n");
        }
    }
    Some(TrackInfo {
        title,
        artist,
        album,
        cover_art_url: first([&images["coverart"], &images["coverarthq"]]),
        share_url: first([&resp["track"]["url"], &resp["track"]["share"]["href"]]),
        match_offset: resp["matches"][0]["offset"].as_f64().unwrap_or(0.0),
        duration_sec: None,
        provider: "Shazam".into(),
        embedded_lyrics,
    })
}

/**
 * Returns whether the match is a false hit on distorted voice-chat audio. Covers and karaoke
 * versions get a tighter limit, because most false hits are among them.
 */
pub fn is_false_match(resp: &Value, title: &str) -> bool {
    let skew = |k: &str| resp["matches"][0][k].as_f64().unwrap_or(0.0).abs();
    let max_time_skew = if SUSPECT_VARIANT.is_match(title) { 0.004 } else { 0.04 };
    skew("timeskew") > max_time_skew || skew("frequencyskew") > 0.04
}

/** Returns how far the match had to be stretched. Clean playback stays below 0.001. */
pub fn skew(resp: &Value) -> f64 {
    let get = |k: &str| resp["matches"][0][k].as_f64().unwrap_or(0.0).abs();
    get("timeskew").max(get("frequencyskew"))
}

/** Keeps requests inside Shazam's per-minute allowance. Times are monotonic seconds. */
#[derive(Default)]
pub struct Pacing {
    cooldown_until: f64,
    next_allowed: f64,
    recent: Vec<f64>,
}

impl Pacing {
    pub fn record_call(&mut self, now: f64) {
        self.recent.retain(|t| *t >= now - 35.0);
        self.recent.push(now);
    }
    pub fn record_rate_limit(&mut self, now: f64) {
        self.cooldown_until = self.cooldown_until.max(now + 25.0);
    }
    /** Records a miss. The next try waits at least as long as Shazam asks for. */
    pub fn record_miss(&mut self, now: f64, retry_ms: Option<f64>) {
        let ms = retry_ms.filter(|m| *m > 0.0).unwrap_or(5000.0);
        self.next_allowed = self.next_allowed.max(now + (ms / 1000.0 + 0.3).clamp(5.2, 12.0));
    }
    pub fn cooldown_remaining(&self, now: f64) -> f64 {
        (self.cooldown_until - now).max(0.0)
    }
    pub fn retry_wait(&self, now: f64) -> f64 {
        (self.next_allowed - now).max(0.0)
    }
    /** Returns whether recent calls leave too little allowance for the quick check. */
    pub fn skip_early_check(&self, now: f64) -> bool {
        self.cooldown_remaining(now) > 0.0
            || self.recent.iter().filter(|t| **t >= now - 35.0).count() >= 2
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    #[test]
    fn parses_track_album_and_lyrics() {
        let r = json!({"matches": [{"offset": 24.5}], "track": {
            "title": "What Is Love", "subtitle": "Sagi Rei",
            "images": {"coverart": "http://c"}, "share": {"href": "http://s"},
            "sections": [
                {"type": "SONG", "metadata": [{"title": "Album", "text": "Emotional Songs"}]},
                {"type": "LYRICS", "text": ["line one", "line two"]}]}});
        let t = parse_response(&r).unwrap();
        assert_eq!((t.album.as_str(), t.match_offset), ("Emotional Songs", 24.5));
        assert_eq!((t.cover_art_url.as_str(), t.share_url.as_str()), ("http://c", "http://s"));
        assert_eq!(t.embedded_lyrics, "line one\nline two");
        assert!(parse_response(&json!({"matches": []})).is_none());
    }

    #[test]
    fn covers_get_a_tighter_skew_limit() {
        let r = json!({"matches": [{"timeskew": 0.01, "frequencyskew": 0.0}]});
        assert!(is_false_match(&r, "7 Years (Acoustic)"));
        assert!(!is_false_match(&r, "7 Years"));
    }

    #[test]
    fn pacing() {
        let mut p = Pacing::default();
        p.record_call(100.0);
        assert!(!p.skip_early_check(100.0));
        p.record_call(101.0);
        assert!(p.skip_early_check(101.0));
        assert!(!p.skip_early_check(140.0));
        p.record_miss(200.0, Some(1000.0));
        assert!((p.retry_wait(200.0) - 5.2).abs() < 1e-9);
        p.record_rate_limit(300.0);
        assert!(p.skip_early_check(320.0) && p.cooldown_remaining(326.0) == 0.0);
    }
}
