/*!
 * Runs the identification pipeline from the command line, for testing.  Usage: `probe identify
 * [app.exe]`, `probe words <size> <file.f32>` or `probe apps`.
 */

use lyricslarper::identify::{demo, find_by_words, for_words, Event, Job, Shared};
use lyricslarper::capture::{Capture, Clip, Source};
use lyricslarper::{dsp, media, media_sync, monotonic, net, processes, store, whisper};
use std::sync::{mpsc, Arc, Mutex};

fn main() {
    let args: Vec<String> = std::env::args().skip(1).collect();
    match args.first().map(String::as_str) {
        Some("identify") => identify(args.get(1).filter(|a| a.ends_with(".exe")).cloned()),
        Some("words") => words(&args[1], &args[2], args.get(3).map_or(4, |s| s.parse().unwrap())),
        Some("record") => record(args.get(1).unwrap(), args.get(2).cloned(), args.get(3).map_or(8, |s| s.parse().unwrap())),
        Some("media") => {
            let _o = lyricslarper::media::Observer::start(|e| println!("{e:?}"));
            std::thread::sleep(std::time::Duration::from_millis(1200));
        }
        Some("toast") => {
            println!("blocked: {}", lyricslarper::win::toasts_are_blocked());
            println!("{:?}", lyricslarper::win::toast("7 Years", "Lukas Graham", &[("copy", "Copy")], |c| println!("{c}")));
            std::thread::sleep(std::time::Duration::from_secs(2));
        }
        Some("apps") => println!("{:?}", processes::media_apps()),
        _ => println!("{:?}", demo().0),
    }
}

fn identify(app: Option<String>) {
    let mut settings = store::AppSettings { vocal_fallback_enabled: false, ..Default::default() };
    if let Some(app) = app {
        settings.audio_source = "process".into();
        settings.target_process = app;
    }
    let cache = std::env::temp_dir().join("lyricslarper_probe_cache.json");
    let shared = Shared {
        cache: Arc::new(Mutex::new(store::LyricsCache::open(cache))),
        transcriber: Arc::default(),
    };
    let (tx, rx) = mpsc::channel();
    let tx = Mutex::new(tx);
    // asks the player too, as the app does, when "player" is among the arguments
    let (st, sr) = mpsc::channel();
    let _o = media::Observer::start(move |e| {
        if let media::MediaEvent::Sessions(s) = e {
            let _ = st.send(s);
        }
    });
    let ask = std::env::args().any(|a| a == "player");
    let sessions = if ask { sr.recv().unwrap() } else { vec![] };
    let player = media_sync::player_to_ask(&sessions, None, &settings).cloned();
    let start = monotonic();
    let _job = Job::identify(&settings, player, shared, Arc::new(move |e| {
        let _ = tx.lock().unwrap().send(e);
    }));
    let mut top = 0f32;
    for event in rx {
        let t = monotonic() - start;
        match event {
            Event::Level(l) => top = top.max(l),
            Event::Lyrics(l, d) => {
                println!("{t:5.2}s lyrics {} synced={} duration={d:?}", l.source, l.synced_lines.len())
            }
            Event::Cover(_, size) => println!("{t:5.2}s cover {size:?}"),
            Event::Done => break,
            other => println!("{t:5.2}s {other:?}"),
        }
    }
    println!("highest level {top:.2}");
}

/** Records the app and saves the sound as raw 16 kHz mono floats. */
fn record(file: &str, app: Option<String>, seconds: u64) {
    let source = app.map_or(Source::System, Source::Process);
    let capture = Capture::start(&source).unwrap();
    std::thread::sleep(std::time::Duration::from_secs(seconds));
    let clip = capture.snapshot();
    println!("{:?} {} Hz, {} channels, {:.2}s, rms {:.5}", capture.fallback, clip.rate, clip.channels,
        clip.samples.len() as f64 / clip.channels as f64 / clip.rate as f64, dsp::rms(&clip.samples));
    let pcm = dsp::resample(&dsp::to_mono(&clip.samples, clip.channels), clip.rate, 16_000);
    let bytes: Vec<u8> = pcm.iter().flat_map(|s| s.to_le_bytes()).collect();
    std::fs::write(file, bytes).unwrap();
    let pcm = dsp::normalize(&pcm, 1).pcm;
    println!("{:?}", net::shazam(&pcm, 10.0));
}

fn words(size: &str, file: &str, step: usize) {
    if !whisper::is_downloaded(size) {
        whisper::download(size, &|| false, &|_, _| {}).unwrap();
    }
    let bytes = std::fs::read(file).unwrap();
    let pcm: Vec<f32> =
        bytes.as_chunks::<4>().0.iter().map(|b| f32::from_le_bytes([b[0], b[1], b[2], b[3]])).collect();
    let mut model = whisper::Transcriber::load(size).unwrap();
    // tries several starting points, like pressing Spot at different moments
    let last = (pcm.len() / 16_000).saturating_sub(8);
    for start in (0..=last).step_by(step) {
        let part = pcm[start * 16_000..].iter().copied().take(8 * 16_000).collect();
        println!("--- from {start}s");
        words_at(&mut model, part);
    }
}

fn words_at(model: &mut whisper::Transcriber, pcm: Vec<f32>) {
    let t1 = monotonic();
    let clip = Clip { samples: pcm, channels: 1, rate: 16_000 };
    let out = model.transcribe(&for_words(&clip), &|| false).unwrap();
    println!("{:.1}s", monotonic() - t1);
    println!("{:?}", out.notes);
    for s in &out.segments {
        println!("{:.2}-{:.2} {}", s.start, s.end, s.text);
    }
    println!("{:?}", find_by_words(&out.segments, &|| false).map(|t| (t.display_name(), t.match_offset)));
}
