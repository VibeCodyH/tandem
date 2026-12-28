<p align="center">
  <img src="assets/tandem-icon.png" alt="Tandem icon" width="120">
</p>

<h1 align="center">Tandem</h1>

<p align="center"><b>Free, open-source, local-first voice &amp; face computer-use agent for Linux, macOS, and Windows.</b></p>

Voice-driven desktop control shouldn't be locked behind a Mac and a $100/month cloud subscription. **Tandem** brings effortless, private, hands-free desktop control to **Linux, macOS, and Windows** — built with physically disabled and nonverbal users as a first-class priority.

Hit one shortcut (or speak a wake word, or raise an eyebrow), say what you want, and work side-by-side with your AI — *in tandem*. Run 100% locally at **$0** on a 6 GB GPU or 8 GB Apple Silicon Mac with **[Tandem-4B R2](https://huggingface.co/PokeBench/Tandem-4B-R2-GGUF)**, or plug in any cloud model you prefer.

---

## Why Tandem?

- **Runs on Linux (daily-tested), plus early preview for macOS & Windows:** Built and live-tested on Linux (Hyprland, Sway, X11), with macOS 14+ and Windows 10/11 backends + GNOME/KDE Wayland portal passing 3-OS CI and looking for real-world hardware testers.
- **$0 local option that ties paid cloud models:** `Tandem-4B R2` (`2.6 GB` Q4_K_M, Apache-2.0) scores **82/130** on MiniWoB++ — matching paid Claude Haiku (`84/130`) with nothing leaving your machine.
- **Built for real accessibility:** Pointer-free **Background mode** (`pointer stays yours`), tremor & controller-drift filters, **Show-Me** highlight-only guidance, offline OCR clicking for Canvas/PDFs/games, full-duplex software echo cancellation, local neural TTS, **Dual-STT rescue** for soft or accented speech, and an **early-preview** optional webcam Face Switches & Semantic Head-Dwell module (the optional `face` extra).
- **Privacy & safety by default:** Fail-closed pre-JPEG pixel blackout on password fields & vaults/incognito windows, sticky document-level prompt-injection tainting, `QuietWatch` speaker-spoof defense, verb-named confirmations (*"yes, send"*, *"yes, delete"*), and optional on-device speaker voiceprint lock.

---

## Use it without touching anything

Tandem can start asleep at login, wake on your voice, and handle everyday control directly on your computer — **no AI model, no API key, and no network needed**:

| Say | What happens |
|---|---|
| *"Hey Tandem, open YouTube"* / *"wake up"* / *"go to sleep"* | Single-breath wake word (~5 MB RAM) or sleep mode. While asleep, room audio stays 100% local. |
| *"stop"* | Stops whatever is running immediately — even mid-sentence while Tandem is speaking. |
| *"show numbers"*, then *"7"* | Numbers every button, link, and field (falling back to offline local OCR on Canvas/PDFs/games). |
| *"click Save"* / *"click second Delete in top left"* | Clicks by name with spatial & ordinal disambiguation (*"right click"*, *"double click"*, *"drag 3 to 7"*). |
| *"where is Export"* / *"show me where Save is"* | **Show-Me guidance mode:** highlights the control without clicking until you say *"1"*. |
| *"select all and copy"* / *"copy then next tab then paste"* | Runs chained local commands atomically at native OS speed. |
| *"show grid"*, then *"5"*, *"2"*, *"click"* | Reaches any pixel on screen, even in games or remote desktops. |
| *"start scrolling down"* | Continuous smooth scroll until *"stop"* (*"faster"* / *"slower"* adjust speed). |
| *"start dictation"* / *"scratch that"* / *"undo"* | Types naturally until *"stop dictation"*; reversible local undo stack. |
| *"continue"* | Resumes an interrupted task from a 2-minute HMAC-authenticated step checkpoint. |
| *"again"* / *"what can I say"* | Repeats the last action or shows the voice cheat sheet. |

### 1-Command Local Setup (Speech, TTS, Wake Word, Local 4B Model, MCP)

```bash
tandem model-setup               # auto-detects VRAM/RAM and downloads Tandem-4B-R2 (Q4_K_M or Q8_0)
tandem voice-setup               # offline Parakeet speech recognition (no key, no network)
tandem tts-setup                 # local sherpa-onnx neural voice (replaces robotic system TTS)
tandem wake-setup                # ~5 MB low-RAM "Hey Tandem" wake-word detector
tandem autostart on              # start asleep at login, ready for "wake up"
tandem connect claude-code       # also supports `cursor` and `codex`
```

The default connection uses the locally installed Tandem environment. Optional `--uvx` starts Tandem from the corresponding version tag in this GitHub repository (requires uv, Git, and network access on first run); it does not install the unrelated PyPI package. If you previously used `--uvx`, update your checkout and rerun `tandem connect <client>` to replace the old launcher.

### Accessibility & Nonverbal Options

- **Background mode (`pointer stays yours`):** Invokes buttons, checkboxes, and fields directly via OS accessibility (`AT-SPI2` / `AXUIElement` / Windows UI Automation) without hijacking your mouse pointer.
- **Optional Webcam Face Switches & Semantic Head-Dwell (see optional extras below, Early Preview — needs real-webcam testing):** Maps MediaPipe's 52 ARKit blendshapes with hold debounce and asymmetric wink guards (natural two-eye blinks never misfire):
  - **Mouth open** → silent emergency **Stop**
  - **Eyebrow raise** → **Confirm / Wake**
  - **Left wink** → **Click** · **Right wink** → **Cancel / No**
  - **Semantic Head-Dwell** → tremor-smoothed head cursor that magnetically snaps onto live buttons and triggers pointer-free `ax.press()`.
- **Dual-STT 300 ms Rescue:** Pair a fast local STT with a fallback (`stt = "parakeet:local+openai:gpt-4o-mini-transcribe"`) so soft, slurred, or accented utterances that stall or drop are rescued automatically.
- **Secret-Free Voice Routines (`~/.config/tandem/macros.toml`):** Parameterized `{{slot}}` macros recorded strictly by `(role, name)` (auto-disqualified on password fields or secrets, strictly blocked from model/prompt-injection invocation) with automatic fallback to Tandem-4B on any miss.
- **Assistive & Controller Drift Filters:** Choose `Normal`, `Assistive`, `Controller drift`, or `Keys & clicks only` so tremors or desk bumps never interrupt Tandem.
- **Settings → Access & Speech:** Larger controls, reduced motion, spoken replies, AGC/AEC toggles, longer confirmation windows, and custom speech-correction dictionaries.

---

## Free Local Model: Tandem-4B R2 ($0 to run, Apache-2.0)

Tandem's clean-room Apache-2.0 fine-tune of `Hcompany/Holo-3.1-4B` (**Tandem-4B R2**) matches paid cloud models locally on consumer GPUs & Macs:

- **Download weights (Apache-2.0):** [huggingface.co/PokeBench/Tandem-4B-R2-GGUF](https://huggingface.co/PokeBench/Tandem-4B-R2-GGUF)

| Model (Apache-2.0 local) | File size | VRAM | MiniWoB++ (130) | Unseen (117) |
|---|---|---|---|---|
| **Tandem-4B R2 (`Q4_K_M`)** | 2.6 GB + 642 MB mmproj | ~4–4.7 GB (fits 6 GB GPUs & 8 GB Macs) | **82 / 130** (+16 vs base) | **73 / 117** |
| **Tandem-4B R2 (`Q8_0`)** | 4.2 GB + 642 MB mmproj | ~6.4 GB (fits 8 GB GPUs & 16 GB Macs) | **78 / 130** (+12 vs base) | **70 / 117** |
| Untuned `Holo-3.1-4B` (`Q8_0`) | 4.2 GB + 642 MB mmproj | ~6.4 GB | 66 / 130 | 59 / 117 |
| Paid `Claude Haiku` (cloud ref.) | Cloud ($) | — | 84 / 130 | 75 / 117 |

With Waves 6–10 active on `main`, Tandem adds `<1 ms` deterministic `EndCheck`, pre-execution `SelectionGuard`, `[NEW]`-first controls, discrete toggle verification, `A-B-A-B` oscillation detection, dynamic per-app hints, directional scroll checks, and controls-only `skip_image_when_clear` fast turns (**2.7× faster** on unambiguous clicks, and flipping `email-inbox-forward` from a 28-turn timeout failure to a 5-turn pass in live testing).

Download automatically via `tandem model-setup` or serve manually with `llama-server` (Linux CUDA/Vulkan, Windows CUDA/Vulkan, or macOS Metal via `brew install llama.cpp`):

```bash
hf download PokeBench/Tandem-4B-R2-GGUF \
  tandem-holo31-4b-r2-q4km.gguf holo31-4b-mmproj.gguf --local-dir .

llama-server \
  -m tandem-holo31-4b-r2-q4km.gguf \
  --mmproj holo31-4b-mmproj.gguf \
  --alias tandem-holo31-4b-r2-q4km \
  -ngl 999 -fa on --jinja --reasoning-format none \
  --chat-template-kwargs '{"enable_thinking":false}' \
  --host 127.0.0.1 --port 8000 -c 16384 -np 1
```

Then select **`openai-compatible:tandem-holo31-4b-r2-q4km`** (or **`openai-compatible:tandem-holo31-4b-r2`** for `Q8_0`) in **Settings → Planner model**, or set in `~/.config/tandem/config.toml`:

```toml
provider = "openai-compatible:tandem-holo31-4b-r2-q4km"
# Optional: escalate 1 turn to a stronger model only if fast 4B gets stuck
# fallback_provider = "anthropic:claude-haiku-5-5"

[base_urls]
openai-compatible = "http://127.0.0.1:8000/v1"
```

Tandem also works out of the box with OpenAI, Google Gemini, Claude, OpenRouter, Mistral, your signed-in ChatGPT Codex / Claude / Gemini CLI, Ollama, LM Studio, and vLLM.

---

## Privacy & Safety Architecture

- **Pre-JPEG pixel blackout (fail-closed):** Password fields and visible vault / incognito / user-excluded windows are painted `#000000` in raw pixels *before* downscaling and JPEG encoding; clicks targeting excluded rects are refused.
- **Sticky document prompt-injection tainting:** A background full-tree AX scan (skipping password fields) taints documents containing injection patterns across turns, tightening `SafetyGate` to require confirmation until you leave the window.
- **`QuietWatch` speaker-spoof defense & verb-named confirmations:** Polls OS audio playback while a confirmation prompt is open and refuses voice confirmation if speakers are playing; high-risk categories require explicit verb confirmation (*"yes, send"*, *"yes, pay"*, *"yes, delete"*).
- **Optional on-device Speaker Voiceprint lock:** Stores only a 24-band L2-normalized embedding vector (`~/.tandem/voiceprint.json`, `0o600`, never raw audio) to block roommates or TV audio — while emergency `"stop"` always bypasses the lock.
- **Redacted telemetry & safe URLs:** `runs/*.jsonl` scrubs secrets and home paths; model-emitted `open` commands reject non-HTTPS schemes, embedded credentials, raw IPs, and `.localhost`/`.local`/`.internal` SSRF targets.

---

## Install

**Linux & macOS:**

```bash
git clone https://github.com/VibeCodyH/tandem && cd tandem
./install.sh
```

**Windows (PowerShell):**

```powershell
git clone https://github.com/VibeCodyH/tandem; cd tandem
.\install.ps1
```

Optional extras: run these from the cloned Tandem repository, using the installer's virtual environment (not the unrelated public PyPI project named `tandem`).

**Linux & macOS:**
```bash
.venv/bin/python -m pip install -e '.[ui,voice]'  # Desktop GUI + microphone support
.venv/bin/python -m pip install -e '.[face]'      # Optional webcam Face Switches & Semantic Head-Dwell
```

**Windows (PowerShell):**
```powershell
.\.venv\Scripts\python.exe -m pip install -e '.[face]'
```

If the installer created the environment with uv and it does not have pip, use `uv pip install --python .venv/bin/python -e '.[face]'` (Windows: `uv pip install --python .venv\Scripts\python.exe -e '.[face]'`). The same approach works for the `ui,voice` extras.

Then verify your setup and start Tandem:

```bash
tandem doctor
tandem app
```

**Platform coverage:**
- **Linux (live-tested):** Hyprland, Sway, X11, plus **early-preview** zero-root GNOME/KDE Wayland input & idle support via `xdg-desktop-portal` (`RemoteDesktop` + `ScreenCast` + `Mutter.IdleMonitor`). Numbered controls via `AT-SPI2` (`PyGObject` or pure-Python `jeepney` fallback) + offline OCR fallback.
- **macOS (Early Preview — Apple Silicon & Intel, macOS 14+):** ScreenCaptureKit capture, Quartz CGEvent input + double-`Esc`/stop-on-touch tap, OS-native `cmd+*` shortcuts, `AXUIElement` numbered controls, and Apple Vision offline OCR. (`Tandem-4B-R2` live-verified on Apple Silicon Metal; desktop GUI/voice testers welcome!)
- **Windows (Early Preview — Windows 10/11):** DPI-aware `mss` capture, Win32 `SendInput` + zero-gap low-level hooks, Windows **UI Automation** (with Job-Object-supervised `1.1 s` out-of-process watchdog), native `System.Speech` / `sherpa-onnx` TTS, and Startup folder autostart (`tandem autostart on`). (CI-verified on `windows-latest`; real-hardware testers welcome!)

### Everyday shortcuts (Hyprland)

Drop [packaging/hyprland/tandem.lua](packaging/hyprland/tandem.lua) into your Hyprland config for the floating frosted-glass pill:

- **`Alt + Space`** — Pop up Tandem and start talking (hit again to stop & tuck away)
- **`Super + Alt + F`** — Show or hide the bar without turning on the mic
- **`Esc` twice anywhere** — Emergency stop

### Run from the terminal

```bash
tandem run --dry-run --provider fake:demo --text "try a safe preview"
tandem run --live --voice --provider openai-compatible:tandem-holo31-4b-r2-q4km
```

---

## Contributing & Feedback

Tandem is community-driven and open source — bug reports, accessibility feedback, compositor tweaks, and PRs are always welcome!

- **Found a bug or accessibility rough edge?** [Open an issue](https://github.com/VibeCodyH/tandem/issues/new/choose) with your OS/compositor, model/STT setup, and `tandem doctor` output.
- **Want to contribute code?** Fork the repo, make a branch, and run the tests before opening a PR:
  ```bash
  make test                                    # 615+ unit tests across all subsystems
  tests/e2e/run.sh                             # real GTK, Qt, and Chromium e2e on X11
  TANDEM_E2E_SESSION=sway tests/e2e/run.sh     # real GTK, Qt, and Chromium e2e on Sway
  ```

---

## License & Thanks

**MIT License** — free to use, tweak, fork, and share. See [LICENSE](LICENSE). (`Tandem-4B-R2-GGUF` weights are released under **Apache-2.0**.)

Tandem started as a Linux port of [Freefall](https://github.com/walidboulanouar/freefall) and draws clean-room design inspiration from the open-source computer-use and accessibility community including [Opensky](https://github.com/saadkamal/opensky), `localdive`, `Versailles`, `ZeroDrag`, `voxclick`, `oxidive`, and Google's `project-gameface`.
