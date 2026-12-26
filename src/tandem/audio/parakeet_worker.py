"""Long-lived Parakeet recogniser: load the model once, answer many utterances.

Runs under whichever Python has `sherpa_onnx` (it may be a different venv from
Tandem's), so this file imports nothing from Tandem.

Protocol, both ways over pipes:
  request:  one JSON line {"id": n, "rate": 16000, "bytes": N} then N bytes PCM16LE mono
  response: one JSON line {"id": n, "text": "..."} or {"id": n, "error": "..."}
The first line written is {"ready": true} once the model is loaded.
"""
import json
import sys


def main() -> int:
    model_dir, threads = sys.argv[1], int(sys.argv[2])
    out = sys.stdout
    try:
        import numpy as np
        import sherpa_onnx

        rec = sherpa_onnx.OfflineRecognizer.from_transducer(
            encoder=f"{model_dir}/encoder.int8.onnx",
            decoder=f"{model_dir}/decoder.int8.onnx",
            joiner=f"{model_dir}/joiner.int8.onnx",
            tokens=f"{model_dir}/tokens.txt",
            num_threads=threads,
            model_type="nemo_transducer",
            provider="cpu",
        )
    except Exception as exc:
        out.write(json.dumps({"error": f"{type(exc).__name__}: {exc}"}) + "\n")
        out.flush()
        return 1
    out.write(json.dumps({"ready": True}) + "\n")
    out.flush()

    stdin = sys.stdin.buffer
    while True:
        line = stdin.readline()
        if not line:
            return 0
        req = json.loads(line)
        pcm = stdin.read(int(req["bytes"]))
        try:
            samples = np.frombuffer(pcm, dtype=np.int16).astype(np.float32) / 32768.0
            stream = rec.create_stream()
            stream.accept_waveform(int(req["rate"]), samples)
            rec.decode_stream(stream)
            resp = {"id": req["id"], "text": stream.result.text.strip()}
        except Exception as exc:
            resp = {"id": req["id"], "error": f"{type(exc).__name__}: {exc}"}
        out.write(json.dumps(resp) + "\n")
        out.flush()


if __name__ == "__main__":
    sys.exit(main())
