//! The identification job: record, ask Shazam, fall back to vocal matching, fetch lyrics.

use crate::capture::{Capture, Clip, Source};
use crate::media::{self, Session};
use crate::media_sync::{is_official, track_from_media};
use crate::models::{LyricLine, LyricsResult, TrackInfo};
use crate::net::{self, ShazamError, PACING};
use crate::store::{AppSettings, LyricsCache};
use crate::vocal_match::{self as vm, Segment};
use crate::whisper::{self, Transcriber};
use crate::{dsp, fingerprint, lyrics, monotonic};
use std::collections::HashSet;
use std::sync::atomic::{AtomicBool, AtomicU64, AtomicU8, Ordering};
use std::sync::{Arc, Mutex};
use std::thread;
use std::time::Duration;

const EARLY_CHECK: f64 = 4.0;

#[derive(Debug, Clone)]
pub enum Event {
    Status(String),
    Level(f32),
    /// Bytes downloaded and total for the speech model.
    Download(u64, u64),
    /// Song found. The time is when the capture started, on the monotonic clock.
    Track(Box<TrackInfo>, f64),
    /// Song named by a media player, which also knows its position.
    Player(Box<TrackInfo>, Box<Session>),
    Lyrics(LyricsResult, Option<f64>),
    LyricsFailed(String),
    /// Decoded cover art: RGBA pixels, width and height.
    Cover(Arc<Vec<u8>>, [usize; 2]),
    /// Nothing was found. The flag is true when no audio was playing.
    Failed(String, bool),
    Done,
}

/// Things kept between jobs.
#[derive(Clone)]
pub struct Shared {
    pub cache: Arc<Mutex<LyricsCache>>,
    pub transcriber: Arc<Mutex<Option<Transcriber>>>,
}

pub type Emit = Arc<dyn Fn(Event) + Send + Sync>;

pub struct Job {
    cancel: Arc<AtomicBool>,
    done: Arc<AtomicBool>,
}

impl Job {
    pub fn cancel(&self) {
        self.cancel.store(true, Ordering::Relaxed);
    }
    pub fn is_running(&self) -> bool {
        !self.done.load(Ordering::Relaxed)
    }

    fn spawn(emit: Emit, work: impl FnOnce(&Worker) + Send + 'static, shared: Shared) -> Self {
        let job = Self { cancel: Arc::default(), done: Arc::default() };
        let worker =
            Worker { cancel: job.cancel.clone(), emit, shared, me: LISTENER, winner: Arc::default() };
        let done = job.done.clone();
        thread::spawn(move || {
            let result = std::panic::catch_unwind(std::panic::AssertUnwindSafe(|| work(&worker)));
            done.store(true, Ordering::Relaxed);
            if result.is_err() {
                worker.send(Event::Failed("Something went wrong. Please try again".into(), false));
            }
            (worker.emit)(Event::Done);
        });
        job
    }

    /// Listen and identify. When a player says what it is playing, that is checked meanwhile,
    /// and the first good answer wins.
    pub fn identify(settings: &AppSettings, player: Option<Session>, shared: Shared, emit: Emit) -> Self {
        let settings = settings.clone();
        let work = move |w: &Worker| {
            let helper = player.map(|session| {
                let w = Worker { me: PLAYER, ..w.clone() };
                thread::spawn(move || w.ask_player(session))
            });
            if let Err(failed) = w.identify(&settings) {
                // Give a slow answer from the player its chance before giving up.
                if let Some(h) = helper {
                    let _ = h.join();
                }
                w.send(failed);
            } else if let Some(h) = helper.filter(|_| w.winner.load(Ordering::Relaxed) == PLAYER) {
                let _ = h.join();
            }
        };
        Self::spawn(emit, work, shared)
    }

    /// Fetch lyrics and art for a song already known, such as one from history.
    pub fn details(track: TrackInfo, use_cache: bool, player: Option<Session>, shared: Shared, emit: Emit) -> Self {
        Self::spawn(emit, move |w| w.details(track, use_cache, player.as_ref()), shared)
    }

