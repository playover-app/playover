"""Transcribe the vocals stem with OpenAI Whisper. Run by app.py as a child process:
    python lyrics_job.py <vocals.flac> <out.json> <model> <language|auto>
"""
import json
import sys

import numpy as np
import soundfile as sf


def main() -> None:
    src, out, model_name, lang = sys.argv[1:5]
    import librosa
    import whisper
    try:
        import torch
        cuda = torch.cuda.is_available()
    except Exception:
        cuda = False

    a, sr = sf.read(src, dtype="float32", always_2d=True)
    y = librosa.resample(a.mean(axis=1), orig_sr=sr, target_sr=16000).astype(np.float32)
    peak = float(np.max(np.abs(y))) or 1.0
    y = y / peak * 0.9                      # quiet vocal stems transcribe better normalised

    dev = "cuda" if cuda else "cpu"
    print("DEVICE", dev, flush=True)
    model = whisper.load_model(model_name, device=dev)
    res = whisper.transcribe(
        model, y, language=None if lang == "auto" else lang, word_timestamps=True,
        condition_on_previous_text=False, verbose=False, fp16=(dev == "cuda"),
        no_speech_threshold=0.6, logprob_threshold=-1.0, compression_ratio_threshold=2.4,
    )

    # Whisper likes to "hear" words in silence. Drop lines where the vocal stem is near silent.
    frame = 1600
    rms = np.sqrt(np.mean(y[: len(y) // frame * frame].reshape(-1, frame) ** 2, axis=1))
    loud = float(np.percentile(rms, 95)) or 1e-6
    lines = []
    for seg in res.get("segments", []):
        text = seg.get("text", "").strip()
        if not text:
            continue
        s, e = float(seg["start"]), float(seg["end"])
        part = rms[int(s * 10): max(int(s * 10) + 1, int(e * 10))]
        if part.size and float(part.mean()) < loud * 0.06:
            continue
        if seg.get("no_speech_prob", 0) > 0.75 and seg.get("avg_logprob", 0) < -0.8:
            continue
        words = [{"w": w["word"], "s": round(float(w["start"]), 2), "e": round(float(w["end"]), 2)}
                 for w in seg.get("words", []) if w.get("word", "").strip()]
        lines.append({"s": words[0]["s"] if words else round(s, 2),
                      "e": words[-1]["e"] if words else round(e, 2), "t": text, "w": words})
    with open(out, "w", encoding="utf-8") as f:
        json.dump({"language": res.get("language"), "model": model_name, "lines": lines}, f,
                  ensure_ascii=False)


if __name__ == "__main__":
    main()
