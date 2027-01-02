/*! Registers system-wide hotkeys on a thread of their own. */

use std::sync::mpsc;
use std::sync::{Arc, Mutex};
use windows::Win32::Foundation::{LPARAM, WPARAM};
use windows::Win32::System::Threading::GetCurrentThreadId;
use windows::Win32::UI::Input::KeyboardAndMouse::*;
use windows::Win32::UI::WindowsAndMessaging::*;

#[derive(Debug, Clone, Copy, PartialEq)]
pub struct Combo {
    pub modifiers: u32,
    pub key: u32,
}

const NAMED: &[(&str, u32)] = &[
    ("space", 0x20), ("page_up", 0x21), ("page_down", 0x22), ("end", 0x23), ("home", 0x24),
    ("left", 0x25), ("up", 0x26), ("right", 0x27), ("down", 0x28), ("insert", 0x2D),
    ("delete", 0x2E), ("pause", 0x13), ("scroll_lock", 0x91), ("tab", 0x09), ("enter", 0x0D),
    ("backspace", 0x08), ("media_next", 0xB0), ("media_previous", 0xB1), ("media_stop", 0xB2),
    ("media_play_pause", 0xB3),
];

/** The punctuation keys of a US layout. */
const SYMBOLS: &[(char, u32)] = &[
    (';', 0xBA), ('=', 0xBB), (',', 0xBC), ('-', 0xBD), ('.', 0xBE), ('/', 0xBF), ('`', 0xC0),
    ('[', 0xDB), ('\\', 0xDC), (']', 0xDD), ('\'', 0xDE),
];

/** Reads a hotkey written like `<ctrl>+<alt>+s` or `ctrl+alt+s`. */
pub fn parse(text: &str) -> Result<Combo, String> {
    let (mut modifiers, mut key) = (0, None);
    let text = text.trim().to_lowercase();
    // a final "+" is the plus key itself, which shares a key with "="
    let (body, plus) = match text.strip_suffix("++") {
        Some(b) => (b.to_string(), true),
        None => (text.clone(), false),
    };
    let mut set_key = |k: u32| match key.replace(k) {
        Some(_) => Err("Use only one key besides Ctrl, Alt, Shift and Win".to_string()),
        None => Ok(()),
    };
    if plus {
        set_key(0xBB)?;
    }
    for part in body.split('+') {
        let name = part.trim().trim_start_matches('<').trim_end_matches('>');
        match name {
            "ctrl" | "control" | "ctrl_l" | "ctrl_r" => modifiers |= MOD_CONTROL.0,
            "alt" | "alt_l" | "alt_r" | "alt_gr" => modifiers |= MOD_ALT.0,
            "shift" | "shift_l" | "shift_r" => modifiers |= MOD_SHIFT.0,
            "cmd" | "win" | "super" => modifiers |= MOD_WIN.0,
            _ => set_key(key_code(name).ok_or_else(|| format!("Unknown key \"{name}\""))?)?,
        }
    }
    let key = key.ok_or("Add a letter, number or function key")?;
    let is_function = (0x70..=0x87).contains(&key) || (0xB0..=0xB3).contains(&key);
    if modifiers & (MOD_CONTROL.0 | MOD_ALT.0 | MOD_WIN.0) == 0 && !is_function {
        return Err("Add Ctrl, Alt or Win, so normal typing still works".into());
    }
    Ok(Combo { modifiers, key })
}

fn key_code(name: &str) -> Option<u32> {
    let mut chars = name.chars();
    if let (Some(c), None) = (chars.next(), chars.next()) {
        if c.is_ascii_alphanumeric() {
            return Some(c.to_ascii_uppercase() as u32);
        }
        return SYMBOLS.iter().find(|(s, _)| *s == c).map(|(_, k)| *k);
    }
    if let Some(n) = name.strip_prefix('f').and_then(|n| n.parse::<u32>().ok()) {
        return (1..=24).contains(&n).then_some(0x6F + n);
    }
    NAMED.iter().find(|(n, _)| *n == name).map(|(_, k)| *k)
}

