//! HTTP: song recognition, lyrics lookup, cover art and search by words.

use crate::fingerprint;
use crate::lyrics::*;
use crate::models::{LyricsResult, TrackInfo};
use crate::shazam::{self, Pacing};
use crate::text::{normalize_media, similarity};
use crate::vocal_match::{self, Hit};
use regex::Regex;
use serde_json::{json, Value};
use std::collections::hash_map::RandomState;
use std::collections::HashSet;
use std::hash::BuildHasher;
use std::sync::{mpsc, LazyLock, Mutex};
use std::time::{Duration, SystemTime, UNIX_EPOCH};
use ureq::tls::{RootCerts, TlsConfig, TlsProvider};
use ureq::Agent;

const USER_AGENT: &str = concat!("LyricsLarper-Rust/", env!("CARGO_PKG_VERSION"));
const NETEASE_HEADERS: [(&str, &str); 1] = [("Referer", "https://music.163.com/")];

pub static AGENT: LazyLock<Agent> = LazyLock::new(|| {
    let tls = TlsConfig::builder()
        .provider(TlsProvider::NativeTls)
        .root_certs(RootCerts::PlatformVerifier)
        .build();
    Agent::config_builder()
        .tls_config(tls)
        .user_agent(USER_AGENT)
        .http_status_as_error(false)
        .timeout_connect(Some(Duration::from_secs(6)))
        .build()
        .into()
});

pub static PACING: LazyLock<Mutex<Pacing>> = LazyLock::new(Mutex::default);

fn get(url: &str, seconds: f64, headers: &[(&str, &str)]) -> Result<Value, String> {
    let mut req = AGENT
        .get(url)
        .config()
        .timeout_global(Some(Duration::from_secs_f64(seconds)))
        .build();
    for (k, v) in headers {
        req = req.header(*k, *v);
    }
    let mut resp = req.call().map_err(|e| e.to_string())?;
    let status = resp.status().as_u16();
    if status != 200 {
        return Err(format!("status {status}"));
    }
    resp.body_mut().read_json().map_err(|e| e.to_string())
}

pub fn get_bytes(url: &str, seconds: f64) -> Result<Vec<u8>, String> {
    if !url.starts_with("https://") && !url.starts_with("http://") {
        return Err("not a web address".into());
    }
    let mut resp = AGENT
        .get(url)
        .config()
        .timeout_global(Some(Duration::from_secs_f64(seconds)))
        .build()
        .call()
        .map_err(|e| e.to_string())?;
    if resp.status().as_u16() != 200 {
        return Err(format!("status {}", resp.status()));
    }
    resp.body_mut().with_config().limit(12_000_000).read_to_vec().map_err(|e| e.to_string())
}

fn random_u64(salt: u64) -> u64 {
    RandomState::new().hash_one(salt)
}

fn uuid() -> String {
    let (a, b) = (random_u64(1), random_u64(2));
    format!(
        "{:08X}-{:04X}-4{:03X}-{:04X}-{:012X}",
        a >> 32,
        (a >> 16) & 0xFFFF,
        a & 0xFFF,
        (b >> 48) & 0x3FFF | 0x8000,
        b & 0xFFFF_FFFF_FFFF
    )
}

#[derive(Debug, PartialEq)]
pub enum ShazamError {
    RateLimited,
    Failed(String),
}

