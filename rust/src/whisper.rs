/*! Recognizes sung words offline with OpenAI Whisper on the CPU. */

use crate::net::AGENT;
use crate::vocal_match::{is_hallucination, Segment, Word};
use candle_core::{DType, Device, IndexOp, Tensor, D};
use candle_nn::{ops::log_softmax, VarBuilder};
use candle_transformers::models::whisper::{self as w, audio::pcm_to_mel, model::Whisper, Config};
use serde_json::Value;
use std::collections::HashMap;
use std::fs;
use std::io::{Read, Write};
use std::path::{Path, PathBuf};
use std::time::Duration;

const FILES: [&str; 3] = ["config.json", "tokenizer.json", "model.safetensors"];
/**
 * The probability below which the language guess is noise, which means there are no clear vocals.
 */
const MIN_LANGUAGE_PROBABILITY: f64 = 0.40;
const MAX_TOKENS: usize = 160;
const MAX_ROUNDS: usize = 3;
/** The silence kept after a clip, in 10 ms frames. A shorter input is much faster to recognize. */
const MARGIN_FRAMES: usize = 100;
/** The seconds that must be left to decode once more. */
const MIN_REST: f64 = 1.6;
/** The number of words that is enough for a search. */
const ENOUGH_WORDS: usize = 12;

pub fn model_dir(size: &str) -> PathBuf {
    crate::store::data_dir().join("models").join(format!("whisper-{size}"))
}

pub fn is_downloaded(size: &str) -> bool {
    FILES.iter().all(|f| model_dir(size).join(f).is_file())
}

pub fn download_megabytes(size: &str) -> u32 {
    match size {
        "tiny" => 151,
        "base" => 290,
        _ => 967,
    }
}

/** Downloads a model and resumes a partial file. `progress` gets the bytes done and the total. */
pub fn download(
    size: &str,
    cancelled: &dyn Fn() -> bool,
    progress: &dyn Fn(u64, u64),
) -> Result<(), String> {
    let dir = model_dir(size);
    fs::create_dir_all(&dir).map_err(|e| e.to_string())?;
    for name in FILES {
        let path = dir.join(name);
        if path.is_file() {
            continue;
        }
        let part = dir.join(format!("{name}.part"));
        let url = format!("https://huggingface.co/openai/whisper-{size}/resolve/main/{name}");
        let mut attempt = 0;
        while let Err(e) = fetch(&url, &part, cancelled, progress) {
            attempt += 1;
            if cancelled() || attempt >= 4 {
                return Err(e);
            }
            std::thread::sleep(Duration::from_secs(attempt));
        }
        fs::rename(&part, &path).map_err(|e| e.to_string())?;
    }
    Ok(())
}

fn fetch(
    url: &str,
    part: &Path,
    cancelled: &dyn Fn() -> bool,
    progress: &dyn Fn(u64, u64),
) -> Result<(), String> {
    let text = |e: std::io::Error| e.to_string();
    let have = fs::metadata(part).map_or(0, |m| m.len());
    let mut req = AGENT.get(url).config().timeout_per_read(Some(Duration::from_secs(20))).build();
    if have > 0 {
        req = req.header("Range", format!("bytes={have}-"));
    }
    let resp = req.call().map_err(|e| e.to_string())?;
    let status = resp.status().as_u16();
    let header = |name: &str| {
        resp.headers().get(name).and_then(|v| v.to_str().ok()).map(str::to_string)
    };
    let (mut done, total) = match status {
        200 => (0, header("content-length").and_then(|v| v.parse().ok()).unwrap_or(0)),
        206 => {
            let range = header("content-range").unwrap_or_default();
            (have, range.rsplit('/').next().and_then(|v| v.parse().ok()).unwrap_or(0))
        }
        416 => {
            // the partial file no longer fits the server's copy
            let _ = fs::remove_file(part);
            return Err("download restarted".into());
        }
        _ => return Err(format!("download failed with status {status}")),
    };
    let mut file = fs::OpenOptions::new()
        .create(true)
        .write(true)
        .append(done > 0)
        .truncate(done == 0)
        .open(part)
        .map_err(text)?;
    let mut body = resp.into_body().into_reader();
    let mut buf = vec![0; 1 << 17];
    loop {
        if cancelled() {
            return Err("cancelled".into());
        }
        let n = body.read(&mut buf).map_err(text)?;
        if n == 0 {
            break;
        }
        file.write_all(&buf[..n]).map_err(text)?;
        done += n as u64;
        if total > 1_000_000 {
            progress(done, total);
        }
    }
    if total > 0 && done != total {
        return Err("the download stopped early".into());
    }
    file.sync_all().map_err(text)
}