    /// Download the speech model ahead of time.
    pub fn download_model(size: String, shared: Shared, emit: Emit) -> Self {
        Self::spawn(
            emit,
            move |w| match w.download(&size) {
                Ok(()) => w.status("Speech model ready"),
                Err(e) if !w.cancelled() => {
                    w.send(Event::Failed(format!("Model download failed: {e}"), false))
                }
                Err(_) => {}
            },
            shared,
        )
    }
}

/// Two workers can look for the same song: one listens, the other asks the player.
const LISTENER: u8 = 1;
const PLAYER: u8 = 2;

#[derive(Clone)]
struct Worker {
    cancel: Arc<AtomicBool>,
    emit: Emit,
    shared: Shared,
    me: u8,
    /// Who found the song first, 0 until then.
    winner: Arc<AtomicU8>,
}

/// Mono 16 kHz audio ready for Shazam.
fn for_shazam(clip: &Clip) -> Vec<i16> {
    let mono = dsp::resample(&dsp::to_mono(&clip.samples, clip.channels), clip.rate, fingerprint::RATE);
    dsp::normalize(&mono, 1).pcm
}

/// Left minus right, which removes voice chat from stereo music.
fn side_for_shazam(clip: &Clip, need_voice: bool) -> Option<Vec<i16>> {
    if clip.channels != 2 {
        return None;
    }
    let side = dsp::side_channel(&clip.samples, need_voice)?;
    let side: Vec<f32> = side.iter().map(|s| *s as f32 / 32768.0).collect();
    Some(dsp::normalize(&dsp::resample(&side, clip.rate, fingerprint::RATE), 1).pcm)
}

/// Most stretch a match may need and still be trusted by itself.
const CLEAN_SKEW: f64 = 0.004;

impl Worker {
    fn cancelled(&self) -> bool {
        let winner = self.winner.load(Ordering::Relaxed);
        self.cancel.load(Ordering::Relaxed) || (winner != 0 && winner != self.me)
    }
    /// True for the first worker with an answer. From then on the other one is cancelled.
    fn wins(&self) -> bool {
        self.winner.compare_exchange(0, self.me, Ordering::Relaxed, Ordering::Relaxed).is_ok()
    }
    fn send(&self, event: Event) {
        if !self.cancelled() {
            (self.emit)(event);
        }
    }
    fn status(&self, text: impl Into<String>) {
        self.send(Event::Status(text.into()));
    }

    /// Record until `until` seconds after the start. False when cancelled.
    fn listen(&self, capture: &Capture, until: f64) -> bool {
        while monotonic() - capture.started_at < until {
            if self.cancelled() {
                return false;
            }
            if capture.error().is_some() {
                break;
            }
            self.send(Event::Level(capture.level()));
            thread::sleep(Duration::from_millis(40));
        }
        !self.cancelled()
    }

