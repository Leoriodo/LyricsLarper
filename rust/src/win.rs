/*! Integrates with Windows: notifications, shortcuts, start with Windows, single instance. */

use crate::{APP_NAME, APP_VERSION};
use std::cell::RefCell;
use std::path::{Path, PathBuf};
use windows::core::{w, Interface, HSTRING, PCWSTR};
use windows::Data::Xml::Dom::XmlDocument;
use windows::Foundation::TypedEventHandler;
use windows::Win32::Foundation::{GetLastError, ERROR_ALREADY_EXISTS, HANDLE, WAIT_OBJECT_0};
use windows::Win32::System::Com::*;
use windows::Win32::System::Registry::*;
use windows::Win32::System::Threading::*;
use windows::Win32::UI::Shell::*;
use windows::Win32::UI::WindowsAndMessaging::SW_SHOWNORMAL;
use windows::UI::Notifications::*;

const APP_ID: &str = "LyricsLarper.Rust";
const RUN_KEY: PCWSTR = w!(r"Software\Microsoft\Windows\CurrentVersion\Run");

/** Opens a web page or folder with its default program. */
pub fn open(target: &str) {
    unsafe {
        ShellExecuteW(
            None,
            w!("open"),
            &HSTRING::from(target),
            PCWSTR::null(),
            PCWSTR::null(),
            SW_SHOWNORMAL,
        );
    }
}

fn set_text(key: &HSTRING, name: &HSTRING, value: &str) -> windows::core::Result<()> {
    let wide: Vec<u16> = value.encode_utf16().chain([0]).collect();
    let size = (wide.len() * 2) as u32;
    unsafe {
        RegSetKeyValueW(HKEY_CURRENT_USER, key, name, REG_SZ.0, Some(wide.as_ptr() as _), size).ok()
    }
}

/** Gives this process a name and icon in notifications and on the taskbar. */
pub fn register_app(icon: &Path) {
    let key = HSTRING::from(format!(r"Software\Classes\AppUserModelId\{APP_ID}"));
    let _ = set_text(&key, &"DisplayName".into(), APP_NAME);
    let _ = set_text(&key, &"IconUri".into(), &icon.to_string_lossy());
    unsafe {
        let _ = SetCurrentProcessExplicitAppUserModelID(&HSTRING::from(APP_ID));
    }
}

pub fn starts_with_windows() -> bool {
    let mut size = 0;
    let name = HSTRING::from(APP_NAME);
    unsafe {
        RegGetValueW(HKEY_CURRENT_USER, RUN_KEY, &name, RRF_RT_REG_SZ, None, None, Some(&mut size))
            .is_ok()
    }
}

pub fn set_autostart(on: bool) -> Result<(), String> {
    let name = HSTRING::from(APP_NAME);
    if on {
        let exe = std::env::current_exe().map_err(|e| e.to_string())?;
        let command = format!("\"{}\" --minimized", exe.display());
        unsafe { set_text(&RUN_KEY.to_hstring(), &name, &command) }.map_err(|e| e.message())
    } else if starts_with_windows() {
        unsafe { RegDeleteKeyValueW(HKEY_CURRENT_USER, RUN_KEY, &name).ok() }
            .map_err(|e| e.message())
    } else {
        Ok(())
    }
}

fn known_folder(id: &windows::core::GUID) -> Result<PathBuf, String> {
    unsafe {
        let path = SHGetKnownFolderPath(id, KF_FLAG_DEFAULT, None).map_err(|e| e.message())?;
        let text = path.to_string().map_err(|e| e.to_string());
        CoTaskMemFree(Some(path.0 as _));
        text.map(PathBuf::from)
    }
}

