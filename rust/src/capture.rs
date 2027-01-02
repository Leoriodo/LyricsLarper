/*! Records desktop audio through WASAPI loopback, without a microphone or a virtual cable. */

use crate::{dsp, monotonic, processes};
use std::mem::ManuallyDrop;
use std::sync::atomic::{AtomicBool, AtomicU32, Ordering};
use std::sync::{mpsc, Arc, Mutex};
use std::thread::{self, JoinHandle};
use std::time::Duration;
use windows::core::{implement, Interface, Ref, Result as WinResult, HRESULT};
use windows::Win32::Media::Audio::*;
use windows::Win32::System::Com::StructuredStorage::*;
use windows::Win32::System::Com::*;
use windows::Win32::System::Variant::VT_BLOB;

const PROCESS_RATE: u32 = 48_000;
const FORMAT_FLOAT: u16 = 3;
const FORMAT_EXTENSIBLE: u16 = 0xFFFE;
/** The most audio kept, in seconds. */
const MAX_SECONDS: usize = 60;

#[derive(Debug, Clone, PartialEq)]
pub enum Source {
    System,
    /** The executable name of one app. Its child processes are included. */
    Process(String),
}

/** Holds interleaved mono or stereo audio. */
#[derive(Clone, Default)]
pub struct Clip {
    pub samples: Vec<f32>,
    pub channels: usize,
    pub rate: u32,
}

impl Clip {
    pub fn is_silent(&self) -> bool {
        dsp::rms(&self.samples) < dsp::SILENCE_RMS
    }
}

#[derive(Default)]
struct Shared {
    clip: Mutex<Clip>,
    level: AtomicU32,
    stop: AtomicBool,
    error: Mutex<Option<String>>,
}

pub struct Capture {
    shared: Arc<Shared>,
    thread: Option<JoinHandle<()>>,
    pub started_at: f64,
    /** Tells the user why system audio is used instead of the chosen app. */
    pub fallback: Option<String>,
}

impl Capture {
    /** Starts recording and returns once audio is flowing. */
    pub fn start(source: &Source) -> Result<Self, String> {
        match source {
            Source::System => Self::open(None, None),
            Source::Process(name) => {
                let note = match processes::root_pid(name) {
                    None => format!("{name} is not running, using System Audio"),
                    Some(pid) => match Self::open(Some(pid), None) {
                        Ok(c) => return Ok(c),
                        Err(e) => {
                            crate::log!("per-app capture of {name} failed: {e}");
                            format!("Could not capture {name}, using System Audio")
                        }
                    },
                };
                Self::open(None, Some(note))
            }
        }
    }

    fn open(pid: Option<u32>, fallback: Option<String>) -> Result<Self, String> {
        let shared = Arc::new(Shared::default());
        let (tx, rx) = mpsc::channel();
        let inner = shared.clone();
        let thread = thread::Builder::new()
            .name("capture".into())
            .spawn(move || unsafe {
                let com = CoInitializeEx(None, COINIT_MULTITHREADED);
                match Stream::open(pid) {
                    Ok(stream) => {
                        let _ = tx.send(Ok(monotonic()));
                        if let Err(e) = stream.record(&inner) {
                            *inner.error.lock().unwrap() = Some(e.message());
                        }
                    }
                    Err(e) => {
                        let _ = tx.send(Err(e.message()));
                    }
                }
                if com.is_ok() {
                    CoUninitialize();
                }
            })
            .map_err(|e| e.to_string())?;
        let started_at = rx
            .recv_timeout(Duration::from_secs(6))
            .map_err(|_| "Windows did not start the audio stream".to_string())??;
        Ok(Self { shared, thread: Some(thread), started_at, fallback })
    }

    /** Returns everything recorded so far. */
    pub fn snapshot(&self) -> Clip {
        self.shared.clip.lock().unwrap().clone()
    }

    pub fn level(&self) -> f32 {
        f32::from_bits(self.shared.level.load(Ordering::Relaxed))
    }

    /** Returns why recording stopped early, such as a disconnected headset. */
    pub fn error(&self) -> Option<String> {
        self.shared.error.lock().unwrap().clone()
    }
}

impl Drop for Capture {
    fn drop(&mut self) {
        self.shared.stop.store(true, Ordering::Relaxed);
        if let Some(t) = self.thread.take() {
            let _ = t.join();
        }
    }
}