/// Ask Shazam about mono 16 kHz audio. `Ok(None)` means it does not know the song.
pub fn shazam(pcm: &[i16], seconds: f64) -> Result<Option<(TrackInfo, f64)>, ShazamError> {
    if PACING.lock().unwrap().cooldown_remaining(crate::monotonic()) > 0.0 {
        return Err(ShazamError::RateLimited);
    }
    let sig = fingerprint::signature(pcm);
    let timestamp = SystemTime::now().duration_since(UNIX_EPOCH).map_or(0, |d| d.as_millis());
    let body = json!({
        "timezone": "Europe/London",
        "signature": {"uri": sig.uri, "samplems": sig.sample_ms},
        "timestamp": timestamp as u64,
        "context": {},
        "geolocation": {},
    });
    let url = format!(
        "https://amp.shazam.com/discovery/v5/en/US/iphone/-/tag/{}/{}?sync=true&webv3=true\
         &sampling=true&connected=&shazamapiversion=v3&sharehub=true&hubv5minorversion=v5.1\
         &hidelb=true&video=v3",
        uuid(),
        uuid()
    );
    PACING.lock().unwrap().record_call(crate::monotonic());
    let failed = |e: ureq::Error| ShazamError::Failed(e.to_string());
    let mut resp = AGENT
        .post(&url)
        .config()
        .timeout_global(Some(Duration::from_secs_f64(seconds)))
        .build()
        .header("User-Agent", "Shazam/3685 CFNetwork/1197 Darwin/20.0.0")
        .header("X-Shazam-Platform", "IPHONE")
        .header("X-Shazam-AppVersion", "14.1.0")
        .header("Accept-Language", "en-US")
        .send_json(&body)
        .map_err(failed)?;
    let status = resp.status().as_u16();
    if status == 429 {
        PACING.lock().unwrap().record_rate_limit(crate::monotonic());
        return Err(ShazamError::RateLimited);
    }
    if status != 200 && status != 204 {
        return Err(ShazamError::Failed(format!("Shazam answered with status {status}")));
    }
    let resp: Value = if status == 204 {
        Value::Null
    } else {
        resp.body_mut().read_json().map_err(failed)?
    };
    let track = shazam::parse_response(&resp).filter(|t| {
        let skewed = shazam::is_skewed_false_match(&resp, &t.title);
        if skewed {
            crate::log!("ignored a distorted match: {}", t.display_name());
        }
        !skewed
    });
    if track.is_none() {
        let retry = resp["retryms"].as_f64();
        PACING.lock().unwrap().record_miss(crate::monotonic(), retry);
    }
    Ok(track.map(|t| (t, shazam::skew(&resp))))
}

// ---- lyrics ---------------------------------------------------------------

const LRCLIB: &str = "https://lrclib.net/api";

fn query(pairs: &[(&str, &str)]) -> String {
    let parts: Vec<_> = pairs
        .iter()
        .filter(|(_, v)| !v.is_empty())
        .map(|(k, v)| format!("{k}={}", url_encode(v, false)))
        .collect();
    parts.join("&")
}

fn lrclib_get(title: &str, artist: &str, album: &str, duration: Option<f64>) -> Option<Value> {
    if title.is_empty() || artist.is_empty() {
        return None;
    }
    let duration = duration.map(|d| d.round().to_string()).unwrap_or_default();
    let q = query(&[
        ("track_name", title),
        ("artist_name", artist),
        ("album_name", album),
        ("duration", &duration),
    ]);
    get(&format!("{LRCLIB}/get?{q}"), 8.0, &[]).ok().filter(Value::is_object)
}

pub fn lrclib_search(pairs: &[(&str, &str)]) -> Result<Vec<Value>, String> {
    let url = format!("{LRCLIB}/search?{}", query(pairs));
    // LRCLIB is sometimes briefly overloaded, so try a second time.
    let resp = get(&url, 9.0, &[]).or_else(|e| {
        if e.contains("404") {
            return Err(e);
        }
        std::thread::sleep(Duration::from_millis(400));
        get(&url, 9.0, &[])
    })?;
    Ok(resp.as_array().cloned().unwrap_or_default())
}

/// Search hits that are really this song, not another song by the artist.
fn relevant(items: Vec<Value>, title: &str, artist: &str) -> Vec<Value> {
    let want = normalize_media(&clean_track_title(title));
    let who = normalize_media(&clean_artist_name(artist));
    items
        .into_iter()
        .filter(|v| {
            let t = normalize_media(&clean_track_title(v["trackName"].as_str().unwrap_or("")));
            let a = normalize_media(v["artistName"].as_str().unwrap_or(""));
            let title_ok = t == want
                || similarity(&t, &want) >= 0.72
                || (want.len() >= 5 && (t.contains(&want) || (t.len() >= 5 && want.contains(&t))));
            let artist_ok = who.is_empty()
                || a.contains(&who)
                || (a.len() >= 3 && who.contains(&a))
                || similarity(&a, &who) >= 0.6;
            title_ok && artist_ok
        })
        .collect()
}

