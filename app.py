"""
Playover - split any song into stems, then play over it.
Copyright (C) 2026 Nethanel Didi

This program is free software: you can redistribute it and/or modify it under the terms of the
GNU General Public License as published by the Free Software Foundation, either version 3 of the
License, or (at your option) any later version.

This program is distributed in the hope that it will be useful, but WITHOUT ANY WARRANTY; without
even the implied warranty of MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE. See the GNU
General Public License (the LICENSE file) for more details.

Run:   python app.py      (or run.bat on Windows)
"""
import importlib.util
import json
import os
import queue
import re
import shutil
import subprocess
import sys
import threading
import time
import urllib.request
import uuid
import webbrowser
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import numpy as np
import soundfile as sf
from fastapi import Body, FastAPI, File, Form, HTTPException, UploadFile
from fastapi.responses import FileResponse, Response
from pydantic import BaseModel

VERSION = "0.9.1"
BASE = Path(__file__).resolve().parent
for _k in [k for k in os.environ if k.startswith("STEM_STUDIO_")]:     # the app's old name
    os.environ.setdefault("PLAYOVER_" + _k[12:], os.environ[_k])
LIB = BASE / "library"
STATIC = BASE / "static"
LIB.mkdir(exist_ok=True)

# Everything the app downloads stays inside its own folder, so deleting the folder (or running
# uninstall.bat) removes all of it. The libraries underneath (PyTorch, Whisper, yt-dlp, Hugging Face,
# Deno) would otherwise drop multi-GB caches into the user's profile. Child processes inherit these.
CACHE = BASE / ".cache"
for _k, _v in {"TORCH_HOME": BASE / "models" / "torch", "XDG_CACHE_HOME": CACHE,
               "HF_HOME": CACHE / "huggingface", "DENO_DIR": CACHE / "deno",
               "NUMBA_CACHE_DIR": CACHE / "numba", "MPLCONFIGDIR": CACHE / "matplotlib"}.items():
    os.environ.setdefault(_k, str(_v))

HOST, PORT = "127.0.0.1", int(os.environ.get("PLAYOVER_PORT", "8000"))

MODELS = ("htdemucs", "htdemucs_ft", "htdemucs_6s", "hdemucs_mmi", "mdx_extra", "rf_sw", "rf_max")
ROFORMER = {"rf_sw": "sw", "rf_max": "max"}            # model id -> roformer_job.py mode
MODELS_DIR = Path(os.environ.get("PLAYOVER_MODELS", str(BASE / "models")))
AUDIO_EXT = {".mp3", ".wav", ".flac", ".m4a", ".mp4", ".aac", ".ogg", ".opus",
             ".aif", ".aiff", ".wma"}
STEM_ORDER = ["vocals", "drums", "bass", "guitar", "piano", "other", "no_vocals"]
SPLIT_PARTS = ("l", "c", "r")

def ensure_ffmpeg() -> str | None:
    """RoFormer (audio-separator) refuses to start without an `ffmpeg` command, and Demucs needs it for
    some formats. If the computer has none, use the copy bundled with the imageio-ffmpeg package:
    put it in ./bin as "ffmpeg(.exe)" and add that folder to PATH (child processes inherit PATH)."""
    exe_name = "ffmpeg.exe" if os.name == "nt" else "ffmpeg"
    local = BASE / "bin" / exe_name
    if local.exists():
        os.environ["PATH"] = str(local.parent) + os.pathsep + os.environ.get("PATH", "")
        return str(local)
    found = shutil.which("ffmpeg")
    if found:
        return found
    try:
        import imageio_ffmpeg
        src = Path(imageio_ffmpeg.get_ffmpeg_exe())
    except Exception:
        return None
    try:
        local.parent.mkdir(exist_ok=True)
        tmp = local.with_suffix(".tmp")
        shutil.copy2(src, tmp)
        os.chmod(tmp, 0o755)
        os.replace(tmp, local)
    except Exception:
        return None
    os.environ["PATH"] = str(local.parent) + os.pathsep + os.environ.get("PATH", "")
    return str(local)


FFMPEG = ensure_ffmpeg()
_scripts = Path(sys.executable).parent
if str(_scripts) not in os.environ.get("PATH", ""):
    os.environ["PATH"] = str(_scripts) + os.pathsep + os.environ.get("PATH", "")

meta_lock = threading.Lock()
render_locks: dict[str, threading.Lock] = {}
class JobQueue:
    """FIFO, except put(..., front=True) jumps ahead (30-second previews must not wait behind whole songs)."""

    def __init__(self):
        import itertools
        self.pq, self.n = queue.PriorityQueue(), itertools.count()

    def put(self, item, front: bool = False):
        self.pq.put((0 if front else 1, next(self.n), item))

    def get(self):
        return self.pq.get()[2]


job_q = JobQueue()
current = {"sid": None, "proc": None, "kind": None, "log": None}
LOG_NAMES = {"sep": "separate", "analyze": "analyze", "lyrics": "lyrics", "karaoke": "karaoke", "preview": "preview"}


def job_log_path(kind: str, sid: str) -> Path:
    if kind == "preview":
        return LIB / "_previews" / f"{sid}.log"
    return LIB / sid / "logs" / f"{LOG_NAMES.get(kind, kind)}.log"


# --------------------------------------------------------------------------- meta
def song_dir(sid: str) -> Path:
    if not re.fullmatch(r"[0-9a-f]{12}", sid or ""):
        raise HTTPException(404, "song not found")
    return LIB / sid


def load_meta(sid: str) -> dict:
    p = song_dir(sid) / "meta.json"
    if not p.exists():
        raise HTTPException(404, "song not found")
    with meta_lock:
        return json.loads(p.read_text(encoding="utf-8"))


def save_meta(meta: dict) -> None:
    d = LIB / meta["id"]
    if not d.exists():
        return
    tmp = d / "meta.json.tmp"
    with meta_lock:
        tmp.write_text(json.dumps(meta, ensure_ascii=False, indent=1), encoding="utf-8")
        os.replace(tmp, d / "meta.json")


def update(sid: str, **kw) -> dict | None:
    try:
        m = load_meta(sid)
    except HTTPException:
        return None
    m.update(kw)
    save_meta(m)
    return m


# --------------------------------------------------------------------------- tags
def read_tags(path: Path, d: Path) -> dict:
    out = {"tags": {}, "cover": None, "duration": None, "bitrate": None, "source_rate": None}
    try:
        from mutagen import File as MFile
    except ImportError:
        return out
    try:
        easy = MFile(path, easy=True)
        if easy is not None:
            if easy.tags:
                for k in ("title", "artist", "album", "albumartist", "date", "genre",
                          "tracknumber", "composer"):
                    try:
                        v = easy.tags.get(k)
                    except Exception:
                        v = None
                    if v:
                        out["tags"][k] = str(v[0]).strip()
            info = getattr(easy, "info", None)
            if info is not None:
                out["duration"] = round(float(getattr(info, "length", 0) or 0), 2) or None
                br = getattr(info, "bitrate", None)
                out["bitrate"] = int(br) if br else None
                out["source_rate"] = getattr(info, "sample_rate", None)
    except Exception:
        pass
    # cover art
    try:
        full = MFile(path)
        data = mime = None
        tags = getattr(full, "tags", None)
        if tags is not None and hasattr(tags, "getall"):           # ID3 (mp3, wav, aiff)
            pics = tags.getall("APIC")
            if pics:
                pics.sort(key=lambda p: 0 if getattr(p, "type", 0) == 3 else 1)
                data, mime = pics[0].data, pics[0].mime
        if data is None and getattr(full, "pictures", None):       # FLAC
            data, mime = full.pictures[0].data, full.pictures[0].mime
        if data is None and tags is not None and "covr" in tags:   # MP4 / M4A
            c = tags["covr"][0]
            data = bytes(c)
            mime = "image/png" if getattr(c, "imageformat", 13) == 14 else "image/jpeg"
        if data:
            mime = mime if mime and mime.startswith("image/") else "image/jpeg"
            (d / "cover.img").write_bytes(data)
            out["cover"] = mime
    except Exception:
        pass
    return out


# --------------------------------------------------------------------------- analysis
NOTE_NAMES = ["C", "C#", "D", "Eb", "E", "F", "F#", "G", "Ab", "A", "Bb", "B"]
KK_MAJOR = np.array([6.35, 2.23, 3.48, 2.33, 4.38, 4.09, 2.52, 5.19, 2.39, 3.66, 2.29, 2.88])
KK_MINOR = np.array([6.33, 2.68, 3.52, 5.38, 2.60, 3.53, 2.54, 4.75, 3.98, 2.69, 3.34, 3.17])


ANALYSIS_VERSION = 2
CHORD_QUALITIES = {"": (0, 4, 7), "m": (0, 3, 7), "5": (0, 7)}


def detect_chords(y_harm, y_bass, beats, sr, duration) -> list[dict]:
    """Beat-synchronous chord recognition: chroma template matching + Viterbi smoothing.
    Recognises major, minor and power chords ("5"), plus N (no chord)."""
    import librosa
    hop = 2048
    C = librosa.feature.chroma_cqt(y=y_harm, sr=sr, hop_length=hop, bins_per_octave=36)
    rms = librosa.feature.rms(y=y_harm, frame_length=hop * 2, hop_length=hop)[0]
    Cb = None
    if y_bass is not None:
        Cb = librosa.feature.chroma_cqt(y=y_bass, sr=sr, hop_length=hop,
                                        fmin=librosa.note_to_hz("C1"), n_octaves=4)
    T = C.shape[1]
    # segment boundaries: beats (or a 0.5 s grid when no beats), always covering the song
    times = [b for b in beats if 0 < b < duration] if len(beats) >= 4 else list(np.arange(0.5, duration, 0.5))
    bounds = np.unique(np.clip(librosa.time_to_frames([0.0] + times, sr=sr, hop_length=hop), 0, T))
    bounds = np.append(bounds, T)
    seg_t = librosa.frames_to_time(bounds, sr=sr, hop_length=hop)
    seg_t[-1] = duration
    n = len(bounds) - 1
    if n <= 0:
        return []

    def sync(M):
        out = np.zeros((M.shape[0], n))
        for i in range(n):
            a, b = bounds[i], max(bounds[i] + 1, bounds[i + 1])
            out[:, i] = np.median(M[:, a:b], axis=1)
        return out

    S = sync(C)
    E = np.array([float(np.mean(rms[bounds[i]:max(bounds[i] + 1, bounds[i + 1])])) for i in range(n)])
    Sb = sync(Cb) if Cb is not None else None

    labels = [(r, q) for r in range(12) for q in CHORD_QUALITIES]
    tmpl = np.zeros((len(labels), 12))
    for k, (r, q) in enumerate(labels):
        for iv in CHORD_QUALITIES[q]:
            tmpl[k, (r + iv) % 12] = 1.0
        tmpl[k, r] += 0.3                      # the root is usually the strongest note
        tmpl[k] /= np.linalg.norm(tmpl[k])
    Sn = S / (np.linalg.norm(S, axis=0, keepdims=True) + 1e-9)
    score = tmpl @ Sn                          # (labels, n) cosine similarity
    if Sb is not None:                         # bass note supports the root
        Sbn = Sb / (Sb.max(axis=0, keepdims=True) + 1e-9)
        roots = np.array([r for r, _ in labels])
        score = score + 0.18 * Sbn[roots, :]
    qual = np.array([q for _, q in labels])
    # A power chord should only win when there is no third. A minor third is strong evidence
    # against it; a major third much less so, because distortion itself creates one (5th harmonic).
    for k, (r, q) in enumerate(labels):
        if q == "5":
            score[k] -= 0.03 + 0.55 * Sn[(r + 3) % 12] + 0.12 * Sn[(r + 4) % 12]

    # N (no chord) state for quiet passages
    thr = np.percentile(E, 90) * 0.06 if np.any(E > 0) else 0
    quiet = E < thr
    score_n = np.where(quiet, 2.0, 0.35)
    score = np.vstack([score, score_n[None, :]])
    K = score.shape[0]

    # Viterbi: emission = beta * score, constant switch penalty
    beta, switch = 12.0, 2.2
    dp = beta * score[:, 0].copy()
    back = np.zeros((K, n), dtype=np.int32)
    for i in range(1, n):
        best_prev = int(np.argmax(dp))
        stay = dp
        move = dp[best_prev] - switch
        choose_move = move > stay
        back[:, i] = np.where(choose_move, best_prev, np.arange(K))
        dp = np.where(choose_move, move, stay) + beta * score[:, i]
    path = np.zeros(n, dtype=np.int32)
    path[-1] = int(np.argmax(dp))
    for i in range(n - 1, 0, -1):
        path[i - 1] = back[path[i], i]

    out = []
    for i, k in enumerate(path):
        r, q = (labels[k] if k < len(labels) else (-1, "N"))
        if out and out[-1]["r"] == r and out[-1]["q"] == q:
            out[-1]["e"] = round(float(seg_t[i + 1]), 3)
        else:
            out.append({"t": round(float(seg_t[i]), 3), "e": round(float(seg_t[i + 1]), 3), "r": int(r), "q": q})
    return out


def analyze(stems_dir: Path, stems: list[str]) -> dict:
    import librosa
    sr = 22050

    def mix(names):
        y = None
        for n in names:
            a, _ = librosa.load(str(stems_dir / f"{n}.flac"), sr=sr, mono=True)
            if y is None:
                y = a
            else:
                k = min(len(y), len(a))
                y = y[:k] + a[:k]
        return y

    stems = [s for s in stems if not s.startswith("take_")]
    non_vocal = [s for s in stems if s != "vocals"]
    rhythm = ["drums"] if "drums" in stems else non_vocal
    harmony = [s for s in non_vocal if s != "drums"] or non_vocal

    # ---- tempo / beats
    yr = mix(rhythm)
    duration = len(yr) / sr
    onset = librosa.onset.onset_strength(y=yr, sr=sr)
    tempo, beats = librosa.beat.beat_track(onset_envelope=onset, sr=sr, units="time")
    beats = np.asarray(beats, dtype=float)
    if len(beats) >= 8:
        # least-squares fit over all beats: far more precise than one frame-quantised interval
        slope = np.polyfit(np.arange(len(beats)), beats, 1)[0]
        bpm = 60.0 / float(slope)
    elif len(beats) >= 2:
        bpm = 60.0 / float(np.median(np.diff(beats)))
    else:
        bpm = float(np.atleast_1d(tempo)[0])

    # ---- key (Krumhansl-Kessler on harmonic chroma)
    yh = librosa.effects.harmonic(mix(harmony))
    chroma = librosa.feature.chroma_cqt(y=yh, sr=sr)
    prof = chroma.mean(axis=1)
    scores = []
    for i in range(12):
        scores.append((float(np.corrcoef(prof, np.roll(KK_MAJOR, i))[0, 1]), i, "major"))
        scores.append((float(np.corrcoef(prof, np.roll(KK_MINOR, i))[0, 1]), i, "minor"))
    scores.sort(reverse=True)
    best, second = scores[0], scores[1]

    # ---- chords
    try:
        y_bass = mix(["bass"]) if "bass" in stems else None
        chords = detect_chords(yh, y_bass, beats, sr, duration)
    except Exception as e:
        print("chord detection failed:", e)
        chords = []

    return {
        "v": ANALYSIS_VERSION,
        "bpm": round(bpm, 2),
        "beats": [round(float(b), 3) for b in beats],
        "key_root": best[1],
        "key_mode": best[2],
        "key": f"{NOTE_NAMES[best[1]]} {best[2]}",
        "key_confidence": round(best[0], 3),
        "key_alt": f"{NOTE_NAMES[second[1]]} {second[2]}",
        "chords": chords,
    }


