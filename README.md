<p align="center">
  <img src="assets/tandem-icon.png" alt="Tandem icon" width="120">
</p>

<h1 align="center">Tandem</h1>

<p align="center"><b>Talk to your Linux desktop, and let it do the clicking.</b></p>

Voice-driven desktop control shouldn't be locked behind a Mac and a $100/month subscription. **Tandem** brings effortless, hands-free accessibility to everyone — *yes, even Linux users*.

Hit one shortcut, say what you want, and work side-by-side with your AI — *in tandem*. Whether you're recovering from an injury, dealing with RSI, eating lunch, or just don't feel like reaching for the mouse, Tandem lets you open sites, click around, scroll, type, and jump across all of your monitors just by talking.

---

## Why Tandem?

Most computer-use and accessibility voice tools treat Linux like an afterthought (if they support it at all). Tandem is built for **Linux first** — Wayland, Hyprland, multi-monitor setups, PipeWire mics, X11 — completely open source, and works with whatever AI model you already use.

Just lean back and say things like:

- *"Open X"*
- *"Click my notifications"*
- *"Scroll down"*
- *"Open YouTube and search for lo-fi beats"*
- *"Copy that"* / *"Paste"* / *"Close tab"* / *"Workspace 2"*

When you aren't using it, Tandem stays quietly tucked in your system tray. Hit **`Alt + Space`** and a small frosted-glass pill floats right on top of your windows, listens to you naturally, shows a live glow while it's thinking and acting, and tucks itself back away when you're done.

---

## Use it without touching anything

Tandem can start by itself, wait for your voice, and do everything below with no keyboard and no mouse. These commands run on your computer. They need no AI model, no API key and no network.

| Say | What happens |
|---|---|
| *"wake up"* / *"go to sleep"* | Starts and stops listening for commands. While asleep it only listens for "wake up". |
| *"stop"* | Stops whatever is running, right away. |
| *"show numbers"*, then *"7"* | Puts a number on every button, link and field. Say the number to click it. |
| *"click Save"* | Clicks something by its name. *"right click"*, *"double click"* and *"drag 3 to 7"* work too. |
| *"show grid"*, then *"5"*, *"2"*, *"click"* | Reaches any point on the screen, even in apps that do not describe their buttons. |
| *"start scrolling down"* | Keeps scrolling until you say *"stop"*. *"faster"* and *"slower"* change the speed. |
| *"start dictation"* | Types what you say until *"stop dictation"*. *"scratch that"* takes the last part back. |
| *"again"* | Repeats the last command. |
| *"what can I say"* | Shows the full list. |

Set it up once:

```bash
tandem voice-setup     # offline speech recognition, a 480 MB download
tandem autostart on    # start asleep at login, ready for "wake up"
```

A few choices that matter if your hands or voice do not always cooperate:

- **It checks what is under the pointer.** If a click would land a few pixels beside a button, Tandem moves it onto the button. If two are equally close, it leaves the click alone.
- **It asks before risky buttons.** Anything named like *Delete*, *Send* or *Buy* waits for *"confirm"*. Silence means no. A plain *"yes"* does not count, because a TV says that too.
- **You always win.** Saying *"stop"* works even while Tandem is talking. Moving the mouse makes it let go, but a tremor or a bumped desk does not. `Esc` twice stops everything. The last two need a permission that `tandem doctor` tells you how to give.
- **Asleep means private.** Tandem only sleeps with the offline model, so waiting for "wake up" never sends the room's audio anywhere.
- **Settings → Access & Speech** has larger controls, reduced motion, spoken replies, longer time to answer, and fixes for words it keeps mishearing.

Everything else goes to the AI model you pick: *"find the cheapest flight on this page and open it"*. It works with OpenAI, Google Gemini, Claude, OpenRouter, Mistral, your signed-in ChatGPT Codex, Claude or Gemini CLI, or local models through Ollama, vLLM, LM Studio or any OpenAI-compatible vision server.

Some small local models only aim well when they answer with tool calls. Tandem does that by itself for **Tandem-4B** (`tandem-holo31-4b-r2` / `tandem-holo31-4b-r2-q4km`), Holo 3 and 4, NorthCUA and Qwen3.5. For another one, put `tool_calls = "on"` in `~/.config/tandem/config.toml`.

### Free local model (no API bill, runs on 6–8 GB GPUs & Apple Silicon Macs)

Tandem's clean-room Apache-2.0 fine-tune of `Hcompany/Holo-3.1-4B` (**Tandem-4B R2**) closes the gap to paid cloud models at $0 to run:

- **Download weights (Apache-2.0):** [huggingface.co/PokeBench/Tandem-4B-R2-GGUF](https://huggingface.co/PokeBench/Tandem-4B-R2-GGUF)

| Model (Apache-2.0 local) | File size | VRAM | MiniWoB++ (130) | Unseen (117) |
|---|---|---|---|---|
| **Tandem-4B R2 (`Q4_K_M`)** | 2.6 GB + 642 MB mmproj | ~4–4.7 GB (fits 6 GB GPUs & 8 GB Macs) | **82 / 130** (+16 vs base) | **73 / 117** |
| **Tandem-4B R2 (`Q8_0`)** | 4.2 GB + 642 MB mmproj | ~6.4 GB (fits 8 GB GPUs & 16 GB Macs) | **78 / 130** (+12 vs base) | **70 / 117** |
| Untuned `Holo-3.1-4B` (`Q8_0`) | 4.2 GB + 642 MB mmproj | ~6.4 GB | 66 / 130 | 59 / 117 |
| Paid `Claude Haiku` (cloud ref.) | Cloud ($) | — | 84 / 130 | 75 / 117 |

Download and serve it locally with `llama-server` (Linux CUDA/Vulkan or macOS Metal via `brew install llama.cpp`):

```bash
hf download PokeBench/Tandem-4B-R2-GGUF \
  tandem-holo31-4b-r2-q4km.gguf holo31-4b-mmproj.gguf --local-dir .

llama-server \
  -m tandem-holo31-4b-r2-q4km.gguf \
  --mmproj holo31-4b-mmproj.gguf \
  --alias tandem-holo31-4b-r2-q4km \
  -ngl 999 -fa on --jinja --reasoning-format deepseek \
  --host 127.0.0.1 --port 8000 -c 16384 -np 1
```

Then select **`openai-compatible:tandem-holo31-4b-r2-q4km`** (or **`openai-compatible:tandem-holo31-4b-r2`** for `Q8_0`) in **Settings → Planner model**, or set in `~/.config/tandem/config.toml`:

```toml
provider = "openai-compatible:tandem-holo31-4b-r2-q4km"
[base_urls]
openai-compatible = "http://127.0.0.1:8000/v1"
```

On Linux, macOS, and Windows the model gets a screenshot and a numbered list of the buttons, links and fields in the window you are using. It answers with *click #7*, and Tandem looks up number 7 again right before clicking. If that button moved, the click follows it. If it is gone, nothing is clicked and nothing after it is typed. The list holds names, which boxes are ticked and which field has the keyboard, never what is written in a field, and it is not sent for password managers or private browser windows. A task gets 30 looks at the screen or 10 minutes, and Tandem tells you when it is stuck.

Tandem looks at the monitor you are working on and switches when you do. You can also give it all monitors at once in Settings, but the picture is less sharp.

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

The installer shows the system packages it needs, asks before installing them, and offers the offline speech download. `./install.sh --yes` skips the questions. It knows the package names for Fedora, Ubuntu, Debian and Arch, and lists them on anything else. You need Python 3.11 or newer.

Then check your setup and start it:

```bash
tandem doctor
tandem app
```

If something is missing, `tandem doctor` prints the command that fixes it. To use an AI model, click **⋯** on the pill, open **Settings & API Keys** and paste a key. It is stored in your system keyring.

**Where it works:**
- **Linux:** Hyprland, Sway, and any desktop in an X11 session (GNOME and KDE on Wayland do not let Tandem find or control windows yet). GTK 3, GTK 4, Qt, and Chromium apps get numbered controls.
- **macOS (Apple Silicon & Intel, macOS 14+):** ScreenCaptureKit capture, Quartz CGEvent input + double-`Esc`/stop-on-touch tap, and `AXUIElement` numbered controls across native apps, Safari, Chrome, and Electron (`tandem doctor` checks Screen Recording, Accessibility, and Input Monitoring and prints exact System Settings links).
- **Windows (Windows 10/11):** DPI-aware `mss` capture, Win32 `SendInput` + low-level double-`Esc`/stop-on-touch hooks, Windows **UI Automation** numbered controls across Win32, UWP, WinUI 3, Electron, Chrome, and Edge, plus Startup folder autostart (`tandem autostart on`).

Apps that do not describe their controls still work with the grid.

### Everyday shortcuts (Hyprland)

Drop [packaging/hyprland/tandem.lua](packaging/hyprland/tandem.lua) into your Hyprland config so the pill always floats on top with real frosted glass blur:

- **`Alt + Space`** — Pop up Tandem and start talking (hit it again to stop & tuck away)
- **`Super + Alt + F`** — Show or hide the bar without turning on the mic
- **`Esc` twice anywhere** — Emergency stop

### Want to run it from the terminal?

```bash
tandem run --dry-run --provider fake:demo --text "try a safe preview"
tandem run --live --voice --provider openai:gpt-6.3-astra
```

---

## Contributing & Feedback

Tandem is early and still needs real-world mileage across different Linux distros, Wayland compositors, X11 setups, mics, and local/cloud models — so bug reports, rough-edge notes, and PRs are very welcome!

- **Found a bug or something that needs tweaking?** [Open an issue](https://github.com/VibeCodyH/tandem/issues/new/choose) and include your OS/compositor, model/STT setup, and the output of `tandem doctor` (plus any relevant lines from your `app.log` if applicable).
- **Want to pitch in with code?** Fork the repo, make a branch, and run the tests before opening a PR:
  ```bash
  make test                                    # unit tests, including spoken commands
  tests/e2e/run.sh                             # clicks real GTK, Qt and Chromium windows on X11
  TANDEM_E2E_SESSION=sway tests/e2e/run.sh     # the same on Sway
  ```
  The second and third run in a container (Podman or Docker) with no access to your screen, mouse or network.
- Ideas for better local open-source vision model tuning (vLLM / Ollama / LM Studio), compositor rules beyond Hyprland, or macOS polish are especially appreciated.

---

## License & Thanks

**MIT License** — free to use, tweak, fork, and share. See [LICENSE](LICENSE).

Tandem started as a Linux port of [Freefall](https://github.com/walidboulanouar/freefall) and takes a lot of UX inspiration from [Opensky](https://github.com/saadkamal/opensky). Big thanks to both projects!