/// Second source, used when LRCLIB has no timed lyrics.
fn netease(track: &TrackInfo) -> Option<LyricsResult> {
    let title = clean_track_title(&track.title);
    let artist = clean_artist_name(&track.artist);
    let q = url_encode(&format!("{title} {artist}"), false);
    let url = format!("https://music.163.com/api/search/get?type=1&limit=8&s={q}");
    let resp = get(&url, 6.0, &NETEASE_HEADERS).ok()?;
    let (want, who) = (normalize_media(&title), normalize_media(&artist));
    let song = resp["result"]["songs"].as_array()?.iter().find(|s| {
        let name = normalize_media(&clean_track_title(s["name"].as_str().unwrap_or("")));
        let by = s["artists"].as_array().into_iter().flatten().any(|a| {
            let a = normalize_media(a["name"].as_str().unwrap_or(""));
            !a.is_empty() && (a == who || similarity(&a, &who) >= 0.8)
        });
        let length = s["duration"].as_f64().map(|ms| ms / 1000.0);
        let same_length = match (track.duration_sec, length) {
            (Some(a), Some(b)) => (a - b).abs() <= 6.0,
            _ => true,
        };
        by && same_length && (name == want || similarity(&name, &want) >= 0.85)
    })?;
    let url = format!("https://music.163.com/api/song/lyric?lv=1&kv=1&tv=-1&id={}", song["id"]);
    let resp = get(&url, 6.0, &NETEASE_HEADERS).ok()?;
    let mut lines = parse_lrc(resp["lrc"]["lyric"].as_str()?);
    // Credits such as "Lyrics by: X" sit at the start as if they were sung.
    lines.retain(|l| {
        let head = l.text.split([':', '：']).next().unwrap_or("").trim();
        let credit = l.text.contains([':', '：'])
            && ["作词", "作曲", "编曲", "制作人", "混音", "母带", "Lyrics by", "Composed by", "Produced by"]
                .iter()
                .any(|c| head.eq_ignore_ascii_case(c));
        !credit
    });
    (lines.iter().filter(|l| !l.text.is_empty()).count() >= 4).then(|| LyricsResult {
        synced_lines: lines,
        source: "netease".into(),
        ..Default::default()
    })
}

fn lyrics_ovh(track: &TrackInfo) -> Option<LyricsResult> {
    let url = format!(
        "https://api.lyrics.ovh/v1/{}/{}",
        url_encode(&clean_artist_name(&track.artist), false),
        url_encode(&clean_track_title(&track.title), false)
    );
    let plain = get(&url, 6.0, &[]).ok()?["lyrics"].as_str()?.trim().to_string();
    (!plain.is_empty()).then(|| LyricsResult {
        plain_lyrics: plain,
        source: "lyrics.ovh".into(),
        ..Default::default()
    })
}

/// Lyrics from LRCLIB, with what it knows about the song.
#[derive(Debug, Clone, Default)]
pub struct Found {
    pub lyrics: LyricsResult,
    pub duration: Option<f64>,
    album: String,
}

impl Found {
    fn from(item: &Value) -> Self {
        Self {
            lyrics: lyrics_from_lrclib(item),
            duration: item["duration"].as_f64().filter(|d| *d > 0.0),
            album: item["albumName"].as_str().unwrap_or("").into(),
        }
    }

    /// Nothing better will come.
    fn settles(&self) -> bool {
        self.lyrics.is_synced() || self.lyrics.instrumental
    }
}

/// The names to ask LRCLIB for, best first. Spanish duets are "A y B" in one catalogue and
/// "A & B" in another.
fn lookups(title: &str, artist: &str, album: &str) -> (Vec<[String; 3]>, Vec<[String; 2]>) {
    static AND: LazyLock<Regex> = LazyLock::new(|| Regex::new(r"(?i)\s+y\s+").unwrap());
    let (title, artist) = (title.trim(), artist.trim());
    let (short, lead) = (clean_track_title(title), clean_artist_name(artist));
    let duo = AND.replace_all(&lead, " & ").into_owned();
    let first = duo.split(" & ").next().unwrap_or("").trim().to_string();
    let get = |t: &str, a: &str, al: &str| [t.to_string(), a.to_string(), al.to_string()];
    let mut exact = Vec::new();
    if duo != lead {
        exact.extend([get(&short, &duo, album), get(&short, &duo, "")]);
    }
    exact.extend([get(title, artist, album), get(&short, &lead, "")]);
    let pair = |t: &str, a: &str| [t.to_string(), a.to_string()];
    let mut search =
        vec![pair(&short, &lead), pair(&short, &duo), pair(&short, &first), pair(title, artist)];
    let mut seen = HashSet::new();
    exact.retain(|e| !e[0].is_empty() && seen.insert(e.clone()));
    let mut seen = HashSet::new();
    search.retain(|e| !e[0].is_empty() && seen.insert(e.clone()));
    (exact, search)
}