pub struct Transcriber {
    pub size: String,
    model: Whisper,
    config: Config,
    filters: Vec<f32>,
    vocab: Vec<Vec<u8>>,
    /** The language tokens with their codes. */
    languages: Vec<(u32, String)>,
    sot: u32,
    eot: u32,
    transcribe: u32,
    no_speech: Option<u32>,
    timestamps: u32,
}

#[derive(Default)]
pub struct Transcript {
    pub segments: Vec<Segment>,
    pub language: String,
    pub language_probability: f64,
    /** How sure each decoding round was, for the log. */
    pub notes: Vec<String>,
}

/** Holds the result of one decoding round. */
struct Part {
    segments: Vec<Segment>,
    language: String,
    language_probability: f64,
    note: String,
}

impl Transcriber {
    pub fn load(size: &str) -> Result<Self, String> {
        Self::open(size).map_err(|e| e.to_string())
    }

    fn open(size: &str) -> Result<Self, Box<dyn std::error::Error>> {
        let dir = model_dir(size);
        let config: Config = serde_json::from_slice(&fs::read(dir.join(FILES[0]))?)?;
        let tokenizer: Value = serde_json::from_slice(&fs::read(dir.join(FILES[1]))?)?;
        let special: HashMap<String, u32> = tokenizer["added_tokens"]
            .as_array()
            .into_iter()
            .flatten()
            .filter_map(|t| Some((t["content"].as_str()?.into(), t["id"].as_u64()? as u32)))
            .collect();
        let need = |t: &str| special.get(t).copied().ok_or(format!("missing token {t}"));
        let transcribe = need(w::TRANSCRIBE_TOKEN)?;
        let mut languages: Vec<(u32, String)> = special
            .iter()
            .filter_map(|(k, id)| {
                let code = k.strip_prefix("<|")?.strip_suffix("|>")?;
                let is_code = (2..=3).contains(&code.len())
                    && code.bytes().all(|b| b.is_ascii_lowercase());
                is_code.then(|| (*id, code.to_string()))
            })
            .collect();
        languages.sort();
        let vb = unsafe {
            VarBuilder::from_mmaped_safetensors(&[dir.join(FILES[2])], DType::F32, &Device::Cpu)?
        };
        Ok(Self {
            size: size.into(),
            model: Whisper::load(&vb, config.clone())?,
            filters: mel_filters(config.num_mel_bins),
            vocab: byte_vocab(&tokenizer["model"]["vocab"], config.vocab_size),
            languages,
            sot: need(w::SOT_TOKEN)?,
            eot: need(w::EOT_TOKEN)?,
            transcribe,
            no_speech: w::NO_SPEECH_TOKENS.iter().find_map(|t| special.get(*t).copied()),
            timestamps: need(w::NO_TIMESTAMPS_TOKEN)? + 1,
            config,
        })
    }

    /** Transcribes mono 16 kHz audio of up to 30 seconds. */
    pub fn transcribe(
        &mut self,
        pcm: &[f32],
        cancelled: &dyn Fn() -> bool,
    ) -> Result<Transcript, String> {
        self.run(pcm, cancelled).map_err(|e| e.to_string())
    }

