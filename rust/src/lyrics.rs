/*! Parses LRC files, cleans up titles and artists, and reads LRCLIB results. */

use crate::models::{format_timestamp, round_to, LyricLine, LyricsResult, TrackInfo};
use regex::Regex;
use serde_json::Value;
use std::sync::LazyLock;

macro_rules! re {
    ($name:ident, $pat:expr) => {
        static $name: LazyLock<Regex> = LazyLock::new(|| Regex::new($pat).unwrap());
    };
}

re!(TIMESTAMP, r"\[(\d{1,3}):(\d{2})(?:[.:](\d{1,3}))?\]");
re!(OFFSET_TAG, r"(?i)^\[offset:\s*([+-]?\d+)\s*\]$");
re!(
    BRACKET_NOISE,
    concat!(
        r"(?i)\s*[(\[](?:feat\.?|ft\.?|featuring|with\s+[^)\]]+|",
        r"\d{4}\s*remaster(?:ed)?|remaster(?:ed)?(?:\s*\d{4})?|",
        r"radio\s*edit|single\s*version|album\s*version|original\s*mix|",
        r"acoustic(?:\s*version)?|live(?:\s*version)?|cover(?:\s*version)?|",
        r"piano\s*version|stripped|unplugged|karaoke|tribute|",
        r"official\s*(?:music\s*)?video|official\s*audio|lyric\s*video|",
        r"deluxe(?:\s*edition)?|bonus\s*track|explicit|clean|mono|stereo)",
        r"[^)\]]*[)\]]"
    )
);
re!(
    DASH_NOISE,
    concat!(
        r"(?i)\s*[-–—]\s*(?:\d{4}\s*remaster(?:ed)?|remaster(?:ed)?(?:\s*\d{4})?|",
        r"radio\s*edit|single\s*version|album\s*version|acoustic(?:\s*version)?|",
        r#"live(?:\s*version)?|cover|stripped|bonus\s*track|deluxe.*|from\s+".*")$"#
    )
);
re!(INLINE_FEAT, r"(?i)\s+(?:feat\.?|ft\.?|featuring)\s+.+$");
re!(ARTIST_FEAT, r"(?i)\s*[(\[]\s*(?:feat\.?|ft\.?|featuring|with)\b[^)\]]*[)\]]");
re!(TRAILING_BRACKET, r"\s*[(\[]\s*$");

/** Strips "(feat. ...)", "(Remastered)", "[Official Video]", "- Radio Edit" and similar parts. */
pub fn clean_track_title(title: &str) -> String {
    let original = title.trim();
    let mut cleaned = original.to_string();
    loop {
        let before = cleaned.clone();
        for re in [&*BRACKET_NOISE, &*DASH_NOISE, &*INLINE_FEAT] {
            cleaned = re.replace_all(&cleaned, "").trim().to_string();
        }
        if cleaned == before {
            break;
        }
    }
    let cleaned = cleaned.split_whitespace().collect::<Vec<_>>().join(" ");
    if cleaned.is_empty() { original.into() } else { cleaned }
}

/**
 * Returns the lead artist. Bracketed features go first, so "A (Ft. B, C)" never leaves "A (Ft. B".
 */
pub fn clean_artist_name(artist: &str) -> String {
    let original = artist.trim();
    let s = ARTIST_FEAT.replace_all(original, "");
    let s = INLINE_FEAT.replace_all(s.trim(), "");
    let lead = s.split([',', ';']).next().unwrap_or("").trim();
    let lead = TRAILING_BRACKET.replace_all(lead, "").trim().to_string();
    if lead.is_empty() { original.into() } else { lead }
}

/** Returns the cache and nudge key. Titles that differ only in a suffix share one. */
pub fn song_key(title: &str, artist: &str) -> Option<String> {
    let title = clean_track_title(title).to_lowercase();
    (!title.is_empty())
        .then(|| duet_key(&format!("{}||{title}", clean_artist_name(artist).to_lowercase())))
}

/** Rewrites "A y B" to "A & B" in a key, because catalogues use both. */
pub fn duet_key(key: &str) -> String {
    match key.split_once("||") {
        Some((artist, title)) => format!("{}||{title}", artist.replace(" y ", " & ")),
        None => key.into(),
    }
}

/**
 * Returns the title and artist named inside an LRC file, or in a file name such as "Artist -
 * Title".
 */