    /// `Err` holds what to tell the person when nothing was found.
    fn identify(&self, settings: &AppSettings) -> Result<(), Event> {
        let source = if settings.audio_source == "process" {
            Source::Process(settings.target_process.clone())
        } else {
            Source::System
        };
        let capture = match Capture::start(&source) {
            Ok(c) => c,
            Err(e) => {
                crate::log!("capture failed: {e}");
                return Err(Event::Failed(format!("Could not record audio: {e}"), false));
            }
        };
        let started = capture.started_at;
        match &capture.fallback {
            Some(note) => self.status(note.clone()),
            None => self.status("Listening..."),
        }

        // A quick check after four seconds, while recording goes on.
        let duration = settings.capture_duration;
        let early = duration >= 6.0 && !PACING.lock().unwrap().skip_early_check(monotonic());
        let mut problem = None;
        // A match that had to be bent to fit. It counts only if the words say nothing better.
        let mut doubtful: Option<TrackInfo> = None;
        if early {
            if !self.listen(&capture, EARLY_CHECK) {
                return Ok(());
            }
            let clip = capture.snapshot();
            if !clip.is_silent() {
                let query = thread::spawn(move || net::shazam(&for_shazam(&clip), 5.5));
                while !query.is_finished() {
                    if self.cancelled() {
                        return Ok(());
                    }
                    self.send(Event::Level(capture.level()));
                    thread::sleep(Duration::from_millis(40));
                }
                match query.join() {
                    Ok(Ok(Some((track, skew)))) => {
                        if skew <= CLEAN_SKEW {
                            drop(capture);
                            return self.found(track, started);
                        }
                        crate::log!("unsure about {} (skew {skew:.4})", track.display_name());
                        doubtful = Some(track);
                    }
                    Ok(Err(e)) => problem = Some(e),
                    _ => {}
                }
                self.status("Listening a little longer...");
            }
        }

        let now = monotonic();
        let wait = PACING.lock().unwrap().retry_wait(now);
        let wait = if early { wait } else { 0.0 };
        if !self.listen(&capture, duration.max(now - started + wait)) {
            return Ok(());
        }
        let clip = capture.snapshot();
        let stopped = capture.error();
        drop(capture);
        self.send(Event::Level(0.0));
        if clip.is_silent() {
            let text = match stopped {
                Some(e) => format!("Recording stopped: {e}"),
                None => "No audio detected. Is something playing?".into(),
            };
            return Err(Event::Failed(text, true));
        }

        self.status("Identifying...");
        // At most two Shazam requests per spot, so its per-minute allowance lasts.
        let mut attempts: Vec<(bool, Vec<i16>)> = Vec::new();
        match side_for_shazam(&clip, true) {
            Some(side) if early => attempts.push((true, side)),
            Some(side) => attempts.extend([(false, for_shazam(&clip)), (true, side)]),
            None => attempts.push((false, for_shazam(&clip))),
        }
        for (i, (is_side, pcm)) in attempts.into_iter().enumerate() {
            if i > 0 {
                let wait = PACING.lock().unwrap().retry_wait(monotonic());
                self.pause(wait);
            }
            if self.cancelled() {
                return Ok(());
            }
            match net::shazam(&pcm, 10.0) {
                Ok(Some((mut track, skew))) => {
                    if is_side {
                        track.provider = "Shazam (L-R)".into();
                    }
                    let same = doubtful.as_ref().is_some_and(|d| d.display_name() == track.display_name());
                    if same || skew <= if is_side { CLEAN_SKEW / 2.0 } else { CLEAN_SKEW } {
                        return self.found(track, started);
                    }
                    crate::log!("unsure about {} (skew {skew:.4})", track.display_name());
                    problem = None;
                    doubtful.get_or_insert(track);
                }
                Ok(None) => problem = None,
                Err(e) => problem = Some(e),
            }
        }

        // Do not start a large download when there is already an answer.
        let ready = doubtful.is_none() || whisper::is_downloaded(&settings.vocal_model_size);
        if settings.vocal_fallback_enabled && ready && !self.cancelled() {
            match self.vocal(&clip, &settings.vocal_model_size) {
                Ok(Some(track)) => return self.found(track, started),
                Ok(None) => {}
                Err(e) => crate::log!("vocal matching failed: {e}"),
            }
        }
        if let Some(track) = doubtful.filter(|_| !self.cancelled()) {
            return self.found(track, started);
        }
        let text = match problem {
            Some(ShazamError::RateLimited) => {
                let s = PACING.lock().unwrap().cooldown_remaining(monotonic()).ceil();
                format!("Shazam is busy. Try again in {s} seconds")
            }
            Some(ShazamError::Failed(e)) => {
                crate::log!("Shazam failed: {e}");
                "Could not reach Shazam. Check your internet connection".into()
            }
            None => "No match found. Try again during the chorus".into(),
        };
        Err(Event::Failed(text, false))
    }