/// Look a song up in LRCLIB, asking in two ways at once. `Ok` without lyrics means it has none.
pub fn lrclib(track: &TrackInfo, cancelled: &dyn Fn() -> bool) -> Result<Found, String> {
    let (exact, mut searches) = lookups(&track.title, &track.artist, &track.album);
    let (title, artist, want) = (track.title.clone(), track.artist.clone(), track.duration_sec);
    let search = move |pairs: &[(&str, &str)]| -> Result<Option<Found>, String> {
        let items = relevant(lrclib_search(pairs)?, &title, &artist);
        Ok(pick_best_candidate(&items, want).map(Found::from))
    };
    let mut plain: Option<Found> = None;
    let mut unreachable = None;
    let mut keep = |found: Found| -> Option<Found> {
        if found.settles() {
            return Some(found);
        }
        if found.lyrics.has_lyrics() && plain.is_none() {
            plain = Some(found);
        }
        None
    };

    // Each question can take a second, so the first two kinds are asked together.
    let (tx, rx) = mpsc::channel();
    let done = tx.clone();
    std::thread::spawn(move || {
        for [t, a, album] in exact {
            if let Some(item) = lrclib_get(&t, &a, &album, want) {
                let found = Found::from(&item);
                let settled = found.settles();
                if done.send(Ok(Some(found))).is_err() || settled {
                    return;
                }
            }
        }
    });
    if !searches.is_empty() {
        let [t, a] = searches.remove(0);
        let search = search.clone();
        std::thread::spawn(move || {
            let found = search(&[("track_name", &t), ("artist_name", &a)]);
            // The best of several versions is only sure when its length fits.
            if let Ok(Some(f)) = &found {
                let fits = matches!((want, f.duration), (Some(a), Some(b)) if (a - b).abs() <= 3.0);
                if !fits {
                    std::thread::sleep(Duration::from_millis(400));
                }
            }
            let _ = tx.send(found);
        });
    } else {
        drop(tx);
    }
    loop {
        if cancelled() {
            return Ok(Found::default());
        }
        match rx.recv_timeout(Duration::from_millis(40)) {
            Ok(Ok(Some(found))) => {
                if let Some(done) = keep(found) {
                    return Ok(done);
                }
            }
            Ok(Ok(None)) | Err(mpsc::RecvTimeoutError::Timeout) => {}
            Ok(Err(e)) => unreachable = Some(e),
            Err(mpsc::RecvTimeoutError::Disconnected) => break,
        }
    }

    let combined =
        format!("{} {}", clean_artist_name(&track.artist), clean_track_title(&track.title));
    let mut rest: Vec<Vec<(&str, &str)>> =
        searches.iter().map(|[t, a]| vec![("track_name", t.as_str()), ("artist_name", a)]).collect();
    rest.push(vec![("q", combined.trim())]);
    for pairs in &rest {
        if cancelled() {
            return Ok(Found::default());
        }
        match search(pairs) {
            Ok(Some(found)) => {
                if let Some(done) = keep(found) {
                    return Ok(done);
                }
            }
            Ok(None) => {}
            Err(e) => unreachable = Some(e),
        }
    }
    match (plain, unreachable) {
        (Some(found), _) => Ok(found),
        (None, Some(e)) if !e.contains("404") => Err(e),
        _ => Ok(Found::default()),
    }
}

/// Find lyrics, preferring timed ones. Fills in the song's duration when a source knows it.
/// Also gives the length of the recording the lyrics were timed to.
/// `Err` means the lyrics services could not be reached.
pub fn fetch_lyrics(
    track: &mut TrackInfo,
    cancelled: &dyn Fn() -> bool,
) -> Result<(LyricsResult, Option<f64>), String> {
    let found = lrclib(track, cancelled);
    let mut plain = None;
    let (mut unreachable, mut length) = (None, None);
    match found {
        Ok(found) => {
            length = found.duration;
            track.duration_sec = track.duration_sec.or(found.duration);
            if track.album.is_empty() {
                track.album = found.album.clone();
            }
            if found.settles() {
                return Ok((found.lyrics, length));
            }
            plain = found.lyrics.has_lyrics().then_some(found.lyrics);
        }
        Err(e) => unreachable = Some(e),
    }
    if cancelled() {
        return Ok(Default::default());
    }
    if let Some(found) = netease(track) {
        return Ok((found, length));
    }
    if let Some(found) = plain {
        return Ok((found, length));
    }
    if !track.embedded_lyrics.trim().is_empty() {
        let shown = LyricsResult {
            plain_lyrics: track.embedded_lyrics.clone(),
            source: "shazam".into(),
            ..Default::default()
        };
        return Ok((shown, length));
    }
    if let Some(found) = lyrics_ovh(track) {
        return Ok((found, length));
    }
    match unreachable {
        Some(e) => Err(e),
        None => Ok(Default::default()),
    }
}

