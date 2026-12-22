/*!
 * Packs spectral peaks into the binary signature that Shazam accepts. Written from the published
 * description of the format.
 */

use base64::{engine::general_purpose::STANDARD, Engine};
use rustfft::{num_complex::Complex, FftPlanner};

pub const RATE: u32 = 16_000;
const SIZE: usize = 2048;
const STEP: usize = 128;
const BINS: usize = SIZE / 2 + 1;
const RING: usize = 256;
const MIN_POWER: f32 = 1.0 / 64.0;
/** The passes between a spectrum arriving and its peaks being decided. */
const LAG: usize = 46;

struct Peak {
    pass: u32,
    magnitude: u16,
    bin: u16,
}

pub struct Signature {
    pub uri: String,
    pub sample_ms: u64,
}

/** Fingerprints mono 16 kHz audio. The match offset refers to the first sample. */
pub fn signature(pcm: &[i16]) -> Signature {
    let bands = find_peaks(pcm);
    let bytes = encode(&bands, pcm.len());
    Signature {
        uri: format!("data:audio/vnd.shazam.sig;base64,{}", STANDARD.encode(bytes)),
        sample_ms: pcm.len() as u64 * 1000 / RATE as u64,
    }
}

/** Finds the peaks in each of the format's four frequency bands. */
fn find_peaks(pcm: &[i16]) -> [Vec<Peak>; 4] {
    let mut bands: [Vec<Peak>; 4] = Default::default();
    let fft = FftPlanner::<f32>::new().plan_fft_forward(SIZE);
    // leaves out the two zero ends of a Hann window of SIZE + 2 points
    let window: Vec<f32> = (1..=SIZE)
        .map(|i| 0.5 - 0.5 * (std::f32::consts::TAU * i as f32 / (SIZE + 1) as f32).cos())
        .collect();
    let mut padded = vec![0i16; SIZE - STEP];
    padded.extend_from_slice(pcm);

    let mut raw = vec![[0f32; BINS]; RING];
    let mut spread = vec![[0f32; BINS]; RING];
    let mut buf = vec![Complex::default(); SIZE];
    for pass in 0..pcm.len() / STEP {
        let chunk = &padded[pass * STEP..pass * STEP + SIZE];
        for ((b, s), w) in buf.iter_mut().zip(chunk).zip(&window) {
            *b = Complex::new(*s as f32 * w, 0.0);
        }
        fft.process(&mut buf);
        let slot = pass % RING;
        for (out, c) in raw[slot].iter_mut().zip(&buf) {
            *out = (c.norm_sqr() / (1 << 17) as f32).max(1e-10);
        }

        // widens each peak over nearby bins, then over the 1st, 3rd and 6th earlier passes
        let mut wide = raw[slot];
        for b in 0..BINS - 2 {
            wide[b] = wide[b].max(wide[b + 1]).max(wide[b + 2]);
        }
        for b in 0..BINS {
            let mut top = wide[b];
            for back in [1, 3, 6] {
                let cell = &mut spread[(slot + RING - back) % RING][b];
                top = top.max(*cell);
                *cell = top;
            }
        }
        spread[slot] = wide;
        if pass + 1 >= LAG {
            pick_peaks(&raw, &spread, pass + 1, &mut bands);
        }
    }
    bands
}