    /**
     * Decodes the clip, then decodes again from the end of the last sentence, because the model
     * often stops at a break in the singing.
     */
    fn run(&mut self, pcm: &[f32], cancelled: &dyn Fn() -> bool) -> candle_core::Result<Transcript> {
        let second = w::SAMPLE_RATE as f64;
        let length = pcm.len() as f64 / second;
        let mut out = Transcript::default();
        let mut from = 0.0;
        for round in 0..MAX_ROUNDS {
            let rest = &pcm[((from * second) as usize).min(pcm.len())..];
            let words: usize = out.segments.iter().map(|s| s.words.len()).sum();
            if cancelled() || words >= ENOUGH_WORDS || (round > 0 && length - from < MIN_REST) {
                break;
            }
            let part = self.window(rest, cancelled)?;
            out.notes.push(part.note);
            if round == 0 || out.segments.is_empty() {
                (out.language, out.language_probability) = (part.language, part.language_probability);
            }
            let end = part.segments.last().map(|s| s.end);
            for mut s in part.segments {
                s.start += from;
                s.end += from;
                out.segments.push(s);
            }
            // the words may begin later in a clip where nothing was heard
            from += end.unwrap_or(2.5).max(1.0);
        }
        Ok(out)
    }

    fn window(&mut self, pcm: &[f32], cancelled: &dyn Fn() -> bool) -> candle_core::Result<Part> {
        let device = Device::Cpu;
        let mels = self.config.num_mel_bins;
        let mel = pcm_to_mel(&self.config, pcm, &self.filters);
        let frames = mel.len() / mels;
        // the encoder halves the frames, so their number must be even
        let used = (pcm.len() / w::HOP_LENGTH + MARGIN_FRAMES).next_multiple_of(2).min(w::N_FRAMES);
        let mel = Tensor::from_vec(mel, (1, mels, frames), &device)?.narrow(2, 0, used)?;
        let audio = self.model.encoder.forward(&mel, true)?;
        self.model.decoder.reset_kv_cache();

        let first = self.log_probs(&[self.sot], &audio, true)?;
        let no_speech = self.no_speech.map_or(0.0, |t| first[t as usize].exp() as f64);
        let total: f64 = self.languages.iter().map(|(t, _)| first[*t as usize].exp() as f64).sum();
        let (lang_token, language) = self
            .languages
            .iter()
            .max_by(|a, b| first[a.0 as usize].total_cmp(&first[b.0 as usize]))
            .cloned()
            .unwrap_or((self.sot + 1, "en".into()));
        let language_probability = first[lang_token as usize].exp() as f64 / total.max(1e-9);
        let note = format!("{language} {language_probability:.2}, no speech {no_speech:.2}");
        let mut out = Part { segments: vec![], language, language_probability, note };
        if language_probability < MIN_LANGUAGE_PROBABILITY {
            return Ok(out);
        }

        let mut tokens = vec![self.sot, lang_token, self.transcribe];
        let prompt = tokens.len();
        let mut chosen: Vec<(u32, f64)> = Vec::new();
        while chosen.len() < MAX_TOKENS && !cancelled() {
            let logp = self.log_probs(&tokens, &audio, false)?;
            let (token, lp) = self.pick(&logp, &tokens[prompt..]);
            chosen.push((token, lp as f64));
            if token == self.eot || loops(&tokens[prompt..]) {
                break;
            }
            tokens.push(token);
        }
        let average = chosen.iter().map(|c| c.1).sum::<f64>() / chosen.len().max(1) as f64;
        out.note += &format!(", average {average:.2}");
        // music alone also counts as "no speech", which alone is not a reason to give up
        if average >= if no_speech > 0.85 { -0.8 } else { -1.65 } {
            let length = pcm.len() as f64 / w::SAMPLE_RATE as f64;
            out.segments = self.segments(&chosen, length);
        }
        Ok(out)
    }