pub fn lrc_song(lrc: &str, file_name: &str) -> Option<(String, String)> {
    let tag = |name: &str| {
        lrc.lines().find_map(|l| {
            let (key, value) = l.trim().trim_start_matches('\u{feff}').strip_prefix('[')?.strip_suffix(']')?.split_once(':')?;
            let value = value.trim();
            (key.trim().eq_ignore_ascii_case(name) && !value.is_empty()).then(|| value.to_string())
        })
    };
    let from_name = || {
        let (artist, title) = file_name.split_once(" - ")?;
        Some((title.trim().to_string(), artist.trim().to_string()))
    };
    match (tag("ti"), tag("ar")) {
        (Some(t), Some(a)) => Some((t, a)),
        (t, a) => match from_name() {
            Some((nt, na)) => Some((t.unwrap_or(nt), a.unwrap_or(na))),
            None => t.map(|t| (t, a.unwrap_or_default())),
        },
    }
}

/** Parses LRC text into time-ordered lines. A positive `[offset:ms]` shows lyrics earlier. */
pub fn parse_lrc(lrc: &str) -> Vec<LyricLine> {
    let mut offset = 0.0;
    let mut entries: Vec<(f64, String)> = Vec::new();
    for line in lrc.lines().map(str::trim).filter(|l| !l.is_empty()) {
        if let Some(c) = OFFSET_TAG.captures(line) {
            if let Ok(ms) = c[1].parse::<i64>() {
                offset = ms as f64 / 1000.0;
            }
            continue;
        }
        let text = TIMESTAMP.replace_all(line, "").trim().to_string();
        for c in TIMESTAMP.captures_iter(line) {
            let num = |i: usize| c[i].parse::<f64>().unwrap_or(0.0);
            let frac = c.get(3).map_or(0.0, |f| {
                f.as_str().parse::<f64>().unwrap_or(0.0) / 10f64.powi(f.len() as i32)
            });
            entries.push((num(1) * 60.0 + num(2) + frac, text.clone()));
        }
    }
    for e in &mut entries {
        e.0 = (e.0 - offset).max(0.0);
    }
    entries.sort_by(|a, b| a.0.total_cmp(&b.0)); // a stable sort keeps the file order of ties

    let mut out: Vec<LyricLine> = Vec::new();
    for (t, text) in entries {
        // collapses runs of empty instrumental markers
        if text.is_empty() && out.last().is_some_and(|l| l.text.is_empty()) {
            continue;
        }
        out.push(LyricLine::new(round_to(t, 4), text));
    }
    out
}

/** Writes timed lyrics as an .lrc file. `shift` moves every line, for a corrected timing. */
pub fn to_lrc(track: &TrackInfo, lines: &[LyricLine], shift: f64) -> String {
    let mut out = String::new();
    let mut tag = |name: &str, value: &str| {
        if !value.is_empty() {
            out += &format!("[{name}:{value}]\r\n");
        }
    };
    tag("ti", &track.title);
    tag("ar", &track.artist);
    tag("al", &track.album);
    if let Some(d) = track.duration_sec {
        tag("length", &format_timestamp(d));
    }
    for l in lines {
        let hundredths = ((l.time_sec + shift).max(0.0) * 100.0).round() as u64;
        let (min, sec, frac) = (hundredths / 6000, hundredths / 100 % 60, hundredths % 100);
        out += &format!("[{min:02}:{sec:02}.{frac:02}]{}\r\n", l.text);
    }
    out
}

fn str_of<'a>(v: &'a Value, key: &str) -> &'a str {
    v[key].as_str().unwrap_or("").trim()
}

pub fn lyrics_from_lrclib(item: &Value) -> LyricsResult {
    LyricsResult {
        synced_lines: parse_lrc(str_of(item, "syncedLyrics")),
        plain_lyrics: str_of(item, "plainLyrics").into(),
        source: "lrclib".into(),
        instrumental: item["instrumental"].as_bool().unwrap_or(false),
    }
}

/**
 * Returns the best search hit: synced before plain, then the closest duration, then LRCLIB's
 * order.
 */
