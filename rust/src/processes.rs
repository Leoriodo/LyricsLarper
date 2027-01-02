/*! Finds running apps, for per-app audio capture. */

use std::collections::{HashMap, HashSet};
use windows::Win32::Foundation::CloseHandle;
use windows::core::Interface;
use windows::Win32::Media::Audio::*;
use windows::Win32::System::Com::{CoCreateInstance, CoInitializeEx, CLSCTX_ALL, COINIT_MULTITHREADED};
use windows::Win32::System::Diagnostics::ToolHelp::*;

#[derive(Debug, Clone)]
pub struct Process {
    pub pid: u32,
    pub parent: u32,
    pub name: String,
}

/** The apps people usually listen in, shown first in the picker. */
const PRIORITY: &[&str] = &[
    "spotify.exe", "discord.exe", "chrome.exe", "msedge.exe", "firefox.exe", "brave.exe",
    "opera.exe", "vlc.exe", "applemusic.exe", "itunes.exe", "tidal.exe", "steam.exe",
    "vivaldi.exe", "helium.exe", "zen.exe", "foobar2000.exe", "musicbee.exe", "obs64.exe", "teams.exe",
];

pub fn all() -> Vec<Process> {
    let mut out = Vec::new();
    unsafe {
        let Ok(snapshot) = CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0) else { return out };
        let mut entry =
            PROCESSENTRY32W { dwSize: size_of::<PROCESSENTRY32W>() as u32, ..Default::default() };
        let mut more = Process32FirstW(snapshot, &mut entry).is_ok();
        while more {
            let len = entry.szExeFile.iter().position(|c| *c == 0).unwrap_or(0);
            out.push(Process {
                pid: entry.th32ProcessID,
                parent: entry.th32ParentProcessID,
                name: String::from_utf16_lossy(&entry.szExeFile[..len]),
            });
            more = Process32NextW(snapshot, &mut entry).is_ok();
        }
        let _ = CloseHandle(snapshot);
    }
    out
}

/**
 * Returns the top process of an app that runs as many processes, such as Discord. If the app runs
 * more than once, returns the copy that is making sound.
 */
pub fn root_pid(name: &str) -> Option<u32> {
    root_of(&all(), name, &sounding_pids().unwrap_or_default())
}

/** Returns the processes with sound playing right now. */
fn sounding_pids() -> windows::core::Result<HashSet<u32>> {
    let mut out = HashSet::new();
    unsafe {
        let _ = CoInitializeEx(None, COINIT_MULTITHREADED);
        let devices: IMMDeviceEnumerator = CoCreateInstance(&MMDeviceEnumerator, None, CLSCTX_ALL)?;
        let outputs = devices.EnumAudioEndpoints(eRender, DEVICE_STATE_ACTIVE)?;
        for d in 0..outputs.GetCount()? {
            let manager: IAudioSessionManager2 = outputs.Item(d)?.Activate(CLSCTX_ALL, None)?;
            let sessions = manager.GetSessionEnumerator()?;
            for i in 0..sessions.GetCount()? {
                let session = sessions.GetSession(i)?;
                if session.GetState()? == AudioSessionStateActive {
                    out.insert(session.cast::<IAudioSessionControl2>()?.GetProcessId()?);
                }
            }
        }
    }
    Ok(out)
}

fn root_of(processes: &[Process], name: &str, sounding: &HashSet<u32>) -> Option<u32> {
    let want = name.trim().to_lowercase();
    let same: Vec<&Process> =
        processes.iter().filter(|p| p.name.to_lowercase() == want).collect();
    let pids: HashSet<u32> = same.iter().map(|p| p.pid).collect();
    let mut children: HashMap<u32, usize> = HashMap::new();
    for p in &same {
        *children.entry(p.parent).or_default() += 1;
    }
    let parents: HashMap<u32, u32> = processes.iter().map(|p| (p.pid, p.parent)).collect();
    let makes_sound = |root: u32| {
        sounding.iter().any(|pid| {
            // the limit guards against reused process ids while following the parents
            let chain = std::iter::successors(Some(*pid), |p| parents.get(p).copied());
            chain.take(12).any(|p| p == root)
        })
    };
    same.iter()
        .filter(|p| !pids.contains(&p.parent))
        .max_by_key(|p| (makes_sound(p.pid), children.get(&p.pid).copied().unwrap_or(0)))
        .or(same.first())
        .map(|p| p.pid)
}

/** Lists the known media apps that are running now, best first. */
pub fn media_apps() -> Vec<String> {
    let running = all();
    PRIORITY
        .iter()
        .filter_map(|want| running.iter().find(|p| p.name.eq_ignore_ascii_case(want)))
        .map(|p| p.name.clone())
        .collect()
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn picks_the_top_of_the_process_tree() {
        let p = |pid, parent, name: &str| Process { pid, parent, name: name.into() };
        let list = [
            p(10, 1, "explorer.exe"),
            p(31, 30, "Discord.exe"),
            p(30, 10, "Discord.exe"),
            p(32, 30, "Discord.exe"),
            p(40, 10, "Discord.exe"),
        ];
        let none = HashSet::new();
        assert_eq!(root_of(&list, "discord.exe", &none), Some(30));
        assert_eq!(root_of(&list, "discord.exe", &[40].into()), Some(40));
        assert_eq!(root_of(&list, "discord.exe", &[32].into()), Some(30));
        assert_eq!(root_of(&list, "spotify.exe", &none), None);
    }

    #[test]
    fn lists_this_process() {
        assert!(all().iter().any(|p| p.pid == std::process::id()));
    }
}