    /** Returns the log probabilities of the next token. */
    fn log_probs(&mut self, tokens: &[u32], audio: &Tensor, flush: bool) -> candle_core::Result<Vec<f32>> {
        let input = Tensor::new(tokens, &Device::Cpu)?.unsqueeze(0)?;
        let hidden = self.model.decoder.forward(&input, audio, flush)?;
        let last = hidden.i((.., tokens.len() - 1..))?;
        let logits = self.model.decoder.final_linear(&last)?.i((0, 0))?;
        log_softmax(&logits, D::Minus1)?.to_vec1()
    }

    /**
     * Picks the best token that Whisper's timestamp rules allow. Times come in pairs around text,
     * never go backwards, and win when their total probability beats every word.
     */
    fn pick(&self, logp: &[f32], so_far: &[u32]) -> (u32, f32) {
        let ts = self.timestamps;
        let is_time = |t: Option<&u32>| t.is_some_and(|t| *t >= ts);
        let last = is_time(so_far.last());
        let before = so_far.len() < 2 || is_time(so_far.get(so_far.len() - 2));
        let latest = so_far.iter().rev().find(|t| **t >= ts).copied();
        let allowed = |t: u32| -> bool {
            if t < ts {
                let text = t < self.eot;
                if so_far.is_empty() || (!text && t != self.eot) {
                    return false;
                }
                if last && !before && text {
                    return false; // an end time must be followed by a start time or the end
                }
                if text && self.config.suppress_tokens.contains(&t) {
                    return false;
                }
                return true;
            }
            if so_far.is_empty() {
                return t <= ts + 50; // speech starts within the first second
            }
            if last && before {
                return false;
            }
            // segments must not be empty, but one may start where the last ended
            latest.is_none_or(|l| if last { t >= l } else { t > l })
        };
        let best = |range: std::ops::Range<u32>| {
            range
                .filter(|t| allowed(*t))
                .map(|t| (t, logp[t as usize]))
                .max_by(|a, b| a.1.total_cmp(&b.1))
        };
        let end = logp.len() as u32;
        let (word, time) = (best(0..ts), best(ts..end));
        let time_total: f64 =
            (ts..end).filter(|t| allowed(*t)).map(|t| logp[t as usize].exp() as f64).sum();
        match (word, time) {
            (Some(a), Some(b)) => if time_total > a.1.exp() as f64 { b } else { a },
            (Some(a), None) => a,
            (None, Some(b)) => b,
            (None, None) => (self.eot, 0.0),
        }
    }

    fn segments(&self, chosen: &[(u32, f64)], length: f64) -> Vec<Segment> {
        let mut out = Vec::new();
        let (mut start, mut current) = (0.0, Vec::<(u32, f64)>::new());
        let mut close = |start: f64, end: f64, tokens: &mut Vec<(u32, f64)>| {
            let words = self.words(tokens);
            tokens.clear();
            let text = words.iter().map(|w| w.text.as_str()).collect::<Vec<_>>().join(" ");
            if !text.is_empty() && !is_hallucination(&text) && start < length {
                out.push(Segment { start, end: end.min(length), text, words });
            }
        };
        for (token, lp) in chosen {
            if *token >= self.timestamps {
                let time = (*token - self.timestamps) as f64 * 0.02;
                if !current.is_empty() {
                    close(start, time, &mut current);
                }
                start = time;
            } else if *token < self.eot {
                current.push((*token, *lp));
            }
        }
        close(start, length, &mut current);
        out
    }

    /** Joins tokens into words. A word's probability is the mean of its tokens'. */
    fn words(&self, tokens: &[(u32, f64)]) -> Vec<Word> {
        let mut groups: Vec<(Vec<u8>, Vec<f64>)> = Vec::new();
        for (t, lp) in tokens {
            let bytes = self.vocab.get(*t as usize).map_or(&[][..], |b| b);
            if groups.is_empty() || bytes.first() == Some(&b' ') {
                groups.push(Default::default());
            }
            let group = groups.last_mut().unwrap();
            group.0.extend(bytes);
            group.1.push(lp.exp());
        }
        groups
            .into_iter()
            .map(|(bytes, p)| Word {
                text: String::from_utf8_lossy(&bytes).trim().to_string(),
                probability: p.iter().sum::<f64>() / p.len() as f64,
            })
            .filter(|w| !w.text.is_empty())
            .collect()
    }
}

