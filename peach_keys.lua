-- Peach MPV Bridge: number keys 1-5 rate 1-5 stars, 0 clears rating.
-- Loaded only for Peach playback sessions via --script=peach_keys.lua.
local seq = 0

local function send_rate(stars)
    seq = seq + 1
    mp.set_property("user-data/peach-key", string.format("rate:%d:%d", stars, seq))
    if stars == 0 then
        mp.osd_message("Peach: 取消评分", 1.2)
    else
        mp.osd_message(string.format("Peach: %s %d 星", string.rep("★", stars), stars), 1.2)
    end
end

for stars = 0, 5 do
    mp.add_forced_key_binding(tostring(stars), "peach-rate-" .. stars, function()
        send_rate(stars)
    end)
    mp.add_forced_key_binding("KP" .. tostring(stars), "peach-rate-kp-" .. stars, function()
        send_rate(stars)
    end)
end

-- WASD seeking: A/D = -5s/+5s, W/S = +60s/-60s (repeatable on hold)
mp.add_forced_key_binding("a", "peach-seek-back-5", function()
    mp.commandv("seek", "-5")
end, { repeatable = true })
mp.add_forced_key_binding("d", "peach-seek-fwd-5", function()
    mp.commandv("seek", "5")
end, { repeatable = true })
mp.add_forced_key_binding("w", "peach-seek-fwd-60", function()
    mp.commandv("seek", "60")
end, { repeatable = true })
mp.add_forced_key_binding("s", "peach-seek-back-60", function()
    mp.commandv("seek", "-60")
end, { repeatable = true })

-- Peach page-order prev/next media navigation
local function send_nav(dir)
    seq = seq + 1
    mp.set_property("user-data/peach-key", string.format("nav:%s:%d", dir, seq))
    mp.osd_message(dir == "prev" and "Peach: 上一个媒体…" or "Peach: 下一个媒体…", 1.2)
end

mp.add_forced_key_binding("PGUP", "peach-nav-prev-pgup", function() send_nav("prev") end)
mp.add_forced_key_binding("PGDWN", "peach-nav-next-pgdn", function() send_nav("next") end)
mp.add_forced_key_binding("Alt+LEFT", "peach-nav-prev-alt", function() send_nav("prev") end)
mp.add_forced_key_binding("Alt+RIGHT", "peach-nav-next-alt", function() send_nav("next") end)