/// Lyrics versions for the "pick other lyrics" list.
pub fn search_candidates(text: &str) -> Result<Vec<LyricsCandidate>, String> {
    Ok(candidates_from_search(&lrclib_search(&[("q", text.trim())])?, text, 30))
}

// ---- cover art ------------------------------------------------------------

/// Artwork address and duration from the iTunes catalogue.
pub fn itunes_lookup(track: &TrackInfo) -> Option<(String, Option<f64>)> {
    let (title, artist) = (clean_track_title(&track.title), clean_artist_name(&track.artist));
    let term = url_encode(format!("{artist} {title}").trim(), true);
    let url = format!("https://itunes.apple.com/search?media=music&entity=song&limit=5&term={term}");
    let resp = get(&url, 6.0, &[]).ok()?;
    let want = normalize_media(&title);
    let who = normalize_media(&artist);
    let hit = resp["results"].as_array()?.iter().find(|r| {
        let t = normalize_media(&clean_track_title(r["trackName"].as_str().unwrap_or("")));
        let a = normalize_media(r["artistName"].as_str().unwrap_or(""));
        similarity(&t, &want) >= 0.7 && (who.is_empty() || a.contains(&who) || who.contains(&a))
    })?;
    let art = hit["artworkUrl100"].as_str().unwrap_or("").replace("100x100bb", "600x600bb");
    Some((art, hit["trackTimeMillis"].as_f64().map(|ms| ms / 1000.0)))
}

// ---- search by words ------------------------------------------------------

/// Songs whose lyrics contain these words.
pub fn search_by_words(words: &str) -> Vec<Hit> {
    let url = format!(
        "https://music.163.com/api/search/get?type=1006&limit=10&s={}",
        url_encode(words, false)
    );
    match get(&url, 7.0, &NETEASE_HEADERS) {
        Ok(v) => vocal_match::parse_word_search(&v),
        Err(e) => {
            crate::log!("word search failed: {e}");
            Vec::new()
        }
    }
}

/// Songs with this title, most popular first.
pub fn search_by_title(title: &str) -> Vec<Hit> {
    let url = format!(
        "https://music.163.com/api/search/get?type=1&limit=10&s={}",
        url_encode(title, false)
    );
    get(&url, 6.0, &NETEASE_HEADERS).map(|v| vocal_match::parse_word_search(&v)).unwrap_or_default()
}

// ---- releases of the original app ----------------------------------------

pub const RELEASES_URL: &str = "https://github.com/Leoriodo/LyricsLarper/releases";

/// Version of the original app's newest release.
pub fn latest_original_release() -> Result<String, String> {
    let url = "https://api.github.com/repos/Leoriodo/LyricsLarper/releases/latest";
    let v = get(url, 8.0, &[("Accept", "application/vnd.github+json")])?;
    let tag = v["tag_name"].as_str().unwrap_or("").trim_start_matches(['v', 'V']);
    if tag.is_empty() { Err("no releases found".into()) } else { Ok(tag.into()) }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn asks_for_duets_in_both_spellings() {
        let (exact, search) = lookups("Song (feat. X)", "Bizarrap y Milo j", "LP");
        assert_eq!(exact[0], ["Song", "Bizarrap & Milo j", "LP"]);
        assert_eq!(exact.len(), 4);
        assert!(search.contains(&["Song".into(), "Bizarrap".into()]));
        let (exact, search) = lookups("7 Years", "Lukas Graham", "");
        assert_eq!((exact.len(), search.len()), (1, 1));
        assert_eq!(lookups("Yoga", "Tyler", "").0[0][1], "Tyler");
    }
}

/// Live checks against the real services: `cargo test -- --ignored`.
#[cfg(test)]
mod live {
    use super::*;

    #[test]
    #[ignore]
    fn lyrics_and_art() {
        let mut t = TrackInfo::new("7 Years", "Lukas Graham");
        let (l, _) = fetch_lyrics(&mut t, &|| false).unwrap();
        println!("{} {} {:?}", l.source, l.synced_lines.len(), t.duration_sec);
        assert!(l.is_synced());
        assert!(itunes_lookup(&t).unwrap().0.contains("600x600"));
        println!("netease: {:?}", netease(&t).map(|l| l.synced_lines.len()));
        println!("ovh: {:?}", lyrics_ovh(&t).map(|l| l.plain_lyrics.len()));
        assert!(!search_by_words("once I was seven years old").is_empty());
        println!("release {:?}", latest_original_release());
    }
}