    /// Check what a media player says it is playing. It answers at once and knows the exact
    /// position, but a video is only believed when its length is that of a real song.
    fn ask_player(&self, session: Session) {
        let Some(mut track) = track_from_media(&session.media, &session.album) else { return };
        let official = is_official(&session.media, &session.album);
        track.duration_sec = Some(session.duration);
        let cached = self.shared.cache.lock().unwrap().get(&track);
        let from_cache = cached.is_some();
        let (lyrics, length) = match cached {
            Some(hit) => hit,
            None => match net::lrclib(&track, &|| self.cancelled()) {
                Ok(found) => (found.lyrics, found.duration),
                Err(e) => {
                    crate::log!("could not check what the player reports: {e}");
                    Default::default()
                }
            },
        };
        let known = lyrics.has_lyrics() || lyrics.instrumental;
        let off = length.map(|l| (l - session.duration).abs());
        let believed = if known {
            // A music video with a long intro has other timing than the song.
            off.map_or(official, |off| off <= if official { 8.0 } else { 3.0 })
                && (official || lyrics.is_synced())
        } else {
            official
        };
        if self.cancelled() || !believed || !self.wins() {
            return;
        }
        crate::log!("found {} from {}", track.display_name(), session.app_name());
        self.send(Event::Player(Box::new(track.clone()), Box::new(session.clone())));
        if known && !from_cache {
            let real = TrackInfo { duration_sec: length.or(track.duration_sec), ..track.clone() };
            let _ = self.shared.cache.lock().unwrap().put(&real, &lyrics);
        }
        if known {
            self.send(Event::Lyrics(lyrics, track.duration_sec));
            self.show_art(&track, Some(&session));
        } else {
            self.details(track, true, Some(&session));
        }
    }

    fn show_art(&self, track: &TrackInfo, player: Option<&Session>) {
        if let Some((pixels, size)) = art(track, player) {
            self.send(Event::Cover(Arc::new(pixels), size));
        }
    }

    fn pause(&self, seconds: f64) {
        let end = monotonic() + seconds;
        while monotonic() < end && !self.cancelled() {
            thread::sleep(Duration::from_millis(40));
        }
    }

    fn found(&self, track: TrackInfo, started: f64) -> Result<(), Event> {
        if self.cancelled() || !self.wins() {
            return Ok(());
        }
        crate::log!("found {} at {:.1}s via {}", track.display_name(), track.match_offset, track.provider);
        self.send(Event::Track(Box::new(track.clone()), started));
        self.details(track, true, None);
        Ok(())
    }

    /// Lyrics and cover art, fetched at the same time.
    fn details(&self, mut track: TrackInfo, use_cache: bool, player: Option<&Session>) {
        self.status("Fetching lyrics...");
        let (worker, art_track, player) = (self.clone(), track.clone(), player.cloned());
        let art = thread::spawn(move || worker.show_art(&art_track, player.as_ref()));
        let cached = use_cache.then(|| self.shared.cache.lock().unwrap().get(&track)).flatten();
        match cached {
            Some((lyrics, duration)) => {
                self.send(Event::Lyrics(lyrics, track.duration_sec.or(duration)))
            }
            None => match net::fetch_lyrics(&mut track, &|| self.cancelled()) {
                Ok((lyrics, length)) => {
                    if !self.cancelled() {
                        let mut cache = self.shared.cache.lock().unwrap();
                        let _ = match lyrics.has_lyrics() || lyrics.instrumental {
                            true => {
                                // The song's own length, not that of the video it plays in.
                                let length = length.or(track.duration_sec);
                                cache.put(&TrackInfo { duration_sec: length, ..track.clone() }, &lyrics)
                            }
                            false => cache.put_miss(&track),
                        };
                    }
                    self.send(Event::Lyrics(lyrics, track.duration_sec));
                }
                Err(e) => {
                    crate::log!("lyrics lookup failed: {e}");
                    self.send(Event::LyricsFailed("Could not reach the lyrics service".into()));
                }
            },
        }
        let _ = art.join();
    }

    fn download(&self, size: &str) -> Result<(), String> {
        whisper::download(size, &|| self.cancelled(), &|done, total| {
            self.send(Event::Download(done, total))
        })
    }

    // ---- vocal matching ----

