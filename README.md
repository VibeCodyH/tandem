# Tandem

**Talk to your Linux desktop, and let it do the clicking.**

Tandem is a tiny, frosted-glass voice bar for Linux that lets you and your AI work side-by-side — *in tandem*. Hit one shortcut, say what you want, and watch it open sites, click around, scroll, type, and jump across all of your monitors without you having to reach for the mouse.

Built for **Linux first** (especially Wayland & Hyprland multi-monitor setups, plus X11), completely open source, and works with whatever AI model you already pay for.

---

## Why Tandem?

Sometimes your hands are busy — or resting, or recovering from an injury — and you just want to lean back and say:

- *"Open X"*
- *"Click my notifications"*
- *"Scroll down"*
- *"Open YouTube and search for lo-fi beats"*
- *"Copy that"* / *"Paste"* / *"Close tab"* / *"Workspace 2"*

When you aren't using it, Tandem stays quietly tucked in your system tray. Hit **`Alt + Space`** and a small frosted-glass pill floats right on top of your windows, listens to you naturally, shows a little glow while it's thinking and acting, and tucks itself back away when you're done.

---

## What makes it feel good

- **Hands-free by default** — No awkward holding down three keys while talking. Tap `Alt + Space`, talk normally, and Tandem listens for when you finish speaking.
- **Sees all your screens at once** — Have two or three monitors? Tandem watches all of them together and moves straight to the right screen without you nudging the mouse over there.
- **Fast for the everyday stuff** — Simple things like opening sites (`open X`, `open YouTube`, `google ...`), scrolling, clicking, copy/paste, and switching tabs happen instantly on your machine without waiting on an AI model.
- **Use any AI you want** — Plug in OpenAI, Google Gemini, Claude, OpenRouter, Mistral, Ollama (fully local), or your existing ChatGPT Codex login. Tandem even fetches the models your account already has access to.
- **You're always in charge** — Double-tap **`Esc`** anywhere on your computer to stop everything instantly. Touch your real mouse or keyboard and Tandem steps back. Risky actions (sending, deleting, buying) ask you first.

---

## Get started in a minute

```bash
git clone https://github.com/yourname/tandem && cd tandem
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

Click the **⋯** button on the pill → **Settings & API Keys** to drop in your API key (saved safely in your system keyring) and pick your favorite model.

### Everyday shortcuts (Hyprland)

Drop [packaging/hyprland/tandem.lua](packaging/hyprland/tandem.lua) into your Hyprland config so the pill always floats on top with real frosted blur:

- **`Alt + Space`** — Pop up Tandem and start talking (hit it again to stop & tuck away)
- **`Super + Alt + F`** — Show or hide the bar without turning on the mic
- **`Esc` twice anywhere** — Emergency stop

### Want to use it from the terminal?

```bash
tandem run --dry-run --provider fake:demo --text "try a safe preview"
tandem run --live --voice --provider openai:gpt-6.3-astra
```

---

## License & Thanks

**MIT License** — free to use, tweak, fork, and share. See [LICENSE](LICENSE).

Tandem started as a Linux port of [Freefall](https://github.com/walidboulanouar/freefall) and takes a lot of UX inspiration from [Opensky](https://github.com/saadkamal/opensky). Big thanks to both projects!