/** Shows `<ctrl>+<alt>+s` as `Ctrl + Alt + S`. */
pub fn pretty(text: &str) -> String {
    if text.trim().is_empty() {
        return "Off".into();
    }
    let nice = |p: &str| {
        let p = p.trim().trim_matches(['<', '>']).replace('_', " ");
        let mut c = p.chars();
        c.next().map_or(String::new(), |f| f.to_uppercase().collect::<String>() + c.as_str())
    };
    let text = text.trim();
    match text.strip_suffix("++") {
        Some(b) => format!("{} + Plus", b.split('+').map(nice).collect::<Vec<_>>().join(" + ")),
        None => text.split('+').map(nice).collect::<Vec<_>>().join(" + "),
    }
}

pub enum HotkeyEvent {
    Pressed(i32),
    /** The hotkey that Windows refused, and the reason. */
    Rejected(i32, String),
}

pub struct Hotkeys {
    thread_id: u32,
    wanted: Arc<Mutex<Vec<(i32, String)>>>,
}

const APPLY: u32 = WM_APP + 1;

impl Hotkeys {
    pub fn start(emit: impl Fn(HotkeyEvent) + Send + 'static) -> Self {
        let wanted = Arc::new(Mutex::new(Vec::<(i32, String)>::new()));
        let list = wanted.clone();
        let (tx, rx) = mpsc::channel();
        std::thread::spawn(move || unsafe {
            let mut msg = MSG::default();
            // creates the message queue before anyone posts to it
            let _ = PeekMessageW(&mut msg, None, WM_USER, WM_USER, PM_NOREMOVE);
            let _ = tx.send(GetCurrentThreadId());
            let mut active: Vec<i32> = Vec::new();
            while GetMessageW(&mut msg, None, 0, 0).0 > 0 {
                match msg.message {
                    WM_HOTKEY => emit(HotkeyEvent::Pressed(msg.wParam.0 as i32)),
                    APPLY => {
                        for id in active.drain(..) {
                            let _ = UnregisterHotKey(None, id);
                        }
                        for (id, text) in list.lock().unwrap().clone() {
                            if text.trim().is_empty() {
                                continue;
                            }
                            let result = parse(&text).and_then(|c| {
                                let mods = HOT_KEY_MODIFIERS(c.modifiers) | MOD_NOREPEAT;
                                RegisterHotKey(None, id, mods, c.key)
                                    .map_err(|_| "Another program already uses it".to_string())
                            });
                            match result {
                                Ok(()) => active.push(id),
                                Err(e) => emit(HotkeyEvent::Rejected(id, e)),
                            }
                        }
                    }
                    _ => {}
                }
            }
        });
        Self { thread_id: rx.recv().unwrap_or(0), wanted }
    }

    /** Replaces all hotkeys. An empty text turns one off. */
    pub fn set(&self, hotkeys: Vec<(i32, String)>) {
        *self.wanted.lock().unwrap() = hotkeys;
        unsafe {
            let _ = PostThreadMessageW(self.thread_id, APPLY, WPARAM(0), LPARAM(0));
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn reads_combinations() {
        let ctrl_alt = MOD_CONTROL.0 | MOD_ALT.0;
        let s = 'S' as u32;
        assert_eq!(parse("<ctrl>+<alt>+s"), Ok(Combo { modifiers: ctrl_alt, key: s }));
        assert_eq!(parse(" Ctrl + Alt + S "), Ok(Combo { modifiers: ctrl_alt, key: s }));
        assert_eq!(parse("<f9>"), Ok(Combo { modifiers: 0, key: 0x78 }));
        assert_eq!(parse("ctrl++").unwrap().key, 0xBB);
        for bad in ["", "s", "<shift>+a", "ctrl+alt", "ctrl+a+b", "ctrl+nope"] {
            assert!(parse(bad).is_err(), "{bad}");
        }
        assert_eq!(pretty("<ctrl>+<alt>+s"), "Ctrl + Alt + S");
        assert_eq!(pretty("ctrl++"), "Ctrl + Plus");
        assert_eq!(pretty(" "), "Off");
    }
}