    fn vocal(&self, clip: &Clip, size: &str) -> Result<Option<TrackInfo>, String> {
        if !whisper::is_downloaded(size) {
            self.status("Downloading the speech model (first time only)...");
            self.download(size)?;
        }
        self.status("Listening to the words...");
        let pcm = for_words(clip);
        let transcript = {
            let mut slot = self.shared.transcriber.lock().unwrap_or_else(|e| e.into_inner());
            if slot.as_ref().is_none_or(|t| t.size != size) {
                *slot = None; // free the old model before loading another
                *slot = Some(Transcriber::load(size)?);
            }
            slot.as_mut().unwrap().transcribe(&pcm, &|| self.cancelled())?
        };
        free_later(self.shared.transcriber.clone());
        let heard = vm::full_text(&transcript.segments);
        crate::log!("heard \"{heard}\" ({})", transcript.notes.join("; "));
        if transcript.segments.is_empty() || self.cancelled() {
            return Ok(None);
        }
        self.status("Matching the words to a song...");
        Ok(find_by_words(&transcript.segments, &|| self.cancelled()))
    }
}

/// Seconds without use after which the speech model leaves memory. It takes over 1 GB.
const KEEP_MODEL: u64 = 300;

fn free_later(model: Arc<Mutex<Option<Transcriber>>>) {
    static USES: AtomicU64 = AtomicU64::new(0);
    let mine = USES.fetch_add(1, Ordering::Relaxed) + 1;
    thread::spawn(move || {
        thread::sleep(Duration::from_secs(KEEP_MODEL));
        let mut slot = model.lock().unwrap_or_else(|e| e.into_inner());
        if USES.load(Ordering::Relaxed) == mine {
            *slot = None;
        }
    });
}

/// The clip as the speech model wants it: 16 kHz, one channel, no rumble, full volume.
pub fn for_words(clip: &Clip) -> Vec<f32> {
    const RATE: u32 = 16_000;
    let mono = dsp::to_mono(&clip.samples, clip.channels);
    let mut pcm = dsp::resample(&mono, clip.rate, RATE);
    dsp::high_pass(&mut pcm, RATE, 80.0);
    let peak = pcm.iter().fold(0f32, |m, s| m.max(s.abs()));
    if peak > 1e-5 {
        pcm.iter_mut().for_each(|s| *s *= 0.9 / peak);
    }
    pcm
}

type Art = (Vec<u8>, [usize; 2]);

fn decode(bytes: &[u8]) -> Option<Art> {
    let img = image::load_from_memory(bytes).ok()?.thumbnail(480, 480).to_rgba8();
    let size = [img.width() as usize, img.height() as usize];
    Some((img.into_raw(), size))
}

/// The player's own picture is there at once, and is right for songs no catalogue has. For
/// ordinary videos it is a still image, so the real cover is better.
fn art(track: &TrackInfo, player: Option<&Session>) -> Option<Art> {
    let Some(s) = player else { return cover(track) };
    let picture = || decode(&media::picture(&s.app).ok()?).filter(|(_, [w, h])| *w.min(h) >= 100);
    if is_official(&s.media, &s.album) {
        picture().or_else(|| cover(track))
    } else {
        cover(track).or_else(picture)
    }
}

pub fn cover(track: &TrackInfo) -> Option<Art> {
    let decode = |url: &str| decode(&net::get_bytes(url, 8.0).ok()?);
    if !track.cover_art_url.is_empty() {
        if let Some(art) = decode(&track.cover_art_url) {
            return Some(art);
        }
    }
    decode(&net::itunes_lookup(track)?.0)
}

struct Match {
    track: TrackInfo,
    score: f64,
}

/// Compare the words heard with a song's lyrics from LRCLIB, which also gives the position.
fn check(track: &TrackInfo, segments: &[Segment]) -> Option<Match> {
    let title = lyrics::clean_track_title(&track.title);
    let artist = lyrics::clean_artist_name(&track.artist);
    let items = net::lrclib_search(&[("track_name", &title), ("artist_name", &artist)]).ok()?;
    let best = lyrics::pick_best_candidate(&items, track.duration_sec)?;
    let found = lyrics::lyrics_from_lrclib(best);
    let (score, match_offset) = if found.is_synced() {
        vm::align(segments, &found.synced_lines)
    } else {
        (vm::score_plain(segments, &found.plain_lyrics), 0.0)
    };
    let duration_sec = best["duration"].as_f64().or(track.duration_sec);
    Some(Match { track: TrackInfo { match_offset, duration_sec, ..track.clone() }, score })
}

