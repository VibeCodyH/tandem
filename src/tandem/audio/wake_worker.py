"""Long-lived ~5 MB sherpa-onnx KeywordSpotter wake-word worker.

Runs under whichever Python has `sherpa_onnx` + `numpy` (e.g. Tandem's
`voice-venv`), using <15 MB RAM while Tandem sleeps so the 1 GB Parakeet model
can stay unloaded and cloud-STT users can still sleep hands-free.

Protocol over stdin/stdout:
  startup:  one JSON line {"ready": true} (or {"error": "..."})
  request:  {"id": n, "rate": 16000, "bytes": N} followed by N bytes mono PCM16LE
            or {"id": n, "reset": true}
  response: {"id": n, "keyword": "HEY TANDEM", "end_s": 0.42}
"""
from __future__ import annotations

import json
from pathlib import Path
import sys


def _find_first(model_dir: Path, patterns: tuple[str, ...]) -> Path | None:
    for pat in patterns:
        matches = sorted(model_dir.glob(pat))
        if matches:
            return matches[0]
    return None


def _ensure_keywords_file(model_dir: Path, keywords: list[str]) -> Path:
    kw_path = model_dir / "tandem_keywords.txt"
    tokens_file = model_dir / "tokens.txt"
    if kw_path.is_file():
        return kw_path
    # Prefer the bundled keywords file if present, else write plain uppercase lines.
    bundled = model_dir / "keywords.txt"
    if bundled.is_file() and not keywords:
        return bundled
    try:
        import sherpa_onnx

        bpe = _find_first(model_dir, ("bpe.model", "*.model"))
        if bpe is not None and hasattr(sherpa_onnx, "text2token"):
            tokenized = sherpa_onnx.text2token(
                keywords,
                tokens=str(tokens_file),
                tokens_type="bpe",
                bpe_model=str(bpe),
            )
            lines = [" ".join(toks) for toks in tokenized if toks]
            if lines:
                kw_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
                return kw_path
    except Exception:
        pass
    # Fallback: character/word lines (works for char-token models or pre-tokenized files)
    lines = [" ".join(list(k.upper().replace(" ", "_"))) for k in keywords if k.strip()]
    if lines:
        kw_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        return kw_path
    return bundled


def main() -> int:
    model_dir = Path(sys.argv[1])
    threads = int(sys.argv[2]) if len(sys.argv) > 2 else 1
    keywords = json.loads(sys.argv[3]) if len(sys.argv) > 3 else ["HEY TANDEM", "WAKE UP TANDEM", "TANDEM WAKE UP"]
    out = sys.stdout
    try:
        import numpy as np
        import sherpa_onnx

        encoder = _find_first(model_dir, ("encoder-*.int8.onnx", "encoder*.onnx"))
        decoder = _find_first(model_dir, ("decoder-*.int8.onnx", "decoder*.onnx"))
        joiner = _find_first(model_dir, ("joiner-*.int8.onnx", "joiner*.onnx"))
        tokens = model_dir / "tokens.txt"
        if not (encoder and decoder and joiner and tokens.is_file()):
            raise FileNotFoundError(f"incomplete KWS model in {model_dir}")
        kw_file = _ensure_keywords_file(model_dir, keywords)
        kws = sherpa_onnx.KeywordSpotter(
            tokens=str(tokens),
            encoder=str(encoder),
            decoder=str(decoder),
            joiner=str(joiner),
            num_threads=threads,
            keywords_file=str(kw_file),
            provider="cpu",
        )
        stream = kws.create_stream()
    except Exception as exc:
        out.write(json.dumps({"error": f"{type(exc).__name__}: {exc}"}) + "\n")
        out.flush()
        return 1

    out.write(json.dumps({"ready": True}) + "\n")
    out.flush()

    stdin = sys.stdin.buffer
    stream_samples = 0
    while True:
        line = stdin.readline()
        if not line:
            return 0
        req = json.loads(line.decode("utf-8"))
        rid = req.get("id")
        if req.get("reset"):
            stream = kws.create_stream()
            stream_samples = 0
            out.write(json.dumps({"id": rid, "keyword": "", "end_s": 0.0}) + "\n")
            out.flush()
            continue
        n_bytes = int(req.get("bytes", 0))
        rate = int(req.get("rate", 16000))
        pcm = stdin.read(n_bytes) if n_bytes > 0 else b""
        try:
            samples = np.frombuffer(pcm, dtype=np.int16).astype(np.float32) / 32768.0
            stream.accept_waveform(rate, samples)
            stream_samples += len(samples)
            while kws.is_ready(stream):
                kws.decode_stream(stream)
            res = kws.get_result(stream)
            kw = str(getattr(res, "keyword", res) or "").strip()
            end_s = stream_samples / float(max(1, rate))
            if kw:
                ts = getattr(res, "timestamps", None)
                if ts:
                    end_s = float(ts[-1])
                kws.reset_stream(stream)
                stream_samples = 0
            out.write(json.dumps({"id": rid, "keyword": kw, "end_s": round(end_s, 4)}) + "\n")
        except Exception as exc:
            out.write(json.dumps({"id": rid, "error": str(exc)[:240]}) + "\n")
        out.flush()


if __name__ == "__main__":
    sys.exit(main())
