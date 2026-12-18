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

## Built to actually be usable hands-free

- **No hand gymnastics** — You shouldn't need two hands to hold down a push-to-talk combo while speaking. Tap `Alt + Space` once, talk normally, and Tandem knows when you finish speaking.
- **Sees all your monitors at once** — Dual or triple screens? Tandem watches all of them together and clicks straight onto the right monitor without you having to drag your cursor over there first.
- **Instant for everyday navigation** — Opening sites (`open X`, `open YouTube`, `google ...`), scrolling, clicking, copy/paste, and switching tabs or workspaces happen locally in milliseconds — no waiting on the cloud.
- **Bring your own AI (cloud or 100% local)** — Works with OpenAI, Google Gemini, Claude, OpenRouter, Mistral, your signed-in ChatGPT Codex / Claude / Gemini CLIs, or fully local open-source models via Ollama, vLLM, LM Studio, or any OpenAI-compatible vision server — plus local Parakeet / Whisper speech-to-text. Tandem even pulls the models your account already has access to.
- **You stay in charge** — Double-tap **`Esc`** anywhere on your computer to stop everything instantly. Touch your real mouse or keyboard and Tandem pauses. Risky actions (sending, deleting, buying) always ask you first.

---

## Get started in a minute

```bash
git clone https://github.com/VibeCodyH/tandem && cd tandem
make install
make link
```

Check that your Linux desktop tools (screen capture, mic, input) are ready:

```bash
tandem doctor
```

Start Tandem quietly in your system tray:

```bash
tandem app --tray
```

Click **⋯** on the pill → **Settings & API Keys** to drop in your API key (stored safely in your system keyring) and pick your favorite model.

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
- **Want to pitch in with code?** Fork the repo, make a branch, and run the test suite before opening a PR:
  ```bash
  make test
  ```
- Ideas for better local open-source vision model tuning (vLLM / Ollama / LM Studio), compositor rules beyond Hyprland, or macOS polish are especially appreciated.

---

## License & Thanks

**MIT License** — free to use, tweak, fork, and share. See [LICENSE](LICENSE).

Tandem started as a Linux port of [Freefall](https://github.com/walidboulanouar/freefall) and takes a lot of UX inspiration from [Opensky](https://github.com/saadkamal/opensky). Big thanks to both projects!
