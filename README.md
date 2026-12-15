# Freefall for Linux

An open-source, model-agnostic **voice-and-screen computer-use agent for Linux** (Wayland / Hyprland / Sway & X11), ported from [Freefall](https://github.com/walidboulanouar/freefall) with hands-free accessibility controls and instant offline commands inspired by [Opensky](https://github.com/saadkamal/opensky).

## What works on Linux

- **Multi-monitor Wayland & Hyprland** — detects every connected monitor (e.g. dual 1440p displays), tracks the live cursor across displays, and maps screenshot pixels accurately to global coordinates.
- **Fast screen capture** — `grim` (in-memory PPM stream, ~90 ms per 1440p HDR frame) on Wayland, `mss` on X11.
- **Native low-latency input injection** — persistent virtual `/dev/uinput` (`evdev`) pointer & keyboard for clicks, drags, holds, scrolling, and shortcuts, paired with Hyprland `hyprctl` cursor positioning and `wtype` for full UTF-8 typing. Falls back cleanly to `ydotool` / `xdotool`.
- **Real Wayland killswitch (`Esc × 2`) & pause-on-touch** — listen-only `evdev` monitor on physical `/dev/input/event*` devices (ignoring Freefall's own virtual device), so pressing **Esc twice** within 1 second stops everything immediately from any app, and touching your real mouse or keyboard pauses Drive mode.
- **Hands-free voice & Live mode** — native PipeWire (`pw-record` / `pw-play`) microphone capture with Energy VAD continuous listening (no need to hold push-to-talk keys!), plus always-on **Gemini Live** and **OpenAI Realtime** sessions.
- **Instant offline local commands** — zero-latency everyday commands (`scroll down`, `scroll up`, `click`, `double click`, `right click`, `copy`, `paste`, `undo`, `new tab`, `close tab`, `back`, `open browser`, `open files`, `workspace 2`, `screenshot`, `type ...`) run locally in <15 ms without calling an API.
- **Native PyQt6 floating bar & click-through overlay** — dark translucent bar with mode switch (`Dry-run` / `Drive`), display selector, live mic level meter, confirmation pill for risky actions, visual target reticle overlay, system tray, and instant IPC (`freefall ctl`) for Hyprland keybindings.
- **Any model** — Gemini, OpenAI, Anthropic, OpenRouter, Mistral, Groq, Ollama, LM Studio, vLLM, or offline `fake:demo`.
- **AT-SPI2 Accessibility** — optional UI element inspection via `pyatspi`.
- **MCP server & Brain WebSocket server** — `freefall mcp` and `freefall serve`.

## Quick start

```bash
# Check permissions, monitors, mic, and API keys
freefall doctor

# Launch the floating voice & command bar
freefall app

# Or start directly with hands-free voice listening ON
freefall app --voice
```

### Safe CLI dry run (no API key needed)

```bash
freefall run --dry-run --provider fake:demo --text "check my screen"
```

### Real CLI run (voice or text)

```bash
export GEMINI_API_KEY=...   # or OPENROUTER_API_KEY / OPENAI_API_KEY / ANTHROPIC_API_KEY / MISTRAL_API_KEY
freefall run --live --voice --provider gemini:gemini-2.5-flash --stt auto
```

## Hyprland Integration

Copy [packaging/hyprland/freefall.lua](packaging/hyprland/freefall.lua) into `~/.config/hypr/hyprland.lua` (or `dofile` it) to float the bar, make the visual overlay click-through, and bind global hotkeys:

| Hotkey | Command | Action |
|---|---|---|
| `Super + Alt + F` | `freefall ctl toggle` | Show / hide the Freefall bar |
| `Super + Alt + V` | `freefall ctl voice` | Toggle hands-free voice listening |
| `Super + Alt + L` | `freefall ctl live` | Toggle Gemini Live / OpenAI Realtime |
| `Super + Alt + Esc` | `freefall ctl stop` | Emergency stop |
| `Esc` twice (anywhere) | built-in `evdev` killswitch | Instant stop + release held keys |

## License

MIT. Based on [Freefall](https://github.com/walidboulanouar/freefall).