# --------------------------------------------------------------------------- separation
def console_python() -> str:
    exe = Path(sys.executable)
    if exe.name.lower() == "pythonw.exe" and (exe.parent / "python.exe").exists():
        return str(exe.parent / "python.exe")
    return sys.executable


def run_proc(cmd: list[str], on_line) -> list[str]:
    """Run a child process, feed every output line (split on \\r and \\n) to on_line,
    return the last non-progress lines. Raises on a non-zero exit code."""
    env = dict(os.environ, PYTHONIOENCODING="utf-8", PYTHONUNBUFFERED="1")
    flags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                            env=env, cwd=str(BASE), creationflags=flags)
    current["proc"] = proc
    log = current.get("log")
    if log:
        log.write("$ " + " ".join(cmd) + "\n")
    last_prog = [0.0]

    def to_log(line):
        if not log:
            return
        if re.search(r"\d{1,3}%\|", line):          # progress bars: one line a second is enough
            now = time.time()
            if now - last_prog[0] < 1.0:
                return
            last_prog[0] = now
        try:
            log.write(time.strftime("%H:%M:%S ") + line + "\n")
        except Exception:
            pass

    tail: list[str] = []
    buf = ""
    while True:
        chunk = proc.stdout.read1(2048)
        if not chunk:
            break
        buf += chunk.decode("utf-8", errors="replace")
        parts = re.split(r"[\r\n]", buf)
        buf = parts.pop()
        for line in parts:
            line = line.strip()
            if line:
                to_log(line)
            if line and not on_line(line):
                tail.append(line)
                tail = tail[-20:]
    rc = proc.wait()
    current["proc"] = None
    if log:
        log.write(time.strftime("%H:%M:%S ") + f"exit code {rc}\n")
    if rc != 0:
        errs = [l for l in tail if re.match(r"^[A-Za-z_.]*(Error|Exception|Exit)\b", l)]
        head = errs[-1] if errs else (tail[-1] if tail else "")
        hint = ""
        if "WinError 2" in head or "No such file or directory: 'ffmpeg'" in head:
            hint = "\nכנראה חסר ffmpeg. הרץ את install.bat, או התקן אותו עם: winget install ffmpeg"
        raise RuntimeError("(קוד %s): %s%s\n\n%s" % (rc, head, hint, "\n".join(tail[-10:])))
    return tail


def run_demucs(sid: str, cmd: list[str], shifts: int, report=None) -> None:
    report = report or (lambda **kw: update(sid, **kw))
    st = {"n_models": 1, "bars": 0, "last": 0, "write": 0.0}

    def on_line(line):
        m = re.search(r"bag of (\d+) models", line)
        if m:
            st["n_models"] = int(m.group(1))
        m = re.search(r"(\d{1,3})%\|", line)
        if not m:
            return False
        pct = int(m.group(1))
        if pct < st["last"]:
            st["bars"] += 1
        st["last"] = pct
        total = st["n_models"] * max(1, shifts)
        now = time.time()
        if now - st["write"] > 0.7:
            st["write"] = now
            report(progress=round(min(0.99, (st["bars"] + pct / 100) / total), 3),
                   stage=f"מפריד… שלב {min(st['bars'] + 1, total)} מתוך {total}")
        return True

    try:
        run_proc(cmd, on_line)
    except RuntimeError as e:
        raise RuntimeError("Demucs נכשל " + str(e))


def run_roformer(sid: str, cmd: list[str], report=None) -> None:
    report = report or (lambda **kw: update(sid, **kw))
    st = {"stage": 1, "stages": 1, "label": "", "last": 0, "write": 0.0}

    def on_line(line):
        m = re.match(r"STAGE (\d+)/(\d+) (.*)", line)
        if m:
            st.update(stage=int(m.group(1)), stages=int(m.group(2)), label=m.group(3), last=0)
            report(stage=f"טוען {st['label']}…", progress=round((st["stage"] - 1) / st["stages"], 3))
            return True
        if line.startswith("STEMS"):
            return True
        if line.startswith("NOTE "):
            report(stage=line[5:].strip())
            return True
        m = re.search(r"(\d{1,3})%\|", line)
        if not m:
            return False
        pct = int(m.group(1))
        now = time.time()
        if now - st["write"] > 0.7:
            st["write"] = now
            if "iB" in line or "B/s" in line:          # model download
                report(stage=f"מוריד את {st['label']} (פעם ראשונה בלבד)… {pct}%" if pct < 100 else f"טוען {st['label']}…")
            else:
                prog = (st["stage"] - 1 + pct / 100) / st["stages"]
                step = f" · שלב {st['stage']} מתוך {st['stages']}" if st["stages"] > 1 else ""
                report(progress=round(min(0.99, prog), 3),
                       stage=f"מפריד עם {st['label']}{step}" if pct < 100 else "מסיים את ההפרדה…")
        return True

    try:
        run_proc(cmd, on_line)
    except RuntimeError as e:
        raise RuntimeError("RoFormer נכשל " + str(e))


def process(sid: str) -> None:
    d = LIB / sid
    if not (d / "meta.json").exists():
        return
    m = load_meta(sid)
    if m.get("source_url") and not (m.get("source_file") and (d / m["source_file"]).is_file()):
        fetch_source(sid)
        if not (d / "meta.json").exists():
            return
        m = load_meta(sid)
    src = d / m["source_file"]
    shifts = int(m.get("shifts", 1))
    update(sid, status="separating", progress=0, stage="טוען מודל…", error=None,
           started_at=time.time(), finished_at=None)

    out = d / "_demucs"
    shutil.rmtree(out, ignore_errors=True)
    if m["model"] in ROFORMER:
        if importlib.util.find_spec("audio_separator") is None:
            raise RuntimeError("מנוע RoFormer לא מותקן. הרץ את install.bat")
        mode = "vocals" if m.get("two_stems") else ROFORMER[m["model"]]
        run_roformer(sid, [console_python(), str(BASE / "roformer_job.py"), str(src),
                           str(out / m["model"]), mode, str(MODELS_DIR)])
        if not d.exists():
            return
        return finish_separation(sid, d, m, out)
    cmd = [console_python(), "-m", "demucs", "-n", m["model"],
           "--shifts", str(shifts), "--overlap", "0.5" if shifts > 1 else "0.25",
           "--float32", "-o", str(out), "--filename", "{stem}.{ext}"]
    if m.get("two_stems"):
        cmd += ["--two-stems", "vocals"]
    if os.environ.get("PLAYOVER_DEVICE"):
        cmd += ["-d", os.environ["PLAYOVER_DEVICE"]]
    if os.environ.get("PLAYOVER_SEGMENT"):
        cmd += ["--segment", os.environ["PLAYOVER_SEGMENT"]]
    cmd.append(str(src))
    run_demucs(sid, cmd, shifts)
    if not d.exists():
        return
    finish_separation(sid, d, m, out)


def finish_separation(sid: str, d: Path, m: dict, out: Path) -> None:
    wavs = sorted((out / m["model"]).glob("*.wav"))
    if not wavs:
        raise RuntimeError("ההפרדה הסתיימה אבל לא נמצאו קבצי ערוצים")
    update(sid, progress=1, stage="שומר ערוצים…")

    # FLAC is integer-only: scale all stems by one common factor if they exceed 0 dBFS,
    # and remember the factor so playback restores the original level exactly.
    datas, sr = {}, 44100
    for w in wavs:
        a, sr = sf.read(str(w), dtype="float32", always_2d=True)
        datas[w.stem] = a
    peak = max(float(np.max(np.abs(a))) for a in datas.values()) or 1.0
    scale = 0.999 / peak if peak > 0.999 else 1.0
    stems_dir = d / "stems"
    shutil.rmtree(stems_dir, ignore_errors=True)
    stems_dir.mkdir()
    for name, a in datas.items():
        sf.write(str(stems_dir / f"{name}.flac"), a * scale, sr, subtype="PCM_24")
    shutil.rmtree(out, ignore_errors=True)
    stems = sorted(datas, key=lambda s: STEM_ORDER.index(s) if s in STEM_ORDER else 99)
    length = len(next(iter(datas.values()))) / sr
    del datas

    shutil.rmtree(d / "renders", ignore_errors=True)
    update(sid, stems=stems, split={}, sample_rate=sr, stem_gain=round(1 / scale, 6),
           duration=round(length, 2), status="analyzing", stage="מזהה BPM וסולם…")
    try:
        analysis = analyze(stems_dir, stems)
    except Exception as e:  # analysis is a bonus - never lose the stems over it
        analysis = {"error": str(e)}
    m = load_meta(sid)
    update(sid, analysis=analysis, status="ready", stage="", progress=1,
           finished_at=time.time(), took=round(time.time() - (m.get("started_at") or time.time()), 1))


def reanalyze(sid: str) -> None:
    d = LIB / sid
    if not (d / "meta.json").exists():
        return
    m = load_meta(sid)
    if m.get("status") != "ready":
        return
    analysis = analyze(d / "stems", m["stems"])
    update(sid, analysis=analysis, reanalyzing=False)


def run_lyrics(sid: str, params: dict) -> None:
    d = LIB / sid
    if not (d / "meta.json").exists():
        return
    m = load_meta(sid)
    vocals = d / "stems" / "vocals.flac"
    if not vocals.exists():
        raise RuntimeError("אין ערוץ שירה לשיר הזה")
    update(sid, lyrics_status="running", lyrics_progress=0, lyrics_stage="טוען מודל…",
           lyrics_error=None, lyrics_started=time.time())
    out = d / "lyrics.tmp.json"
    st = {"write": 0.0}

    def on_line(line):
        m_ = re.search(r"(\d{1,3})%\|", line)
        if not m_:
            return line.startswith("DEVICE")
        now = time.time()
        if now - st["write"] > 0.7:
            st["write"] = now
            stage = "מוריד מודל (פעם ראשונה בלבד)…" if "B/s" in line or "iB" in line else "מתמלל…"
            update(sid, lyrics_progress=round(int(m_.group(1)) / 100, 3), lyrics_stage=stage)
        return True

    cmd = [console_python(), str(BASE / "lyrics_job.py"), str(vocals), str(out),
           params.get("model", "turbo"), params.get("language", "auto")]
    try:
        run_proc(cmd, on_line)
    except RuntimeError as e:
        raise RuntimeError("התמלול נכשל " + str(e))
    if not d.exists():
        return
    os.replace(out, d / "lyrics.json")
    update(sid, lyrics_status="ready", lyrics_progress=1, lyrics_stage="",
           lyrics_took=round(time.time() - (load_meta(sid).get("lyrics_started") or time.time()), 1))


def worker() -> None:
    while True:
        kind, sid, params = job_q.get()
        current["sid"], current["kind"] = sid, kind
        try:
            lp = job_log_path(kind, sid)
            lp.parent.mkdir(parents=True, exist_ok=True)
            current["log"] = open(lp, "w", encoding="utf-8", buffering=1)
            current["log"].write(time.strftime("%Y-%m-%d %H:%M:%S ") + f"{kind} started · Playover {VERSION}\n")
        except Exception:
            current["log"] = None
        try:
            if kind == "sep":
                process(sid)
            elif kind == "analyze":
                reanalyze(sid)
            elif kind == "lyrics":
                run_lyrics(sid, params or {})
            elif kind == "preview":
                run_preview(sid, params or {})
            elif kind == "karaoke":
                run_karaoke(sid)
        except Exception as e:
            if current.get("log"):
                import traceback
                current["log"].write(time.strftime("%H:%M:%S ") + "FAILED\n" + traceback.format_exc())
            if kind == "preview":
                if sid in PREVIEW:
                    PREVIEW[sid].update(status="error", error=str(e), stage="")
            elif kind == "karaoke":
                if (LIB / sid).exists():
                    update(sid, kara_status="error", kara_error=str(e), kara_stage="")
            elif (LIB / sid).exists():
                if kind == "sep":
                    update(sid, status="error", error=str(e), stage="")
                elif kind == "lyrics":
                    update(sid, lyrics_status="error", lyrics_error=str(e), lyrics_stage="")
                else:
                    update(sid, reanalyzing=False, analysis_error=str(e))
        finally:
            if current.get("log"):
                try:
                    current["log"].write(time.strftime("%H:%M:%S ") + "done\n")
                    current["log"].close()
                except Exception:
                    pass
            current["sid"] = None
            current["kind"] = None
            current["proc"] = None
            current["log"] = None


# --------------------------------------------------------------------------- app
app = FastAPI(title="Playover")


def public(m: dict, full: bool = False) -> dict:
    m = dict(m)
    if not full and isinstance(m.get("analysis"), dict):
        m["analysis"] = {k: v for k, v in m["analysis"].items() if k != "beats"}
    return m


UI_LANGS = {"he": "rtl", "en": "ltr"}        # keep in step with LANGS in static/i18n.js


def system_lang() -> str:
    """The language Windows (or the OS) shows its own menus in: Hebrew -> "he", anything else -> "en"."""
    try:
        if os.name == "nt":
            import ctypes
            langid = ctypes.windll.kernel32.GetUserDefaultUILanguage()
            return "he" if (langid & 0x3FF) == 0x0D else "en"     # 0x0D = LANG_HEBREW
        import locale
        loc = (locale.getlocale()[0] or os.environ.get("LANG") or "").lower()
        return "he" if loc.startswith(("he", "iw", "hebrew")) else "en"
    except Exception:
        return "en"


def ui_lang() -> str:
    """The user's choice from the flag menu; until they make one, the system's language."""
    try:
        lang = json.loads(SETTINGS.read_text(encoding="utf-8")).get("lang")
    except Exception:
        lang = None
    return lang if lang in UI_LANGS else system_lang()


def page(name: str) -> Response:
    """Serve a UI page with the interface language baked in, so it renders in the
    right language and direction from the first paint."""
    html = (STATIC / name).read_text(encoding="utf-8")
    lang = ui_lang()
    html = html.replace('<html lang="he" dir="rtl">', f'<html lang="{lang}" dir="{UI_LANGS[lang]}">', 1)
    html = html.replace("<head>", f'<head>\n<script>window.SS_LANG="{lang}"</script>', 1)
    return Response(html, media_type="text/html; charset=utf-8", headers={"Cache-Control": "no-store"})


@app.get("/")
def index():
    return page("index.html")


@app.get("/i18n.js")
def i18n_js():
    return FileResponse(STATIC / "i18n.js", media_type="text/javascript", headers={"Cache-Control": "no-store"})


