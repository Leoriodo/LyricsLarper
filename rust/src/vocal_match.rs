/*!
 * Finds a song from transcribed vocals. Builds lyric searches, ranks the songs they find and lines
 * the transcript up with timed lyrics.
 */

use crate::lyrics::{clean_artist_name, clean_track_title};
use crate::models::{round_to, LyricLine, TrackInfo};
use crate::text::{normalize_lyrics, similarity};
use regex::Regex;
use serde_json::Value;
use std::collections::HashSet;
use std::sync::LazyLock;

/** The score below which a match is never shown. */
pub const MIN_SCORE: f64 = 0.56;

#[derive(Debug, Clone)]
pub struct Word {
    pub text: String,
    pub probability: f64,
}

#[derive(Debug, Clone)]
pub struct Segment {
    pub start: f64,
    pub end: f64,
    pub text: String,
    pub words: Vec<Word>,
}

/** The phrases Whisper invents on music without vocals. */
const HALLUCINATIONS: &[&str] = &[
    "thank you", "thank you for watching", "thanks for watching", "please subscribe", "subscribe",
    "like and subscribe", "subtitles by", "translated by", "amara org", "music", "instrumental",
    "applause", "you", "the end", "gracias", "gracias por ver", "suscribete", "musica",
];

/** Common English and Spanish words that would inflate the overlap between unrelated songs. */
static STOPWORDS: LazyLock<HashSet<&str>> = LazyLock::new(|| {
    "a an and are as at be but by do for from have he her his i if im in is it its just me my no \
     not now of oh on or out so that the they this to up was we what when with yeah you your youre \
     dont cant wont ill ive al con como de del el ella en es esa ese eso esta este esto ha la las \
     le les lo los mas mi mis ni nos o para pero por que se si sin su sus te ti tu tus un una uno \
     y ya yo aqui alla algo bueno creo digo estaba entonces hacer hacia mira nada poco pues sabe \
     sabes tengo tiene todo vamos vez"
        .split_whitespace()
        .collect()
});

static VARIANT: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(concat!(
        r"(?i)[(\[（【](?:[^)\]）】]*\b)?(?:acoustic|cover|live|remix|demo|karaoke|instrumental|tribute|stripped|",
        r"piano\s*version|sped\s*up|slowed|reverb|nightcore|edit|bootleg|version)\b[^)\]）】]*[)\]）】]|",
        r"\b(?:acoustic\s+version|live\s+version|cover|karaoke|tribute|medley|mash-?up|remix)\b"
    ))
    .unwrap()
});

pub fn is_variant_title(title: &str) -> bool {
    VARIANT.is_match(title)
}

/**
 * Returns the head start that the original gets over remixes, covers and medleys, which share its
 * words.
 */
pub fn variant_penalty(title: &str) -> f64 {
    if is_variant_title(title) { 0.12 } else { 0.0 }
}

pub fn is_hallucination(text: &str) -> bool {
    let norm = normalize_lyrics(text);
    if norm.len() < 3 || HALLUCINATIONS.contains(&norm.as_str()) {
        return true;
    }
    let words: Vec<&str> = norm.split(' ').collect();
    let unique = words.iter().collect::<HashSet<_>>().len();
    (words.len() >= 3 && unique == 1)
        || (words.len() >= 6 && (unique as f64 / words.len() as f64) < 0.35)
        || !words.iter().any(|w| w.len() >= 2 && w.chars().any(char::is_alphabetic))
}

fn is_content(norm_word: &str, min_len: usize) -> bool {
    norm_word.len() >= min_len && !STOPWORDS.contains(norm_word)
}

/**
 * Returns a strict 0..1 similarity that needs both ordered text and shared content words. Inputs
 * must already be normalized.
 */
fn phrase_score(query: &str, target: &str) -> f64 {
    if query.is_empty() || target.is_empty() {
        return 0.0;
    }
    let ratio = similarity(query, target);
    let q: Vec<&str> = query.split(' ').filter(|w| is_content(w, 3)).collect();
    let t: HashSet<&str> = target.split(' ').filter(|w| is_content(w, 3)).collect();
    if q.is_empty() || t.is_empty() {
        return (ratio * 0.55).min(0.45);
    }
    let matched: f64 = q
        .iter()
        .map(|w| {
            if t.contains(w) {
                return 1.0;
            }
            // accepts near spellings such as "vivir" and "vivia"
            let best = t.iter().map(|x| similarity(w, x)).fold(0.0, f64::max);
            if best >= 0.78 { best * 0.85 } else { 0.0 }
        })
        .sum();
    let recall = matched / q.len() as f64;
    let blended = 0.55 * ratio + 0.45 * recall;
    if q.iter().collect::<HashSet<_>>().len() < 2 {
        (blended * 0.65).min(0.48)
    } else if ratio < 0.42 {
        ratio.min(recall) * 0.75
    } else {
        blended
    }
}