pub fn pick_best_candidate(items: &[Value], duration: Option<f64>) -> Option<&Value> {
    let score = |v: &Value| {
        let penalty = match (duration, v["duration"].as_f64()) {
            (Some(want), Some(have)) => -(have - want).abs(),
            _ => 0.0,
        };
        (!str_of(v, "syncedLyrics").is_empty(), !str_of(v, "plainLyrics").is_empty(), penalty)
    };
    let mut best: Option<(&Value, (bool, bool, f64))> = None;
    for item in items.iter().filter(|i| i.is_object()) {
        let s = score(item);
        if best.as_ref().is_none_or(|(_, b)| s > *b) {
            best = Some((item, s));
        }
    }
    let (item, (synced, plain, _)) = best?;
    (synced || plain || item["instrumental"].as_bool() == Some(true)).then_some(item)
}

#[derive(Debug, Clone)]
pub struct LyricsCandidate {
    pub title: String,
    pub artist: String,
    pub album: String,
    pub duration_sec: Option<f64>,
    pub result: LyricsResult,
}

impl LyricsCandidate {
    pub fn summary(&self) -> String {
        let badge = if self.result.is_synced() {
            "Synced"
        } else if self.result.instrumental {
            "Instrumental"
        } else {
            "Plain"
        };
        let mut s = format!("[{badge}] {} — {}", self.title, self.artist);
        if !self.album.is_empty() {
            s += &format!(" — {}", self.album);
        }
        if let Some(d) = self.duration_sec.filter(|d| *d > 0.0) {
            s += &format!(" • {}", format_timestamp(d));
        }
        s
    }
}

/** Turns an LRCLIB search response into the list shown in the lyrics picker. */
pub fn candidates_from_search(items: &[Value], query: &str, limit: usize) -> Vec<LyricsCandidate> {
    let mut out: Vec<_> = items
        .iter()
        .filter_map(|v| {
            let result = lyrics_from_lrclib(v);
            if !result.has_lyrics() && !result.instrumental {
                return None;
            }
            let title = [str_of(v, "trackName"), str_of(v, "name"), query]
                .into_iter()
                .find(|s| !s.is_empty())
                .unwrap_or("");
            Some(LyricsCandidate {
                title: title.into(),
                artist: str_of(v, "artistName").into(),
                album: str_of(v, "albumName").into(),
                duration_sec: v["duration"].as_f64(),
                result,
            })
        })
        .collect();
    out.sort_by_key(|c| (!c.result.is_synced(), c.title.to_lowercase()));
    out.truncate(limit);
    out
}

/** Percent-encodes text for a URL. `plus` writes spaces as "+", for query strings. */
pub fn url_encode(text: &str, plus: bool) -> String {
    let mut out = String::new();
    for b in text.bytes() {
        match b {
            b'A'..=b'Z' | b'a'..=b'z' | b'0'..=b'9' | b'-' | b'_' | b'.' | b'~' => out.push(b as char),
            b' ' if plus => out.push('+'),
            _ => out += &format!("%{b:02X}"),
        }
    }
    out
}

pub fn spotify_search_url(track: &TrackInfo) -> String {
    let q = format!("{} {}", track.artist, track.title);
    format!("https://open.spotify.com/search/{}", url_encode(q.trim(), true))
}