@app.get("/fonts/{name}")
def font(name: str):
    f = STATIC / "fonts" / Path(name).name
    if not f.is_file() or f.suffix != ".woff2":
        raise HTTPException(404)
    return FileResponse(f, media_type="font/woff2", headers={"Cache-Control": "max-age=31536000"})


_cuda: dict = {}


def cuda_available() -> bool:
    if "v" not in _cuda:
        try:
            import torch
            _cuda["v"] = bool(torch.cuda.is_available())
        except Exception:
            _cuda["v"] = False
    return _cuda["v"]


@app.get("/api/status")
def status():
    return {"now": time.time(), "demucs": importlib.util.find_spec("demucs") is not None,
            "pedalboard": importlib.util.find_spec("pedalboard") is not None,
            "whisper": importlib.util.find_spec("whisper") is not None,
            "lameenc": importlib.util.find_spec("lameenc") is not None,
            "roformer": importlib.util.find_spec("audio_separator") is not None,
            "ffmpeg": FFMPEG is not None,
            "cuda": cuda_available(), "python": sys.executable, "version": VERSION,
            "onedrive": in_onedrive(BASE)}


# --------------------------------------------------------------------------- settings
SETTINGS = BASE / "settings.json"


@app.get("/api/songs/{sid}/log/{kind}")
def get_job_log(sid: str, kind: str):
    """The last lines of a job's log (separation, karaoke split, lyrics...), for the log viewer."""
    if not re.fullmatch(r"[0-9a-f]{6,32}", sid) or kind not in LOG_NAMES:
        raise HTTPException(404)
    p = job_log_path(kind, sid)
    running = current.get("sid") == sid and current.get("kind") == kind
    if not p.exists():
        return {"text": "", "running": running}
    lines = p.read_text(encoding="utf-8", errors="replace").splitlines()
    return {"text": "\n".join(lines[-400:]), "running": running, "lines": len(lines)}


@app.get("/api/license")
def license_text():
    p = BASE / "LICENSE"
    return Response(p.read_text(encoding="utf-8") if p.exists() else "GNU General Public License v3.0",
                    media_type="text/plain; charset=utf-8")


# ---------------------------------------------------------------- updates
# Once a day (and on demand from the About screen) the app asks GitHub for the latest release. Nothing is
# sent except that request. "Update" downloads the release ZIP, checks its SHA-256 against the value GitHub
# publishes for it, and hands over to update.ps1, which swaps the program files after the app has closed.
# The songs, settings, Python environment and models are never touched.
REPO = "playover-app/playover"
REPO_URL = f"https://github.com/{REPO}"
UPDATE_DIR = CACHE / "update"
UPD = {"busy": False, "stage": "", "error": ""}


def version_tuple(v: str) -> tuple:
    nums = re.findall(r"\d+", v or "")
    return tuple(int(x) for x in nums[:3]) + (0,) * (3 - len(nums[:3]))


def fetch_latest_release() -> dict:
    req = urllib.request.Request(f"https://api.github.com/repos/{REPO}/releases/latest",
                                 headers={"Accept": "application/vnd.github+json", "User-Agent": f"Playover/{VERSION}"})
    with urllib.request.urlopen(req, timeout=10) as r:
        rel = json.loads(r.read().decode("utf-8"))
    asset = next((a for a in rel.get("assets", []) if re.fullmatch(r"Playover-[\w.\-]+\.zip", a.get("name", ""))), None)
    sha = ""
    if asset and str(asset.get("digest", "")).startswith("sha256:"):
        sha = asset["digest"].split(":", 1)[1].lower()
    if not sha:                      # fall back to the "SHA-256: ..." line in the release notes
        m = re.search(r"SHA-?256:?\s*`?([0-9a-fA-F]{64})", rel.get("body") or "")
        sha = m.group(1).lower() if m else ""
    return {"version": (rel.get("tag_name") or "").lstrip("vV"), "notes": rel.get("body") or "",
            "page": rel.get("html_url") or f"{REPO_URL}/releases/latest",
            "asset": asset.get("browser_download_url") if asset else None,
            "size": asset.get("size") if asset else None, "sha256": sha}


@app.get("/api/update/check")
def update_check(force: bool = False):
    f = CACHE / "update.json"
    data = None
    try:
        c = json.loads(f.read_text(encoding="utf-8"))
        if not force and time.time() - c.get("t", 0) < 24 * 3600 and c.get("for") == VERSION:
            data = c.get("data")
    except Exception:
        pass
    if data is None:
        try:
            data = fetch_latest_release()
        except Exception as e:
            return {"current": VERSION, "available": False, "error": str(e)[:200]}
        try:
            CACHE.mkdir(exist_ok=True)
            f.write_text(json.dumps({"t": time.time(), "for": VERSION, "data": data}), encoding="utf-8")
        except Exception:
            pass
    newer = version_tuple(data.get("version")) > version_tuple(VERSION)
    return {"current": VERSION, "available": newer, **data,
            "auto": bool(newer and os.name == "nt" and data.get("asset") and data.get("sha256")),
            "repo": REPO_URL}


@app.get("/api/update/status")
def update_status():
    return UPD


def run_update(info: dict) -> None:
    import hashlib, zipfile
    try:
        url = info["asset"]
        if not re.match(r"https://(github\.com|objects\.githubusercontent\.com|release-assets\.githubusercontent\.com)/", url):
            raise RuntimeError("unexpected download address")
        if UPDATE_DIR.exists():
            shutil.rmtree(UPDATE_DIR, ignore_errors=True)
        UPDATE_DIR.mkdir(parents=True, exist_ok=True)
        zpath = UPDATE_DIR / "update.zip"
        UPD.update(stage="download")
        h = hashlib.sha256()
        req = urllib.request.Request(url, headers={"User-Agent": f"Playover/{VERSION}"})
        with urllib.request.urlopen(req, timeout=60) as r, open(zpath, "wb") as out:
            while chunk := r.read(1 << 16):
                h.update(chunk)
                out.write(chunk)
        UPD.update(stage="verify")
        if h.hexdigest() != info["sha256"]:
            raise RuntimeError("the downloaded file doesn't match its published SHA-256 - not installing it")
        new = UPDATE_DIR / "new"
        with zipfile.ZipFile(zpath) as z:
            for n in z.namelist():           # no absolute paths or ".." in the archive
                if n.startswith(("/", "\\")) or ".." in Path(n).parts:
                    raise RuntimeError("unsafe path in the archive")
            z.extractall(new)
        root = new / "playover" if (new / "playover" / "app.py").exists() else new
        if not (root / "app.py").exists() or not (root / "update.ps1").exists():
            raise RuntimeError("the archive doesn't look like a Playover release")
        UPD.update(stage="restart")
        subprocess.Popen(["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(root / "update.ps1"),
                          "-AppDir", str(BASE), "-NewDir", str(root), "-WaitPid", str(os.getpid())],
                         creationflags=getattr(subprocess, "CREATE_NEW_CONSOLE", 0), cwd=str(UPDATE_DIR))
        time.sleep(1.5)
        shutdown()
    except Exception as e:
        UPD.update(busy=False, stage="error", error=str(e)[:300])


@app.post("/api/update/apply")
def update_apply():
    if UPD["busy"]:
        return UPD
    info = update_check()
    if not info.get("auto"):
        raise HTTPException(400, "automatic update isn't available - download it from the release page")
    if current.get("proc") is not None:
        raise HTTPException(409, "a separation is running - update when it finishes")
    UPD.update(busy=True, stage="start", error="")
    threading.Thread(target=run_update, args=(info,), daemon=True).start()
    return UPD


ALLOWED_LINKS = ("https://github.com/playover-app/",)


@app.post("/api/open-link")
def open_link(data: dict):
    url = str(data.get("url", ""))
    if not url.startswith(ALLOWED_LINKS):
        raise HTTPException(400, "not allowed")
    webbrowser.open(url)
    return {"ok": True}


@app.get("/api/settings")
def get_settings():
    try:
        return json.loads(SETTINGS.read_text(encoding="utf-8"))
    except Exception:
        return {}


@app.put("/api/settings")
def put_settings(data: dict):
    tmp = SETTINGS.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(tmp, SETTINGS)
    return {"ok": True}


@app.get("/api/songs")
def list_songs():
    out = []
    for p in LIB.glob("*/meta.json"):
        try:
            out.append(public(json.loads(p.read_text(encoding="utf-8"))))
        except Exception:
            pass
    out.sort(key=lambda m: m.get("added", 0), reverse=True)
    return out


@app.get("/api/songs/{sid}")
def get_song(sid: str):
    return public(load_meta(sid), full=True)


@app.post("/api/songs")
async def upload(file: UploadFile = File(...), model: str = Form("htdemucs_ft"),
                 shifts: int = Form(1), two_stems: bool = Form(False), folder: str = Form("")):
    ext = Path(file.filename or "").suffix.lower()
    if ext not in AUDIO_EXT:
        raise HTTPException(400, f"סוג קובץ לא נתמך: {ext or '?'}")
    if model not in MODELS:
        raise HTTPException(400, "מודל לא מוכר")
    shifts = max(1, min(10, int(shifts)))
    sid = uuid.uuid4().hex[:12]
    d = LIB / sid
    d.mkdir()
    dest = d / f"source{ext}"
    with dest.open("wb") as f:
        while chunk := await file.read(1 << 20):
            f.write(chunk)
    t = read_tags(dest, d)
    stem_name = Path(file.filename).stem
    size = dest.stat().st_size
    meta = {
        "id": sid, "filename": file.filename, "source_file": dest.name,
        "added": time.time(), "status": "queued", "progress": 0, "stage": "בתור",
        "error": None, "model": model, "shifts": shifts, "two_stems": bool(two_stems),
        "title": t["tags"].get("title") or stem_name, "tags": t["tags"],
        "cover": t["cover"], "duration": t["duration"], "bitrate": t["bitrate"],
        "source_rate": t["source_rate"], "format": ext.lstrip(".").upper(),
        "source_size": size, "folder": folder.strip().strip("/\\")[:300],
        "stems": [], "analysis": None,
    }
    save_meta(meta)
    job_q.put(("sep", sid, None))
    return public(meta)



# --------------------------------------------------------------------------- import from a link
def link_kind(url: str) -> str:
    from urllib.parse import urlparse
    host = (urlparse(url).hostname or "").lower()
    if host.endswith(("youtube.com", "youtu.be", "youtube-nocookie.com")):
        return "youtube"
    if host.endswith(("dropbox.com", "dropboxusercontent.com")):
        return "dropbox"
    if host.endswith(("drive.google.com", "docs.google.com", "drive.usercontent.google.com")):
        return "gdrive"
    return "direct"


def direct_link(url: str) -> str:
    """Turn share links into links that return the file itself."""
    from urllib.parse import parse_qs, urlencode, urlparse, urlunparse
    kind = link_kind(url)
    u = urlparse(url)
    if kind == "dropbox":
        q = parse_qs(u.query)
        q.pop("dl", None)
        q["dl"] = ["1"]
        return urlunparse(u._replace(query=urlencode(q, doseq=True)))
    if kind == "gdrive":
        m = re.search(r"/d/([A-Za-z0-9_-]{10,})", u.path) or re.search(r"(?:^|&)id=([A-Za-z0-9_-]{10,})", u.query)
        if not m:
            raise RuntimeError("לא הצלחתי לזהות את הקובץ בקישור של Google Drive")
        return f"https://drive.usercontent.google.com/download?id={m.group(1)}&export=download&confirm=t"
    return url


def http_download(sid: str, url: str, d: Path) -> tuple[Path, str]:
    import urllib.request
    from urllib.parse import unquote, urlparse
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) Playover"})
    with urllib.request.urlopen(req, timeout=30) as r:
        ctype = (r.headers.get("Content-Type") or "").lower()
        cd = r.headers.get("Content-Disposition") or ""
        name = ""
        m = re.search(r"filename\*=(?:UTF-8'')?([^;]+)", cd, re.I)
        if m:
            name = unquote(m.group(1).strip().strip('"'))
        else:
            m = re.search(r'filename="?([^";]+)"?', cd, re.I)
            if m:
                name = m.group(1).strip()
        if not name:
            name = unquote(Path(urlparse(r.geturl()).path).name) or "audio"
        ext = Path(name).suffix.lower()
        if ext not in AUDIO_EXT:
            if "text/html" in ctype:
                raise RuntimeError("הקישור מוביל לדף אינטרנט ולא לקובץ. ודא שהקובץ משותף ל\"כל מי שיש לו את הקישור\".")
            guess = {"audio/mpeg": ".mp3", "audio/wav": ".wav", "audio/x-wav": ".wav", "audio/flac": ".flac",
                     "audio/mp4": ".m4a", "audio/x-m4a": ".m4a", "audio/ogg": ".ogg", "audio/aac": ".aac"}
            ext = next((v for k, v in guess.items() if k in ctype), "")
            if not ext:
                raise RuntimeError(f"הקובץ בקישור הוא לא קובץ אודיו נתמך ({ctype or 'סוג לא ידוע'})")
            name = Path(name).stem + ext
        total = int(r.headers.get("Content-Length") or 0)
        if total > 600 * 1024 * 1024:
            raise RuntimeError("הקובץ גדול מדי (מעל 600MB)")
        dest = d / f"source{ext}"
        got, last = 0, 0.0
        with dest.open("wb") as f:
            while chunk := r.read(1 << 16):
                f.write(chunk)
                got += len(chunk)
                if got > 600 * 1024 * 1024:
                    raise RuntimeError("הקובץ גדול מדי (מעל 600MB)")
                if time.time() - last > 0.7:
                    last = time.time()
                    mb = got / 1048576
                    update(sid, progress=round(got / total, 3) if total else 0,
                           stage=f"מוריד… {mb:.1f} MB" + (f" מתוך {total / 1048576:.1f}" if total else ""))
    return dest, name


def youtube_download(sid: str, url: str, d: Path) -> tuple[Path, str, dict]:
    try:
        import yt_dlp
    except ImportError:
        raise RuntimeError("yt-dlp לא מותקן. הרץ את install.bat")
    last = {"t": 0.0}

    def hook(h):
        if h.get("status") == "downloading" and time.time() - last["t"] > 0.7:
            last["t"] = time.time()
            tot = h.get("total_bytes") or h.get("total_bytes_estimate") or 0
            done = h.get("downloaded_bytes") or 0
            update(sid, progress=round(done / tot, 3) if tot else 0,
                   stage=f"מוריד מיוטיוב… {done / 1048576:.1f} MB")
        elif h.get("status") == "finished":
            update(sid, stage="ממיר לאודיו…")

    opts = {"format": "bestaudio/best", "outtmpl": str(d / "source.%(ext)s"), "noplaylist": True,
            "quiet": True, "no_warnings": True, "progress_hooks": [hook], "writethumbnail": True,
            "postprocessors": [{"key": "FFmpegExtractAudio", "preferredcodec": "flac"},
                               {"key": "FFmpegThumbnailsConvertor", "format": "jpg"}]}
    if FFMPEG:
        opts["ffmpeg_location"] = FFMPEG
    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(url, download=True)
    except Exception as e:
        msg = re.sub(r"\x1b\[[0-9;]*m", "", str(e))
        raise RuntimeError("ההורדה מיוטיוב נכשלה: " + msg[-400:] +
                           "\nאם זה קורה בכל הסרטונים, הרץ שוב את install.bat כדי לעדכן את yt-dlp.")
    if info.get("entries"):
        info = info["entries"][0]
    dest = d / "source.flac"
    if not dest.exists():
        found = [p for p in d.glob("source.*") if p.suffix.lower() in AUDIO_EXT]
        if not found:
            raise RuntimeError("ההורדה הסתיימה אבל קובץ האודיו לא נמצא")
        dest = found[0]
    thumb = d / "source.jpg"
    if thumb.exists():
        os.replace(thumb, d / "cover.img")
    title = info.get("track") or info.get("title") or "YouTube"
    return dest, f"{title}.flac", {"title": title, "artist": info.get("artist") or info.get("uploader") or info.get("channel") or "",
                                   "album": info.get("album") or "", "date": str(info.get("release_year") or info.get("upload_date", "")[:4] or "")}