/// Find the song whose lyrics contain the words heard.
pub fn find_by_words(segments: &[Segment], cancelled: &dyn Fn() -> bool) -> Option<TrackInfo> {
    let mut hits = Vec::new();
    let mut best: Option<Match> = None;
    let mut seen = HashSet::new();
    for query in vm::search_queries(segments) {
        if cancelled() {
            return None;
        }
        hits.extend(net::search_by_words(&query));
        for (text_score, track) in vm::rank_hits(hits.clone(), segments).into_iter().take(3) {
            if cancelled() {
                return None;
            }
            if !seen.insert(vm::candidate_key(&track.title, &track.artist)) {
                continue;
            }
            // Songs missing from LRCLIB still count by their words, without a position.
            let penalty = vm::variant_penalty(&track.title);
            let mut found = check(&track, segments)
                .unwrap_or(Match { track, score: text_score + penalty - 0.1 });
            found.score -= penalty;
            if best.as_ref().is_none_or(|b| found.score > b.score + 0.03) {
                best = Some(found);
            }
        }
        if best.as_ref().is_some_and(|b| b.score >= 0.70) {
            break;
        }
    }
    let best = best.filter(|b| b.score >= vm::MIN_SCORE)?;
    if cancelled() {
        return None;
    }
    Some(original_of(best, segments).track)
}

/// Prefer the well-known original over a cover with the same words.
fn original_of(found: Match, segments: &[Segment]) -> Match {
    let title = lyrics::clean_track_title(&found.track.title);
    let (key, artist) = vm::candidate_key(&found.track.title, &found.track.artist);
    // Title search lists popular songs first, so the first plain copy is the original.
    let variant = vm::is_variant_title(&found.track.title);
    let original = net::search_by_title(&title).into_iter().find(|h| {
        let other = vm::candidate_key(&h.track.title, &h.track.artist).0;
        // Uploaders often name a remix "Artist - Title", with themselves as the artist.
        (other == key || (variant && other.len() > 3 && key.contains(&other)))
            && !vm::is_variant_title(&h.track.title)
    });
    match original {
        Some(h) if vm::candidate_key(&h.track.title, &h.track.artist).1 != artist => {
            match check(&h.track, segments) {
                Some(m) if m.score >= vm::MIN_SCORE.max(found.score - 0.08) => m,
                _ => found,
            }
        }
        _ => found,
    }
}

/// Built-in example song, so the app can be tried without any audio.
/// The words are original to this app.
pub fn demo() -> (TrackInfo, LyricsResult) {
    let track = TrackInfo {
        album: "Built-in example".into(),
        duration_sec: Some(64.0),
        provider: "Demo".into(),
        match_offset: 2.0,
        ..TrackInfo::new("Midnight Signal", "LyricsLarper Demo")
    };
    let lines = [
        (3.0, "Late night glow on a sleeping street"),
        (7.0, "Headphones humming a borrowed beat"),
        (11.0, "Every word lights up in time"),
        (15.0, "One more second, one more line"),
        (19.5, ""),
        (23.0, "Turn it up, let the signal through"),
        (27.0, "Somebody wrote this song for you"),
        (31.0, "Tap a line and jump ahead"),
        (35.0, "Or let it roll until the end"),
        (39.5, ""),
        (43.0, "Fade the lights and close the door"),
        (47.0, "The needle knows what the night is for"),
        (51.0, "When the last note drifts away"),
        (55.0, "Press the key and start again"),
    ];
    let synced_lines = lines.iter().map(|(t, s)| LyricLine::new(*t, *s)).collect();
    (track, LyricsResult { synced_lines, source: "demo".into(), ..Default::default() })
}