/** Saves a file into Downloads and never replaces another file. */
pub fn save_to_downloads(name: &str, extension: &str, text: &str) -> Result<PathBuf, String> {
    let dir = known_folder(&FOLDERID_Downloads)?;
    let safe: String = name
        .chars()
        .map(|c| if c.is_control() || r#"\/:*?"<>|"#.contains(c) { '_' } else { c })
        .take(120)
        .collect();
    let safe = safe.trim().trim_end_matches('.');
    for n in 1..1000 {
        let suffix = if n == 1 { String::new() } else { format!(" ({n})") };
        let path = dir.join(format!("{safe}{suffix}.{extension}"));
        match std::fs::OpenOptions::new().write(true).create_new(true).open(&path) {
            Ok(mut f) => {
                std::io::Write::write_all(&mut f, text.as_bytes()).map_err(|e| e.to_string())?;
                return Ok(path);
            }
            Err(e) if e.kind() == std::io::ErrorKind::AlreadyExists => continue,
            Err(e) => return Err(e.to_string()),
        }
    }
    Err("too many files with this name".into())
}

/** Creates a shortcut on the desktop or in the Start menu. */
pub fn create_shortcut(on_desktop: bool) -> Result<(), String> {
    let folder = known_folder(if on_desktop { &FOLDERID_Desktop } else { &FOLDERID_Programs })?;
    let exe = std::env::current_exe().map_err(|e| e.to_string())?;
    let make = || -> windows::core::Result<()> {
        unsafe {
            let _ = CoInitializeEx(None, COINIT_APARTMENTTHREADED);
            let link: IShellLinkW = CoCreateInstance(&ShellLink, None, CLSCTX_INPROC_SERVER)?;
            link.SetPath(&HSTRING::from(exe.as_os_str()))?;
            link.SetDescription(w!("Live song recognition with synced lyrics"))?;
            if let Some(dir) = exe.parent() {
                link.SetWorkingDirectory(&HSTRING::from(dir.as_os_str()))?;
            }
            let file: IPersistFile = link.cast()?;
            file.Save(&HSTRING::from(folder.join(format!("{APP_NAME}.lnk")).as_os_str()), true)
        }
    };
    make().map_err(|e| e.message())
}

/**
 * Returns true during a full-screen game, a presentation or Do Not Disturb, when Windows hides
 * toasts.
 */
pub fn toasts_are_blocked() -> bool {
    let state = unsafe { SHQueryUserNotificationState() };
    let quiet = state.is_ok_and(|s| s != QUNS_ACCEPTS_NOTIFICATIONS);
    let off = ToastNotificationManager::CreateToastNotifierWithId(&APP_ID.into())
        .and_then(|n| n.Setting())
        .is_ok_and(|s| s != NotificationSetting::Enabled);
    quiet || off
}

fn escape(text: &str) -> String {
    text.replace('&', "&amp;")
        .replace('<', "&lt;")
        .replace('>', "&gt;")
        .replace('"', "&quot;")
        .chars()
        .filter(|c| !c.is_control())
        .collect()
}

thread_local! {
    // clicks are only delivered while the notification object is alive
    static TOAST: RefCell<Option<ToastNotification>> = const { RefCell::new(None) };
}

/** Shows a silent notification. `clicked` gets the chosen button's name, or "show". */
pub fn toast(
    title: &str,
    body: &str,
    buttons: &[(&str, &str)],
    clicked: impl Fn(String) + Send + Sync + 'static,
) -> windows::core::Result<()> {
    let actions: String = buttons
        .iter()
        .map(|(id, label)| {
            format!("<action content=\"{}\" arguments=\"{}\"/>", escape(label), escape(id))
        })
        .collect();
    let xml = format!(
        "<toast launch=\"show\"><visual><binding template=\"ToastGeneric\"><text>{}</text>\
         <text>{}</text></binding></visual><audio silent=\"true\"/><actions>{actions}</actions></toast>",
        escape(title),
        escape(body)
    );
    let doc = XmlDocument::new()?;
    doc.LoadXml(&xml.into())?;
    let toast = ToastNotification::CreateToastNotification(&doc)?;
    toast.SetTag(&"song".into())?;
    toast.Activated(&TypedEventHandler::new(move |_, args: windows::core::Ref<windows::core::IInspectable>| {
        let choice = args
            .as_ref()
            .and_then(|a| a.cast::<ToastActivatedEventArgs>().ok())
            .and_then(|a| a.Arguments().ok())
            .map_or("show".to_string(), |a| a.to_string_lossy());
        clicked(choice);
        Ok(())
    }))?;
    ToastNotificationManager::CreateToastNotifierWithId(&APP_ID.into())?.Show(&toast)?;
    TOAST.with(|t| *t.borrow_mut() = Some(toast));
    Ok(())
}

/** Marks the app as running, so a second start wakes this copy instead. */
pub struct Instance {
    wake: HANDLE,
}

unsafe impl Send for Instance {}

impl Instance {
    /** Returns None when the app is already running, and tells that copy to show itself. */
    pub fn claim() -> Option<Self> {
        unsafe {
            let wake = CreateEventW(None, false, false, w!(r"Local\LyricsLarper.Rust.Wake")).ok()?;
            let _mutex = CreateMutexW(None, true, w!(r"Local\LyricsLarper.Rust.Instance"));
            if GetLastError() == ERROR_ALREADY_EXISTS {
                let _ = SetEvent(wake);
                return None;
            }
            Some(Self { wake })
        }
    }

    pub fn on_wake(self, action: impl Fn() + Send + 'static) {
        std::thread::spawn(move || {
            let me = self;
            while unsafe { WaitForSingleObject(me.wake, INFINITE) } == WAIT_OBJECT_0 {
                action();
            }
        });
    }
}


use crate::store::Rect;
use windows::core::BOOL;
use windows::Win32::Foundation::{HWND, LPARAM, POINT, RECT};
use windows::Win32::Graphics::Gdi::*;
use windows::Win32::UI::WindowsAndMessaging::{
    GetAncestor, GetForegroundWindow, GetWindowRect, IsIconic, IsWindowVisible,
    SetForegroundWindow, SetWindowPos, ShowWindow, WindowFromPoint, GA_ROOT, SWP_NOACTIVATE,
    SWP_NOZORDER, SW_RESTORE, SW_SHOWNA, SW_SHOWNOACTIVATE,
};

#[derive(Clone, Copy)]
pub struct Window(pub isize);

fn to_rect(r: RECT) -> Rect {
    [r.left, r.top, r.right - r.left, r.bottom - r.top]
}

impl Window {
    fn handle(self) -> HWND {
        HWND(self.0 as _)
    }

    pub fn rect(self) -> Option<Rect> {
        let mut r = RECT::default();
        unsafe { GetWindowRect(self.handle(), &mut r).ok()? };
        Some(to_rect(r))
    }

    pub fn place(self, [x, y, w, h]: Rect) {
        unsafe {
            let _ =
                SetWindowPos(self.handle(), None, x, y, w, h, SWP_NOZORDER | SWP_NOACTIVATE);
        }
    }

    pub fn is_minimized(self) -> bool {
        unsafe { IsIconic(self.handle()).as_bool() }
    }

    pub fn show_without_focus(self) {
        unsafe {
            let how = if self.is_minimized() { SW_SHOWNOACTIVATE } else { SW_SHOWNA };
            let _ = ShowWindow(self.handle(), how);
        }
    }

    pub fn bring_to_front(self) {
        unsafe {
            if IsIconic(self.handle()).as_bool() {
                let _ = ShowWindow(self.handle(), SW_RESTORE);
            }
            let _ = SetForegroundWindow(self.handle());
        }
    }

    /** Returns whether other windows hide most of this one. */
    pub fn is_covered(self) -> bool {
        let hwnd = self.handle();
        unsafe {
            if !IsWindowVisible(hwnd).as_bool() || IsIconic(hwnd).as_bool() {
                return true;
            }
            if GetForegroundWindow() == hwnd {
                return false;
            }
        }
        let Some([x, y, w, h]) = self.rect() else { return true };
        let points = [(1, 1), (3, 1), (2, 2), (1, 3), (3, 3)];
        let visible = points
            .iter()
            .filter(|(i, j)| unsafe {
                let at = WindowFromPoint(POINT { x: x + w * i / 4, y: y + h * j / 4 });
                GetAncestor(at, GA_ROOT) == hwnd
            })
            .count();
        visible < 3
    }
}

/** Returns the usable area of every connected screen, the main one first. */
pub fn screens() -> Vec<Rect> {
    unsafe extern "system" fn add(m: HMONITOR, _: HDC, _: *mut RECT, out: LPARAM) -> BOOL {
        let out = &mut *(out.0 as *mut Vec<(bool, Rect)>);
        let mut info =
            MONITORINFO { cbSize: size_of::<MONITORINFO>() as u32, ..Default::default() };
        if GetMonitorInfoW(m, &mut info).as_bool() {
            out.push((info.dwFlags & 1 == 0, to_rect(info.rcWork)));
        }
        true.into()
    }
    let mut out: Vec<(bool, Rect)> = Vec::new();
    unsafe {
        let _ = EnumDisplayMonitors(None, None, Some(add), LPARAM(&mut out as *mut _ as isize));
    }
    out.sort_by_key(|(secondary, _)| *secondary);
    out.into_iter().map(|(_, r)| r).collect()
}

/** Returns the usable area of the main screen, or a common size when Windows reports none. */
pub fn main_screen() -> Rect {
    screens().first().copied().unwrap_or([0, 0, 1920, 1080])
}

/** Returns whether version text `a` is newer than `b`. */
pub fn is_newer(a: &str, b: &str) -> bool {
    let parts = |v: &str| -> Vec<u32> {
        v.split('.').map(|p| p.chars().take_while(char::is_ascii_digit).collect::<String>())
            .map(|p| p.parse().unwrap_or(0))
            .collect()
    };
    parts(a) > parts(b)
}

/** Shows a plain message box, for problems before the window exists. */
pub fn message(text: &str) {
    use windows::Win32::UI::WindowsAndMessaging::{MessageBoxW, MB_OK};
    unsafe {
        MessageBoxW(None, &HSTRING::from(text), &HSTRING::from(APP_NAME), MB_OK);
    }
}

pub fn about() -> String {
    format!("{APP_NAME} {APP_VERSION} for Rust")
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn versions_and_escaping() {
        assert!(is_newer("1.10.0", "1.9.9") && !is_newer("1.2.1", "1.2.1"));
        assert_eq!(escape("A & B <\"x\">"), "A &amp; B &lt;&quot;x&quot;&gt;");
    }
}