def fetch_source(sid: str) -> None:
    d = LIB / sid
    m = load_meta(sid)
    url = m["source_url"]
    kind = link_kind(url)
    update(sid, status="downloading", progress=0, stage="מתחבר…", error=None, started_at=time.time())
    for old in d.glob("source.*"):
        old.unlink(missing_ok=True)
    extra = {}
    if kind == "youtube":
        dest, name, yt = youtube_download(sid, url, d)
        extra = {k: v for k, v in yt.items() if v}
    else:
        dest, name = http_download(sid, direct_link(url), d)
    t = read_tags(dest, d)
    tags = {**extra, **{k: v for k, v in t["tags"].items() if v}}
    has_cover = t["cover"] or ("image/jpeg" if (d / "cover.img").exists() else None)
    update(sid, source_file=dest.name, filename=name, title=tags.get("title") or Path(name).stem, tags=tags,
           cover=has_cover, duration=t["duration"], bitrate=t["bitrate"], source_rate=t["source_rate"],
           format=dest.suffix.lstrip(".").upper(), source_size=dest.stat().st_size,
           status="queued", stage="בתור", progress=0)


class LinkReq(BaseModel):
    url: str
    model: str = "htdemucs_ft"
    shifts: int = 1
    two_stems: bool = False


@app.post("/api/songs/url")
def add_from_link(req: LinkReq):
    url = req.url.strip()
    if not re.match(r"^https?://", url, re.I):
        raise HTTPException(400, "הקישור צריך להתחיל ב-http:// או https://")
    if req.model not in MODELS:
        raise HTTPException(400, "מודל לא מוכר")
    kind = link_kind(url)
    if kind == "youtube" and importlib.util.find_spec("yt_dlp") is None:
        raise HTTPException(500, "yt-dlp לא מותקן. הרץ את install.bat")
    sid = uuid.uuid4().hex[:12]
    (LIB / sid).mkdir()
    label = {"youtube": "YouTube", "dropbox": "Dropbox", "gdrive": "Google Drive"}.get(kind, "קישור")
    meta = {"id": sid, "filename": url, "source_file": None, "source_url": url, "source_kind": kind,
            "added": time.time(), "status": "queued", "progress": 0, "stage": "בתור", "error": None,
            "model": req.model, "shifts": max(1, min(10, int(req.shifts))), "two_stems": bool(req.two_stems),
            "title": f"שיר מ-{label}", "tags": {}, "cover": None, "duration": None, "bitrate": None,
            "source_rate": None, "format": "", "folder": "", "stems": [], "analysis": None}
    save_meta(meta)
    job_q.put(("sep", sid, None))
    return public(meta)


# --------------------------------------------------------------------------- setlists
SETLISTS = BASE / "setlists.json"


@app.get("/api/setlists")
def get_setlists():
    try:
        return json.loads(SETLISTS.read_text(encoding="utf-8"))
    except Exception:
        return []


@app.put("/api/setlists")
def put_setlists(data: list = Body(...)):
    tmp = SETLISTS.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(tmp, SETLISTS)
    broadcast_remote({"type": "setlists"})
    return {"ok": True}


@app.post("/api/songs/{sid}/retry")
def retry(sid: str):
    m = load_meta(sid)
    if m["status"] not in ("error",):
        raise HTTPException(409, "השיר לא במצב שגיאה")
    update(sid, status="queued", stage="בתור", progress=0, error=None, started_at=None)
    job_q.put(("sep", sid, None))
    return {"ok": True}


@app.delete("/api/songs/{sid}")
def delete_song(sid: str):
    d = song_dir(sid)
    if not d.exists():
        raise HTTPException(404, "song not found")
    if current["sid"] == sid and current["proc"] is not None:
        try:
            current["proc"].kill()
        except Exception:
            pass
    for _ in range(10):
        shutil.rmtree(d, ignore_errors=True)
        if not d.exists():
            break
        time.sleep(0.3)
    return {"ok": True}


@app.get("/api/songs/{sid}/cover")
def cover(sid: str):
    m = load_meta(sid)
    p = song_dir(sid) / "cover.img"
    if not m.get("cover") or not p.exists():
        raise HTTPException(404)
    return FileResponse(p, media_type=m["cover"])


def write_flac(path: Path, data: np.ndarray, sr: int) -> None:
    """Write via a temporary name so a half-written file is never mistaken for a finished one."""
    tmp = path.with_name(path.name + ".part")
    sf.write(str(tmp), np.clip(data, -1, 1), sr, format="FLAC", subtype="PCM_24")
    os.replace(tmp, path)


def safe_name(s: str) -> str:
    return re.sub(r'[\\/:*?"<>|]+', "_", s).strip() or "song"


@app.get("/api/songs/{sid}/stems/{stem}")
def stem_file(sid: str, stem: str, r: str = "", download: int = 0):
    m = load_meta(sid)
    if stem not in m.get("stems", []):
        raise HTTPException(404)
    d = song_dir(sid)
    if r:
        if not re.fullmatch(r"p-?\d{1,2}_t\d{2,3}", r):
            raise HTTPException(400)
        p = d / "renders" / r / f"{stem}.flac"
    else:
        p = d / "stems" / f"{stem}.flac"
    if not p.exists():
        raise HTTPException(404)
    kw = {}
    if download:
        kw["filename"] = safe_name(f"{m['title']} - {stem}{(' ' + r) if r else ''}") + ".flac"
    return FileResponse(p, media_type="audio/flac", **kw)


class RenderReq(BaseModel):
    pitch: int = 0
    tempo: int = 100   # percent


@app.post("/api/songs/{sid}/render")
def render(sid: str, req: RenderReq):
    m = load_meta(sid)
    if m["status"] != "ready":
        raise HTTPException(409, "השיר עדיין לא מוכן")
    pitch = max(-12, min(12, int(req.pitch)))
    tempo = max(50, min(150, int(req.tempo)))
    if pitch == 0 and tempo == 100:
        return {"key": ""}
    key = f"p{pitch}_t{tempo}"
    d = song_dir(sid)
    rdir = d / "renders" / key
    lock = render_locks.setdefault(sid, threading.Lock())
    with lock:
        if not (rdir / ".done").exists():
            try:
                import pedalboard
            except ImportError:
                raise HTTPException(500, "חסרה הספרייה pedalboard: python -m pip install pedalboard")
            tmp = d / "renders" / f"{key}.tmp"
            shutil.rmtree(tmp, ignore_errors=True)
            tmp.mkdir(parents=True)

            def one(stem):
                a, sr = sf.read(str(d / "stems" / f"{stem}.flac"), dtype="float32", always_2d=True)
                y = pedalboard.time_stretch(np.ascontiguousarray(a.T), sr,
                                            stretch_factor=tempo / 100.0,
                                            pitch_shift_in_semitones=float(pitch),
                                            high_quality=True)
                sf.write(str(tmp / f"{stem}.flac"), np.clip(y.T, -1, 1), sr, subtype="PCM_24")

            with ThreadPoolExecutor(max_workers=min(4, len(m["stems"]))) as ex:
                list(ex.map(one, m["stems"]))
            (tmp / ".done").write_text("ok")
            # keep only the newest few renders to save disk space
            old = sorted((p for p in (d / "renders").iterdir()
                          if p.is_dir() and p != tmp and not p.name.startswith("seg_")),
                         key=lambda p: p.stat().st_mtime)
            for p in old[:-2]:
                shutil.rmtree(p, ignore_errors=True)
            shutil.rmtree(rdir, ignore_errors=True)
            os.replace(tmp, rdir)
        else:
            missing = [st for st in m["stems"] if not (rdir / f"{st}.flac").exists()]
            if missing:                     # e.g. a take recorded after this version was made
                import pedalboard

                def one_missing(stem):
                    a, sr = sf.read(str(d / "stems" / f"{stem}.flac"), dtype="float32", always_2d=True)
                    y = pedalboard.time_stretch(np.ascontiguousarray(a.T), sr, stretch_factor=tempo / 100.0,
                                                pitch_shift_in_semitones=float(pitch), high_quality=True)
                    write_flac(rdir / f"{stem}.flac", y.T, sr)

                with ThreadPoolExecutor(max_workers=min(4, len(missing))) as ex:
                    list(ex.map(one_missing, missing))
            os.utime(rdir)
    return {"key": key}




