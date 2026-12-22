/*! Notices which program is in front, so the overlay can open by itself in games. */

use crate::store::Rect;
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::Arc;
use std::time::Duration;
use windows::core::{BOOL, PWSTR};
use windows::Win32::Foundation::{CloseHandle, HWND, LPARAM};
use windows::Win32::System::Threading::{
    OpenProcess, QueryFullProcessImageNameW, PROCESS_NAME_WIN32, PROCESS_QUERY_LIMITED_INFORMATION,
};
use windows::Win32::UI::WindowsAndMessaging::{
    EnumWindows, GetForegroundWindow, GetWindowTextW, GetWindowThreadProcessId, IsWindowVisible,
};

/** Parts of Windows and its overlays, which are never offered as games. */
const NOT_GAMES: &[&str] = &[
    "explorer.exe", "searchhost.exe", "searchapp.exe", "shellexperiencehost.exe",
    "startmenuexperiencehost.exe", "applicationframehost.exe", "textinputhost.exe", "lockapp.exe",
    "dwm.exe", "systemsettings.exe", "taskmgr.exe", "nvidia overlay.exe", "gamebar.exe",
];

/** The places offered for the overlay. */
pub const SPOTS: [(&str, &str); 6] = [
    ("top-left", "Top left"),
    ("top-center", "Top middle"),
    ("top-right", "Top right"),
    ("bottom-left", "Bottom left"),
    ("bottom-center", "Bottom middle"),
    ("bottom-right", "Bottom right"),
];

/** Returns the corner of a window placed at one of `SPOTS`. */
pub fn spot_position(spot: &str, screen: Rect, [w, h]: [i32; 2]) -> [i32; 2] {
    const MARGIN: i32 = 28;
    let [sx, sy, sw, sh] = screen;
    let x = match spot {
        s if s.ends_with("left") => sx + MARGIN,
        s if s.ends_with("right") => sx + MARGIN.max(sw - w - MARGIN),
        _ => sx + MARGIN.max((sw - w) / 2),
    };
    let y = if spot.starts_with("bottom") { sy + MARGIN.max(sh - h - MARGIN) } else { sy + MARGIN };
    [x, y]
}

fn window_pid(window: HWND) -> u32 {
    let mut pid = 0;
    unsafe { GetWindowThreadProcessId(window, Some(&mut pid)) };
    pid
}

fn process_name(pid: u32) -> Option<String> {
    let mut path = [0u16; 1024];
    let mut len = path.len() as u32;
    unsafe {
        let process = OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, false, pid).ok()?;
        let read =
            QueryFullProcessImageNameW(process, PROCESS_NAME_WIN32, PWSTR(path.as_mut_ptr()), &mut len);
        let _ = CloseHandle(process);
        read.ok()?;
    }
    let path = String::from_utf16_lossy(&path[..len as usize]);
    path.rsplit('\\').next().map(String::from)
}

/** Lists the programs that have a window, as file name and window title. */
pub fn open_programs() -> Vec<(String, String)> {
    unsafe extern "system" fn add(window: HWND, out: LPARAM) -> BOOL {
        let out = &mut *(out.0 as *mut Vec<(u32, String)>);
        let mut text = [0u16; 200];
        let len = GetWindowTextW(window, &mut text) as usize;
        if len > 0 && IsWindowVisible(window).as_bool() {
            out.push((window_pid(window), String::from_utf16_lossy(&text[..len])));
        }
        true.into()
    }
    let mut windows: Vec<(u32, String)> = Vec::new();
    unsafe {
        let _ = EnumWindows(Some(add), LPARAM(&mut windows as *mut _ as isize));
    }
    let mut out: Vec<(String, String)> = Vec::new();
    for (pid, title) in windows {
        if pid == std::process::id() {
            continue;
        }
        let Some(name) = process_name(pid) else { continue };
        let known = out.iter().any(|(n, _)| n.eq_ignore_ascii_case(&name));
        if !known && !NOT_GAMES.contains(&name.to_lowercase().as_str()) {
            out.push((name, title));
        }
    }
    out.sort_by_key(|(name, _)| name.to_lowercase());
    out
}

/** Reports the program in front whenever it changes, while switched on. */
pub struct Watcher {
    on: Arc<AtomicBool>,
}

impl Watcher {
    pub fn start(emit: impl Fn(String) + Send + 'static) -> Self {
        let on = Arc::new(AtomicBool::new(false));
        let active = on.clone();
        std::thread::spawn(move || {
            let mut last = 0;
            loop {
                std::thread::sleep(Duration::from_millis(500));
                if !active.load(Ordering::Relaxed) {
                    last = 0;
                    continue;
                }
                let pid = window_pid(unsafe { GetForegroundWindow() });
                // dragging the overlay does not count as leaving the game
                if pid == 0 || pid == last || pid == std::process::id() {
                    continue;
                }
                last = pid;
                emit(process_name(pid).unwrap_or_default());
            }
        });
        Self { on }
    }

    pub fn switch(&self, on: bool) {
        self.on.store(on, Ordering::Relaxed);
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn overlay_spots_stay_on_the_screen() {
        let screen = [0, 0, 1920, 1080];
        assert_eq!(spot_position("top-left", screen, [520, 128]), [28, 28]);
        assert_eq!(spot_position("top-center", screen, [520, 128]), [700, 28]);
        assert_eq!(spot_position("bottom-right", screen, [520, 128]), [1372, 924]);
        assert_eq!(spot_position("bottom-left", [1920, 0, 800, 600], [540, 128]), [1948, 444]);
    }

    #[test]
    fn names_this_process() {
        let name = process_name(std::process::id()).unwrap();
        assert!(name.starts_with("lyricslarper") && name.ends_with(".exe"), "{name}");
    }
}
