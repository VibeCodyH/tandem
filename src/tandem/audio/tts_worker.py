"""Long-lived sherpa-onnx neural TTS worker (Kokoro or Piper VITS).

Runs under whichever Python has `sherpa_onnx` + `numpy` (e.g. Tandem's
`voice-venv`), so this file imports nothing from Tandem.

Protocol over stdin/stdout:
  startup:  one JSON line {"ready": true, "sample_rate": 22050, "engine": "piper"|"kokoro"}
  request:  one JSON line {"id": n, "text": "...", "sid": 0, "speed": 1.0}
  response: one JSON line {"id": n, "rate": 22050, "bytes": N} followed by N bytes mono PCM16LE
            (or {"id": n, "error": "..."} with no binary payload)
"""
from __future__ import annotations

import json
from pathlib import Path
import sys


def _build_tts(sherpa_onnx, model_dir: Path, threads: int):
    tokens = model_dir / "tokens.txt"
    data_dir = model_dir / "espeak-ng-data"
    lexicon = model_dir / "lexicon.txt"
    voices = model_dir / "voices.bin"

    if voices.is_file() and (model_dir / "model.onnx").is_file():
        kokoro = sherpa_onnx.OfflineTtsKokoroModelConfig(
            model=str(model_dir / "model.onnx"),
            voices=str(voices),
            tokens=str(tokens),
            data_dir=str(data_dir) if data_dir.is_dir() else "",
            lexicon=str(lexicon) if lexicon.is_file() else "",
        )
        model_cfg = sherpa_onnx.OfflineTtsModelConfig(
            kokoro=kokoro,
            num_threads=threads,
            provider="cpu",
        )
        engine = "kokoro"
    else:
        onnx_files = sorted(model_dir.glob("*.onnx"))
        if not onnx_files:
            raise FileNotFoundError(f"no .onnx model file found in {model_dir}")
        vits = sherpa_onnx.OfflineTtsVitsModelConfig(
            model=str(onnx_files[0]),
            tokens=str(tokens),
            data_dir=str(data_dir) if data_dir.is_dir() else "",
            lexicon=str(lexicon) if lexicon.is_file() else "",
        )
        model_cfg = sherpa_onnx.OfflineTtsModelConfig(
            vits=vits,
            num_threads=threads,
            provider="cpu",
        )
        engine = "piper"

    cfg = sherpa_onnx.OfflineTtsConfig(model=model_cfg, max_num_sentences=1)
    return sherpa_onnx.OfflineTts(cfg), engine


def main() -> int:
    model_dir = Path(sys.argv[1])
    threads = int(sys.argv[2]) if len(sys.argv) > 2 else 2
    out_buf = sys.stdout.buffer
    try:
        import numpy as np
        import sherpa_onnx

        tts, engine = _build_tts(sherpa_onnx, model_dir, threads)
    except Exception as exc:
        out_buf.write((json.dumps({"error": f"{type(exc).__name__}: {exc}"}) + "\n").encode("utf-8"))
        out_buf.flush()
        return 1

    hello = {"ready": True, "sample_rate": int(tts.sample_rate), "engine": engine}
    out_buf.write((json.dumps(hello) + "\n").encode("utf-8"))
    out_buf.flush()

    stdin = sys.stdin.buffer
    while True:
        line = stdin.readline()
        if not line:
            return 0
        try:
            req = json.loads(line.decode("utf-8"))
            rid = req.get("id")
            text = str(req.get("text") or "").strip()
            sid = int(req.get("sid", 0))
            speed = float(req.get("speed", 1.0))
            if not text:
                hdr = json.dumps({"id": rid, "rate": int(tts.sample_rate), "bytes": 0}) + "\n"
                out_buf.write(hdr.encode("utf-8"))
                out_buf.flush()
                continue
            audio = tts.generate(text, sid=sid, speed=speed)
            samples = np.asarray(audio.samples, dtype=np.float32)
            pcm = np.clip(np.rint(samples * 32767.0), -32768.0, 32767.0).astype(np.int16).tobytes()
            hdr = json.dumps({"id": rid, "rate": int(audio.sample_rate), "bytes": len(pcm)}) + "\n"
            out_buf.write(hdr.encode("utf-8"))
            out_buf.write(pcm)
            out_buf.flush()
        except Exception as exc:
            err = json.dumps({"id": req.get("id") if isinstance(req, dict) else None, "error": str(exc)[:240]}) + "\n"
            out_buf.write(err.encode("utf-8"))
            out_buf.flush()


if __name__ == "__main__":
    sys.exit(main())
