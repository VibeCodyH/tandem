-- Freefall Linux — Hyprland v0.56+ Lua hover (floating+pinned) rules & bindings
-- Paste into ~/.config/hypr/hyprland.lua (or dofile this file).

-- 1. Floating & pinned frosted glass pill (real Hyprland backdrop blur, never tiles)
hl.window_rule({
    name        = "freefall-bar",
    match       = { title = "^Freefall$" },
    float       = true,
    pin         = true,
    move        = "(monitor_w-window_w)/2 28",
    rounding    = 28,
    border_size = 0,
})

-- 2. Transparent click-through visual companion overlay (never steals focus)
hl.window_rule({
    name             = "freefall-overlay",
    match            = { title = "^Freefall Overlay$" },
    float            = true,
    pin              = true,
    no_focus         = true,
    no_initial_focus = true,
    no_anim          = true,
    no_blur          = true,
    no_shadow        = true,
    border_size      = 0,
})

-- 3. Global bindings (one-handed friendly; Esc x2 anywhere also emergency-stops!)
hl.bind("ALT + Space",           hl.dsp.exec_cmd("/home/cody/.local/bin/freefall summon"))      -- Summon & talk / stop & hide to tray
hl.bind("SUPER + ALT + F",       hl.dsp.exec_cmd("/home/cody/.local/bin/freefall ctl toggle"))  -- Show / hide hovering bar
hl.bind("SUPER + ALT + Escape",  hl.dsp.exec_cmd("/home/cody/.local/bin/freefall ctl stop"))    -- Emergency stop & hide