pub fn youtube_search_url(track: &TrackInfo) -> String {
    let q = format!("{} {}", track.artist, track.title);
    format!("https://www.youtube.com/results?search_query={}", url_encode(q.trim(), true))
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    fn parsed(s: &str) -> Vec<(f64, String)> {
        parse_lrc(s).into_iter().map(|l| (l.time_sec, l.text)).collect()
    }
    fn want(v: &[(f64, &str)]) -> Vec<(f64, String)> {
        v.iter().map(|(t, s)| (*t, s.to_string())).collect()
    }

    #[test]
    fn names_a_song_from_a_file() {
        let song = |t: &str, a: &str| Some((t.to_string(), a.to_string()));
        assert_eq!(lrc_song("[ti: Halo]\n[ar:Beyonce]\n[00:01.00]x", "a"), song("Halo", "Beyonce"));
        assert_eq!(lrc_song("[00:01.00]x", "Adele - Hello"), song("Hello", "Adele"));
        assert_eq!(lrc_song("[ti:Hello]", "Adele - x"), song("Hello", "Adele"));
        assert_eq!(lrc_song("[00:01.00]x", "track01"), None);
    }

    #[test]
    fn exported_lyrics_read_back_the_same() {
        let lines = vec![LyricLine::new(1.5, "one"), LyricLine::new(75.25, "two")];
        let text = to_lrc(&TrackInfo::new("T", "A"), &lines, 0.5);
        assert!(text.starts_with("[ti:T]") && text.contains("[01:15.75]two"));
        assert_eq!(parse_lrc(&text)[0], LyricLine::new(2.0, "one"));
        assert_eq!(parse_lrc(&text).len(), 2);
    }

    #[test]
    fn lrc_sorting_precision_and_metadata() {
        assert_eq!(
            parsed("[ar:X]\n[bad:time]no\nplain\n[00:12.50]Second\n [00:05.00]First\n[01:02.25]Third"),
            want(&[(5.0, "First"), (12.5, "Second"), (62.25, "Third")])
        );
        assert_eq!(
            parsed("[00:01]a\n[00:02.5]b\n[00:03.25]c\n[00:04.125]d\n[00:05:50]e"),
            want(&[(1.0, "a"), (2.5, "b"), (3.25, "c"), (4.125, "d"), (5.5, "e")])
        );
        assert!(parsed("  \n\t\n").is_empty());
    }

    #[test]
    fn lrc_repeats_offsets_and_gaps() {
        assert_eq!(
            parsed("[00:10.00][01:00.50]Chorus\n[00:30.00]Verse"),
            want(&[(10.0, "Chorus"), (30.0, "Verse"), (60.5, "Chorus")])
        );
        assert_eq!(
            parsed("[offset:+500]\n[00:00.20]Early\n[00:10.00]Later"),
            want(&[(0.0, "Early"), (9.5, "Later")])
        );
        assert_eq!(parsed("[offset:-750]\n[00:10.00]Late"), want(&[(10.75, "Late")]));
        assert_eq!(
            parsed("[00:05.00]1\n[00:08.00]\n[00:09.00]\n[00:12.00]2"),
            want(&[(5.0, "1"), (8.0, ""), (12.0, "2")])
        );
    }

    #[test]
    fn title_cleanup() {
        for (raw, clean) in [
            ("Blinding Lights (feat. Rosalía)", "Blinding Lights"),
            ("Bohemian Rhapsody - Remastered 2011", "Bohemian Rhapsody"),
            ("Time (2023 Remaster) [Official Audio]", "Time"),
            ("One More Time - Radio Edit", "One More Time"),
            ("Starboy ft. Daft Punk", "Starboy"),
            ("Midnight City", "Midnight City"),
            ("7 Years (Acoustic)", "7 Years"),
        ] {
            assert_eq!(clean_track_title(raw), clean);
        }
    }

    #[test]
    fn artist_cleanup() {
        for (raw, clean) in [
            ("The Weeknd, Daft Punk", "The Weeknd"),
            ("Daft Punk feat. Pharrell Williams", "Daft Punk"),
            ("Simon & Garfunkel", "Simon & Garfunkel"),
            ("godtearz (SPAIN) (Ft. Bgsti, FRRER & Yvng Ceder)", "godtearz (SPAIN)"),
            ("Babo, Monoplug, DJ Miguel Soria (Ft. Big Man, Campa Valdez)", "Babo"),
        ] {
            assert_eq!(clean_artist_name(raw), clean);
        }
    }

    #[test]
    fn lrclib_records_and_ranking() {
        let plain = json!({"syncedLyrics": null, "plainLyrics": "Just plain", "duration": 200});
        let near = json!({"syncedLyrics": "[00:01.00]Hi", "duration": 201});
        let far = json!({"syncedLyrics": "[00:01.00]Hi", "duration": 260});
        assert!(!lyrics_from_lrclib(&plain).is_synced() && lyrics_from_lrclib(&plain).has_lyrics());
        let items = [plain, far, near.clone()];
        assert_eq!(pick_best_candidate(&items, Some(200.0)), Some(&near));
        assert!(pick_best_candidate(&[json!({"plainLyrics": ""})], None).is_none());
    }

    #[test]
    fn urls_and_summary() {
        let t = TrackInfo::new("Midnight City", "M83");
        assert!(spotify_search_url(&t).ends_with("/search/M83+Midnight+City"));
        assert!(youtube_search_url(&t).ends_with("search_query=M83+Midnight+City"));
        assert_eq!(url_encode("a/é b", false), "a%2F%C3%A9%20b");
        let items = [json!({"trackName": "Midnight City", "artistName": "M83",
            "duration": 243, "syncedLyrics": "[00:01.00]x"})];
        assert_eq!(
            candidates_from_search(&items, "q", 5)[0].summary(),
            "[Synced] Midnight City — M83 • 4:03"
        );
    }
}
