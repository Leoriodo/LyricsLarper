/*! Mixes, normalizes and resamples audio, and removes mono voices. */

/** The RMS below which audio counts as silence, about -76 dBFS. */
pub const SILENCE_RMS: f32 = 0.00015;
const MAX_GAIN_DB: f64 = 54.0;
const TARGET_PEAK: f64 = 0.90;

pub fn rms(samples: &[f32]) -> f32 {
    if samples.is_empty() {
        return 0.0;
    }
    (samples.iter().map(|s| (*s as f64).powi(2)).sum::<f64>() / samples.len() as f64).sqrt() as f32
}

/** Maps RMS to a 0..1 meter from -64 dBFS to -6 dBFS. */
pub fn meter_level(rms: f32) -> f32 {
    if rms <= 1e-4 {
        return 0.0;
    }
    ((20.0 * rms.log10() + 64.0) / 58.0).clamp(0.0, 1.0)
}

/**
 * Blends surround audio into stereo and leaves mono and stereo unchanged. Returns interleaved
 * samples and the channel count.
 */
pub fn downmix(samples: &[f32], channels: usize) -> (Vec<f32>, usize) {
    let ch = channels.max(1);
    if samples.is_empty() || ch <= 2 {
        return (samples.to_vec(), ch);
    }
    const S: f32 = 0.707;
    let mut out = Vec::with_capacity(samples.len() / ch * 2);
    for f in samples.chunks_exact(ch) {
        let (l, r) = if ch >= 8 {
            (
                (f[0] + S * (f[2] + f[4] + f[6])) / 2.2,
                (f[1] + S * (f[2] + f[5] + f[7])) / 2.2,
            )
        } else if ch >= 6 {
            ((f[0] + S * (f[2] + f[4])) / 1.85, (f[1] + S * (f[2] + f[5])) / 1.85)
        } else {
            let mean = |start: usize| {
                let n = f.iter().skip(start).step_by(2).count() as f32;
                f.iter().skip(start).step_by(2).sum::<f32>() / n
            };
            (mean(0), mean(1))
        };
        out.push(l);
        out.push(r);
    }
    (out, 2)
}

pub struct Normalized {
    pub pcm: Vec<i16>,
    pub rms: f32,
    pub peak: f32,
    pub gain_db: f64,
}

/**
 * Removes the DC offset and boosts quiet audio before 16-bit conversion. The gain follows the
 * 99.5th percentile, so one loud ping cannot hold back a quiet song.
 */
pub fn normalize(samples: &[f32], channels: usize) -> Normalized {
    let ch = channels.max(1);
    let usable = samples.len() - samples.len() % ch;
    let mut x: Vec<f32> = samples[..usable]
        .iter()
        .map(|s| if s.is_nan() { 0.0 } else if s.is_infinite() { s.signum() } else { *s })
        .collect();
    if x.is_empty() {
        return Normalized { pcm: vec![], rms: 0.0, peak: 0.0, gain_db: 0.0 };
    }
    for c in 0..ch {
        let n = (x.len() / ch) as f64;
        let mean = (x.iter().skip(c).step_by(ch).map(|s| *s as f64).sum::<f64>() / n) as f32;
        x.iter_mut().skip(c).step_by(ch).for_each(|s| *s -= mean);
    }
    let raw_rms = rms(&x);
    let mut mags: Vec<f32> = x.iter().map(|s| s.abs()).collect();
    mags.sort_unstable_by(f32::total_cmp);
    let peak = mags[mags.len() - 1];
    if peak <= 1e-6 || raw_rms <= 1e-6 {
        return Normalized { pcm: vec![0; x.len()], rms: raw_rms, peak, gain_db: 0.0 };
    }
    let pos = 0.995 * (mags.len() - 1) as f64;
    let (lo, frac) = (pos as usize, pos.fract() as f32);
    let hi = (lo + 1).min(mags.len() - 1);
    let p995 = mags[lo] + (mags[hi] - mags[lo]) * frac;
    let reference = if p995 > 1e-6 { p995 } else { peak } as f64;
    let gain = (TARGET_PEAK / reference).max(1.0).min(10f64.powf(MAX_GAIN_DB / 20.0));

    const KNEE: f32 = 0.90;
    let pcm = x
        .iter()
        .map(|s| {
            let mut v = s * gain as f32;
            if v.abs() > KNEE {
                v = v.signum() * (KNEE + (1.0 - KNEE) * ((v.abs() - KNEE) / (1.0 - KNEE)).tanh());
            }
            (v.clamp(-1.0, 1.0) * 32767.0) as i16
        })
        .collect();
    Normalized { pcm, rms: raw_rms, peak, gain_db: 20.0 * gain.log10() }
}

/**
 * Returns left minus right, normalized. This cancels voice chat, which is mono, and keeps stereo
 * music. Returns None without stereo width, or when `need_voice` is set and no voice dominates.
 */
pub fn side_channel(stereo: &[f32], need_voice: bool) -> Option<Vec<i16>> {
    let clean = |s: f32| if s.is_finite() { s } else { 0.0 };
    let (mid, side): (Vec<f32>, Vec<f32>) = stereo
        .as_chunks::<2>().0.iter()
        .map(|f| (clean(f[0]), clean(f[1])))
        .map(|(l, r)| ((l + r) * 0.5, (l - r) * 0.5))
        .unzip();
    let side_rms = rms(&side);
    if side_rms < SILENCE_RMS || (need_voice && rms(&mid) / side_rms < 1.8) {
        return None;
    }
    Some(normalize(&side, 1).pcm)
}

