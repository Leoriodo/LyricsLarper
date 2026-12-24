/*! Defines the theme presets and the appearance settings. */

use serde::{Deserialize, Serialize};

pub type Rgb = (u8, u8, u8);

pub struct ThemePreset {
    pub key: &'static str,
    pub name: &'static str,
    pub base: Rgb,
    pub primary: Rgb,
    pub secondary: Rgb,
    pub accent: &'static str,
}

const fn preset(
    key: &'static str,
    name: &'static str,
    base: Rgb,
    primary: Rgb,
    secondary: Rgb,
    accent: &'static str,
) -> ThemePreset {
    ThemePreset { key, name, base, primary, secondary, accent }
}

pub const PRESETS: [ThemePreset; 6] = [
    preset("midnight", "Midnight Glass", (11, 15, 28), (24, 58, 96), (36, 26, 72), "#38BDF8"),
    preset("obsidian", "Obsidian AMOLED", (8, 8, 12), (34, 24, 56), (16, 14, 26), "#A78BFA"),
    preset("aurora", "Aurora Emerald", (8, 20, 22), (14, 76, 68), (18, 42, 62), "#34D399"),
    preset("sunset", "Sunset Ember", (22, 12, 18), (104, 38, 48), (66, 24, 56), "#FB923C"),
    preset("frost", "Nordic Frost", (15, 22, 34), (40, 66, 98), (28, 42, 70), "#60A5FA"),
    preset("rose", "Velvet Rose", (22, 12, 20), (96, 28, 66), (48, 20, 44), "#F472B6"),
];

pub const ACCENT_SWATCHES: [&str; 8] = [
    "#38BDF8", "#A78BFA", "#34D399", "#FB923C", "#F472B6", "#FACC15", "#60A5FA", "#F87171",
];

pub fn parse_hex(value: &str) -> Option<Rgb> {
    let hex = value.trim().strip_prefix('#')?;
    if hex.len() != 6 || !hex.bytes().all(|b| b.is_ascii_hexdigit()) {
        return None;
    }
    let n = u32::from_str_radix(hex, 16).ok()?;
    Some(((n >> 16) as u8, (n >> 8) as u8, n as u8))
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(default)]
pub struct ThemeConfig {
    pub preset: String,
    pub accent_color: String,
    pub background_opacity: i64,
    pub dynamic_cover_tint: bool,
    pub lyric_font_size: i64,
}

impl Default for ThemeConfig {
    fn default() -> Self {
        Self {
            preset: "midnight".into(),
            accent_color: "#38BDF8".into(),
            background_opacity: 90,
            dynamic_cover_tint: true,
            lyric_font_size: 19,
        }
    }
}

impl ThemeConfig {
    pub fn preset(&self) -> &'static ThemePreset {
        PRESETS.iter().find(|p| p.key == self.preset).unwrap_or(&PRESETS[0])
    }

    pub fn accent(&self) -> Rgb {
        parse_hex(&self.accent_color)
            .or_else(|| parse_hex(self.preset().accent))
            .unwrap_or((56, 189, 248))
    }

    pub fn normalized(mut self) -> Self {
        let p = self.preset();
        self.preset = p.key.into();
        self.accent_color = match parse_hex(&self.accent_color) {
            Some(_) => self.accent_color.trim().to_uppercase(),
            None => p.accent.into(),
        };
        self.background_opacity = self.background_opacity.clamp(55, 100);
        self.lyric_font_size = self.lyric_font_size.clamp(15, 26);
        self
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn invalid_values_are_repaired() {
        let t = ThemeConfig {
            preset: "nope".into(),
            accent_color: "red".into(),
            background_opacity: 10,
            lyric_font_size: 99,
            ..Default::default()
        }
        .normalized();
        assert_eq!((t.preset.as_str(), t.accent_color.as_str()), ("midnight", "#38BDF8"));
        assert_eq!((t.background_opacity, t.lyric_font_size), (55, 26));
        assert_eq!(parse_hex("#FB923C"), Some((251, 146, 60)));
    }
}
