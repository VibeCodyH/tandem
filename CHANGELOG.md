# Changelog

## v0.3.0 (2026-12-26)

Major cross-platform, accessibility, local-audio, and local-4B reliability release (Waves 1–10 + live benchmark verification across Linux, macOS, and Windows).

### Accessibility & Nonverbal / Hands-Free Input
- **Pointer-free direct accessibility execution & `Background (pointer stays yours)` mode** (`AT-SPI2`, macOS `AXUIElement`, Windows UI Automation `press`, `focus`, `set_value`, `scroll_to`).
- **Optional webcam Face Switches (`python -m pip install -e '.[face]'` from the checkout in Tandem's environment) & Semantic Head-Dwell** (`src/tandem/input/face_switch.py`): 52 ARKit blendshapes with hold debounce, hysteresis, and asymmetric wink guards (mouth open = silent emergency stop, eyebrow raise = confirm/wake, left wink = click, right wink = cancel) plus magnetic accessibility snapping.
- **Assistive & Controller `PointerTravel` drift presets** (`normal`, `assistive`, `controller`, `keys_only`) so tremors or stick drift never prematurely cancel tasks.
- **`Show-Me` guidance mode** (`"where is Export"`, `"show me where Save is"`): highlights controls cleanly without clicking until you confirm.
- **Instant offline local OCR clicking (`src/tandem/act/ocr.py`)**: Apple Vision on macOS, `rapidocr-onnxruntime` / `tesseract` + white-on-color inverted contrast pass on Linux & Windows — unlocks zero-LLM clicking inside Canvas, PDFs, Electron, and games.
- **Spatial/ordinal disambiguation & chained local commands**: `"click second Delete in top left"`, `"select all and copy"`, `"copy then next tab then paste"`.
- **Dual-STT 300 ms Rescue (`src/tandem/audio/rescue.py`)**: automatic secondary fallback (`primary+rescue` STT specs) for dysarthric, soft, or heavily accented speech.

### Full-Duplex Local Audio Stack (Zero Cloud Required)
- **Partitioned-block FDAF two-filter software Echo Canceller (`src/tandem/audio/echo.py`)**: true talk-over-TTS barge-in across Linux, macOS, and Windows.
- **Streaming local neural TTS (`tandem tts-setup`)**: `sherpa-onnx` Piper/Kokoro voices + native Windows `System.Speech` fallback.
- **Speech-safe boost-only `AdaptiveAGC` + silent-mic alert (`src/tandem/audio/agc.py`)** for soft-spoken or far-field wheelchair-mounted mics.
- **~5 MB `KeywordSpotter` wake word (`tandem wake-setup`)** with single-breath command splitting (*"Hey Tandem, open YouTube"*).

### Local 4B Speed, Reliability & 1-Command Onboarding
- **1-command `tandem model-setup` (`src/tandem/model_setup.py`)**: detects VRAM/RAM across Linux, macOS, and Windows, selects `Tandem-4B-R2-GGUF` `Q4_K_M` (2.6 GB) vs `Q8_0` (4.2 GB), and pairs with anti-CSRF `ManagedLlamaServer` (`--api-prefix`, relative `cwd` paths, `PR_SET_PDEATHSIG` / Win32 Job Object lifecycle).
- **1-command `tandem connect claude-code|cursor|codex`** local MCP registration.
- **`<1 ms` `EndCheck` verifier, `SelectionGuard`, `A-B-A-B` oscillation detector, discrete `ticked` toggle verification, `[NEW]`-first controls, dynamic per-app hints, directional scroll verifier, and strict `should_skip_image` controls-only fast turns** (verified 2.7× faster on unambiguous single-control turns and flipping `email-inbox-forward` from a 28-turn timeout failure to a 5-turn pass).
- **Safe hold-until-match `SpeculativePlanner`** (`WastedCalls <= 2`), **optional 2-slot Fast-4B → Smart fallback escalation**, **secret-free semantic voice routines (`macros.toml`)**, **reversible `ActionHistory` undo stack**, and **2-minute HMAC-signed `Continue` checkpoint**.

### Privacy, Security & OS Resilience
- **Fail-closed pre-JPEG pixel blackout** over password fields and vault/incognito/excluded windows before downscale and JPEG encoding.
- **Sticky document-level prompt-injection tainting (`DocumentTaintGuard`)** across turns via full-tree background AX scanning.
- **`QuietWatch` speaker-spoof defense + verb-named confirmations** (*"yes, send"*, *"yes, pay"*, *"yes, delete"*), **optional on-device `SpeakerVoiceprint` lock** (emergency stop always bypasses), redacted `telemetry.py`, planner SSRF URL guard, and single-use 30 s MCP `observation_id`.
- **Full Windows 10/11 & macOS 14+ support**, **GNOME/KDE Wayland `xdg-desktop-portal` backend**, **pure-Python `jeepney` AT-SPI2 fallback**, and **Job-Object-supervised out-of-process Windows UIA worker (`1.1 s` watchdog)**.
- **Live-benchmark verified fixes**: exact unstretched 16:9 `1280×720` geometry in `fit_size(..., align=32)` (`<=1%` aspect distortion cap) and verified Hugging Face `PokeBench/Tandem-4B-R2-GGUF` filenames.

## v0.2.0
- Initial open-source cross-platform hands-free Tandem release with `Tandem-4B-R2-GGUF` support and 4-way sharded CI.