/** Returns whether Whisper is stuck repeating one phrase. */
fn loops(tokens: &[u32]) -> bool {
    (1..=12).any(|n| {
        let need = if n < 4 { 8 } else { 4 };
        tokens.len() >= n * need && {
            let tail = &tokens[tokens.len() - n * need..];
            tail.chunks(n).all(|c| c == &tail[..n])
        }
    })
}

/** Turns the printable characters that the tokenizer writes for raw bytes back into bytes. */
fn byte_vocab(vocab: &Value, size: usize) -> Vec<Vec<u8>> {
    let mut to_byte = HashMap::new();
    let mut extra = 0;
    for b in 0..=255u8 {
        let printable = matches!(b, 33..=126 | 161..=172 | 174..=255);
        let c = if printable {
            b as char
        } else {
            extra += 1;
            char::from_u32(255 + extra).unwrap()
        };
        to_byte.insert(c, b);
    }
    let mut out = vec![Vec::new(); size];
    for (text, id) in vocab.as_object().into_iter().flatten() {
        if let Some(slot) = id.as_u64().and_then(|i| out.get_mut(i as usize)) {
            *slot = text.chars().filter_map(|c| to_byte.get(&c).copied()).collect();
        }
    }
    out
}

/** Builds triangular mel filters on the Slaney scale, one row of N_FFT / 2 + 1 weights per band. */
fn mel_filters(bands: usize) -> Vec<f32> {
    let step = 200.0 / 3.0;
    let log_step = 6.4f64.ln() / 27.0;
    let to_hz = |m: f64| {
        if m < 15.0 { m * step } else { 1000.0 * ((m - 15.0) * log_step).exp() }
    };
    let top = 15.0 + (w::SAMPLE_RATE as f64 / 2.0 / 1000.0).ln() / log_step;
    let edges: Vec<f64> =
        (0..bands + 2).map(|i| to_hz(top * i as f64 / (bands + 1) as f64)).collect();
    let bins = w::N_FFT / 2 + 1;
    let mut out = Vec::with_capacity(bands * bins);
    for e in edges.windows(3) {
        for b in 0..bins {
            let hz = (b * w::SAMPLE_RATE) as f64 / w::N_FFT as f64;
            let rise = (hz - e[0]) / (e[1] - e[0]);
            let fall = (e[2] - hz) / (e[2] - e[1]);
            out.push((rise.min(fall).max(0.0) * 2.0 / (e[2] - e[0])) as f32);
        }
    }
    out
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    #[test]
    fn mel_filters_match_the_reference_values() {
        // the expected weights come from librosa.filters.mel(sr=16000, n_fft=400, n_mels=80)
        let f = mel_filters(80);
        assert_eq!(f.len(), 80 * 201);
        assert!((f[1] - 0.024862).abs() < 1e-4, "{}", f[1]);
        assert!((f[201 + 1] - 0.001991).abs() < 1e-4, "{}", f[202]);
    }

    #[test]
    fn vocabulary_bytes() {
        let v = byte_vocab(&json!({"Ġhello": 1, "Ã©": 0}), 2);
        assert_eq!(v[1], b" hello");
        assert_eq!(v[0], "é".as_bytes());
    }

    #[test]
    fn repetition_is_noticed() {
        assert!(loops(&[7; 8]));
        assert!(!loops(&[1, 2, 3, 4, 5, 6, 7, 8]));
        assert!(loops(&[1, 2, 3, 4, 1, 2, 3, 4, 1, 2, 3, 4, 1, 2, 3, 4]));
    }
}
