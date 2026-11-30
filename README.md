<p align="center"><img src="docs/icon.svg" width="96" alt=""></p>

<h1 align="center">Playover</h1>

<p align="center"><b>Split any song into stems, then play over it.</b><br>
A practice studio for guitarists, bassists, drummers and singers, running entirely on your own computer.</p>

<p align="center"><b>English</b> · <a href="README.he.md">עברית</a></p>

![Playover: every stem on its own lane, a loop on the hard part, the metronome following the song](docs/screenshot.jpg)

Playover separates a song into vocals, drums, bass, guitar, keys and the rest, using open AI models
(Demucs and RoFormer). Then it gives you what you need to learn the song and play along: a mixer,
loops, slow-downs, a metronome that follows the drummer, a speed trainer, recording, a tuner and setlists.

No account, no subscription, no upload: your songs never leave your computer.

## What it does

**Separation**
- Several models to choose from by what you need: fast, balanced, maximum quality (RoFormer), separate guitar and keys, or just vocals and backing track
- **Try it on 30 seconds first**: hear how each model sounds on *your* song before separating the whole thing
- **Guitars by side**: split the guitar stem into left, center and right, so you can mute only the guitar you play
- **Lead and backing vocals**: split the vocals with a karaoke model
- Add songs from files, whole folders, or a link (YouTube, Google Drive, Dropbox, a direct file link)

**Practice**
- Mixer with mute, solo and level for every stem
- Loops by dragging, snapped to the beat
- Tempo from 50% to 150% and pitch in semitones, without hurting the sound
- **Speed trainer**: plays the loop again and again, a little faster each round
- Metronome that **follows the beats detected in the song** (or a fixed tempo), with count-in, odd meters and subdivisions
- Chords, key and BPM detected automatically, shown in the new key when you change pitch
- Lyrics transcribed from the vocal stem (Whisper) and synced to the song

**Recording and the rest**
- Record yourself over the song, with automatic latency calibration; every take becomes a channel in the mixer, with optional effects
- Built-in tuner (standard, drop, 7 and 8 strings, 4 and 5 string bass, chromatic)
- Setlists with per-song tempo, pitch and mix
- **Phone remote**: scan a QR code and control everything from your phone over Wi-Fi
- Keyboard shortcuts, Bluetooth foot pedals and MIDI controllers
- Export the mix (WAV, FLAC, MP3) or every stem in a ZIP, ready for a DAW
- Hebrew and English interface; press F1 for help on every part of the app

## Install (Windows 10/11)

1. Download `Playover-<version>.zip` from the [latest release](https://github.com/playover-app/playover/releases/latest) and extract it to a folder of your own, for example `C:\Playover`.
   Avoid the Desktop and Documents if they sync to OneDrive (the app offers to move itself if they do).
2. Double-click **`run.bat`**.

The first run downloads Python, PyTorch, the libraries and the separation engine **into the app's own folder**
(about 3 GB with NVIDIA GPU support). That happens once. After that, open Playover from the Start menu (setup asks whether to add a Desktop shortcut too).
Each AI model downloads the first time you use it.

**Requirements**: 64-bit Windows 10 or 11, about 6 GB of free disk space, 8 GB of RAM.
An NVIDIA GPU makes separation much faster but isn't required.

**Windows asks "Do you want to run this file?"** That's Windows being careful with any unsigned file from the internet.
To skip it, right-click the ZIP → Properties → tick **Unblock** before extracting. It only happens on the first run either way.

**Antivirus blocked the install?** The installer downloads Python and libraries and runs PowerShell scripts, which some antivirus
programs are suspicious of. All the code is here to read. Allow the Playover folder and run `run.bat` again.

### Moving and uninstalling

- **Moving**: you can move the folder anywhere, even to another drive. Run `run.bat` once from the new place and it updates itself and the shortcuts.
- **Uninstalling**: double-click **`uninstall.bat`**. It offers to keep your songs, removes the shortcuts and the phone remote's firewall rules, and deletes the folder. Nothing is left behind.

macOS and Linux versions are planned.

## Privacy

Everything runs locally. Playover sends nothing anywhere: no analytics, no telemetry, no account.
It only connects to the internet to download its own components and models, when you import a song from a link, and once a day to ask GitHub whether a new version is out (Help → About lets you turn that off). Updates install from Help → About: the download is checked against its published SHA-256 before anything is replaced, and your songs, settings and models are never touched.
The phone remote works only on Wi-Fi networks you have approved, so it is never open on a café or hotel network.

## Troubleshooting

- **Something got stuck or failed?** Every job (separation, vocal split, lyrics) has a log: the **Log** button in the separation panel,
  the link in the Lyrics tab, or click the percentage on the vocals channel while splitting. The last lines say what happened.
- **Running out of disk space?** The disk icon at the bottom of the library opens **Storage**: songs, pitch/tempo versions, models,
  and what you can safely clear.
- Reporting a bug? Please include the version (bottom of the library) and the log.

## Downloading from YouTube

Importing from YouTube is meant for personal use, with content you're allowed to download. Respect the rights of the artists
and the terms of the sites you use.

## License

Copyright © 2026 Nethanel Didi.

Playover is free software, released under the **GNU General Public License v3.0** (see [`LICENSE`](LICENSE)).
You may use, study, change and share it, as long as any version you distribute stays open source under the same license.

## Credits

Playover stands on the shoulders of excellent open-source projects. They are downloaded during setup, not included in this
repository, and each comes with its own license:

| Project | Used for |
|---|---|
| [Demucs](https://github.com/facebookresearch/demucs) (Meta) | stem separation |
| [python-audio-separator](https://github.com/nomadkaraoke/python-audio-separator) and the RoFormer / karaoke models by the community | high-quality and karaoke separation |
| [Whisper](https://github.com/openai/whisper) (OpenAI) | lyrics transcription |
| [pedalboard](https://github.com/spotify/pedalboard) (Spotify, GPL-3.0) | pitch, tempo and take effects |
| [librosa](https://github.com/librosa/librosa) | beats, key and chords |
| [FastAPI](https://github.com/fastapi/fastapi), [pywebview](https://github.com/r0x0r/pywebview) | the app itself |
| [yt-dlp](https://github.com/yt-dlp/yt-dlp), [FFmpeg](https://ffmpeg.org) | importing links, audio conversion |
| [uv](https://github.com/astral-sh/uv) | installing Python and the libraries |
| IBM Plex, Barlow, DSEG fonts (SIL Open Font License) | the interface |

The separation models are trained and published by their authors; check each model's terms before using its output commercially.