# --------------------------------------------------------------------------- stereo split (L / C / R)
def lcr_split(a: np.ndarray) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Split a stereo stem by where things sit in the stereo image.
    Centre = what both channels share (coherent, same level). Whatever is not shared stays in its own
    channel: the left-only part becomes "L", the right-only part "R" (in metal: the two double-tracked
    rhythm guitars, panned hard left and right). The three parts always add back up to the original."""
    import librosa
    from scipy.ndimage import uniform_filter1d
    n = len(a)
    n_fft, hop = 4096, 1024
    XL = librosa.stft(np.ascontiguousarray(a[:, 0]), n_fft=n_fft, hop_length=hop)
    XR = librosa.stft(np.ascontiguousarray(a[:, 1]), n_fft=n_fft, hop_length=hop)
    tot = np.abs(XL) ** 2 + np.abs(XR) ** 2 + 1e-12
    coh = np.clip(2 * np.real(XL * np.conj(XR)) / tot, 0, 1)      # 1 = identical in both channels
    del tot
    mc = (uniform_filter1d(coh, 5, axis=1) ** 3).astype(np.float32)  # smoothed: less "musical noise"
    del coh
    zero = np.zeros(n, dtype=np.float32)
    left = librosa.istft((1 - mc) * XL, hop_length=hop, length=n).astype(np.float32)
    right = librosa.istft((1 - mc) * XR, hop_length=hop, length=n).astype(np.float32)
    L = np.stack([left, zero], axis=1)
    R = np.stack([zero, right], axis=1)
    C = (a - L - R).astype(np.float32)                            # exact: L + C + R == original
    return L, C, R


class SplitReq(BaseModel):
    stem: str
    on: bool = True
    kind: str = "lcr"           # "lcr": by stereo position (instant) | "karaoke": lead vs backing vocals (a model)


def apply_split(sid: str, base: str, kind: str, on: bool) -> None:
    """Swap a stem for its karaoke parts (files already made), or back."""
    m = load_meta(sid)
    d = song_dir(sid)
    stems, split = list(m["stems"]), dict(m.get("split") or {})
    info = (m.get("split_info") or {}).get(f"{base}:karaoke")
    with render_locks.setdefault(sid, threading.Lock()):
        if on:
            if base not in stems or base in split or not info:
                raise HTTPException(400, "אין ערוץ כזה לפיצול")
            i = stems.index(base)
            stems[i:i + 1] = list(KARA_PARTS)
            split[base] = {"kind": "karaoke", **info}
        else:
            idx = [stems.index(p) for p in KARA_PARTS if p in stems]
            stems = [x for x in stems if x not in KARA_PARTS]
            stems.insert(min(idx) if idx else len(stems), base)
            split.pop(base, None)
        shutil.rmtree(d / "renders", ignore_errors=True)
        update(sid, stems=stems, split=split)


@app.post("/api/songs/{sid}/split")
def split_stem(sid: str, req: SplitReq):
    m = load_meta(sid)
    if m["status"] != "ready":
        raise HTTPException(409, "השיר עדיין לא מוכן")
    d = song_dir(sid)
    base = req.stem
    if req.kind == "karaoke" or (not req.on and (m.get("split") or {}).get(base, {}).get("kind") == "karaoke"):
        if base != "vocals":
            raise HTTPException(400, "פיצול קריוקי אפשרי רק בערוץ השירה")
        if not req.on:
            apply_split(sid, base, "karaoke", False)
        elif (m.get("split_info") or {}).get("vocals:karaoke") and all((d / "stems" / f"{p}.flac").exists() for p in KARA_PARTS):
            apply_split(sid, base, "karaoke", True)
        else:
            if "vocals" not in m["stems"]:
                raise HTTPException(400, "אין ערוץ שירה בשיר הזה")
            if importlib.util.find_spec("audio_separator") is None:
                raise HTTPException(400, "מנוע RoFormer לא מותקן. הרץ את install.bat")
            if m.get("kara_status") in ("queued", "running"):
                raise HTTPException(409, "הפיצול כבר רץ")
            update(sid, kara_status="queued", kara_progress=0, kara_stage="בתור…", kara_error=None)
            job_q.put(("karaoke", sid, None))
        return public(load_meta(sid), full=True)
    parts = [f"{base}_{p}" for p in SPLIT_PARTS]
    stems = list(m["stems"])
    split = dict(m.get("split") or {})          # stems that are split right now -> L/C/R energy shares
    cache = dict(m.get("split_info") or {})     # energy shares of every split ever made (files are kept)
    lock = render_locks.setdefault(sid, threading.Lock())
    with lock:
        if req.on:
            if base not in stems or base in split:
                raise HTTPException(400, "אין ערוץ כזה לפיצול")
            if base not in cache or not all((d / "stems" / f"{p}.flac").exists() for p in parts):
                a_, sr = sf.read(str(d / "stems" / f"{base}.flac"), dtype="float32", always_2d=True)
                if a_.shape[1] < 2:
                    raise HTTPException(400, "הערוץ מונו: אין מה לפצל לפי צדדים")
                if float(np.sqrt(np.mean(a_ ** 2))) < 2e-4:
                    raise HTTPException(400, "הערוץ הזה כמעט שקט בשיר הזה, אז אין מה לפצל")
                L, C, R = lcr_split(a_[:, :2])
                energy = [float(np.sum(x ** 2)) for x in (L, C, R)]
                total = sum(energy) or 1.0
                for name, x in zip(parts, (L, C, R)):
                    sf.write(str(d / "stems" / f"{name}.flac"), np.clip(x, -1, 1), sr, subtype="PCM_24")
                cache[base] = {"l": round(energy[0] / total, 3), "c": round(energy[1] / total, 3),
                               "r": round(energy[2] / total, 3)}
            split[base] = cache[base]
            i = stems.index(base)
            stems[i:i + 1] = parts
        else:
            if base not in split:
                raise HTTPException(400, "הערוץ לא מפוצל")
            idx = [stems.index(p) for p in parts if p in stems]
            stems = [x for x in stems if x not in parts]
            stems.insert(min(idx) if idx else len(stems), base)
            split.pop(base, None)
        shutil.rmtree(d / "renders", ignore_errors=True)      # pitch/tempo versions no longer match
        update(sid, stems=stems, split=split, split_info=cache)
    return public(load_meta(sid), full=True)


# --------------------------------------------------------------------------- recorded takes
# A take is stored as one more stem: a full-length file in song time (at the original tempo and key),
# silent outside the recorded part. So the mixer, pitch/tempo, loops, the trainer and export all
# handle takes like any other stem. The unprocessed recording is kept in takes_raw/ for the FX.
TAKE_RX = re.compile(r"take_\d{1,3}")


def fx_chain(name: str):
    import pedalboard as pb
    presets = {
        "clean": [pb.HighpassFilter(80), pb.Compressor(threshold_db=-18, ratio=3),
                  pb.Reverb(room_size=0.3, wet_level=0.15, dry_level=0.9)],
        "crunch": [pb.NoiseGate(threshold_db=-50, ratio=4), pb.HighpassFilter(90), pb.Distortion(drive_db=18),
                   pb.PeakFilter(cutoff_frequency_hz=700, gain_db=2, q=0.8), pb.LowpassFilter(6000),
                   pb.Reverb(room_size=0.2, wet_level=0.08, dry_level=1.0)],
        "metal": [pb.NoiseGate(threshold_db=-45, ratio=10, release_ms=80), pb.HighpassFilter(110),
                  pb.Distortion(drive_db=32), pb.HighpassFilter(120),
                  pb.PeakFilter(cutoff_frequency_hz=750, gain_db=-5, q=1.0),
                  pb.PeakFilter(cutoff_frequency_hz=2800, gain_db=3, q=1.0), pb.LowpassFilter(5200),
                  pb.Compressor(threshold_db=-16, ratio=3), pb.Reverb(room_size=0.15, wet_level=0.05, dry_level=1.0)],
        "vocal": [pb.HighpassFilter(90), pb.Compressor(threshold_db=-20, ratio=4),
                  pb.Reverb(room_size=0.4, wet_level=0.18, dry_level=0.9)],
    }
    return presets.get(name)


def apply_fx(raw: np.ndarray, sr: int, preset: str) -> np.ndarray:
    chain = fx_chain(preset)
    if not chain:
        return raw
    import pedalboard as pb
    y = pb.Pedalboard(chain)(np.ascontiguousarray(raw.T), sr).T
    # keep the loudness of the original so switching presets doesn't jump in level
    on = np.abs(raw).max(axis=1) > 1e-4
    if on.any():
        r_in = float(np.sqrt(np.mean(raw[on] ** 2)))
        r_out = float(np.sqrt(np.mean(y[on] ** 2))) or 1.0
        y = y * (r_in / r_out)
    peak = float(np.max(np.abs(y))) if y.size else 0
    return (y * (0.98 / peak) if peak > 0.98 else y).astype(np.float32)


def song_length(d: Path, m: dict) -> tuple[int, int]:
    first = next(p for p in (d / "stems").glob("*.flac") if not TAKE_RX.fullmatch(p.stem))
    info = sf.info(str(first))
    return info.frames, info.samplerate


def drop_renders_of(d: Path, stem: str) -> None:
    for p in (d / "renders").rglob(f"{stem}.flac"):
        p.unlink(missing_ok=True)


@app.post("/api/songs/{sid}/takes")
async def add_take(sid: str, file: UploadFile = File(...), start: float = Form(...), rate: float = Form(1.0),
                   pitch: int = Form(0), label: str = Form(""), source: str = Form("")):
    m = load_meta(sid)
    if m["status"] != "ready":
        raise HTTPException(409, "השיר עדיין לא מוכן")
    d = song_dir(sid)
    import io
    try:
        a, rec_sr = sf.read(io.BytesIO(await file.read()), dtype="float32", always_2d=True)
    except Exception:
        raise HTTPException(400, "קובץ ההקלטה לא תקין")
    if len(a) < rec_sr * 0.2:
        raise HTTPException(400, "ההקלטה קצרה מדי")
    if a.shape[1] == 1:
        a = np.repeat(a, 2, axis=1)
    a = a[:, :2]
    n_song, sr = song_length(d, m)
    if rec_sr != sr:
        import librosa
        a = librosa.resample(a.T, orig_sr=rec_sr, target_sr=sr).T.astype(np.float32)
    rate = max(0.3, min(1.5, float(rate)))
    pitch = max(-12, min(12, int(pitch)))
    if abs(rate - 1) > 1e-3 or pitch:
        # recorded against a slowed / transposed version: bring it back to the song's own tempo and key
        import pedalboard
        a = pedalboard.time_stretch(np.ascontiguousarray(a.T), sr, stretch_factor=1.0 / rate,
                                    pitch_shift_in_semitones=float(-pitch), high_quality=True).T
    full = np.zeros((n_song, 2), dtype=np.float32)
    i0 = int(round(float(start) * sr))
    src0 = max(0, -i0)
    dst0 = max(0, i0)
    k = min(len(a) - src0, n_song - dst0)
    if k <= 0:
        raise HTTPException(400, "ההקלטה מחוץ לגבולות השיר")
    full[dst0:dst0 + k] = a[src0:src0 + k]
    lock = render_locks.setdefault(sid, threading.Lock())
    with lock:
        m = load_meta(sid)
        takes = dict(m.get("takes") or {})
        used = [int(x.split("_")[1]) for x in list(takes) + m["stems"] if TAKE_RX.fullmatch(x)]
        num = max(used, default=0) + 1
        name = f"take_{num}"
        (d / "takes_raw").mkdir(exist_ok=True)
        write_flac(d / "takes_raw" / f"{name}.flac", full, sr)
        scale = 1.0 / float(m.get("stem_gain") or 1.0)     # playback multiplies every stem by stem_gain
        write_flac(d / "stems" / f"{name}.flac", full * scale, sr)
        takes[name] = {"label": (f"טייק {num}" + (f" · {label.strip()}" if label.strip() else ""))[:40], "created": time.time(),
                       "start": round(dst0 / sr, 3), "length": round(k / sr, 3), "rate": round(rate, 3),
                       "pitch": pitch, "fx": "none", "source": source[:80]}
        update(sid, stems=m["stems"] + [name], takes=takes)
    return public(load_meta(sid), full=True)


@app.delete("/api/songs/{sid}/takes/{name}")
def delete_take(sid: str, name: str):
    if not TAKE_RX.fullmatch(name):
        raise HTTPException(404)
    d = song_dir(sid)
    lock = render_locks.setdefault(sid, threading.Lock())
    with lock:
        m = load_meta(sid)
        takes = dict(m.get("takes") or {})
        takes.pop(name, None)
        (d / "stems" / f"{name}.flac").unlink(missing_ok=True)
        (d / "takes_raw" / f"{name}.flac").unlink(missing_ok=True)
        drop_renders_of(d, name)
        update(sid, stems=[x for x in m["stems"] if x != name], takes=takes)
    return public(load_meta(sid), full=True)


class TakeEdit(BaseModel):
    fx: str | None = None
    label: str | None = None


@app.post("/api/songs/{sid}/takes/{name}")
def edit_take(sid: str, name: str, req: TakeEdit):
    if not TAKE_RX.fullmatch(name):
        raise HTTPException(404)
    d = song_dir(sid)
    lock = render_locks.setdefault(sid, threading.Lock())
    with lock:
        m = load_meta(sid)
        takes = dict(m.get("takes") or {})
        if name not in takes:
            raise HTTPException(404)
        t = dict(takes[name])
        if req.label is not None:
            t["label"] = req.label.strip()[:40] or t["label"]
        if req.fx is not None and req.fx != t.get("fx"):
            if req.fx != "none" and fx_chain(req.fx) is None:
                raise HTTPException(400, "אפקט לא מוכר")
            raw, sr = sf.read(str(d / "takes_raw" / f"{name}.flac"), dtype="float32", always_2d=True)
            y = apply_fx(raw, sr, req.fx)
            write_flac(d / "stems" / f"{name}.flac", y / float(m.get("stem_gain") or 1.0), sr)
            drop_renders_of(d, name)
            t["fx"] = req.fx
        takes[name] = t
        update(sid, takes=takes)
    return public(load_meta(sid), full=True)

# --------------------------------------------------------------------------- lyrics
class LyricsReq(BaseModel):
    model: str = "turbo"
    language: str = "auto"


WHISPER_MODELS = ("tiny", "base", "small", "medium", "turbo", "large-v3")


@app.post("/api/songs/{sid}/lyrics")
def start_lyrics(sid: str, req: LyricsReq):
    m = load_meta(sid)
    if m["status"] != "ready":
        raise HTTPException(409, "השיר עדיין לא מוכן")
    if not (song_dir(sid) / "stems" / "vocals.flac").exists():
        raise HTTPException(400, "אין ערוץ שירה לשיר הזה")
    if m.get("lyrics_status") in ("queued", "running"):
        raise HTTPException(409, "התמלול כבר רץ")
    if importlib.util.find_spec("whisper") is None:
        raise HTTPException(500, "Whisper לא מותקן. הרץ את install.bat")
    model = req.model if req.model in WHISPER_MODELS else "turbo"
    lang = re.sub(r"[^a-z]", "", req.language.lower())[:5] or "auto"
    update(sid, lyrics_status="queued", lyrics_progress=0, lyrics_stage="בתור", lyrics_error=None,
           lyrics_model=model, lyrics_language=lang)
    job_q.put(("lyrics", sid, {"model": model, "language": lang}))
    return {"ok": True}


@app.get("/api/songs/{sid}/lyrics")
def get_lyrics(sid: str):
    p = song_dir(sid) / "lyrics.json"
    if not p.exists():
        raise HTTPException(404)
    return json.loads(p.read_text(encoding="utf-8"))


@app.put("/api/songs/{sid}/lyrics")
def put_lyrics(sid: str, data: dict):
    d = song_dir(sid)
    if not (d / "meta.json").exists():
        raise HTTPException(404)
    lines = []
    for ln in data.get("lines", []):
        try:
            item = {"s": float(ln["s"]), "e": float(ln["e"]), "t": str(ln["t"])[:500],
                    "w": [{"w": str(w["w"]), "s": float(w["s"]), "e": float(w["e"])} for w in ln.get("w", [])]}
        except (KeyError, TypeError, ValueError):
            continue
        lines.append(item)
    old = {}
    if (d / "lyrics.json").exists():
        old = json.loads((d / "lyrics.json").read_text(encoding="utf-8"))
    old.update(lines=lines, edited=True)
    (d / "lyrics.json").write_text(json.dumps(old, ensure_ascii=False), encoding="utf-8")
    update(sid, lyrics_status="ready")
    return {"ok": True}


# --------------------------------------------------------------------------- loop segments
class SegReq(BaseModel):
    start: float
    end: float
    pitch: int = 0
    tempos: list[int]


@app.post("/api/songs/{sid}/segment")
def segment(sid: str, req: SegReq):
    """Render one loop region at several tempos (for the speed trainer)."""
    m = load_meta(sid)
    if m["status"] != "ready":
        raise HTTPException(409, "השיר עדיין לא מוכן")
    try:
        import pedalboard
    except ImportError:
        raise HTTPException(500, "חסרה הספרייה pedalboard")
    start = max(0.0, float(req.start))
    end = min(float(m.get("duration") or 1e9), float(req.end))
    if not 0.3 <= end - start <= 180:
        raise HTTPException(400, "אורך הלולאה צריך להיות בין 0.3 ל-180 שניות")
    pitch = max(-12, min(12, int(req.pitch)))
    tempos = sorted({max(30, min(150, int(t))) for t in req.tempos})[:20]
    d = song_dir(sid)
    key = f"seg_{int(start * 1000)}_{int(end * 1000)}_p{pitch}"
    base = d / "renders" / key
    lock = render_locks.setdefault(sid, threading.Lock())
    with lock:
        jobs = [(t, st) for t in tempos for st in m["stems"] if not (base / f"t{t}" / f"{st}.flac").exists()]
        if jobs:
            margin = 0.5
            src = {}
            sr = 44100
            for stem in {st for _, st in jobs}:
                with sf.SoundFile(str(d / "stems" / f"{stem}.flac")) as f:
                    sr = f.samplerate
                    pre = min(margin, start)
                    f.seek(int((start - pre) * sr))
                    a = f.read(int((end - start + pre + margin) * sr), dtype="float32", always_2d=True)
                src[stem] = (a, pre)

            def one(job):
                t, stem = job
                a, pre = src[stem]
                rate = t / 100.0
                if t == 100 and pitch == 0:
                    y = a.T
                else:
                    y = pedalboard.time_stretch(np.ascontiguousarray(a.T), sr, stretch_factor=rate,
                                                pitch_shift_in_semitones=float(pitch), high_quality=True)
                i0 = int(round(pre * sr / rate))
                n = int(round((end - start) * sr / rate))
                y = y[:, i0:i0 + n]
                if y.shape[1] < n:
                    y = np.pad(y, ((0, 0), (0, n - y.shape[1])))
                out = base / f"t{t}"
                out.mkdir(parents=True, exist_ok=True)
                write_flac(out / f"{stem}.flac", y.T, sr)

            with ThreadPoolExecutor(max_workers=4) as ex:
                list(ex.map(one, jobs))
        base.mkdir(parents=True, exist_ok=True)
        os.utime(base)
        segs = sorted((p for p in (d / "renders").iterdir() if p.is_dir() and p.name.startswith("seg_")),
                      key=lambda p: p.stat().st_mtime)
        for p in segs[:-2]:
            shutil.rmtree(p, ignore_errors=True)
    return {"key": key, "tempos": tempos}


@app.get("/api/songs/{sid}/seg/{key}/{tempo}/{stem}")
def seg_file(sid: str, key: str, tempo: int, stem: str):
    m = load_meta(sid)
    if stem not in m.get("stems", []) or not re.fullmatch(r"seg_\d+_\d+_p-?\d+", key):
        raise HTTPException(404)
    p = song_dir(sid) / "renders" / key / f"t{int(tempo)}" / f"{stem}.flac"
    if not p.exists():
        raise HTTPException(404)
    return FileResponse(p, media_type="audio/flac")


# --------------------------------------------------------------------------- export mix
class ExportReq(BaseModel):
    r: str = ""
    gains: dict[str, float]
    master: float = 1.0
    start: float = 0.0          # seconds in the (possibly time-stretched) render
    end: float | None = None
    fmt: str = "wav"
    clicks: list[list[float]] = []   # [time in output seconds, accent 0/1]
    click_vol: float = 0.7
    label: str = ""
    kind: str = "mix"                # "mix": one file; "zip": every channel as its own file (+ the mix, + a click track)
    with_mix: bool = True


EXPORTS = LIB / "_exports"


def click_sound(sr: int, accent: bool, vol: float) -> np.ndarray:
    n = int(0.06 * sr)
    t = np.arange(n) / sr
    f = 1760.0 if accent else 1100.0
    wave = np.sign(np.sin(2 * np.pi * f * t))
    env = np.minimum(t / 0.002, 1.0) * np.exp(-np.maximum(t - 0.002, 0) / 0.0047)
    return (wave * env * vol * (0.5 if accent else 0.32)).astype(np.float32)


STEM_FILE_NAMES = {"vocals": "Vocals", "drums": "Drums", "bass": "Bass", "other": "Other", "guitar": "Guitar",
                   "piano": "Piano", "no_vocals": "Instrumental", "guitar_l": "Guitar L", "guitar_c": "Guitar C",
                   "guitar_r": "Guitar R", "other_l": "Other L", "other_c": "Other C", "other_r": "Other R",
                   "vocals_lead": "Lead Vocals", "vocals_backing": "Backing Vocals"}


def read_range(p: Path, start: float, end: float | None) -> tuple[np.ndarray, int]:
    with sf.SoundFile(str(p)) as f:
        sr = f.samplerate
        i0 = int(max(0.0, start) * sr)
        i1 = f.frames if end is None else min(f.frames, int(end * sr))
        f.seek(min(i0, f.frames))
        return f.read(max(0, i1 - i0), dtype="float32", always_2d=True), sr


def encode_audio(acc: np.ndarray, sr: int, fmt: str, out: Path) -> None:
    if fmt == "mp3":
        import lameenc
        enc = lameenc.Encoder()
        enc.set_bit_rate(320)
        enc.set_in_sample_rate(sr)
        enc.set_channels(acc.shape[1])
        enc.set_quality(2)
        pcm = (np.clip(acc, -1, 1) * 32767).astype("<i2").tobytes()
        out.write_bytes(enc.encode(pcm) + enc.flush())
    else:
        sf.write(str(out), acc, sr, subtype="PCM_24" if fmt == "wav" else "PCM_24")


def export_zip(sid: str, m: dict, req: ExportReq, src: Path, fmt: str) -> dict:
    """Every channel as its own file, cut to the same range, plus the current mix and a click track."""
    import zipfile
    base_gain = float(m.get("stem_gain") or 1.0)
    tmp = EXPORTS / f"zip_{uuid.uuid4().hex[:8]}"
    tmp.mkdir(parents=True)
    files, acc, sr = [], None, int(m.get("sample_rate") or 44100)
    takes = m.get("takes") or {}
    try:
        for i, stem in enumerate(m["stems"], 1):
            p = src / f"{stem}.flac"
            if not p.exists():
                raise HTTPException(404, "הערוצים בגרסה הזו לא נמצאו. החל שוב פיץ׳ וטמפו")
            a, sr = read_range(p, req.start, req.end)
            a = a * base_gain
            nice = takes[stem]["label"] if stem in takes else STEM_FILE_NAMES.get(stem, stem.replace("_", " ").title())
            out = tmp / safe_name(f"{i:02d} {nice}.{fmt}")
            pk = float(np.max(np.abs(a))) if a.size else 0.0
            encode_audio(a * (0.999 / pk if pk > 0.999 else 1.0), sr, fmt, out)
            files.append(out)
            g = float(req.gains.get(stem, 0.0))
            if req.with_mix and g > 0:
                if acc is None:
                    acc = np.zeros_like(a)
                k = min(len(acc), len(a))
                acc[:k] += a[:k] * g
        n = len(files) + 1
        if req.with_mix and acc is not None:
            acc *= float(req.master)
            pk = float(np.max(np.abs(acc))) if acc.size else 0.0
            if pk > 0.999:
                acc *= 0.999 / pk
            out = tmp / safe_name(f"00 Mix.{fmt}")
            encode_audio(acc, sr, fmt, out)
            files.insert(0, out)
        if req.clicks:
            length = len(acc) if acc is not None else int(((req.end or 0) - req.start) * sr) or sr
            ck = np.zeros((length, 1), dtype=np.float32)
            for t, accent in req.clicks:
                c = click_sound(sr, bool(accent), max(0.0, min(1.0, req.click_vol)))
                j = int(t * sr)
                if 0 <= j < length:
                    k = min(len(c), length - j)
                    ck[j:j + k, 0] += c[:k]
            out = tmp / safe_name(f"{n:02d} Click.{fmt}")
            encode_audio(np.repeat(ck, 2, axis=1), sr, fmt, out)
            files.append(out)
        token = uuid.uuid4().hex[:16]
        zpath = EXPORTS / f"{token}.zip"
        comp = zipfile.ZIP_DEFLATED if fmt == "wav" else zipfile.ZIP_STORED
        folder = safe_name(f"{m['title']}{(' (' + req.label + ')') if req.label else ''}")
        with zipfile.ZipFile(zpath, "w", comp) as z:
            for f in files:
                z.write(f, f"{folder}/{f.name}")
        (EXPORTS / f"{token}.name").write_text(folder + ".zip", encoding="utf-8")
        return {"url": f"/api/exports/{token}", "name": folder + ".zip", "limited": False, "count": len(files)}
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


@app.post("/api/songs/{sid}/export")
def export_mix(sid: str, req: ExportReq):
    m = load_meta(sid)
    if m["status"] != "ready":
        raise HTTPException(409, "השיר עדיין לא מוכן")
    d = song_dir(sid)
    if req.r and not re.fullmatch(r"p-?\d{1,2}_t\d{2,3}", req.r):
        raise HTTPException(400)
    src = d / "renders" / req.r if req.r else d / "stems"
    fmt = req.fmt if req.fmt in ("wav", "flac", "mp3") else "wav"
    if fmt == "mp3" and importlib.util.find_spec("lameenc") is None:
        raise HTTPException(500, "חסרה הספרייה lameenc לייצוא MP3. הרץ את install.bat")
    EXPORTS.mkdir(exist_ok=True)
    for old in EXPORTS.iterdir():             # tidy up exports older than an hour
        if old.is_file() and time.time() - old.stat().st_mtime > 3600:
            old.unlink(missing_ok=True)
    if req.kind == "zip":
        return export_zip(sid, m, req, src, fmt)
    base_gain = float(m.get("stem_gain") or 1.0)
    acc, sr = None, int(m.get("sample_rate") or 44100)
    for stem in m["stems"]:
        g = float(req.gains.get(stem, 0.0))
        p = src / f"{stem}.flac"
        if not p.exists():
            raise HTTPException(404, "הערוצים בגרסה הזו לא נמצאו. החל שוב פיץ׳ וטמפו")
        with sf.SoundFile(str(p)) as f:
            sr = f.samplerate
            i0 = int(max(0.0, req.start) * sr)
            i1 = f.frames if req.end is None else min(f.frames, int(req.end * sr))
            if acc is None:
                acc = np.zeros((max(1, i1 - i0), f.channels), dtype=np.float32)
            if g <= 0:
                continue
            f.seek(i0)
            a = f.read(i1 - i0, dtype="float32", always_2d=True)
        k = min(len(acc), len(a))
        acc[:k] += a[:k] * g * base_gain
    acc *= float(req.master)
    for t, accent in req.clicks:
        c = click_sound(sr, bool(accent), max(0.0, min(1.0, req.click_vol)))
        i = int(t * sr)
        if 0 <= i < len(acc):
            k = min(len(c), len(acc) - i)
            acc[i:i + k] += c[:k, None]
    peak = float(np.max(np.abs(acc))) if acc.size else 0.0
    if peak > 0.999:
        acc *= 0.999 / peak
    token = uuid.uuid4().hex[:16]
    out = EXPORTS / f"{token}.{fmt}"
    encode_audio(acc, sr, fmt, out)
    name = safe_name(f"{m['title']}{(' (' + req.label + ')') if req.label else ''}") + f".{fmt}"
    (EXPORTS / f"{token}.name").write_text(name, encoding="utf-8")
    return {"url": f"/api/exports/{token}", "name": name, "limited": peak > 0.999}


@app.get("/api/exports/{token}")
def get_export(token: str):
    if not re.fullmatch(r"[0-9a-f]{16}", token):
        raise HTTPException(404)
    files = [p for p in EXPORTS.glob(f"{token}.*") if p.suffix != ".name"]
    if not files:
        raise HTTPException(404)
    name = (EXPORTS / f"{token}.name").read_text(encoding="utf-8")
    mt = {".mp3": "audio/mpeg", ".flac": "audio/flac", ".wav": "audio/wav", ".zip": "application/zip"}[files[0].suffix]
    return FileResponse(files[0], media_type=mt, filename=name)




# --------------------------------------------------------------------------- 30-second previews
# Try a model on a short piece of the song before committing minutes to the whole thing.
# Previews live in memory + library/_previews/<id>/ and are thrown away after an hour.
PREVIEWS = LIB / "_previews"
PREVIEW: dict[str, dict] = {}
PREVIEW_LEN = 30.0


def preview_key(model: str, shifts: int, two: bool, start: float) -> str:
    return f"{model}_s{shifts}_{'two' if two else 'all'}_{int(round(start * 10))}"


def preview_dir(pid: str) -> Path:
    if not re.fullmatch(r"[0-9a-f]{12}", pid or "") or pid not in PREVIEW:
        raise HTTPException(404, "התצוגה המקדימה פגה. נסו שוב")
    return PREVIEWS / pid


def tidy_previews() -> None:
    now = time.time()
    for pid, st in list(PREVIEW.items()):
        if now - st.get("touched", now) > 3600 and st.get("status") != "running":
            PREVIEW.pop(pid, None)
            shutil.rmtree(PREVIEWS / pid, ignore_errors=True)


def cut_snippet(src: Path, start: float, out: Path) -> float:
    """30 s of the song as 44.1 kHz stereo WAV. Returns the snippet's length."""
    if FFMPEG:
        subprocess.run([FFMPEG, "-y", "-loglevel", "error", "-ss", f"{start:.2f}", "-t", f"{PREVIEW_LEN:.0f}",
                        "-i", str(src), "-ac", "2", "-ar", "44100", "-c:a", "pcm_f32le", str(out)],
                       check=True, creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0)
    else:
        import librosa
        y, _ = librosa.load(str(src), sr=44100, mono=False, offset=start, duration=PREVIEW_LEN)
        y = np.atleast_2d(y)
        if y.shape[0] == 1:
            y = np.repeat(y, 2, axis=0)
        sf.write(str(out), y.T, 44100, subtype="FLOAT")
    info = sf.info(str(out))
    if info.frames < 44100:
        raise RuntimeError("הקטע שנבחר קצר מדי. בחרו נקודת התחלה מוקדמת יותר")
    return info.frames / info.samplerate