fn pick_peaks(raw: &[[f32; BINS]], spread: &[[f32; BINS]], done: usize, bands: &mut [Vec<Peak>; 4]) {
    let back = |n: usize| (done + 2 * RING - n) % RING;
    let now = &raw[back(LAG)];
    let near = &spread[back(49)];
    for bin in 10..=1014usize {
        let power = now[bin];
        if power < MIN_POWER || power < near[bin - 1] {
            continue;
        }
        let beats_neighbours = [-10isize, -7, -4, -3, 1, 2, 5, 8]
            .iter()
            .all(|o| near.get((bin as isize + o) as usize).is_none_or(|v| power > *v));
        let mut other_passes =
            [53, 45].into_iter().chain((56..=91).step_by(7)).chain((7..=42).step_by(7));
        if !beats_neighbours || !other_passes.all(|n| power > spread[back(n)][bin - 1]) {
            continue;
        }
        let level = |p: f32| p.max(MIN_POWER).ln() * 1477.3 + 6144.0;
        let (mag, before, after) = (level(power), level(now[bin - 1]), level(now[bin + 1]));
        let curve = mag * 2.0 - before - after;
        if curve <= 0.0 {
            continue;
        }
        let exact = (bin as f32 * 64.0 + (after - before) * 32.0 / curve) as u16;
        let hz = exact as f32 * RATE as f32 / 2.0 / 1024.0 / 64.0;
        let band = match hz as u32 {
            250..=519 => 0,
            520..=1449 => 1,
            1450..=3499 => 2,
            3500..=5500 => 3,
            _ => continue,
        };
        bands[band].push(Peak {
            pass: (done - LAG) as u32,
            magnitude: mag as u16,
            bin: exact,
        });
    }
}

fn encode(bands: &[Vec<Peak>; 4], samples: usize) -> Vec<u8> {
    let mut body = Vec::new();
    for (i, peaks) in bands.iter().enumerate().filter(|(_, p)| !p.is_empty()) {
        let mut data = Vec::new();
        let mut last = 0;
        for p in peaks {
            if p.pass - last >= 255 {
                data.push(0xff);
                data.extend(p.pass.to_le_bytes());
                last = p.pass;
            }
            data.push((p.pass - last) as u8);
            data.extend(p.magnitude.to_le_bytes());
            data.extend(p.bin.to_le_bytes());
            last = p.pass;
        }
        body.extend((0x6003_0040 + i as u32).to_le_bytes());
        body.extend((data.len() as u32).to_le_bytes());
        data.resize(data.len().next_multiple_of(4), 0);
        body.extend(data);
    }
    let size = body.len() as u32 + 8;
    let mut rest = Vec::new();
    for word in [
        size,
        0x94119c00,
        0,
        0,
        0,
        3 << 27, // stands for 16 kHz
        0,
        0,
        samples as u32 + (RATE as f32 * 0.24) as u32,
        (15 << 19) + 0x40000,
        0x4000_0000,
        size,
    ] {
        rest.extend(word.to_le_bytes());
    }
    rest.extend(body);
    let mut out = 0xcafe2580u32.to_le_bytes().to_vec();
    out.extend(crc32fast::hash(&rest).to_le_bytes());
    out.extend(rest);
    out
}

#[cfg(test)]
mod tests {
    use super::*;

    /** Returns two alternating tones, which give steady peaks at known frequencies. */
    fn tones() -> Vec<i16> {
        (0..RATE as usize * 6)
            .map(|i| {
                let t = i as f32 / RATE as f32;
                let hz = if ((t * 4.0) as u32).is_multiple_of(2) { 440.0 } else { 1000.0 };
                ((std::f32::consts::TAU * hz * t).sin() * 9000.0) as i16
            })
            .collect()
    }

    #[test]
    fn finds_the_tones_in_their_bands() {
        let bands = find_peaks(&tones());
        assert!(!bands[0].is_empty() && !bands[1].is_empty());
        let hz = |p: &Peak| p.bin as f32 * RATE as f32 / 2.0 / 1024.0 / 64.0;
        let strongest = |b: &Vec<Peak>| hz(b.iter().max_by_key(|p| p.magnitude).unwrap());
        assert!((strongest(&bands[0]) - 440.0).abs() < 10.0);
        assert!((strongest(&bands[1]) - 1000.0).abs() < 10.0);
        assert!(bands.iter().all(|b| b.windows(2).all(|w| w[0].pass <= w[1].pass)));
    }

    #[test]
    fn header_is_consistent() {
        let bytes = encode(&find_peaks(&tones()), 96_000);
        let word = |i: usize| u32::from_le_bytes(bytes[i..i + 4].try_into().unwrap());
        assert_eq!(word(0), 0xcafe2580);
        assert_eq!(word(4), crc32fast::hash(&bytes[8..]));
        assert_eq!(word(8) as usize, bytes.len() - 48);
        assert_eq!(word(52), word(8));
        assert_eq!(bytes.len() % 4, 0);
    }
}
