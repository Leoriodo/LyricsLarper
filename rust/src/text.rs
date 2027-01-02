/*!
 * Normalizes text and ports the similarity ratio of Python's difflib, which the original app's
 * match thresholds were tuned against.
 */

use std::collections::HashMap;
use unicode_normalization::{char::is_combining_mark, UnicodeNormalization};

fn fold(text: &str) -> impl Iterator<Item = char> + '_ {
    text.nfkd().filter(|c| !is_combining_mark(*c)).flat_map(char::to_lowercase)
}

fn collapse(chars: impl Iterator<Item = char>) -> String {
    let s: String =
        chars.map(|c| if c.is_ascii_lowercase() || c.is_ascii_digit() { c } else { ' ' }).collect();
    s.split_whitespace().collect::<Vec<_>>().join(" ")
}

/**
 * Returns lowercase text without accents or punctuation. Apostrophes vanish ("don't" -> "dont").
 */
pub fn normalize_lyrics(text: &str) -> String {
    collapse(fold(text).filter(|c| *c != '\''))
}

/** Normalizes like `normalize_lyrics`, but splits words at apostrophes, as media titles expect. */
pub fn normalize_media(text: &str) -> String {
    collapse(fold(text))
}

/**
 * Returns `difflib.SequenceMatcher(None, a, b).ratio()`, including its "popular character" rule.
 */
pub fn similarity(a: &str, b: &str) -> f64 {
    let a: Vec<char> = a.chars().collect();
    let b: Vec<char> = b.chars().collect();
    let total = a.len() + b.len();
    if total == 0 {
        return 1.0;
    }
    let mut index: HashMap<char, Vec<usize>> = HashMap::new();
    for (j, c) in b.iter().enumerate() {
        index.entry(*c).or_default().push(j);
    }
    if b.len() >= 200 {
        let limit = b.len() / 100 + 1;
        index.retain(|_, v| v.len() <= limit);
    }

    let mut matched = 0;
    let mut queue = vec![(0, a.len(), 0, b.len())];
    while let Some((alo, ahi, blo, bhi)) = queue.pop() {
        let (i, j, k) = longest_match(&a, &b, &index, alo, ahi, blo, bhi);
        if k > 0 {
            matched += k;
            queue.push((alo, i, blo, j));
            queue.push((i + k, ahi, j + k, bhi));
        }
    }
    2.0 * matched as f64 / total as f64
}

fn longest_match(
    a: &[char],
    b: &[char],
    index: &HashMap<char, Vec<usize>>,
    alo: usize,
    ahi: usize,
    blo: usize,
    bhi: usize,
) -> (usize, usize, usize) {
    let (mut bi, mut bj, mut size) = (alo, blo, 0);
    let mut prev: HashMap<usize, usize> = HashMap::new();
    #[allow(clippy::needless_range_loop)] // `i` is a position in both texts
    for i in alo..ahi {
        let mut cur = HashMap::new();
        for &j in index.get(&a[i]).map(Vec::as_slice).unwrap_or(&[]) {
            if j < blo {
                continue;
            }
            if j >= bhi {
                break;
            }
            let k = if j == 0 { 0 } else { prev.get(&(j - 1)).copied().unwrap_or(0) } + 1;
            cur.insert(j, k);
            if k > size {
                (bi, bj, size) = (i + 1 - k, j + 1 - k, k);
            }
        }
        prev = cur;
    }
    while bi > alo && bj > blo && a[bi - 1] == b[bj - 1] {
        bi -= 1;
        bj -= 1;
        size += 1;
    }
    while bi + size < ahi && bj + size < bhi && a[bi + size] == b[bj + size] {
        size += 1;
    }
    (bi, bj, size)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn normalization() {
        assert_eq!(
            normalize_lyrics("¡Si te he fallado, te pido perdón!"),
            "si te he fallado te pido perdon"
        );
        assert_eq!(normalize_lyrics("Don't stop..."), "dont stop");
        assert_eq!(normalize_media("Don't Stop"), "don t stop");
    }

    #[test]
    fn similarity_matches_difflib() {
        // the example is from the Python documentation
        assert!((similarity("abcd", "bcde") - 0.75).abs() < 1e-9);
        assert_eq!(similarity("", ""), 1.0);
        assert_eq!(similarity("abc", "xyz"), 0.0);
    }
}