def run_preview(pid: str, p: dict) -> None:
    st = PREVIEW.get(pid)
    if not st:
        return
    d = PREVIEWS / pid
    key, model, shifts, two, start = p["key"], p["model"], int(p["shifts"]), bool(p["two"]), float(p["start"])
    st.update(status="running", key=key, progress=0, stage="מכין את הקטע…", error=None, started=time.time())

    def report(**kw):
        st.update({k: v for k, v in kw.items() if k in ("progress", "stage")})
    snip = d / f"snip_{int(round(start * 10))}.wav"
    if not snip.exists():
        cut_snippet(d / st["source"], start, snip)
    out = d / "_work"
    shutil.rmtree(out, ignore_errors=True)
    if model in ROFORMER:
        if importlib.util.find_spec("audio_separator") is None:
            raise RuntimeError("מנוע RoFormer לא מותקן. הרץ את install.bat")
        run_roformer(pid, [console_python(), str(BASE / "roformer_job.py"), str(snip), str(out / model),
                           "vocals" if two else ROFORMER[model], str(MODELS_DIR)], report=report)
    else:
        cmd = [console_python(), "-m", "demucs", "-n", model, "--shifts", str(shifts),
               "--overlap", "0.5" if shifts > 1 else "0.25", "--float32", "-o", str(out), "--filename", "{stem}.{ext}"]
        if two:
            cmd += ["--two-stems", "vocals"]
        if os.environ.get("PLAYOVER_DEVICE"):
            cmd += ["-d", os.environ["PLAYOVER_DEVICE"]]
        cmd.append(str(snip))
        run_demucs(pid, cmd, shifts, report=report)
    if pid not in PREVIEW:
        return
    wavs = sorted((out / model).glob("*.wav"))
    if not wavs:
        raise RuntimeError("ההפרדה הסתיימה בלי קבצי ערוצים")
    dest = d / "runs" / key
    shutil.rmtree(dest, ignore_errors=True)
    dest.mkdir(parents=True)
    for w in wavs:
        a, sr = sf.read(str(w), dtype="float32", always_2d=True)
        sf.write(str(dest / f"{w.stem}.flac"), np.clip(a, -1, 1), sr, subtype="PCM_24")
    shutil.rmtree(out, ignore_errors=True)
    stems = sorted((w.stem for w in wavs), key=lambda x: STEM_ORDER.index(x) if x in STEM_ORDER else 99)
    took = round(time.time() - st["started"], 1)
    st["runs"][key] = {"stems": stems, "took": took, "model": model, "shifts": shifts, "two": two, "start": start}
    st.update(status="ready", progress=1, stage="", took=took, stems=stems)


@app.post("/api/preview")
async def new_preview(file: UploadFile = File(...)):
    tidy_previews()
    ext = Path(file.filename or "").suffix.lower()
    if ext not in AUDIO_EXT:
        raise HTTPException(400, "פורמט לא נתמך")
    pid = uuid.uuid4().hex[:12]
    d = PREVIEWS / pid
    d.mkdir(parents=True)
    with open(d / f"source{ext}", "wb") as f:
        while chunk := await file.read(1 << 20):
            f.write(chunk)
    PREVIEW[pid] = {"id": pid, "source": f"source{ext}", "status": "idle", "runs": {}, "touched": time.time()}
    return {"id": pid}


class PreviewRun(BaseModel):
    model: str
    shifts: int = 1
    two_stems: bool = False
    start: float = 0.0


@app.post("/api/preview/{pid}/run")
def run_preview_req(pid: str, req: PreviewRun):
    preview_dir(pid)
    if req.model not in MODELS:
        raise HTTPException(400, "מודל לא מוכר")
    st = PREVIEW[pid]
    shifts = 1 if req.model in ROFORMER else max(1, min(10, req.shifts))
    key = preview_key(req.model, shifts, req.two_stems, max(0.0, req.start))
    st["touched"] = time.time()
    if key in st["runs"]:                                  # already made: switch to it instantly
        r = st["runs"][key]
        st.update(status="ready", key=key, stems=r["stems"], took=r["took"], error=None, progress=1, stage="")
        return preview_state(pid)
    if st.get("status") in ("queued", "running"):
        raise HTTPException(409, "תצוגה מקדימה כבר רצה. חכו שתסתיים")
    st.update(status="queued", key=key, progress=0, stage="ממתין בתור…", error=None, stems=[])
    job_q.put(("preview", pid, {"key": key, "model": req.model, "shifts": shifts, "two": req.two_stems,
                                "start": max(0.0, req.start)}), front=True)
    return preview_state(pid)


@app.get("/api/preview/{pid}")
def preview_state(pid: str):
    preview_dir(pid)
    st = PREVIEW[pid]
    st["touched"] = time.time()
    busy = current["kind"] in ("sep", "lyrics", "karaoke") and st.get("status") == "queued"
    return {k: st.get(k) for k in ("id", "status", "key", "progress", "stage", "error", "stems", "took")} | {"waiting": busy}