pub fn full_text(segments: &[Segment]) -> String {
    segments.iter().map(|s| s.text.as_str()).collect::<Vec<_>>().join(" ")
}

/** Returns the best score of `probe` over runs of 1 to 3 lines, and the first line's index. */
fn best_window(probe: &str, lines: &[String]) -> (f64, usize) {
    let mut best = (0.0, 0);
    for size in 1..=3 {
        for (i, window) in lines.windows(size).enumerate() {
            let score = phrase_score(probe, &window.join(" "));
            if score > best.0 {
                best = (score, i);
            }
        }
    }
    best
}

/**
 * Matches a transcript to timed lyrics. Returns the score and the song position at the start of
 * the clip.
 */
pub fn align(segments: &[Segment], lyrics: &[LyricLine]) -> (f64, f64) {
    let (times, lines): (Vec<f64>, Vec<String>) = lyrics
        .iter()
        .map(|l| (l.time_sec, normalize_lyrics(&l.text)))
        .filter(|(_, t)| !t.is_empty())
        .unzip();
    if segments.is_empty() || lines.is_empty() {
        return (0.0, 0.0);
    }
    let full = normalize_lyrics(&full_text(segments));
    let mut probes = vec![(full.clone(), segments[0].start)];
    let mut longest = (String::new(), 0.0);
    for s in segments {
        let norm = normalize_lyrics(&s.text);
        if norm.len() > longest.0.len() {
            longest = (norm, s.start);
        }
    }
    if longest.0 != full && longest.0.split(' ').count() >= 3 {
        probes.push(longest);
    }
    let mut best = (0.0, 0.0);
    for (probe, start) in probes {
        let (score, i) = best_window(&probe, &lines);
        if score > best.0 {
            best = (score, (times[i] - start).max(0.0));
        }
    }
    (round_to(best.0, 4), round_to(best.1, 3))
}

pub fn score_plain(segments: &[Segment], plain: &str) -> f64 {
    let lines: Vec<String> =
        plain.lines().map(normalize_lyrics).filter(|l| !l.is_empty()).collect();
    best_window(&normalize_lyrics(&full_text(segments)), &lines).0
}

/**
 * Returns up to four word searches, most reliable first. Drops words that Whisper was unsure
 * about.
 */
pub fn search_queries(segments: &[Segment]) -> Vec<String> {
    fn add(queries: &mut Vec<String>, words: &[&str]) {
        let q = words.join(" ").split_whitespace().collect::<Vec<_>>().join(" ");
        let known = queries.iter().any(|x| x.to_lowercase() == q.to_lowercase());
        if q.split(' ').count() >= 3 && !known {
            queries.push(q);
        }
    }
    /** Returns the first item with the highest key, as Python's max() does. */
    fn first_max<T>(items: &[T], key: impl Fn(&T) -> f64) -> Option<&T> {
        let mut best: Option<(&T, f64)> = None;
        for item in items {
            let k = key(item);
            if best.is_none_or(|(_, b)| k > b) {
                best = Some((item, k));
            }
        }
        best.map(|(item, _)| item)
    }

    let mut queries = Vec::new();
    let all: Vec<&Word> = segments.iter().flat_map(|s| &s.words).collect();
    if all.len() >= 4 {
        let strongest = first_max(segments, |s| {
            let mean = if s.words.is_empty() {
                0.5
            } else {
                s.words.iter().map(|w| w.probability).sum::<f64>() / s.words.len() as f64
            };
            mean * s.text.split_whitespace().count().min(10) as f64
        });
        let words = match strongest {
            Some(s) if !s.words.is_empty() => s.words.iter().collect(),
            _ => all.clone(),
        };
        let sure: Vec<&str> =
            words.iter().filter(|w| w.probability >= 0.5).map(|w| w.text.as_str()).collect();
        if sure.len() >= 4 {
            add(&mut queries, &sure[..sure.len().min(10)]);
        }

        let mut content: Vec<(usize, &Word)> = all
            .iter()
            .enumerate()
            .filter(|(_, w)| is_content(&normalize_lyrics(&w.text), 3))
            .map(|(i, w)| (i, *w))
            .collect();
        if content.len() >= 3 {
            content.sort_by(|a, b| b.1.probability.total_cmp(&a.1.probability));
            content.truncate(5);
            content.sort_by_key(|(i, _)| *i);
            add(&mut queries, &content.iter().map(|(_, w)| w.text.as_str()).collect::<Vec<_>>());
        }
    }
    if let Some(longest) = first_max(segments, |s| s.text.split_whitespace().count() as f64) {
        let words: Vec<&str> = longest.text.split_whitespace().take(10).collect();
        add(&mut queries, &words);
    }
    let full = full_text(segments);
    let words: Vec<&str> = full.split_whitespace().collect();
    add(&mut queries, &words[..words.len().min(12)]);
    let content: Vec<&str> =
        words.into_iter().filter(|w| is_content(&normalize_lyrics(w), 4)).take(5).collect();
    add(&mut queries, &content);
    queries.truncate(4);
    queries
}