#[derive(Clone, Copy)]
enum Encoding {
    Float,
    Int(u16),
}

struct Stream {
    client: IAudioClient,
    reader: IAudioCaptureClient,
    channels: usize,
    rate: u32,
    encoding: Encoding,
}

impl Stream {
    unsafe fn open(pid: Option<u32>) -> WinResult<Self> {
        let (client, format, encoding) = match pid {
            Some(pid) => {
                let format = WAVEFORMATEX {
                    wFormatTag: FORMAT_FLOAT,
                    nChannels: 2,
                    nSamplesPerSec: PROCESS_RATE,
                    nAvgBytesPerSec: PROCESS_RATE * 8,
                    nBlockAlign: 8,
                    wBitsPerSample: 32,
                    cbSize: 0,
                };
                let client = activate_process_loopback(pid)?;
                client.Initialize(
                    AUDCLNT_SHAREMODE_SHARED,
                    AUDCLNT_STREAMFLAGS_LOOPBACK,
                    2_000_000,
                    0,
                    &format,
                    None,
                )?;
                (client, format, Encoding::Float)
            }
            None => {
                let devices: IMMDeviceEnumerator =
                    CoCreateInstance(&MMDeviceEnumerator, None, CLSCTX_ALL)?;
                let device = devices.GetDefaultAudioEndpoint(eRender, eConsole)?;
                let client: IAudioClient = device.Activate(CLSCTX_ALL, None)?;
                let mix = client.GetMixFormat()?;
                let format = mix.read_unaligned();
                let mut tag = format.wFormatTag;
                if tag == FORMAT_EXTENSIBLE && format.cbSize >= 22 {
                    // the sub-format id starts with the real format
                    let ext = mix as *const WAVEFORMATEXTENSIBLE;
                    tag = std::ptr::addr_of!((*ext).SubFormat).read_unaligned().data1 as u16;
                }
                let bits = format.wBitsPerSample;
                let encoding =
                    if tag == FORMAT_FLOAT { Encoding::Float } else { Encoding::Int(bits) };
                let started = client.Initialize(
                    AUDCLNT_SHAREMODE_SHARED,
                    AUDCLNT_STREAMFLAGS_LOOPBACK,
                    5_000_000,
                    0,
                    mix,
                    None,
                );
                CoTaskMemFree(Some(mix as _));
                started?;
                (client, format, encoding)
            }
        };
        let reader = client.GetService()?;
        client.Start()?;
        Ok(Self {
            client,
            reader,
            channels: format.nChannels as usize,
            rate: format.nSamplesPerSec,
            encoding,
        })
    }

    unsafe fn record(&self, shared: &Shared) -> WinResult<()> {
        let start = monotonic();
        let out_channels = self.channels.clamp(1, 2);
        *shared.clip.lock().unwrap() =
            Clip { samples: Vec::new(), channels: out_channels, rate: self.rate };
        let mut frames_done = 0usize;
        let mut level = 0f32;
        while !shared.stop.load(Ordering::Relaxed) {
            thread::sleep(Duration::from_millis(10));
            let mut batch = Vec::new();
            loop {
                if self.reader.GetNextPacketSize()? == 0 {
                    break;
                }
                let (mut data, mut frames, mut flags) = (std::ptr::null_mut(), 0, 0);
                self.reader.GetBuffer(&mut data, &mut frames, &mut flags, None, None)?;
                let count = frames as usize * self.channels;
                if flags & AUDCLNT_BUFFERFLAGS_SILENT.0 as u32 != 0 || data.is_null() {
                    batch.resize(batch.len() + count, 0.0);
                } else {
                    self.decode(data, count, &mut batch);
                }
                self.reader.ReleaseBuffer(frames)?;
            }
            // Windows sends nothing while no app plays, so gaps are filled to keep time correct
            let got = batch.len() / self.channels;
            let expected = ((monotonic() - start) * self.rate as f64) as usize;
            let behind = expected.saturating_sub(frames_done + got);
            let gap = if behind > self.rate as usize / 4 { behind } else { 0 };
            if gap + got == 0 {
                continue;
            }
            frames_done += gap + got;
            let (mixed, _) = dsp::downmix(&batch, self.channels);
            let now = dsp::meter_level(dsp::rms(&mixed));
            level = if now > level { now } else { level * 0.85 + now * 0.15 };
            shared.level.store(level.to_bits(), Ordering::Relaxed);
            let mut clip = shared.clip.lock().unwrap();
            if clip.samples.len() < MAX_SECONDS * self.rate as usize * out_channels {
                let len = clip.samples.len();
                clip.samples.resize(len + gap * out_channels, 0.0);
                clip.samples.extend(mixed);
            }
        }
        Ok(())
    }