/** Averages the channels of interleaved audio. */
pub fn to_mono(samples: &[f32], channels: usize) -> Vec<f32> {
    let ch = channels.max(1);
    samples.chunks_exact(ch).map(|f| f.iter().sum::<f32>() / ch as f32).collect()
}

/** Resamples mono audio with a windowed-sinc filter, so high notes do not fold back as noise. */
pub fn resample(samples: &[f32], from: u32, to: u32) -> Vec<f32> {
    if from == to || samples.is_empty() {
        return samples.to_vec();
    }
    const ZEROS: f64 = 16.0;
    let step = from as f64 / to as f64;
    let cutoff = (1.0 / step).min(1.0) * 0.95;
    let half = ZEROS / cutoff;
    let kernel = |x: f64| {
        let p = std::f64::consts::PI * x * cutoff;
        let sinc = if p.abs() < 1e-9 { 1.0 } else { p.sin() / p };
        let hann = 0.5 + 0.5 * (std::f64::consts::PI * x / half).cos();
        (sinc * hann * cutoff) as f32
    };
    // output positions repeat with a short period, which allows precomputed filter taps
    let gcd = {
        let (mut a, mut b) = (from, to);
        while b != 0 {
            (a, b) = (b, a % b);
        }
        a
    };
    let phases = (to / gcd) as usize;
    let reach = half.ceil() as isize;
    let taps: Vec<Vec<f32>> = (0..phases)
        .map(|p| {
            let frac = (p as f64 * step).fract();
            (-reach..=reach).map(|k| {
                let x = k as f64 - frac;
                if x.abs() < half { kernel(x) } else { 0.0 }
            })
            .collect()
        })
        .collect();
    let count = (samples.len() as u64 * to as u64 / from as u64) as usize;
    (0..count)
        .map(|i| {
            let centre = (i as u64 * from as u64 / to as u64) as isize;
            let taps = &taps[i % phases];
            let start = centre - reach;
            let skip = (-start).max(0) as usize;
            let begin = (start + skip as isize) as usize;
            taps[skip.min(taps.len())..]
                .iter()
                .zip(samples.get(begin..).unwrap_or(&[]))
                .map(|(t, s)| t * s)
                .sum()
        })
        .collect()
}

/** Removes rumble below `cutoff` Hz. */
pub fn high_pass(samples: &mut [f32], rate: u32, cutoff: f32) {
    let rc = 1.0 / (std::f32::consts::TAU * cutoff);
    let alpha = rc / (rc + 1.0 / rate as f32);
    let (mut last_in, mut last_out) = (0.0, 0.0);
    for s in samples {
        last_out = alpha * (last_out + *s - last_in);
        last_in = *s;
        *s = last_out;
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::f32::consts::TAU;

    fn sine(freq: f32, amp: f32, n: usize) -> Vec<f32> {
        (0..n).map(|i| amp * (TAU * freq * i as f32 / 48000.0).sin()).collect()
    }
    fn power(pcm: &[i16], freq: f32) -> f64 {
        let (mut re, mut im) = (0.0, 0.0);
        for (i, s) in pcm.iter().enumerate() {
            let p = (TAU * freq) as f64 * i as f64 / 48000.0;
            re += *s as f64 * p.cos();
            im += *s as f64 * p.sin();
        }
        re.hypot(im)
    }

    #[test]
    fn surround_downmix() {
        assert_eq!(downmix(&[0.1, 0.2], 2), (vec![0.1, 0.2], 2));
        for ch in [4, 6, 8] {
            let (out, n) = downmix(&vec![0.9; ch * 100], ch);
            assert_eq!((n, out.len()), (2, 200));
            assert!(out.iter().all(|s| *s > 0.7 && *s < 1.3));
        }
    }

    #[test]
    fn resampling_keeps_low_tones_and_drops_high_ones() {
        for (hz, keep) in [(1000.0, true), (12000.0, false)] {
            for rate in [48000, 44100] {
                let tone: Vec<f32> =
                    (0..rate).map(|i| (TAU * hz * i as f32 / rate as f32).sin()).collect();
                let out = resample(&tone, rate as u32, 16000);
                assert_eq!(out.len(), 16000);
                let level = rms(&out[200..15800]);
                assert!(if keep { (level - std::f32::consts::FRAC_1_SQRT_2).abs() < 0.01 } else { level < 0.01 }, "{hz} {level}");
            }
        }
    }

    #[test]
    fn quiet_music_survives_a_loud_ping() {
        let mut x = sine(440.0, 0.003, 48000);
        x[..40].fill(0.95);
        let n = normalize(&x, 1);
        assert!(n.rms > SILENCE_RMS && n.gain_db > 40.0);
        assert!(n.pcm[100..].iter().map(|s| s.unsigned_abs()).max().unwrap() > 24000);
    }

    #[test]
    fn side_channel_cancels_a_much_louder_voice() {
        let voice = sine(280.0, 0.5, 12000);
        let music = sine(880.0, 0.004, 12000);
        let mix: Vec<f32> =
            voice.iter().zip(&music).flat_map(|(v, m)| [v + m, v - m]).collect();
        let pcm = side_channel(&mix, true).unwrap();
        assert!(power(&pcm, 880.0) > 50.0 * power(&pcm, 280.0));
        let mono: Vec<f32> = voice.iter().flat_map(|v| [*v, *v]).collect();
        assert!(side_channel(&mono, false).is_none());
    }
}
