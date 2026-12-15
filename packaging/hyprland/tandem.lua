-- Tandem Linux — Hyprland v0.56+ Lua hover (floating+pinned) rules & bindings
-- Paste into ~/.config/hypr/hyprland.lua (or dofile this file).

-- 1. Floating & pinned animated mascot orb + glass pill (transparent canvas; Tandem manages anchor position)
hl.window_rule({
    name        = "tandem-bar",
    match       = { title = "^Tandem$" },
    float       = true,
    pin         = true,
    no_blur     = true,
    no_shadow   = true,
    border_size = 0,
})

-- 2. Transparent click-through visual companion overlay (never steals focus)
hl.window_rule({
    name             = "tandem-overlay",
    match            = { title = "^Tandem Overlay$" },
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
hl.bind("ALT + Space",           hl.dsp.exec_cmd("/home/cody/.local/bin/tandem summon"))      -- Always summon & start talking
hl.bind("ALT + Escape",          hl.dsp.exec_cmd("/home/cody/.local/bin/tandem ctl stop"))    -- Stop & hide to tray from anywhere
hl.bind("SUPER + ALT + F",       hl.dsp.exec_cmd("/home/cody/.local/bin/tandem ctl toggle"))  -- Show / hide hovering bar
hl.bind("SUPER + ALT + Escape",  hl.dsp.exec_cmd("/home/cody/.local/bin/tandem ctl stop"))    -- Emergency stop & hide
