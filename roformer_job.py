"""Separate a song with RoFormer models (via the audio-separator package).
Run by app.py as a child process:
    python roformer_job.py <input audio> <output dir> <mode> <models dir>

mode:
  sw      BS-RoFormer SW: one pass, 6 stems (vocals, drums, bass, guitar, piano, other)
  max     Mel-RoFormer (Kim) for the vocals, then BS-RoFormer SW on the instrumental
  vocals  Mel-RoFormer (Kim) only: vocals + no_vocals
  karaoke Mel-RoFormer Karaoke (aufr33 & viperx) on a vocals stem: vocals_lead + vocals_backing
Writes <output dir>/<stem>.wav (float32). Prints "STAGE i/n text" lines for the progress bar.
"""
import logging
import os
import re
import shutil
import sys
import tempfile

import numpy as np
import soundfile as sf

VOCALS_MODEL = "vocals_mel_band_roformer.ckpt"   # Kim Mel-RoFormer: top vocal SDR in audio-separator's tests
SW_MODEL = "BS-Roformer-SW.ckpt"                 # jarredou BS-RoFormer SW: 6 stems incl. guitar and piano
KARAOKE_MODEL = "mel_band_roformer_karaoke_aufr33_viperx_sdr_10.1956.ckpt"   # lead vocal vs everything else
NAMES = {"vocals": "vocals", "instrumental": "no_vocals", "other": "other", "drums": "drums",
         "bass": "bass", "guitar": "guitar", "piano": "piano", "no vocals": "no_vocals"}


def stage(i, n, text):
    print(f"STAGE {i}/{n} {text}", flush=True)


def load_wav(path, out_path):
    """Decode any input to a 44.1 kHz stereo float WAV the separator reads reliably."""
    try:
        a, sr = sf.read(path, dtype="float32", always_2d=True)
    except Exception:
        import librosa
        y, sr = librosa.load(path, sr=None, mono=False)
        a = np.atleast_2d(y).T.astype(np.float32)
    if a.shape[1] == 1:
        a = np.repeat(a, 2, axis=1)
    a = a[:, :2]
    if sr != 44100:
        import librosa
        a = librosa.resample(a.T, orig_sr=sr, target_sr=44100).T.astype(np.float32)
    sf.write(out_path, a, 44100, subtype="FLOAT")
    return len(a)


def run(sep, model, wav, workdir):
    sep.load_model(model_filename=model)
    files = sep.separate(wav)
    out = {}
    for f in files:
        p = f if os.path.isabs(f) else os.path.join(workdir, f)
        m = re.search(r"_\(([^)]+)\)", os.path.basename(p))
        if not m:
            continue
        name = NAMES.get(m.group(1).strip().lower())
        if name:
            a, _ = sf.read(p, dtype="float32", always_2d=True)
            out[name] = a
    return out


def main():
    src, outdir, mode, models_dir = sys.argv[1:5]
    os.makedirs(outdir, exist_ok=True)
    os.makedirs(models_dir, exist_ok=True)
    from audio_separator.separator import Separator

    work = tempfile.mkdtemp(prefix="rf_")
    try:
        wav = os.path.join(work, "input.wav")
        n = load_wav(src, wav)
        sep = Separator(log_level=logging.WARNING, model_file_dir=models_dir, output_dir=work,
                        output_format="WAV", use_soundfile=True, normalization_threshold=1.0,
                        amplification_threshold=0.0, sample_rate=44100)
        stems = {}
        if mode == "sw":
            stage(1, 1, "BS-RoFormer SW")
            stems = run(sep, SW_MODEL, wav, work)
        elif mode == "vocals":
            stage(1, 1, "Mel-RoFormer שירה")
            stems = run(sep, VOCALS_MODEL, wav, work)
        elif mode == "max":
            stage(1, 2, "Mel-RoFormer שירה")
            v = run(sep, VOCALS_MODEL, wav, work)
            stems["vocals"] = v["vocals"]
            inst = v.get("no_vocals")
            if inst is None:
                a, _ = sf.read(wav, dtype="float32", always_2d=True)
                k = min(len(a), len(v["vocals"]))
                inst = a[:k] - v["vocals"][:k]
            inst_wav = os.path.join(work, "instrumental.wav")
            sf.write(inst_wav, inst, 44100, subtype="FLOAT")
            stage(2, 2, "BS-RoFormer SW כלים")
            rest = run(sep, SW_MODEL, inst_wav, work)
            # what SW still hears as "vocals" in the instrumental is bleed: keep it in "other"
            leftover = rest.pop("vocals", None)
            if leftover is not None and "other" in rest:
                k = min(len(leftover), len(rest["other"]))
                rest["other"] = rest["other"][:k] + leftover[:k]
            stems.update(rest)
        elif mode == "karaoke":
            # fed the vocals stem: the model's "vocals" is the lead singer, the rest is the backing vocals
            stage(1, 1, "Mel-RoFormer קריוקי")
            sep.load_model(model_filename=KARAOKE_MODEL)
            got = {}
            files = sep.separate(wav)
            print("NOTE מחשב את קולות הרקע…", flush=True)
            for f in files:
                p = f if os.path.isabs(f) else os.path.join(work, f)
                m = re.search(r"_\(([^)]+)\)", os.path.basename(p))
                if m:
                    got[m.group(1).strip().lower()], _ = sf.read(p, dtype="float32", always_2d=True)
            lead = next((got[k] for k in got if "vocal" in k and "instrument" not in k and "back" not in k), None)
            if lead is None:
                raise SystemExit("the karaoke model returned no lead vocal: " + ",".join(got))
            a, _ = sf.read(wav, dtype="float32", always_2d=True)
            k = min(len(a), len(lead))
            stems = {"vocals_lead": lead[:k], "vocals_backing": a[:k] - lead[:k]}   # the two always add up to the original
        else:
            raise SystemExit(f"unknown mode {mode}")
        if not stems:
            raise SystemExit("the separator produced no stems")
        print("NOTE שומר את החלקים…", flush=True)
        for name, a in stems.items():
            a = a[:n] if len(a) >= n else np.pad(a, ((0, n - len(a)), (0, 0)))
            sf.write(os.path.join(outdir, f"{name}.wav"), a, 44100, subtype="FLOAT")
        print("STEMS " + ",".join(sorted(stems)), flush=True)
    finally:
        shutil.rmtree(work, ignore_errors=True)


if __name__ == "__main__":
    main()