@app.get("/api/preview/{pid}/{key}/{stem}")
def preview_stem(pid: str, key: str, stem: str):
    d = preview_dir(pid)
    if not re.fullmatch(r"[a-z0-9_]{3,60}", key) or not re.fullmatch(r"[a-z_]{2,20}", stem):
        raise HTTPException(404)
    p = d / "runs" / key / f"{stem}.flac"
    if not p.is_file():
        raise HTTPException(404)
    return FileResponse(p, media_type="audio/flac")


@app.delete("/api/preview/{pid}")
def drop_preview(pid: str):
    if re.fullmatch(r"[0-9a-f]{12}", pid or "") and PREVIEW.get(pid, {}).get("status") not in ("running",):
        PREVIEW.pop(pid, None)
        shutil.rmtree(PREVIEWS / pid, ignore_errors=True)
    return {"ok": True}


# --------------------------------------------------------------------------- which models are on disk
DEMUCS_SIGS = {"htdemucs": ["955717e8"], "htdemucs_ft": ["f7e0c4bc", "d12395a8", "92cfc3b6", "04573f0d"],
               "htdemucs_6s": ["5c90dfd2"], "hdemucs_mmi": ["75fc33f5"],
               "mdx_extra": ["e51eebcc", "a1d90b5c", "5d2d6c55", "cfa93e08"]}
RF_FILES = {"rf_sw": ["BS-Roformer-SW.ckpt"], "rf_max": ["vocals_mel_band_roformer.ckpt", "BS-Roformer-SW.ckpt"],
            "karaoke": ["mel_band_roformer_karaoke_aufr33_viperx_sdr_10.1956.ckpt"]}


def torch_hub_dir() -> Path:
    if os.environ.get("TORCH_HOME"):
        return Path(os.environ["TORCH_HOME"]) / "hub"
    cache = os.environ.get("XDG_CACHE_HOME") or str(Path.home() / ".cache")
    return Path(cache) / "torch" / "hub"


def in_onedrive(path: Path) -> bool:
    """True when the folder is inside a OneDrive-synced folder (Desktop and Documents often are),
    which would upload gigabytes of Python, models and songs to the cloud."""
    roots = [os.environ.get(k) for k in ("OneDrive", "OneDriveConsumer", "OneDriveCommercial")]
    try:
        p = str(path.resolve()).lower()
    except OSError:
        return False
    return any(r and (p + "\\").startswith(r.lower().rstrip("\\/") + "\\") for r in roots) or "\\onedrive" in p


def adopt_legacy_models() -> None:
    """Older versions let Demucs and Whisper download into ~/.cache. Move our own model files
    (and only those) into the app folder, so they aren't downloaded twice or left behind."""
    old = Path.home() / ".cache"
    sigs = {x for v in DEMUCS_SIGS.values() for x in v}
    pairs = [(old / "torch" / "hub" / "checkpoints", torch_hub_dir() / "checkpoints",
              lambda n: n.endswith(".th") and n.split("-")[0] in sigs),
             (old / "whisper", Path(os.environ["XDG_CACHE_HOME"]) / "whisper",
              lambda n: n in {"tiny.pt", "base.pt", "small.pt", "medium.pt", "large-v3.pt", "large-v3-turbo.pt"})]
    for src, dst, ours in pairs:
        try:
            if not src.is_dir() or src.resolve() == dst.resolve():
                continue
            for f in list(src.iterdir()):
                if f.is_file() and ours(f.name):
                    dst.mkdir(parents=True, exist_ok=True)
                    if (dst / f.name).exists():
                        f.unlink()
                    else:
                        shutil.move(str(f), str(dst / f.name))
            for d in (src, src.parent, src.parent.parent):        # leave no empty folders behind
                if d.is_dir() and d != old and not any(d.iterdir()):
                    d.rmdir()
        except OSError:
            pass


# --------------------------------------------------------------------------- storage
def tree_size(p: Path) -> int:
    if p.is_file():
        return p.stat().st_size
    total = 0
    for root, _dirs, files in os.walk(p):
        for f in files:
            try:
                total += os.path.getsize(os.path.join(root, f))
            except OSError:
                pass
    return total


ENGINE_SIZE = {"bytes": None}


def measure_engine() -> None:
    """Python, the libraries and uv: thousands of files, so measured once in the background."""
    ENGINE_SIZE["bytes"] = sum(tree_size(BASE / d) for d in (".venv", ".python", ".tools") if (BASE / d).exists())


WHISPER_NAMES = {"tiny.pt": "Whisper Tiny", "base.pt": "Whisper Base", "small.pt": "Whisper Small",
                 "medium.pt": "Whisper Medium", "large-v3.pt": "Whisper Large v3", "large-v3-turbo.pt": "Whisper Turbo"}
RF_NAMES = {"BS-Roformer-SW.ckpt": "BS-RoFormer SW", "vocals_mel_band_roformer.ckpt": "Mel-RoFormer שירה",
            "mel_band_roformer_karaoke_aufr33_viperx_sdr_10.1956.ckpt": "Mel-RoFormer קריוקי"}
DEMUCS_NAMES = {"htdemucs": "HT Demucs", "htdemucs_ft": "HT Demucs FT", "htdemucs_6s": "HT Demucs 6S",
                "hdemucs_mmi": "Hybrid Demucs MMI", "mdx_extra": "MDX Extra"}


def model_groups() -> list[dict]:
    """Every downloaded model, as the user thinks of them, with the files that make it up."""
    out = []
    ck = torch_hub_dir() / "checkpoints"
    files = list(ck.glob("*.th")) if ck.is_dir() else []
    claimed = set()
    for mid, sigs in DEMUCS_SIGS.items():
        fs = [f for f in files if f.name.split("-")[0] in sigs]
        if fs:
            claimed.update(fs)
            out.append({"key": "demucs:" + mid, "name": DEMUCS_NAMES.get(mid, mid), "kind": "separation", "paths": fs})
    if MODELS_DIR.is_dir():
        for f in MODELS_DIR.iterdir():
            if f.is_file() and f.suffix == ".ckpt":
                extra = [g for g in MODELS_DIR.glob(f.stem + "*") if g.is_file() and g != f]   # its .yaml config
                out.append({"key": "rf:" + f.name, "name": RF_NAMES.get(f.name, f.stem),
                            "kind": "karaoke" if "karaoke" in f.name else "separation", "paths": [f, *extra]})
    wd = Path(os.environ["XDG_CACHE_HOME"]) / "whisper"
    if wd.is_dir():
        for f in wd.glob("*.pt"):
            out.append({"key": "whisper:" + f.name, "name": WHISPER_NAMES.get(f.name, f.stem), "kind": "lyrics", "paths": [f]})
    for g in out:
        g["bytes"] = sum(tree_size(x) for x in g["paths"])
    return out


@app.get("/api/storage")
def storage():
    songs, renders = [], 0
    for d in LIB.iterdir():
        if d.is_dir() and not d.name.startswith("_") and (d / "meta.json").exists():
            try:
                m = load_meta(d.name)
            except Exception:
                continue
            r = tree_size(d / "renders") if (d / "renders").exists() else 0
            renders += r
            songs.append({"id": d.name, "title": m.get("title") or d.name, "artist": (m.get("tags") or {}).get("artist", ""),
                          "bytes": tree_size(d) - r, "renders": r})
    songs.sort(key=lambda x: -x["bytes"])
    models = [{k: v for k, v in g.items() if k != "paths"} for g in model_groups()]
    temp = sum(tree_size(p) for p in (LIB / "_exports", LIB / "_previews", CACHE / "uv") if p.exists())
    try:
        free = shutil.disk_usage(BASE).free
    except OSError:
        free = None
    return {"songs": songs, "songs_bytes": sum(x["bytes"] for x in songs), "renders_bytes": renders,
            "models": sorted(models, key=lambda x: -x["bytes"]), "models_bytes": sum(x["bytes"] for x in models),
            "engine_bytes": ENGINE_SIZE["bytes"], "temp_bytes": temp, "free_bytes": free, "busy": current.get("sid") is not None}


@app.delete("/api/storage/model")
def delete_model(key: str):
    if current.get("proc") is not None:
        raise HTTPException(409, "יש עבודה שרצה עכשיו. נסו שוב כשהיא תסתיים")
    g = next((g for g in model_groups() if g["key"] == key), None)
    if not g:
        raise HTTPException(404, "המודל לא נמצא")
    for f in g["paths"]:
        try:
            f.unlink()
        except OSError:
            pass
    return {"ok": True}


@app.post("/api/storage/clean")
def clean_storage(what: str):
    """renders: pitch/tempo and trainer versions (made again on demand) · temp: exports, previews, caches"""
    if what == "renders":
        for d in LIB.iterdir():
            if d.is_dir() and not d.name.startswith("_"):
                shutil.rmtree(d / "renders", ignore_errors=True)
    elif what == "temp":
        for p in (LIB / "_exports", CACHE / "uv"):
            shutil.rmtree(p, ignore_errors=True)
        if not any(v.get("status") in ("queued", "running") for v in PREVIEW.values()):
            shutil.rmtree(LIB / "_previews", ignore_errors=True)
    else:
        raise HTTPException(400)
    return {"ok": True}


@app.get("/api/models")
def models_on_disk():
    ck = torch_hub_dir() / "checkpoints"
    have = {p.name.split("-")[0] for p in ck.glob("*.th")} if ck.is_dir() else set()
    out = {m: all(sig in have for sig in sigs) for m, sigs in DEMUCS_SIGS.items()}
    out.update({m: all((MODELS_DIR / f).is_file() for f in fs) for m, fs in RF_FILES.items()})
    return out


# --------------------------------------------------------------------------- karaoke split (lead vs backing vocals)
KARA_PARTS = ("vocals_lead", "vocals_backing")


def run_karaoke(sid: str) -> None:
    d = LIB / sid
    if not (d / "meta.json").exists():
        return
    if importlib.util.find_spec("audio_separator") is None:
        raise RuntimeError("מנוע RoFormer לא מותקן. הרץ את install.bat")
    update(sid, kara_status="running", kara_progress=0, kara_stage="טוען מודל קריוקי…", kara_error=None, kara_started=time.time())
    out = d / "_kara"
    shutil.rmtree(out, ignore_errors=True)
    rep = lambda **kw: update(sid, **{("kara_" + k): v for k, v in kw.items() if k in ("progress", "stage")})
    run_roformer(sid, [console_python(), str(BASE / "roformer_job.py"), str(d / "stems" / "vocals.flac"),
                       str(out), "karaoke", str(MODELS_DIR)], report=rep)
    if not d.exists():
        return
    update(sid, kara_stage="שומר את החלקים…")
    parts = {}
    for name in KARA_PARTS:
        w = out / f"{name}.wav"
        if not w.exists():
            raise RuntimeError("מודל הקריוקי לא החזיר את שני החלקים")
        parts[name], sr = sf.read(str(w), dtype="float32", always_2d=True)
    for name, a in parts.items():
        sf.write(str(d / "stems" / f"{name}.flac"), np.clip(a, -1, 1), sr, subtype="PCM_24")
    shutil.rmtree(out, ignore_errors=True)
    energy = {k: float(np.sum(a ** 2)) for k, a in parts.items()}
    tot = sum(energy.values()) or 1.0
    m = load_meta(sid)
    cache = dict(m.get("split_info") or {})
    cache["vocals:karaoke"] = {"lead": round(energy["vocals_lead"] / tot, 3), "backing": round(energy["vocals_backing"] / tot, 3)}
    update(sid, split_info=cache, kara_status="done", kara_stage="", kara_progress=1)
    try:
        apply_split(sid, "vocals", "karaoke", True)
    except HTTPException:
        pass


# --------------------------------------------------------------------------- phone remote
# The desktop app listens only on 127.0.0.1. When the user turns on "phone control", a second
# listener opens on the local network. Every request that does not come from this computer must
# carry the secret key from the QR code (stored by the phone as a cookie).
from fastapi import Request, WebSocket, WebSocketDisconnect
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse

REMOTE = {"server": None, "thread": None, "port": None, "desktops": set(), "remotes": set(), "loop": None}
LOCAL_HOSTS = {"127.0.0.1", "::1", "localhost"}
# What the phone page itself loads. Everything else (deleting, uploading, importing links, settings)
# stays on the computer; the phone's play/mix commands travel over /ws to the desktop window.
REMOTE_PATHS = re.compile(r"/(remote|remote\.webmanifest|icon\.png|i18n\.js|fonts/[\w.-]+\.woff2|api/songs|api/setlists|api/songs/[0-9a-f]{12}/cover)")


def settings_data() -> dict:
    try:
        return json.loads(SETTINGS.read_text(encoding="utf-8"))
    except Exception:
        return {}