/** Holds a song found by its words. */
#[derive(Debug, Clone)]
pub struct Hit {
    pub track: TrackInfo,
    pub lyrics: String,
}

/** Reads a word search response. */
pub fn parse_word_search(payload: &Value) -> Vec<Hit> {
    let songs = payload["result"]["songs"].as_array();
    songs
        .into_iter()
        .flatten()
        .filter_map(|s| {
            let title = s["name"].as_str()?.trim();
            let artists: Vec<&str> =
                s["artists"].as_array()?.iter().filter_map(|a| a["name"].as_str()).collect();
            if title.is_empty() || artists.is_empty() {
                return None;
            }
            let track = TrackInfo {
                album: s["album"]["name"].as_str().unwrap_or("").into(),
                duration_sec: s["duration"].as_f64().map(|ms| ms / 1000.0),
                provider: "Vocal AI".into(),
                ..TrackInfo::new(title, &artists.join(", "))
            };
            Some(Hit { track, lyrics: s["lyrics"]["txt"].as_str().unwrap_or("").into() })
        })
        .collect()
}

/**
 * Scores hits by their words and merges copies of one song, best first. Copies add a little,
 * because songs that come up several times are usually the well-known original.
 */
pub fn rank_hits(hits: Vec<Hit>, segments: &[Segment]) -> Vec<(f64, TrackInfo)> {
    let mut songs: Vec<((String, String), f64, u32, TrackInfo)> = Vec::new();
    for hit in hits {
        let key = candidate_key(&hit.track.title, &hit.track.artist);
        let score = score_plain(segments, &hit.lyrics);
        match songs.iter_mut().find(|s| s.0 == key) {
            Some(s) => {
                s.2 += 1;
                s.1 = s.1.max(score);
                if is_variant_title(&s.3.title) && !is_variant_title(&hit.track.title) {
                    s.3 = hit.track;
                }
            }
            None => songs.push((key, score, 1, hit.track)),
        }
    }
    let mut ranked: Vec<_> = songs
        .into_iter()
        .filter(|s| s.1 >= MIN_SCORE - 0.1)
        .map(|(_, score, copies, track)| {
            let penalty = variant_penalty(&track.title);
            (score + 0.02 * (copies.min(4) - 1) as f64 - penalty, track)
        })
        .collect();
    ranked.sort_by(|a, b| b.0.total_cmp(&a.0)); // a stable sort keeps the search order of ties
    ranked
}

