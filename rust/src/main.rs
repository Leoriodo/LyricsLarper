#![cfg_attr(not(debug_assertions), windows_subsystem = "windows")]

use eframe::egui::{Vec2, ViewportBuilder};
use lyricslarper::app::{icon_rgba, App, Options, MIN_SIZE, NORMAL_SIZE};
use lyricslarper::{log, win, APP_NAME};

const HELP: &str = "LyricsLarper: live song recognition with synced lyrics

  --demo                      start with a built-in example song
  --minimized                 start in the tray
  --duration <seconds>        listening time, 4 to 12
  --hotkey <keys>             for example \"ctrl+alt+s\"
  --clickthrough-hotkey <keys>
  --allow-multiple            allow a second copy to run
  --smoke-test                open, draw for two seconds and close
  --help";

fn main() {
    std::panic::set_hook(Box::new(|info| log!("panic: {info}")));
    let mut options = Options {
        demo: false,
        minimized: false,
        hotkey: None,
        clickthrough_hotkey: None,
        duration: None,
    };
    let (mut multiple, mut smoke) = (false, false);
    let mut args = std::env::args().skip(1);
    while let Some(arg) = args.next() {
        match arg.as_str() {
            "--demo" => options.demo = true,
            "--minimized" => options.minimized = true,
            "--hotkey" => options.hotkey = args.next(),
            "--clickthrough-hotkey" => options.clickthrough_hotkey = args.next(),
            "--duration" => options.duration = args.next().and_then(|v| v.parse().ok()),
            "--allow-multiple" => multiple = true,
            "--smoke-test" => (smoke, multiple, options.demo) = (true, true, true),
            "--help" | "-h" => return win::message(HELP),
            other => return win::message(&format!("Unknown option: {other}\n\n{HELP}")),
        }
    }
    let instance = if multiple {
        None
    } else {
        match win::Instance::claim() {
            Some(i) => Some(i),
            None => return, // the copy already running shows itself
        }
    };
    log!("{} starting", win::about());

    let viewport = ViewportBuilder::default()
        .with_title(APP_NAME)
        .with_app_id("LyricsLarper.Rust")
        .with_icon(icon_rgba(false))
        .with_inner_size(Vec2::from(NORMAL_SIZE))
        .with_min_inner_size(Vec2::from(MIN_SIZE))
        .with_decorations(false)
        .with_transparent(true)
        .with_resizable(true)
        .with_visible(!options.minimized);
    let native = eframe::NativeOptions { viewport, centered: true, ..Default::default() };
    let result = eframe::run_native(
        APP_NAME,
        native,
        Box::new(move |cc| {
            if smoke {
                let ctx = cc.egui_ctx.clone();
                std::thread::spawn(move || {
                    std::thread::sleep(std::time::Duration::from_secs(2));
                    log!("smoke test passed");
                    ctx.request_repaint();
                    std::process::exit(0);
                });
            }
            Ok(Box::new(App::new(cc, options, instance)))
        }),
    );
    if let Err(e) = result {
        log!("window failed: {e}");
        win::message(&format!("LyricsLarper could not open its window.\n\n{e}"));
    }
}
