-- Freefall Linux — Hyprland v0.56+ Lua window rules and hands-free bindings
-- Paste into ~/.config/hypr/hyprland.lua (or dofile this file).

-- 1. Floating command & voice bar (stays on top across workspaces)
hl.window_rule({
    name    = "freefall-bar",
    match   = { class = "^freefall$", title = "^Freefall$" },
    float   = true,
    pin     = true,
    no_blur = true,
})

-- 2. Transparent click-through visual companion overlay (never steals focus)
hl.window_rule({
    name             = "freefall-overlay",
    match            = { class = "^freefall$", title = "^Freefall Overlay$" },
    float            = true,
    pin              = true,
    no_focus         = true,
    no_initial_focus = true,
    no_anim          = true,
    no_blur          = true,
    no_shadow        = true,
    border_size      = 0,
})

-- 3. Global bindings (adjust keys to taste; Esc x2 anywhere also emergency-stops!)
hl.bind("SUPER ALT, F",      hl.dsp.exec_cmd("freefall ctl toggle"))  -- Show / hide Freefall bar
hl.bind("SUPER ALT, V",      hl.dsp.exec_cmd("freefall ctl voice"))   -- Toggle hands-free voice listening
hl.bind("SUPER ALT, L",      hl.dsp.exec_cmd("freefall ctl live"))    -- Toggle Gemini Live / OpenAI Realtime
hl.bind("SUPER ALT, Escape", hl.dsp.exec_cmd("freefall ctl stop"))    -- Emergency stop