pub fn candidate_key(title: &str, artist: &str) -> (String, String) {
    (clean_track_title(title).to_lowercase(), clean_artist_name(artist).to_lowercase())
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    fn seg(start: f64, end: f64, text: &str) -> Segment {
        Segment { start, end, text: text.into(), words: vec![] }
    }

    #[test]
    fn variants() {
        for t in ["Halo (Live)", "Lukas Graham-7 Years（CokeCod remix）", "Best of 2016 Medley: A / B",
            "Hello [Piano Version]", "Song (2016 Remix)"] {
            assert!(is_variant_title(t), "{t}");
        }
        for t in ["7 Years", "Live and Let Die", "Hello (feat. Someone)", "Alive (Album Mix)"] {
            assert!(!is_variant_title(t), "{t}");
        }
    }

    #[test]
    fn hallucinations() {
        assert!(is_hallucination(
            "I'm sorry, I'm sorry, I'm sorry, I'm sorry, I'm sorry, I'm sorry"
        ));
        assert!(is_hallucination("1 tbc 1 tbc 1 tbc 1 tbc"));
        assert!(is_hallucination("Thanks for watching!"));
        assert!(!is_hallucination("You're not there, give you my love"));
    }

    #[test]
    fn alignment_finds_the_song_position_at_clip_start() {
        let lyrics = [
            LyricLine::new(12.0, "Primera linea que no coincide"),
            LyricLine::new(45.5, "Si te he fallado te pido perdón"),
            LyricLine::new(49.2, "De la única forma que sé"),
            LyricLine::new(54.0, "Abriendo las puertas de mi corazón"),
        ];
        let segs = [
            seg(1.5, 5.1, "Si te he fallado te pido perdon"),
            seg(5.1, 8.0, "de la unica forma que se"),
        ];
        let (score, offset) = align(&segs, &lyrics);
        assert!(score >= 0.85, "score {score}");
        assert!((offset - 44.0).abs() < 0.01, "offset {offset}");
    }

    #[test]
    fn everyday_speech_does_not_match_a_song() {
        let segs = [
            seg(1.9, 3.2, "que lo que hacía es"),
            seg(3.6, 4.4, "nada, dejate"),
            seg(4.6, 5.5, "un poco"),
            seg(6.1, 7.0, "una vez"),
        ];
        let lyrics = [
            LyricLine::new(110.0, "Lo siento nena"),
            LyricLine::new(113.8, "que lo que hacía es nada"),
            LyricLine::new(117.0, "un poco una vez más"),
        ];
        assert!(align(&segs, &lyrics).0 < MIN_SCORE);
        let segs = [seg(0.0, 5.0, "I don't know how to do it but I'm not sure")];
        let lyrics = [
            LyricLine::new(10.0, "I don't want to go back home tonight"),
            LyricLine::new(14.0, "Walking down the empty street alone"),
        ];
        assert!(align(&segs, &lyrics).0 < MIN_SCORE);
    }

    #[test]
    fn queries_drop_uncertain_words() {
        let words = [
            ("I", 0.92), ("was", 0.90), ("scared", 0.88), ("of", 0.85), ("fake", 0.25),
            ("girls", 0.91), ("and", 0.82), ("started", 0.38), ("conversations", 0.94),
        ];
        let s = Segment {
            words: words
                .iter()
                .map(|(t, p)| Word { text: t.to_string(), probability: *p })
                .collect(),
            ..seg(0.0, 6.5, "I was scared of fake girls and started conversations")
        };
        let queries = search_queries(std::slice::from_ref(&s));
        assert_eq!(queries[0], "I was scared of girls and conversations");
        let lyrics = [
            LyricLine::new(11.0, "I was scared of dentists and the dark"),
            LyricLine::new(15.2, "I was scared of pretty girls and starting conversations"),
        ];
        let (score, offset) = align(&[s], &lyrics);
        assert!(score >= 0.70 && (offset - 15.2).abs() < 0.05, "{score} {offset}");
    }

    #[test]
    fn word_search_merges_copies_and_prefers_originals() {
        let song = |name: &str, by: &str| {
            json!({"name": name, "artists": [{"name": by}], "duration": 200000,
                "lyrics": {"txt": "Walking down the empty street alone\nNothing left to say"}})
        };
        let payload = json!({"result": {"songs": [
            song("Empty Street (Live)", "Cover Band"),
            song("Empty Street (Live)", "The Band"),
            song("Empty Street", "The Band"),
            {"name": "Unrelated", "artists": [{"name": "X"}], "lyrics": {"txt": "la la"}}]}});
        let ranked = rank_hits(
            parse_word_search(&payload),
            &[seg(0.0, 4.0, "walking down the empty street alone")],
        );
        assert_eq!(ranked.len(), 2);
        assert_eq!(ranked[0].1.display_name(), "The Band - Empty Street");
        assert_eq!(ranked[0].1.duration_sec, Some(200.0));
    }
}
