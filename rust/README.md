# LyricsLarper for Rust

A Windows app that names the song your PC is playing and shows its lyrics in time with the music.
It is a rewrite in Rust of [LyricsLarper](https://github.com/Leoriodo/LyricsLarper) by Leoriodo
(MIT License). It needs no account, API key or Python.

## Start it

Build it first (see the end), then run `lyricslarper.exe`. It is one file and can live in any folder. Play a song and press
**Ctrl + Alt + S**, or click **Spot**. Closing the window keeps the app in the tray. To quit,
right-click the tray icon.

| To do this | Do that |
| --- | --- |
| Spot a song, or stop listening | Ctrl + Alt + S |
| Open or close the small overlay | The small-window button at the top, or the tray menu |
| Let mouse clicks pass through the overlay | Ctrl + Alt + T |
| Play or pause | Space |
| Shift the lyrics half a second (hold Shift for a tenth) | Left and right arrows |
| Jump to a line, or mark it as playing now | Click the line |
| Use your own lyrics | Drop an `.lrc` file on the window |

The global hotkeys can be changed in Settings. Four more are off until you set them:
the overlay, play or pause, and moving the lyrics half a second back or ahead.

## How it finds songs

When one player (Spotify, a browser with YouTube, and so on) tells Windows what it is playing, the app
checks that with LRCLIB, a public lyrics site, and shows the lyrics at the player's own position. This
takes well under a second. A video is only trusted when its length fits the song.

The app starts listening at the same moment, in case the player cannot name the song:

1. It records what the PC plays, either everything or one app. It never uses the microphone.
2. It makes a sound fingerprint on the PC and sends only that to Shazam.
3. If Shazam has no answer, a speech model on the PC writes down the sung words, and those words are
   looked up. This helps with songs played by Discord bots. The model downloads on first use:
   967 MB for Best, 290 MB for Balanced, 151 MB for Fast. It leaves memory after 30 seconds without
   use. **Match by sung words** in Settings turns this step off.
4. Lyrics come from LRCLIB, then NetEase, then lyrics.ovh.

The lyrics pause, skip and jump together with the player.

## In games

Turn on **Overlay in games** in Settings and add your games. The overlay opens at its own place when
the game comes to the front and closes after it. It does not take the keyboard from the game. Games
in exclusive full screen hide other windows, so use a borderless window there.

## Your data

Settings, history, saved lyrics, the speech model and the log are in the LyricsLarper folder of
`%LOCALAPPDATA%`.
Set `LYRICSLARPER_DATA` to use another folder.

## Options

`--demo`, `--minimized`, `--duration <4 to 12>`, `--hotkey "<ctrl>+<alt>+s"`,
`--clickthrough-hotkey "<ctrl>+<alt>+t"`, `--allow-multiple`, `--smoke-test`, `--help`

## Not in this version yet

These parts of the Python app are missing: updating itself, the shortcut entries in the tray menu,
the theme's Reset button, Shazam links in the history, and the buttons on the in-app banner.

## Build it

```
cargo test
cargo build --release
```

The program appears in the target/release folder.
The build needs the `x86_64-pc-windows-gnu` toolchain and a MinGW-w64 GCC. It takes several minutes,
because the release settings favour a small program.