    unsafe fn decode(&self, data: *const u8, count: usize, out: &mut Vec<f32>) {
        let bytes = |width: usize| std::slice::from_raw_parts(data, count * width);
        match self.encoding {
            Encoding::Float => out.extend(
                bytes(4).as_chunks::<4>().0.iter().map(|b| f32::from_le_bytes([b[0], b[1], b[2], b[3]])),
            ),
            Encoding::Int(16) => out.extend(
                bytes(2).as_chunks::<2>().0.iter().map(|b| i16::from_le_bytes([b[0], b[1]]) as f32 / 32768.0),
            ),
            Encoding::Int(24) => out.extend(bytes(3).as_chunks::<3>().0.iter().map(|b| {
                (i32::from_le_bytes([0, b[0], b[1], b[2]]) >> 8) as f32 / 8_388_608.0
            })),
            Encoding::Int(32) => out.extend(bytes(4).as_chunks::<4>().0.iter().map(|b| {
                i32::from_le_bytes([b[0], b[1], b[2], b[3]]) as f32 / 2_147_483_648.0
            })),
            Encoding::Int(_) => out.resize(out.len() + count, 0.0),
        }
    }
}

impl Drop for Stream {
    fn drop(&mut self) {
        unsafe {
            let _ = self.client.Stop();
        }
    }
}

#[implement(IActivateAudioInterfaceCompletionHandler)]
struct Activated(mpsc::Sender<()>);

impl IActivateAudioInterfaceCompletionHandler_Impl for Activated_Impl {
    fn ActivateCompleted(
        &self,
        _: Ref<IActivateAudioInterfaceAsyncOperation>,
    ) -> windows::core::Result<()> {
        let _ = self.0.send(());
        Ok(())
    }
}

/** Opens the audio of one process and its children. Needs Windows 10 2004 or later. */
unsafe fn activate_process_loopback(pid: u32) -> WinResult<IAudioClient> {
    let mut params = AUDIOCLIENT_ACTIVATION_PARAMS {
        ActivationType: AUDIOCLIENT_ACTIVATION_TYPE_PROCESS_LOOPBACK,
        Anonymous: AUDIOCLIENT_ACTIVATION_PARAMS_0 {
            ProcessLoopbackParams: AUDIOCLIENT_PROCESS_LOOPBACK_PARAMS {
                TargetProcessId: pid,
                ProcessLoopbackMode: PROCESS_LOOPBACK_MODE_INCLUDE_TARGET_PROCESS_TREE,
            },
        },
    };
    // the blob points at `params`, so Windows must never free it
    let variant = ManuallyDrop::new(PROPVARIANT {
        Anonymous: PROPVARIANT_0 {
            Anonymous: ManuallyDrop::new(PROPVARIANT_0_0 {
                vt: VT_BLOB,
                Anonymous: PROPVARIANT_0_0_0 {
                    blob: BLOB {
                        cbSize: size_of_val(&params) as u32,
                        pBlobData: &mut params as *mut _ as *mut u8,
                    },
                },
                ..Default::default()
            }),
        },
    });
    let (tx, rx) = mpsc::channel();
    let handler: IActivateAudioInterfaceCompletionHandler = Activated(tx).into();
    let operation = ActivateAudioInterfaceAsync(
        VIRTUAL_AUDIO_DEVICE_PROCESS_LOOPBACK,
        &IAudioClient::IID,
        Some(&*variant),
        &handler,
    )?;
    let timed_out = || windows::core::Error::from(HRESULT(0x800705B4u32 as i32));
    rx.recv_timeout(Duration::from_secs(4)).map_err(|_| timed_out())?;
    let (mut status, mut client) = (HRESULT(0), None);
    operation.GetActivateResult(&mut status, &mut client)?;
    status.ok()?;
    client.ok_or_else(timed_out)?.cast()
}