def settings_patch(**kw) -> dict:
    d = settings_data()
    d.update(kw)
    tmp = SETTINGS.with_suffix(".tmp")
    tmp.write_text(json.dumps(d, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(tmp, SETTINGS)
    return d


def remote_key(new: bool = False) -> str:
    d = settings_data()
    k = d.get("remote_key")
    if new or not k:
        import secrets
        k = secrets.token_urlsafe(12)
        settings_patch(remote_key=k)
    return k


def is_local(host: str | None) -> bool:
    return (host or "") in LOCAL_HOSTS


@app.middleware("http")
async def remote_auth(request: Request, call_next):
    if not is_local(request.client.host if request.client else None):
        path = request.url.path
        if path in ("/remote", "/remote.webmanifest", "/icon.png") and request.query_params.get("k") == remote_key():
            resp = await call_next(request)
            resp.set_cookie("ss_key", remote_key(), max_age=3600 * 24 * 365, samesite="lax")
            return resp
        if request.cookies.get("ss_key") != remote_key():
            if path in ("/remote", "/"):
                return HTMLResponse("<meta name=viewport content='width=device-width'><body dir=rtl style='font:18px system-ui;padding:24px;background:#0a0b0d;color:#e7e9ec'>"
                                    "<h2>Playover</h2><p>כדי להתחבר, סרוק את קוד ה-QR מחלון \"שליטה מהטלפון\" במחשב.</p></body>", 401)
            return JSONResponse({"detail": "unauthorized"}, 401)
        if path == "/":
            return RedirectResponse("/remote")
        if request.method not in ("GET", "HEAD") or not REMOTE_PATHS.fullmatch(path):
            return JSONResponse({"detail": "not available from the phone"}, 403)
    return await call_next(request)


_HOSTS = {"t": 0.0, "ips": set()}


def allowed_host(host: str) -> bool:
    h = host.strip().lower()
    h = h[1:h.index("]")] if h.startswith("[") and "]" in h else h.rsplit(":", 1)[0] if h.count(":") == 1 else h
    if h in LOCAL_HOSTS:
        return True
    if time.time() - _HOSTS["t"] > 20:
        _HOSTS.update(t=time.time(), ips=set(lan_ips()))
    return h in _HOSTS["ips"]


class OriginGuard:
    """Only our own pages may talk to the app. A website open in another browser tab can't send it
    commands (Origin / Sec-Fetch-Site), and a hostname pointed at 127.0.0.1 (DNS rebinding) is refused."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] in ("http", "websocket") and not self.ok(scope):
            if scope["type"] == "http":
                await send({"type": "http.response.start", "status": 403,
                            "headers": [(b"content-type", b"text/plain; charset=utf-8")]})
                await send({"type": "http.response.body", "body": b"forbidden"})
            else:
                await send({"type": "websocket.close", "code": 4403})
            return
        await self.app(scope, receive, send)

    @staticmethod
    def ok(scope) -> bool:
        hd = {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in scope.get("headers", [])}
        host = hd.get("host", "")
        if not allowed_host(host):
            return False
        path = scope.get("path", "")
        if hd.get("sec-fetch-site") == "cross-site" and (path.startswith("/api") or path.startswith("/ws")):
            return False
        origin = hd.get("origin")
        changes = scope["type"] == "websocket" or scope.get("method", "GET") not in ("GET", "HEAD", "OPTIONS")
        if origin is not None and changes:
            if origin == "null" or origin.split("://", 1)[-1].lower() != host.lower():
                return False
        return True


app.add_middleware(OriginGuard)


def lan_ips() -> list[str]:
    import socket
    ips = []
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sk:
            sk.connect(("192.168.1.1", 9))      # no packet is sent; this just picks the LAN interface
            ips.append(sk.getsockname()[0])
    except Exception:
        pass
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            ip = info[4][0]
            if ip not in ips and not ip.startswith("127."):
                ips.append(ip)
    except Exception:
        pass
    private = [ip for ip in ips if ip.startswith(("192.168.", "10.")) or re.match(r"172\.(1[6-9]|2\d|3[01])\.", ip)]
    return private + [ip for ip in ips if ip not in private]


def start_remote_server() -> int:
    if REMOTE["server"] is not None:
        return REMOTE["port"]
    import uvicorn
    port = int(os.environ.get("PLAYOVER_REMOTE_PORT", "8765" if PORT != 8765 else "8766"))
    if port_state(port) != "free":
        import socket
        with socket.socket() as sk:
            sk.bind(("0.0.0.0", 0))
            port = sk.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(app, host="0.0.0.0", port=port, log_level="warning", log_config=None))
    t = threading.Thread(target=server.run, daemon=True)
    t.start()
    REMOTE.update(server=server, thread=t, port=port)
    return port


def stop_remote_server() -> None:
    srv = REMOTE.get("server")
    if srv is not None:
        srv.should_exit = True
    REMOTE.update(server=None, thread=None, port=None)


def network_id() -> tuple[str, str]:
    """(id, display name) of the network this computer is on: the Wi-Fi name, or the LAN subnet."""
    if os.name == "nt":
        try:
            out = subprocess.run(["netsh", "wlan", "show", "interfaces"], capture_output=True, timeout=4,
                                 creationflags=0x08000000).stdout.decode("utf-8", "replace")
            m = re.search(r"^\s*SSID\s*:\s*(.+?)\s*$", out, re.M)
            if m:
                return "wifi:" + m.group(1), m.group(1)
        except Exception:
            pass
    nets = sorted({".".join(ip.split(".")[:3]) for ip in lan_ips()})
    return ("lan:" + ",".join(nets), " · ".join(n + ".x" for n in nets)) if nets else ("", "")


def remote_watch() -> None:
    """Keeps the phone listener off on networks the user never approved (a cafe, a hotel, a venue)."""
    while True:
        try:
            if settings_data().get("remote_on"):
                nid, name = network_id()
                trusted = bool(nid) and nid in settings_data().get("remote_nets", [])
                if trusted and REMOTE["server"] is None:
                    start_remote_server()
                elif not trusted and REMOTE["server"] is not None:
                    stop_remote_server()
                    print(f"phone control paused: network '{name}' is not approved")
        except Exception as e:
            print("remote watch:", e)
        time.sleep(15)


def remote_info() -> dict:
    on = REMOTE["server"] is not None
    nid, name = network_id()
    nets = settings_data().get("remote_nets", [])
    ips = lan_ips()
    key = remote_key()
    urls = [f"http://{ip}:{REMOTE['port']}/remote?k={key}" for ip in ips] if on else []
    return {"on": on, "port": REMOTE["port"], "ips": ips, "urls": urls,
            "phones": len(REMOTE["remotes"]), "desktop": len(REMOTE["desktops"]),
            "want": bool(settings_data().get("remote_on")), "net": name, "trusted": bool(nid) and nid in nets,
            "nets": len(nets)}


class RemoteReq(BaseModel):
    on: bool = True
    new_key: bool = False
    forget: bool = False


@app.get("/api/remote")
def get_remote(request: Request):
    if not is_local(request.client.host if request.client else None):
        raise HTTPException(403)
    return remote_info()


@app.post("/api/remote")
def set_remote(req: RemoteReq, request: Request):
    if not is_local(request.client.host if request.client else None):
        raise HTTPException(403)
    if req.new_key:
        remote_key(new=True)
        for ws in list(REMOTE["remotes"]):
            try:
                asyncio_run(ws.close(code=4401))
            except Exception:
                pass
    if req.forget:
        settings_patch(remote_nets=[])
    if req.on:                      # switching it on here also approves the current network
        nid, _ = network_id()
        nets = settings_data().get("remote_nets", [])
        if nid and nid not in nets:
            settings_patch(remote_nets=nets + [nid])
        start_remote_server()
    else:
        stop_remote_server()
    settings_patch(remote_on=bool(req.on))
    time.sleep(0.4)
    return remote_info()


@app.get("/api/remote/qr.svg")
def remote_qr(url: str, request: Request):
    if not is_local(request.client.host if request.client else None):
        raise HTTPException(403)
    try:
        import qrcode
        import qrcode.image.svg
    except ImportError:
        raise HTTPException(500, "חסרה הספרייה qrcode. הרץ את install.bat")
    img = qrcode.make(url, image_factory=qrcode.image.svg.SvgPathImage, box_size=12, border=2)
    import io
    buf = io.BytesIO()
    img.save(buf)
    svg = buf.getvalue().decode()
    svg = svg.replace("<svg ", '<svg style="background:#fff" ', 1)
    return Response(svg, media_type="image/svg+xml")


def asyncio_run(coro):
    import asyncio
    loop = REMOTE.get("loop")
    if loop:
        asyncio.run_coroutine_threadsafe(coro, loop)


def broadcast_remote(msg: dict, to: str = "remotes") -> None:
    for ws in list(REMOTE[to]):
        asyncio_run(ws.send_json(msg))


@app.websocket("/ws")
async def ws_endpoint(ws: WebSocket):
    import asyncio
    host = ws.client.host if ws.client else None
    role = ws.query_params.get("role", "remote")
    if not is_local(host) and (ws.cookies.get("ss_key") != remote_key() and ws.query_params.get("k") != remote_key()):
        await ws.close(code=4401)
        return
    if role == "desktop" and not is_local(host):
        await ws.close(code=4403)
        return
    await ws.accept()
    REMOTE["loop"] = asyncio.get_running_loop()
    group = REMOTE["desktops" if role == "desktop" else "remotes"]
    group.add(ws)
    others = REMOTE["remotes" if role == "desktop" else "desktops"]
    try:
        if role == "remote":
            for d in list(REMOTE["desktops"]):          # ask the desktop for a fresh state
                await d.send_json({"type": "hello"})
            if not REMOTE["desktops"]:
                await ws.send_json({"type": "nodesktop"})
        while True:
            msg = await ws.receive_json()
            if isinstance(msg, dict) and msg.get("type") == "ping":     # heartbeat: answered here, not relayed
                await ws.send_json({"type": "pong", "desktop": bool(REMOTE["desktops"])})
                continue
            for o in list(others):
                try:
                    await o.send_json(msg)
                except Exception:
                    others.discard(o)
    except WebSocketDisconnect:
        pass
    except Exception:
        pass
    finally:
        group.discard(ws)
        if role == "desktop":
            for r in list(REMOTE["remotes"]):
                try:
                    await r.send_json({"type": "nodesktop"})
                except Exception:
                    pass


@app.get("/remote")
def remote_page():
    return page("remote.html")


@app.get("/remote.webmanifest")
def remote_manifest():
    lang = ui_lang()
    return JSONResponse({"name": "Playover Remote", "short_name": "Playover", "start_url": "/remote",
                         "display": "standalone", "background_color": "#0a0b0d", "theme_color": "#0a0b0d",
                         "orientation": "portrait", "lang": lang, "dir": UI_LANGS[lang],
                         "icons": [{"src": "/icon.png", "sizes": "256x256", "type": "image/png"}]},
                        media_type="application/manifest+json")


@app.get("/{name}")
def static_file(name: str):
    p = STATIC / name
    if name and p.is_file() and p.resolve().parent == STATIC.resolve():
        return FileResponse(p)
    raise HTTPException(404)


def startup_queue() -> None:
    shutil.rmtree(PREVIEWS, ignore_errors=True)
    for p in LIB.glob("*/meta.json"):
        try:
            mm = json.loads(p.read_text(encoding="utf-8"))
            if mm.get("kara_status") in ("queued", "running"):
                mm.update(kara_status="error", kara_error="הופסק כשהתוכנה נסגרה. נסו שוב", kara_stage="")
                save_meta(mm)
        except Exception:
            pass
    pending, upgrade, lyrics = [], [], []
    for p in LIB.glob("*/meta.json"):
        try:
            m = json.loads(p.read_text(encoding="utf-8"))
        except Exception:
            continue
        if m.get("status") in ("queued", "downloading", "separating", "analyzing"):
            m.update(status="queued", stage="בתור", progress=0, started_at=None)
            save_meta(m)
            pending.append(m)
        elif m.get("status") == "ready":
            if (m.get("analysis") or {}).get("v", 1) < ANALYSIS_VERSION:
                m["reanalyzing"] = True
                save_meta(m)
                upgrade.append(m)
            if m.get("lyrics_status") in ("queued", "running"):
                m.update(lyrics_status="queued", lyrics_progress=0)
                save_meta(m)
                lyrics.append(m)
    for m in sorted(pending, key=lambda m: m.get("added", 0)):
        job_q.put(("sep", m["id"], None))
    for m in upgrade:                       # songs from older versions get chords etc.
        job_q.put(("analyze", m["id"], None))
    for m in lyrics:
        job_q.put(("lyrics", m["id"], {"model": m.get("lyrics_model", "turbo"),
                                       "language": m.get("lyrics_language", "auto")}))


def port_state(port: int) -> str:
    """'ours' if Playover already answers there, 'busy' if something else does, else 'free'."""
    import socket
    import urllib.request
    with socket.socket() as sk:
        sk.settimeout(0.3)
        if sk.connect_ex((HOST, port)) != 0:
            return "free"
    try:
        with urllib.request.urlopen(f"http://{HOST}:{port}/api/status", timeout=1) as r:
            return "ours" if "demucs" in json.loads(r.read()) else "busy"
    except Exception:
        return "busy"


def free_port() -> int:
    import socket
    with socket.socket() as sk:
        sk.bind((HOST, 0))
        return sk.getsockname()[1]


def wait_for_server(port: int, timeout: float = 20) -> bool:
    end = time.time() + timeout
    while time.time() < end:
        if port_state(port) == "ours":
            return True
        time.sleep(0.15)
    return False


def set_windows_icon(title: str) -> None:
    """pywebview can't set the window icon on Windows, so do it through the Win32 API."""
    if os.name != "nt":
        return
    try:
        import ctypes
        u = ctypes.windll.user32
        ico = str(STATIC / "icon.ico")
        for _ in range(50):
            hwnd = u.FindWindowW(None, title)
            if hwnd:
                break
            time.sleep(0.1)
        if not hwnd:
            return
        for size, which in ((16, 0), (32, 1)):              # ICON_SMALL, ICON_BIG
            h = u.LoadImageW(None, ico, 1, size, size, 0x10)   # IMAGE_ICON, LR_LOADFROMFILE
            if h:
                u.SendMessageW(hwnd, 0x80, which, h)        # WM_SETICON
    except Exception:
        pass


def shutdown() -> None:
    proc = current.get("proc")
    if proc is not None:          # interrupted song is re-queued on the next start
        try:
            proc.kill()
        except Exception:
            pass
    os._exit(0)


if __name__ == "__main__":
    adopt_legacy_models()
    for leftover in (UPDATE_DIR / "new", UPDATE_DIR / "update.zip"):     # from the last update, if any
        try:
            shutil.rmtree(leftover) if leftover.is_dir() else leftover.unlink(missing_ok=True)
        except Exception:
            pass
    threading.Thread(target=measure_engine, daemon=True).start()
    # pythonw.exe (desktop shortcut) has no console: send output to a log file instead
    if sys.stdout is None or sys.stderr is None:
        log = open(BASE / "app.log", "w", encoding="utf-8", buffering=1)
        sys.stdout = sys.stderr = log
    if os.name == "nt":
        try:  # own taskbar entry instead of being grouped with Python
            import ctypes
            ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("Playover.App")
        except Exception:
            pass

    import uvicorn

    if importlib.util.find_spec("demucs") is None:
        print("!! Demucs is not installed in this Python:", sys.executable)
        print("   Run install.bat")

    state = port_state(PORT)
    port = PORT
    if state == "busy":
        port = free_port()
    if state != "ours":            # start our own server (unless one is already running)
        startup_queue()
        threading.Thread(target=worker, daemon=True).start()
        server = uvicorn.Server(uvicorn.Config(app, host=HOST, port=port, log_level="warning",
                                               log_config=None))
        threading.Thread(target=server.run, daemon=True).start()
        if not wait_for_server(port):
            print("!! The server did not start")
            sys.exit(1)
    url = f"http://{HOST}:{port}"
    print(f"Playover {VERSION} is running at {url}")
    if state != "ours":
        threading.Thread(target=remote_watch, daemon=True).start()     # starts the remote only on an approved network

    use_window = not os.environ.get("PLAYOVER_BROWSER")
    webview = None
    if use_window:
        try:
            import webview  # pywebview
        except ImportError:
            print("pywebview is not installed - opening in the browser instead (run install.bat to get the app window)")

    if webview is not None:
        try:
            webview.settings["ALLOW_DOWNLOADS"] = True
        except Exception:
            pass
        title = "Playover"
        win = webview.create_window(title, url, width=1320, height=900, min_size=(900, 640),
                                    background_color="#0f1115", text_select=True)
        win.events.shown += lambda: threading.Thread(target=set_windows_icon, args=(title,),
                                                      daemon=True).start()
        try:                       # keep WebView2's profile inside the app folder too
            webview.start(private_mode=True, storage_path=str(CACHE / "webview"))
        except TypeError:          # older pywebview
            webview.start()
        shutdown()                 # window closed -> quit the whole app
    else:
        if not os.environ.get("PLAYOVER_NO_BROWSER"):
            webbrowser.open(url)
        print("Press Ctrl+C to quit")
        try:
            while True:
                time.sleep(1)
        except KeyboardInterrupt:
            shutdown()
