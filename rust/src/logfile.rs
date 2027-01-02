/*! Writes a small log file that starts over at a size limit and keeps one older copy. */

use std::fs::{self, OpenOptions};
use std::io::Write;
use std::sync::Mutex;

static LOCK: Mutex<()> = Mutex::new(());
const MAX_BYTES: u64 = 1_000_000;

pub fn path() -> std::path::PathBuf {
    crate::store::data_dir().join("lyricslarper.log")
}

pub fn write(message: &str) {
    if cfg!(test) {
        return;
    }
    let _guard = LOCK.lock();
    let path = path();
    if fs::metadata(&path).is_ok_and(|m| m.len() > MAX_BYTES) {
        let _ = fs::rename(&path, path.with_extension("log.old"));
    }
    if let Some(dir) = path.parent() {
        let _ = fs::create_dir_all(dir);
    }
    if let Ok(mut f) = OpenOptions::new().create(true).append(true).open(&path) {
        let _ = writeln!(f, "{} {message}", chrono::Local::now().format("%Y-%m-%d %H:%M:%S%.3f"));
    }
}

#[macro_export]
macro_rules! log {
    ($($arg:tt)*) => { $crate::logfile::write(&format!($($arg)*)) };
}
