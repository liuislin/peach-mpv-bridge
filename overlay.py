"""High-DPI Cairo anti-aliased Peach-styled hideable mini floating overlay for mpv.net."""
import argparse
import ctypes
from ctypes import wintypes
import json
import math
import os
import queue
import sys
import threading
import time
from pathlib import Path

# Enable Per-Monitor DPI awareness BEFORE importing/initializing Tk so Windows
# renders at native 1:1 physical pixels.
try:
    ctypes.windll.shcore.SetProcessDpiAwareness(2)
except Exception:
    try:
        ctypes.windll.user32.SetProcessDPIAware()
    except Exception:
        pass

import cairo  # noqa: E402
from PIL import Image, ImageTk  # noqa: E402
import tkinter as tk  # noqa: E402

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import tracking  # noqa: E402

user32 = ctypes.windll.user32
dwmapi = getattr(ctypes.windll, "dwmapi", None)
GWL_EXSTYLE = -20
WS_EX_TOOLWINDOW = 0x00000080
DWMWA_WINDOW_CORNER_PREFERENCE = 33
DWMWA_BORDER_COLOR = 34
DWMWCP_ROUND = 2

WNDENUMPROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)


class RECT(ctypes.Structure):
    _fields_ = [
        ("left", wintypes.LONG),
        ("top", wintypes.LONG),
        ("right", wintypes.LONG),
        ("bottom", wintypes.LONG),
    ]


def find_process_window(pid):
    """Return the main visible top-level HWND for a given process ID, or 0."""
    if not pid:
        return 0
    best = [0, 0]

    def callback(hwnd, _lparam):
        if not user32.IsWindowVisible(hwnd):
            return True
        proc_id = wintypes.DWORD(0)
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(proc_id))
        if proc_id.value != pid:
            return True
        rect = RECT()
        if not user32.GetWindowRect(hwnd, ctypes.byref(rect)):
            return True
        w = rect.right - rect.left
        h = rect.bottom - rect.top
        if w < 120 or h < 80:
            return True
        area = w * h
        if area > best[1]:
            best[0] = hwnd
            best[1] = area
        return True

    user32.EnumWindows(WNDENUMPROC(callback), 0)
    return best[0]


def get_window_rect(hwnd):
    rect = RECT()
    if hwnd and user32.GetWindowRect(hwnd, ctypes.byref(rect)):
        return rect.left, rect.top, rect.right, rect.bottom
    return None


def is_process_alive(pid):
    if not pid:
        return True
    SYNCHRONIZE = 0x00100000
    handle = ctypes.windll.kernel32.OpenProcess(SYNCHRONIZE, False, int(pid))
    if not handle:
        return False
    try:
        wait = ctypes.windll.kernel32.WaitForSingleObject(handle, 0)
        return wait == 0x00000102
    finally:
        ctypes.windll.kernel32.CloseHandle(handle)


def rating_to_stars(rating):
    if not isinstance(rating, (int, float)) or rating <= 0:
        return 0
    return max(0, min(5, int(round(rating / 20.0))))


def hex_rgb(color):
    h = color.lstrip("#")
    return int(h[0:2], 16) / 255.0, int(h[2:4], 16) / 255.0, int(h[4:6], 16) / 255.0


def cairo_surface_to_photo(surface):
    w, h = surface.get_width(), surface.get_height()
    img = Image.frombuffer("RGBA", (w, h), surface.get_data(), "raw", "BGRA", 0, 1).copy()
    return ImageTk.PhotoImage(img)


def cairo_rounded_rect(ctx, x, y, w, h, r):
    r = min(r, w / 2.0, h / 2.0)
    ctx.new_sub_path()
    ctx.arc(x + w - r, y + r, r, -math.pi / 2, 0)
    ctx.arc(x + w - r, y + h - r, r, 0, math.pi / 2)
    ctx.arc(x + r, y + h - r, r, math.pi / 2, math.pi)
    ctx.arc(x + r, y + r, r, math.pi, 3 * math.pi / 2)
    ctx.close_path()


def cairo_star_path(ctx, cx, cy, r_outer, r_inner):
    ctx.new_path()
    for i in range(10):
        angle = math.radians(-90 + i * 36)
        r = r_outer if i % 2 == 0 else r_inner
        px = cx + r * math.cos(angle)
        py = cy + r * math.sin(angle)
        if i == 0:
            ctx.move_to(px, py)
        else:
            ctx.line_to(px, py)
    ctx.close_path()


def make_cairo_context(w, h, bg_hex):
    surf = cairo.ImageSurface(cairo.FORMAT_ARGB32, int(w), int(h))
    ctx = cairo.Context(surf)
    ctx.set_antialias(cairo.ANTIALIAS_BEST)
    ctx.set_source_rgb(*hex_rgb(bg_hex))
    ctx.paint()
    return surf, ctx


class CairoIconButton(tk.Label):
    """Silky anti-aliased Cairo rounded-square button matching Peach's dark UI."""

    def __init__(self, parent, width, height, radius, bg_parent, draw_icon, on_click=None, on_right_click=None):
        super().__init__(parent, bg=bg_parent, bd=0, highlightthickness=0, cursor="hand2")
        self._btn_w = int(width)
        self._btn_h = int(height)
        self._btn_r = float(radius)
        self._bg_parent = bg_parent
        self._draw_icon = draw_icon
        self._hover = False
        self._state = {}
        self._cache = {}
        self._photo = None
        self.bind("<Enter>", self._on_enter)
        self.bind("<Leave>", self._on_leave)
        if on_click:
            self.bind("<Button-1>", lambda _e: on_click())
        if on_right_click:
            self.bind("<Button-3>", lambda _e: on_right_click())

    def _on_enter(self, _e):
        self._hover = True
        self.redraw()

    def _on_leave(self, _e):
        self._hover = False
        self.redraw()

    def set_state(self, **kwargs):
        if kwargs != self._state:
            self._state = kwargs
            self.redraw()

    def redraw(self):
        key = (self._hover, tuple(sorted(self._state.items())))
        photo = self._cache.get(key)
        if photo is None:
            surf, ctx = make_cairo_context(self._btn_w, self._btn_h, self._bg_parent)
            active = bool(self._state.get("active", False))
            fill = self._state.get("fill_active", "#26262c") if active else (
                self._state.get("fill_hover", "#2b2b33") if self._hover else self._state.get("fill", "#1f1f24")
            )
            outline = self._state.get("border_active", "#f4f4f5") if active else (
                self._state.get("border_hover", "#484854") if self._hover else self._state.get("border", "#2c2c34")
            )
            bw = 1.9 if active else 1.2
            inset = bw / 2.0 + 0.5
            cairo_rounded_rect(
                ctx, inset, inset,
                self._btn_w - inset * 2, self._btn_h - inset * 2,
                self._btn_r,
            )
            ctx.set_source_rgb(*hex_rgb(fill))
            ctx.fill_preserve()
            ctx.set_source_rgb(*hex_rgb(outline))
            ctx.set_line_width(bw)
            ctx.stroke()

            self._draw_icon(ctx, self._btn_w, self._btn_h, self._state, self._hover)
            photo = cairo_surface_to_photo(surf)
            if len(self._cache) > 24:
                self._cache.clear()
            self._cache[key] = photo
        self._photo = photo
        self.configure(image=photo)


class PeachOverlay:
    BG = "#141417"
    BG_ELEVATED = "#1f1f24"
    BG_INPUT = "#1a1a1f"
    BORDER = "#2c2c33"
    DIVIDER = "#2a2a31"
    TEXT = "#f4f4f5"
    MUTED = "#8e8e98"
    STAR_ON = "#f2b830"
    STAR_EMPTY_OUTLINE = "#d4a234"
    STAR_MUTED = "#63636e"
    LIKE_ACTIVE = "#f4f4f5"
    O_ACTIVE = "#fb923c"
    REASON_ACTIVE = "#60a5fa"
    TRASH_ACTIVE = "#ef4444"
    ALPHA_EXPANDED_IDLE = 0.58
    ALPHA_EXPANDED_HOVER = 0.90
    ALPHA_COLLAPSED_IDLE = 0.38
    ALPHA_COLLAPSED_HOVER = 0.85
    OK = "#4ade80"
    ERR = "#f87171"

    def __init__(self, asset_id, mpv_pid=0, initial_item=None, client=None, ipc_pipe="", part_index=1, part_count=1, part_label="卷", nav_index=0, nav_count=0):
        self.asset_id = int(asset_id)
        self.mpv_pid = int(mpv_pid or 0)
        self.client = client
        self.ipc_pipe = str(ipc_pipe or "")
        self.part_index = max(1, int(part_index or 1))
        self.part_count = max(1, int(part_count or 1))
        self.part_label = str(part_label or "卷")
        self.nav_index = max(0, int(nav_index or 0))
        self.nav_count = max(0, int(nav_count or 0))
        item = initial_item or {}

        self.stars = rating_to_stars(item.get("rating"))
        self.liked = bool(item.get("liked"))
        self.reason = str(item.get("like_reason") or "")
        self.o_count = max(0, int(item.get("o_count") or 0))
        self.trashed = (item.get("disposal") == "trash")
        self._trash_armed = False
        self._trash_arm_timer = None
        self._bar_hovered = False
        self.title = str(
            item.get("display_code")
            or item.get("display_title")
            or item.get("catalog_title")
            or item.get("name")
            or f"#{self.asset_id}"
        )

        self.collapsed = False
        self.reason_open = False
        self.busy = False
        self.hover_star = 0
        self.mpv_hwnd = 0
        self.custom_offset = None
        self._drag_start = None
        self._visible_for_focus = False
        self._last_geom = None
        self._z_ticks = 0
        self._status_timer = None
        self._autosave_timer = None
        self._reason_dirty = False
        self._miss_ticks = 0
        self._ui_queue = queue.Queue()
        self._stars_cache = {}
        self._stars_photo = None

        self.root = tk.Tk()
        self.root.title("Peach MPV")
        self.root.overrideredirect(True)
        self.root.attributes("-topmost", True)
        self.root.attributes("-alpha", self.ALPHA_EXPANDED_IDLE)
        self.root.configure(bg=self.BORDER)
        if self.mpv_pid:
            self.root.withdraw()
        self.root.bind("<Enter>", self._on_root_enter)
        self.root.bind("<Leave>", self._on_root_leave)

        self.dpi_scale = max(1.0, self.root.winfo_fpixels("1i") / 96.0)
        self._build_ui()
        self._refresh_visuals()
        self.root.update_idletasks()
        self._apply_window_chrome()
        if not self.mpv_pid:
            self._visible_for_focus = True
            self._position_initial()

        if self.client is None:
            threading.Thread(target=self._init_client_and_sync, daemon=True).start()
        elif not initial_item:
            threading.Thread(target=self._fetch_item, daemon=True).start()

        self.root.after(25, self._drain_ui_queue)
        self.root.after(25, self._poll_mpv_window)
        self._bind_local_hotkeys()
        self._start_stdin_listener()

    def _bind_local_hotkeys(self):
        for digit in range(6):
            self.root.bind(f"<Key-{digit}>", lambda e, d=digit: self._on_local_digit_key(e, d))
            self.root.bind(f"<KP_{digit}>", lambda e, d=digit: self._on_local_digit_key(e, d))

    def _on_local_digit_key(self, event, digit):
        if event.widget is self.reason_text:
            return
        self._apply_rate_shortcut(digit)

    def _start_stdin_listener(self):
        if sys.stdin is None or sys.stdin.isatty():
            return

        def reader():
            stream = getattr(sys.stdin, "buffer", None)
            if stream is None:
                return
            while True:
                try:
                    raw = stream.readline()
                except Exception:
                    break
                if not raw:
                    break
                try:
                    line = raw.decode("utf-8", errors="replace").strip()
                    if line.startswith("rate "):
                        val = line[5:].strip()
                        if val.isdigit():
                            stars = int(val)
                            if 0 <= stars <= 5:
                                self._enqueue_ui(lambda s=stars: self._apply_rate_shortcut(s))
                    elif line.startswith("switch "):
                        raw_json = line[7:].strip()
                        try:
                            payload = json.loads(raw_json)
                        except ValueError:
                            payload = None
                        if isinstance(payload, dict) and payload.get("asset_id"):
                            self._enqueue_ui(lambda p=payload: self._switch_asset(p))
                    elif line.startswith("status "):
                        msg = line[7:].strip()
                        if msg:
                            self._enqueue_ui(lambda m=msg: self._flash_status(m, self.MUTED, 1600))
                except Exception:
                    continue

        threading.Thread(target=reader, daemon=True).start()

    def _apply_rate_shortcut(self, stars):
        if self.busy or not self.client:
            return
        if stars == self.stars:
            self._flash_status(f"已评 {stars} 星" if stars else "未评分", self.OK, 1200)
            return
        self._submit_rating(stars)

    def s(self, px):
        return max(1, int(round(px * self.dpi_scale)))

    def _apply_window_chrome(self):
        try:
            hwnd = user32.GetParent(self.root.winfo_id()) or self.root.winfo_id()
            style = user32.GetWindowLongW(hwnd, GWL_EXSTYLE)
            user32.SetWindowLongW(hwnd, GWL_EXSTYLE, style | WS_EX_TOOLWINDOW)
            if dwmapi is not None:
                pref = ctypes.c_int(DWMWCP_ROUND)
                dwmapi.DwmSetWindowAttribute(
                    hwnd, DWMWA_WINDOW_CORNER_PREFERENCE, ctypes.byref(pref), ctypes.sizeof(pref)
                )
                border_color = ctypes.c_int(0x003C3434)
                dwmapi.DwmSetWindowAttribute(
                    hwnd, DWMWA_BORDER_COLOR, ctypes.byref(border_color), ctypes.sizeof(border_color)
                )
        except Exception:
            pass

    def _draw_thumbs_up(self, ctx, w, h, state, _hover):
        active = bool(state.get("active"))
        color = hex_rgb(self.LIKE_ACTIVE if active else "#a1a1aa")
        ctx.save()
        # Scale from 24x24 Lucide thumbs-up coordinate space
        scale = min(w, h) * 0.56 / 24.0
        ctx.translate((w - 24 * scale) / 2.0, (h - 24 * scale) / 2.0)
        ctx.scale(scale, scale)
        ctx.set_line_cap(cairo.LINE_CAP_ROUND)
        ctx.set_line_join(cairo.LINE_JOIN_ROUND)
        ctx.set_line_width(2.1)
        ctx.set_source_rgb(*color)

        # Cuff (left side)
        cairo_rounded_rect(ctx, 2.5, 10.5, 4.5, 11.0, 1.4)
        if active:
            ctx.fill_preserve()
        ctx.stroke()

        # Hand + thumb (Lucide path)
        ctx.new_path()
        ctx.move_to(7.0, 10.5)
        ctx.line_to(11.0, 3.0)
        ctx.curve_to(12.2, 3.0, 13.8, 3.9, 13.8, 5.8)
        ctx.line_to(13.8, 9.5)
        ctx.line_to(19.6, 9.5)
        ctx.curve_to(21.0, 9.5, 22.0, 10.7, 21.7, 12.1)
        ctx.line_to(20.4, 19.3)
        ctx.curve_to(20.2, 20.6, 19.1, 21.5, 17.8, 21.5)
        ctx.line_to(7.0, 21.5)
        ctx.close_path()
        if active:
            ctx.set_source_rgba(*color, 0.22)
            ctx.fill_preserve()
            ctx.set_source_rgb(*color)
        ctx.stroke()
        ctx.restore()

    def _draw_flame(self, ctx, w, h, state, _hover):
        count = int(state.get("count", 0))
        color = hex_rgb(self.O_ACTIVE if count > 0 else "#a1a1aa")
        ctx.save()
        scale = h * 0.54 / 24.0
        ox = (w * 0.34 - 12 * scale) if count > 0 else (w - 24 * scale) / 2.0
        oy = (h - 24 * scale) / 2.0
        ctx.translate(ox, oy)
        ctx.scale(scale, scale)
        ctx.set_line_cap(cairo.LINE_CAP_ROUND)
        ctx.set_line_join(cairo.LINE_JOIN_ROUND)
        ctx.set_line_width(2.0)

        ctx.new_path()
        ctx.move_to(12.0, 2.2)
        ctx.curve_to(15.5, 6.2, 19.2, 9.6, 19.2, 14.3)
        ctx.curve_to(19.2, 18.6, 16.0, 21.8, 12.0, 21.8)
        ctx.curve_to(8.0, 21.8, 4.8, 18.6, 4.8, 14.3)
        ctx.curve_to(4.8, 11.4, 6.4, 8.8, 8.2, 7.1)
        ctx.curve_to(8.1, 9.2, 9.2, 10.4, 10.3, 10.6)
        ctx.curve_to(9.9, 7.4, 10.8, 4.4, 12.0, 2.2)
        ctx.close_path()
        if count > 0:
            ctx.set_source_rgba(*color, 0.32)
            ctx.fill_preserve()
        ctx.set_source_rgb(*color)
        ctx.stroke()
        ctx.restore()

        if count > 0:
            ctx.save()
            ctx.select_font_face("Segoe UI", cairo.FONT_SLANT_NORMAL, cairo.FONT_WEIGHT_BOLD)
            ctx.set_font_size(h * 0.40)
            txt = str(count)
            ext = ctx.text_extents(txt)
            tx = w * 0.72 - (ext.width / 2.0 + ext.x_bearing)
            ty = h * 0.52 - (ext.height / 2.0 + ext.y_bearing)
            ctx.move_to(tx, ty)
            ctx.set_source_rgb(*hex_rgb(self.TEXT))
            ctx.show_text(txt)
            ctx.restore()

    def _draw_notebook(self, ctx, w, h, state, _hover):
        has_reason = bool(state.get("has_reason"))
        is_open = bool(state.get("is_open"))
        color = hex_rgb(self.TEXT if (has_reason or is_open) else "#a1a1aa")
        ctx.save()
        scale = min(w, h) * 0.56 / 24.0
        ctx.translate((w - 24 * scale) / 2.0, (h - 24 * scale) / 2.0)
        ctx.scale(scale, scale)
        ctx.set_line_cap(cairo.LINE_CAP_ROUND)
        ctx.set_line_join(cairo.LINE_JOIN_ROUND)
        ctx.set_line_width(2.0)
        ctx.set_source_rgb(*color)

        # Notebook page
        cairo_rounded_rect(ctx, 5.0, 2.5, 13.5, 19.0, 2.4)
        ctx.stroke()

        # Spiral rings
        for y in (6.5, 10.2, 13.9, 17.6):
            ctx.move_to(2.8, y)
            ctx.line_to(6.2, y)
            ctx.stroke()

        # Pencil diagonal
        ctx.set_source_rgb(*hex_rgb(self.REASON_ACTIVE if has_reason else (self.TEXT if is_open else "#a1a1aa")))
        ctx.set_line_width(2.2)
        ctx.move_to(13.2, 14.0)
        ctx.line_to(20.6, 6.6)
        ctx.stroke()
        ctx.restore()

        if has_reason:
            ctx.save()
            r = max(2.8, w * 0.085)
            ctx.arc(w - r - 4.5, r + 4.5, r, 0, math.tau)
            ctx.set_source_rgb(*hex_rgb(self.REASON_ACTIVE))
            ctx.fill()
            ctx.restore()

    def _draw_trash(self, ctx, w, h, state, _hover):
        trashed = bool(state.get("trashed"))
        armed = bool(state.get("armed"))
        color = hex_rgb(self.TRASH_ACTIVE if (trashed or armed) else "#a1a1aa")
        ctx.save()
        scale = min(w, h) * 0.56 / 24.0
        ctx.translate((w - 24 * scale) / 2.0, (h - 24 * scale) / 2.0)
        ctx.scale(scale, scale)
        ctx.set_line_cap(cairo.LINE_CAP_ROUND)
        ctx.set_line_join(cairo.LINE_JOIN_ROUND)
        ctx.set_line_width(2.0)
        ctx.set_source_rgb(*color)

        # Lid bar
        ctx.move_to(3.5, 6.2)
        ctx.line_to(20.5, 6.2)
        ctx.stroke()

        # Lid handle
        ctx.move_to(8.8, 6.2)
        ctx.line_to(8.8, 4.0)
        ctx.curve_to(8.8, 3.2, 9.4, 2.7, 10.2, 2.7)
        ctx.line_to(13.8, 2.7)
        ctx.curve_to(14.6, 2.7, 15.2, 3.2, 15.2, 4.0)
        ctx.line_to(15.2, 6.2)
        ctx.stroke()

        # Bin body
        ctx.new_path()
        ctx.move_to(5.6, 6.2)
        ctx.line_to(6.6, 19.6)
        ctx.curve_to(6.7, 20.7, 7.6, 21.5, 8.7, 21.5)
        ctx.line_to(15.3, 21.5)
        ctx.curve_to(16.4, 21.5, 17.3, 20.7, 17.4, 19.6)
        ctx.line_to(18.4, 6.2)
        ctx.close_path()
        if trashed:
            ctx.set_source_rgba(*color, 0.28)
            ctx.fill_preserve()
            ctx.set_source_rgb(*color)
        ctx.stroke()

        # Inner vertical lines
        ctx.move_to(10.0, 10.6)
        ctx.line_to(10.3, 17.4)
        ctx.move_to(14.0, 10.6)
        ctx.line_to(13.7, 17.4)
        ctx.stroke()
        ctx.restore()

    def _build_ui(self):
        pad_x = self.s(8)
        pad_y = self.s(6)
        self.shell = tk.Frame(self.root, bg=self.BG, padx=pad_x, pady=pad_y)
        self.shell.pack(fill="both", expand=True, padx=1, pady=1)

        # --- Collapsed pill ---
        self.pill_frame = tk.Frame(self.shell, bg=self.BG)
        self.pill_btn = tk.Label(
            self.pill_frame,
            text="★",
            bg=self.BG,
            fg=self.STAR_ON,
            font=("Segoe UI", 9, "bold"),
            cursor="hand2",
            padx=self.s(6),
            pady=self.s(1),
        )
        self.pill_btn.pack()
        self.pill_btn.bind("<Button-1>", lambda _e: self._set_collapsed(False))

        # --- Expanded bar ---
        self.bar_frame = tk.Frame(self.shell, bg=self.BG)
        self.bar_frame.pack(fill="x")

        top_row = tk.Frame(self.bar_frame, bg=self.BG)
        top_row.pack(fill="x")

        # Drag handle
        self.drag_lbl = tk.Label(
            top_row,
            text="⋮⋮",
            bg=self.BG,
            fg="#5c5c66",
            font=("Segoe UI", 9),
            cursor="fleur",
            padx=self.s(2),
        )
        self.drag_lbl.pack(side="left")
        self.drag_lbl.bind("<ButtonPress-1>", self._on_drag_start)
        self.drag_lbl.bind("<B1-Motion>", self._on_drag_move)
        self.drag_lbl.bind("<ButtonRelease-1>", self._on_drag_end)

        # Page-order prev/next media buttons (shown only when nav_count > 1)
        self.nav_frame = tk.Frame(top_row, bg=self.BG)
        self.prev_media_btn = tk.Label(
            self.nav_frame,
            text="‹",
            bg="#1f1f24",
            fg="#d4d4d8",
            font=("Segoe UI", 10, "bold"),
            cursor="hand2",
            padx=self.s(5),
            pady=0,
            highlightthickness=1,
            highlightbackground="#2c2c33",
            highlightcolor="#2c2c33",
        )
        self.next_media_btn = tk.Label(
            self.nav_frame,
            text="›",
            bg="#1f1f24",
            fg="#d4d4d8",
            font=("Segoe UI", 10, "bold"),
            cursor="hand2",
            padx=self.s(5),
            pady=0,
            highlightthickness=1,
            highlightbackground="#2c2c33",
            highlightcolor="#2c2c33",
        )
        self.prev_media_btn.pack(side="left", padx=(0, self.s(2)))
        self.next_media_btn.pack(side="left")
        self.prev_media_btn.bind("<Button-1>", lambda _e: self._request_nav(-1))
        self.next_media_btn.bind("<Button-1>", lambda _e: self._request_nav(1))
        self.prev_media_btn.bind("<Enter>", lambda _e: self.prev_media_btn.configure(bg="#2b2b32", fg="#ffffff"))
        self.prev_media_btn.bind("<Leave>", lambda _e: self._refresh_nav_btns())
        self.next_media_btn.bind("<Enter>", lambda _e: self.next_media_btn.configure(bg="#2b2b32", fg="#ffffff"))
        self.next_media_btn.bind("<Leave>", lambda _e: self._refresh_nav_btns())
        if self.nav_count > 1:
            self.nav_frame.pack(side="left", padx=(0, self.s(5)))

        # Multi-part / multi-version switcher badge (shown only when part_count > 1)
        self.part_btn = tk.Label(
            top_row,
            text=f"{self.part_label}{self.part_index}/{self.part_count}",
            bg="#1f1f24",
            fg="#d4d4d8",
            font=("Segoe UI", 8, "bold"),
            cursor="hand2",
            padx=self.s(6),
            pady=self.s(2),
            highlightthickness=1,
            highlightbackground="#2c2c33",
            highlightcolor="#2c2c33",
        )
        self.part_btn.bind("<Button-1>", lambda _e: self._switch_part(1))
        self.part_btn.bind("<Button-3>", lambda _e: self._switch_part(-1))
        self.part_btn.bind("<Enter>", lambda _e: self.part_btn.configure(bg="#2b2b32", fg="#ffffff"))
        self.part_btn.bind("<Leave>", lambda _e: self.part_btn.configure(bg="#1f1f24", fg="#d4d4d8"))
        if self.part_count > 1:
            self.part_btn.pack(side="left", padx=(0, self.s(6)))

        # 5 Cairo anti-aliased stars
        self._star_step = self.s(24)
        self._star_h = self.s(28)
        self._stars_w = self._star_step * 5 + self.s(4)
        self.stars_label = tk.Label(
            top_row,
            bg=self.BG,
            bd=0,
            highlightthickness=0,
            cursor="hand2",
        )
        self.stars_label.pack(side="left", padx=(self.s(2), self.s(4)))
        self.stars_label.bind("<Motion>", self._on_stars_motion)
        self.stars_label.bind("<Leave>", lambda _e: self._on_star_hover(0))
        self.stars_label.bind("<Button-1>", self._on_stars_click)

        self.star_text = tk.Label(
            top_row,
            text="未评",
            bg=self.BG,
            fg=self.MUTED,
            font=("Microsoft YaHei UI", 9),
            width=4,
            anchor="w",
        )
        self.star_text.pack(side="left", padx=(0, self.s(4)))

        # Subtle vertical divider
        tk.Frame(top_row, bg=self.DIVIDER, width=1, height=self.s(20)).pack(
            side="left", padx=(self.s(2), self.s(6)), pady=self.s(4)
        )

        btn_h = self.s(30)
        btn_r = self.s(8)

        # Like button
        self.like_btn = CairoIconButton(
            top_row, btn_h, btn_h, btn_r, self.BG,
            draw_icon=self._draw_thumbs_up,
            on_click=self._on_like_click,
        )
        self.like_btn.pack(side="left", padx=(0, self.s(5)))

        # O-count (高潮) button
        self.o_btn = CairoIconButton(
            top_row, self.s(40), btn_h, btn_r, self.BG,
            draw_icon=self._draw_flame,
            on_click=lambda: self._on_o_click(undo=False),
            on_right_click=lambda: self._on_o_click(undo=True),
        )
        self.o_btn.pack(side="left", padx=(0, self.s(5)))

        # Reason button
        self.reason_btn = CairoIconButton(
            top_row, btn_h, btn_h, btn_r, self.BG,
            draw_icon=self._draw_notebook,
            on_click=self._toggle_reason_drawer,
        )
        self.reason_btn.pack(side="left", padx=(0, self.s(5)))

        # Trash / Dispose button: left-click move to recycle bin, right-click restore
        self.trash_btn = CairoIconButton(
            top_row, btn_h, btn_h, btn_r, self.BG,
            draw_icon=self._draw_trash,
            on_click=lambda: self._on_trash_click(undo=False),
            on_right_click=lambda: self._on_trash_click(undo=True),
        )
        self.trash_btn.pack(side="left", padx=(0, self.s(4)))

        # Status message
        self.status_lbl = tk.Label(
            top_row,
            text="",
            bg=self.BG,
            fg=self.OK,
            font=("Microsoft YaHei UI", 8),
        )
        self.status_lbl.pack(side="left", padx=(self.s(2), self.s(2)))

        # Collapse / Hide button
        self.hide_btn = tk.Label(
            top_row,
            text="—",
            bg=self.BG,
            fg=self.MUTED,
            font=("Segoe UI", 9, "bold"),
            cursor="hand2",
            padx=self.s(5),
            pady=self.s(2),
        )
        self.hide_btn.pack(side="right")
        self.hide_btn.bind("<Button-1>", lambda _e: self._set_collapsed(True))
        self.hide_btn.bind("<Enter>", lambda _e: self.hide_btn.configure(fg=self.TEXT))
        self.hide_btn.bind("<Leave>", lambda _e: self.hide_btn.configure(fg=self.MUTED))

        # --- Expandable reason editor drawer ---
        self.drawer = tk.Frame(self.bar_frame, bg=self.BG, pady=self.s(4))
        header_row = tk.Frame(self.drawer, bg=self.BG)
        header_row.pack(fill="x", pady=(self.s(4), self.s(4)))
        tk.Label(
            header_row,
            text="喜爱理由",
            bg=self.BG,
            fg=self.TEXT,
            font=("Microsoft YaHei UI", 9, "bold"),
        ).pack(side="left")
        self.count_lbl = tk.Label(
            header_row,
            text="0/2000",
            bg=self.BG,
            fg=self.MUTED,
            font=("Segoe UI", 8),
        )
        self.count_lbl.pack(side="right")

        self.reason_text = tk.Text(
            self.drawer,
            width=36,
            height=4,
            bg=self.BG_INPUT,
            fg=self.TEXT,
            insertbackground=self.TEXT,
            relief="flat",
            font=("Microsoft YaHei UI", 9),
            wrap="word",
            highlightthickness=1,
            highlightbackground=self.BORDER,
            highlightcolor="#71717a",
            padx=self.s(8),
            pady=self.s(6),
        )
        self.reason_text.pack(fill="x")
        self.reason_text.bind("<KeyRelease>", lambda _e: self._on_reason_changed())
        self.reason_text.bind("<FocusOut>", lambda _e: self._flush_reason_async())
        self.reason_text.bind("<Control-Return>", lambda _e: (self._save_reason(close_drawer=True), "break")[1])
        self.reason_text.bind("<Escape>", lambda _e: self._toggle_reason_drawer(False))

        btn_row = tk.Frame(self.drawer, bg=self.BG, pady=self.s(5))
        btn_row.pack(fill="x")

        self.auto_like_var = tk.BooleanVar(value=True)
        self.auto_like_cb = tk.Checkbutton(
            btn_row,
            text="同时点赞",
            variable=self.auto_like_var,
            bg=self.BG,
            fg=self.MUTED,
            selectcolor=self.BG_ELEVATED,
            activebackground=self.BG,
            activeforeground=self.TEXT,
            font=("Microsoft YaHei UI", 8),
            bd=0,
            highlightthickness=0,
        )
        self.auto_like_cb.pack(side="left")

        cancel_btn = tk.Button(
            btn_row,
            text="收起",
            command=lambda: self._toggle_reason_drawer(False),
            bg=self.BG_ELEVATED,
            fg=self.MUTED,
            activebackground="#2f2f38",
            activeforeground=self.TEXT,
            relief="flat",
            font=("Microsoft YaHei UI", 8),
            padx=self.s(8),
            pady=self.s(2),
            cursor="hand2",
        )
        cancel_btn.pack(side="right", padx=(self.s(5), 0))

        save_btn = tk.Button(
            btn_row,
            text="保存",
            command=lambda: self._save_reason(close_drawer=True),
            bg="#f4f4f5",
            fg="#141417",
            activebackground="#d4d4d8",
            activeforeground="#141417",
            relief="flat",
            font=("Microsoft YaHei UI", 8, "bold"),
            padx=self.s(9),
            pady=self.s(2),
            cursor="hand2",
        )
        save_btn.pack(side="right")

        tk.Label(
            btn_row,
            text="退出自动保存",
            bg=self.BG,
            fg="#71717a",
            font=("Microsoft YaHei UI", 8),
        ).pack(side="right", padx=(0, self.s(8)))

    def _star_index_at(self, x):
        idx = int(x // self._star_step) + 1
        return max(1, min(5, idx))

    def _on_stars_motion(self, event):
        idx = self._star_index_at(event.x)
        if idx != self.hover_star:
            self._on_star_hover(idx)

    def _on_stars_click(self, event):
        self._on_star_click(self._star_index_at(event.x))

    def _draw_stars(self):
        shown = self.hover_star or self.stars
        photo = self._stars_cache.get(shown)
        if photo is None:
            surf, ctx = make_cairo_context(self._stars_w, self._star_h, self.BG)
            ctx.set_line_join(cairo.LINE_JOIN_ROUND)
            ctx.set_line_cap(cairo.LINE_CAP_ROUND)
            cy = self._star_h / 2.0
            r_out = self.s(9.0)
            r_in = self.s(4.3)
            stroke = max(1.5, 1.7 * self.dpi_scale)
            ctx.set_line_width(stroke)
            for i in range(1, 6):
                cx = (i - 0.5) * self._star_step + self.s(2)
                cairo_star_path(ctx, cx, cy, r_out, r_in)
                filled = i <= shown
                if filled:
                    ctx.set_source_rgb(*hex_rgb(self.STAR_ON))
                    ctx.fill_preserve()
                    ctx.stroke()
                else:
                    outline = self.STAR_EMPTY_OUTLINE if shown > 0 else self.STAR_MUTED
                    ctx.set_source_rgb(*hex_rgb(outline))
                    ctx.stroke()
            photo = cairo_surface_to_photo(surf)
            self._stars_cache[shown] = photo
        self._stars_photo = photo
        self.stars_label.configure(image=photo)

    def _enqueue_ui(self, fn):
        self._ui_queue.put(fn)

    def _drain_ui_queue(self):
        while True:
            try:
                fn = self._ui_queue.get_nowait()
            except queue.Empty:
                break
            try:
                fn()
            except Exception:
                pass
        self.root.after(25, self._drain_ui_queue)

    def _init_client_and_sync(self):
        try:
            self.client = tracking.Client(tracking.load_token())
            self._fetch_item()
        except Exception:
            self._enqueue_ui(lambda: self._flash_status("鉴权失败", self.ERR, 4000))

    def _fetch_item(self):
        if not self.client:
            return
        try:
            item = self.client.request(f"/api/item?id={self.asset_id}")
            self._enqueue_ui(lambda: self._apply_item(item))
        except Exception:
            pass

    def _apply_item(self, item):
        self.stars = rating_to_stars(item.get("rating"))
        self.liked = bool(item.get("liked"))
        self.reason = str(item.get("like_reason") or "")
        self.o_count = max(0, int(item.get("o_count") or 0))
        self.trashed = (item.get("disposal") == "trash")
        self._refresh_visuals()

    def _refresh_visuals(self):
        self._draw_stars()
        self.star_text.configure(
            text=f"{self.stars} 星" if self.stars else "未评",
            fg=self.MUTED if not self.stars else "#c4c4cc",
        )
        self.like_btn.set_state(
            active=self.liked,
            fill="#1f1f24",
            fill_active="#24242a",
            border="#2c2c33",
            border_active="#f4f4f5",
        )
        self.o_btn.set_state(
            active=self.o_count > 0,
            count=self.o_count,
            fill="#1f1f24",
            fill_active="#2a1f19",
            border="#2c2c33",
            border_active="#f97316",
        )
        has_reason = bool(self.reason.strip())
        self.reason_btn.set_state(
            active=has_reason or self.reason_open,
            has_reason=has_reason,
            is_open=self.reason_open,
            fill="#1f1f24",
            fill_active="#1e2533",
            border="#2c2c33",
            border_active="#60a5fa" if has_reason else "#a1a1aa",
        )
        self.trash_btn.set_state(
            active=self.trashed or self._trash_armed,
            trashed=self.trashed,
            armed=self._trash_armed,
            fill="#1f1f24",
            fill_active="#33181a" if self.trashed else "#2e1b1d",
            border="#2c2c33",
            border_active=self.TRASH_ACTIVE,
        )

        self._refresh_nav_btns()
        if self.part_count > 1:
            self.part_btn.configure(text=f"{self.part_label}{self.part_index}/{self.part_count}")
            if not self.part_btn.winfo_manager():
                anchor = self.nav_frame if self.nav_frame.winfo_manager() else self.drag_lbl
                self.part_btn.pack(side="left", after=anchor, padx=(0, self.s(6)))
        elif self.part_btn.winfo_manager():
            self.part_btn.pack_forget()

        pill_parts = []
        if self.part_count > 1:
            pill_parts.append(f"{self.part_label}{self.part_index}/{self.part_count}")
        pill_parts.append(f"★ {self.stars}" if self.stars else "☆")
        if self.liked:
            pill_parts.append("赞")
        if self.o_count > 0:
            pill_parts.append(f"O×{self.o_count}")
        if self.trashed:
            pill_parts.append("删")
        self.pill_btn.configure(
            text=" · ".join(pill_parts),
            fg=self.STAR_ON if self.stars else self.MUTED,
        )
        self._update_alpha()

    def _update_alpha(self):
        if self.collapsed:
            alpha = self.ALPHA_COLLAPSED_HOVER if self._bar_hovered else self.ALPHA_COLLAPSED_IDLE
        else:
            alpha = self.ALPHA_EXPANDED_HOVER if (self._bar_hovered or self.reason_open) else self.ALPHA_EXPANDED_IDLE
        try:
            self.root.attributes("-alpha", alpha)
        except Exception:
            pass

    def _on_root_enter(self, _e):
        self._bar_hovered = True
        self._update_alpha()

    def _on_root_leave(self, _e):
        px, py = self.root.winfo_pointerx(), self.root.winfo_pointery()
        rx, ry = self.root.winfo_rootx(), self.root.winfo_rooty()
        rw, rh = self.root.winfo_width(), self.root.winfo_height()
        if rx <= px < rx + rw and ry <= py < ry + rh:
            return
        self._bar_hovered = False
        self._update_alpha()

    def _flash_status(self, text, color=None, duration_ms=1600):
        if self._status_timer is not None:
            try:
                self.root.after_cancel(self._status_timer)
            except Exception:
                pass
            self._status_timer = None
        self.status_lbl.configure(text=text, fg=color or self.OK)
        if text and duration_ms > 0:
            self._status_timer = self.root.after(
                duration_ms, lambda: self.status_lbl.configure(text="")
            )

    def _on_star_hover(self, idx):
        self.hover_star = idx
        self._draw_stars()

    def _on_star_click(self, idx):
        if self.busy or not self.client:
            return
        new_stars = 0 if idx == self.stars else idx
        self._submit_rating(new_stars)

    def _submit_rating(self, new_stars):
        new_stars = max(0, min(5, int(new_stars)))
        new_value = new_stars * 20
        old_stars = self.stars
        self.stars = new_stars
        self.hover_star = 0
        self.busy = True
        self._refresh_visuals()
        self._flash_status("保存中…", self.MUTED, 0)

        target_id = self.asset_id

        def worker():
            try:
                res = self.client.request(
                    "/api/feedback",
                    {"id": target_id, "kind": "rate", "value": new_value},
                )
                actual = rating_to_stars(res.get("rating"))
                self._enqueue_ui(lambda: self._on_rate_done(actual, None, target_id=target_id))
            except Exception as exc:
                self._enqueue_ui(lambda err=exc: self._on_rate_done(old_stars, err, target_id=target_id))

        threading.Thread(target=worker, daemon=True).start()

    def _on_rate_done(self, stars, error, target_id=None):
        if target_id is not None and target_id != self.asset_id:
            return
        self.busy = False
        self.stars = stars
        self._refresh_visuals()
        if error:
            self._flash_status("评分失败", self.ERR, 2500)
        else:
            self._flash_status(f"已评 {stars} 星" if stars else "已取消评分", self.OK, 1400)

    def _on_like_click(self):
        if self.busy or not self.client:
            return
        old_liked = self.liked
        new_liked = not self.liked
        self.liked = new_liked
        self.busy = True
        self._refresh_visuals()
        self._flash_status("保存中…", self.MUTED, 0)

        def worker():
            try:
                res = self.client.request(
                    "/api/preference",
                    {"id": self.asset_id, "liked": new_liked, "reason": self.reason},
                )
                self._enqueue_ui(
                    lambda: self._on_pref_done(
                        bool(res.get("liked")), str(res.get("like_reason") or ""), None
                    )
                )
            except Exception as exc:
                self._enqueue_ui(
                    lambda err=exc: self._on_pref_done(old_liked, self.reason, err)
                )

        threading.Thread(target=worker, daemon=True).start()

    def _on_o_click(self, undo=False):
        if self.busy or not self.client:
            return
        if undo and self.o_count <= 0:
            return
        old_count = self.o_count
        self.o_count = max(0, old_count - 1) if undo else old_count + 1
        self.busy = True
        self._refresh_visuals()
        self._flash_status("保存中…", self.MUTED, 0)

        target_id = self.asset_id

        def worker():
            try:
                res = self.client.request(
                    "/api/feedback",
                    {"id": target_id, "kind": "o-undo" if undo else "o"},
                )
                actual = max(0, int(res.get("o_count") or 0))
                self._enqueue_ui(lambda: self._on_o_done(actual, undo, None, target_id=target_id))
            except Exception as exc:
                self._enqueue_ui(lambda err=exc: self._on_o_done(old_count, undo, err, target_id=target_id))

        threading.Thread(target=worker, daemon=True).start()

    def _on_o_done(self, count, undo, error, target_id=None):
        if target_id is not None and target_id != self.asset_id:
            return
        self.busy = False
        self.o_count = count
        self._refresh_visuals()
        if error:
            self._flash_status("记录失败", self.ERR, 2500)
        else:
            self._flash_status(f"高潮 {'-1' if undo else '+1'} ({count})", self.OK, 1400)

    def _on_trash_click(self, undo=False):
        if self.busy or not self.client:
            return
        if not undo and self.trashed:
            self._flash_status("已在回收站 (右键还原)", self.TRASH_ACTIVE, 1600)
            return
        if undo and not self.trashed:
            return
        old_trashed = self.trashed
        self.trashed = not undo
        self.busy = True
        self._refresh_visuals()
        self._flash_status("处理中…", self.MUTED, 0)

        target_id = self.asset_id

        def worker():
            try:
                res = self.client.request(
                    "/api/feedback",
                    {"id": target_id, "kind": "dispose"},
                )
                actual = (res.get("disposal") == "trash")
                self._enqueue_ui(lambda: self._on_trash_done(actual, None, target_id=target_id))
            except Exception as exc:
                self._enqueue_ui(lambda err=exc: self._on_trash_done(old_trashed, err, target_id=target_id))

        threading.Thread(target=worker, daemon=True).start()

    def _on_trash_done(self, trashed, error, target_id=None):
        if target_id is not None and target_id != self.asset_id:
            return
        self.busy = False
        self.trashed = trashed
        self._refresh_visuals()
        if error:
            self._flash_status("操作失败", self.ERR, 2500)
        else:
            scope = f" (仅本{self.part_label})" if self.part_count > 1 else ""
            msg = f"已移入回收站{scope}" if trashed else f"已还原{scope}"
            self._flash_status(msg, self.TRASH_ACTIVE if trashed else self.OK, 2000)

    def _toggle_reason_drawer(self, force=None):
        want = (not self.reason_open) if force is None else bool(force)
        if want == self.reason_open:
            return
        if not want and self._reason_dirty:
            self._flush_reason_async()
        self.reason_open = want
        if self.reason_open:
            self.reason_text.delete("1.0", "end")
            self.reason_text.insert("1.0", self.reason)
            self._reason_dirty = False
            self._update_char_count()
            self.drawer.pack(fill="x")
            self.root.update_idletasks()
            self._reposition(force=True)
            self.reason_text.focus_force()
            self.reason_text.mark_set("insert", "end")
        else:
            self.drawer.pack_forget()
            self.root.update_idletasks()
            self._reposition(force=True)
        self._refresh_visuals()

    def _on_reason_changed(self):
        self._update_char_count()
        current = self.reason_text.get("1.0", "end-1c").strip()
        self._reason_dirty = current != self.reason
        if self._autosave_timer is not None:
            try:
                self.root.after_cancel(self._autosave_timer)
            except Exception:
                pass
            self._autosave_timer = None
        if self._reason_dirty and len(current) <= 2000:
            self._autosave_timer = self.root.after(1200, self._flush_reason_async)

    def _update_char_count(self):
        text = self.reason_text.get("1.0", "end-1c")
        n = len(text)
        self.count_lbl.configure(
            text=f"{n}/2000", fg=self.ERR if n > 2000 else self.MUTED
        )

    def _flush_reason_async(self):
        if self._autosave_timer is not None:
            try:
                self.root.after_cancel(self._autosave_timer)
            except Exception:
                pass
            self._autosave_timer = None
        if not self._reason_dirty:
            return
        self._save_reason(close_drawer=False)

    def _flush_reason_sync_on_exit(self):
        if not self._reason_dirty or not self.client:
            return
        text = self.reason_text.get("1.0", "end-1c").strip()
        if text == self.reason or len(text) > 2000:
            return
        new_liked = True if (text and self.auto_like_var.get()) else self.liked
        try:
            res = self.client.request(
                "/api/preference",
                {"id": self.asset_id, "liked": new_liked, "reason": text},
            )
            self.liked = bool(res.get("liked"))
            self.reason = str(res.get("like_reason") or "")
            self._reason_dirty = False
        except Exception:
            pass

    def _save_reason(self, close_drawer=False):
        if self.busy or not self.client:
            return
        if self._autosave_timer is not None:
            try:
                self.root.after_cancel(self._autosave_timer)
            except Exception:
                pass
            self._autosave_timer = None
        text = self.reason_text.get("1.0", "end-1c").strip()
        if len(text) > 2000:
            self._flash_status("超过2000字", self.ERR, 2500)
            return
        if text == self.reason and not close_drawer:
            self._reason_dirty = False
            return
        old_liked, old_reason = self.liked, self.reason
        new_liked = True if (text and self.auto_like_var.get()) else self.liked
        self.busy = True
        self._flash_status("保存中…", self.MUTED, 0)

        def worker():
            try:
                res = self.client.request(
                    "/api/preference",
                    {"id": self.asset_id, "liked": new_liked, "reason": text},
                )
                self._enqueue_ui(
                    lambda: self._on_pref_done(
                        bool(res.get("liked")),
                        str(res.get("like_reason") or ""),
                        None,
                        close_drawer=close_drawer,
                        from_reason=True,
                    )
                )
            except Exception as exc:
                self._enqueue_ui(
                    lambda err=exc: self._on_pref_done(old_liked, old_reason, err, from_reason=True)
                )

        threading.Thread(target=worker, daemon=True).start()

    def _on_pref_done(self, liked, reason, error, close_drawer=False, from_reason=False):
        self.busy = False
        self.liked = liked
        self.reason = reason
        if not error and from_reason:
            current = self.reason_text.get("1.0", "end-1c").strip() if self.reason_open else reason
            self._reason_dirty = current != self.reason
        if close_drawer and not error:
            self._toggle_reason_drawer(False)
        self._refresh_visuals()
        if error:
            self._flash_status("保存失败", self.ERR, 2500)
        elif from_reason:
            self._flash_status("理由已保存", self.OK, 1400)
        else:
            self._flash_status("已点赞" if liked else "已取消赞", self.OK, 1400)

    def _refresh_nav_btns(self):
        if self.nav_count > 1:
            if not self.nav_frame.winfo_manager():
                self.nav_frame.pack(side="left", after=self.drag_lbl, padx=(0, self.s(5)))
            has_prev = self.nav_index > 1
            has_next = self.nav_index < self.nav_count
            self.prev_media_btn.configure(bg="#1f1f24", fg="#d4d4d8" if has_prev else "#52525b")
            self.next_media_btn.configure(bg="#1f1f24", fg="#d4d4d8" if has_next else "#52525b")
        elif self.nav_frame.winfo_manager():
            self.nav_frame.pack_forget()

    def _request_nav(self, delta):
        if self.nav_count <= 1:
            return
        if delta < 0 and self.nav_index <= 1:
            self._flash_status("已是列表第一个", self.MUTED, 1400)
            return
        if delta > 0 and self.nav_index >= self.nav_count:
            self._flash_status("已是列表最后一个", self.MUTED, 1400)
            return
        self._flash_status("切换上一部…" if delta < 0 else "切换下一部…", self.MUTED, 2500)
        try:
            sys.stdout.write(("nav prev\n" if delta < 0 else "nav next\n"))
            sys.stdout.flush()
        except Exception:
            pass

    def _switch_part(self, delta):
        if self.part_count <= 1 or not self.ipc_pipe:
            return
        cur_zero = max(0, min(self.part_count - 1, self.part_index - 1))
        target_zero = (cur_zero + (1 if delta > 0 else -1)) % self.part_count
        cmd = ["set_property", "playlist-pos", target_zero]
        pipe = self.ipc_pipe

        def worker():
            payload = (json.dumps({"command": cmd}) + "\n").encode("utf-8")
            for attempt in range(4):
                try:
                    with open(pipe, "wb", buffering=0) as h:
                        h.write(payload)
                    return
                except OSError:
                    if attempt < 3:
                        time.sleep(0.03)
            self._enqueue_ui(lambda: self._flash_status("切卷失败", self.ERR, 1800))

        threading.Thread(target=worker, daemon=True).start()

    def _ensure_topmost(self):
        try:
            own_hwnd = user32.GetParent(self.root.winfo_id()) or self.root.winfo_id()
            # HWND_TOPMOST = -1 (pointer-sized on 64-bit Windows), SWP_NOMOVE|SWP_NOSIZE|SWP_NOACTIVATE
            user32.SetWindowPos.argtypes = [
                ctypes.c_void_p, ctypes.c_void_p, ctypes.c_int, ctypes.c_int,
                ctypes.c_int, ctypes.c_int, ctypes.c_uint,
            ]
            user32.SetWindowPos(ctypes.c_void_p(own_hwnd), ctypes.c_void_p(-1), 0, 0, 0, 0, 0x0013)
        except Exception:
            pass

    def _switch_asset(self, payload):
        # Flush unsaved reason for the previous asset before switching
        if self._reason_dirty and self.client and self.reason_open:
            old_id = self.asset_id
            old_liked = self.liked
            text = self.reason_text.get("1.0", "end-1c").strip()
            if len(text) <= 2000 and text != self.reason:
                new_liked = True if (text and self.auto_like_var.get()) else old_liked
                client = self.client

                def save_old():
                    try:
                        client.request("/api/preference", {"id": old_id, "liked": new_liked, "reason": text})
                    except Exception:
                        pass

                threading.Thread(target=save_old, daemon=True).start()
        if self._autosave_timer is not None:
            try:
                self.root.after_cancel(self._autosave_timer)
            except Exception:
                pass
            self._autosave_timer = None
        self._reason_dirty = False
        self.busy = False
        self.asset_id = int(payload["asset_id"])
        if payload.get("part_index"):
            self.part_index = max(1, int(payload["part_index"]))
        if payload.get("part_count"):
            self.part_count = max(1, int(payload["part_count"]))
        if payload.get("part_label"):
            self.part_label = str(payload["part_label"])
        if payload.get("nav_index") is not None:
            self.nav_index = max(0, int(payload["nav_index"]))
        if payload.get("nav_count") is not None:
            self.nav_count = max(0, int(payload["nav_count"]))
        item = payload.get("item") if isinstance(payload.get("item"), dict) else {}
        self.stars = rating_to_stars(item.get("rating"))
        self.liked = bool(item.get("liked"))
        self.reason = str(item.get("like_reason") or "")
        self.o_count = max(0, int(item.get("o_count") or 0))
        self.trashed = (item.get("disposal") == "trash")
        self.title = str(
            item.get("display_code")
            or item.get("display_title")
            or item.get("catalog_title")
            or item.get("name")
            or f"#{self.asset_id}"
        )
        if self.reason_open:
            self.reason_text.delete("1.0", "end")
            if self.reason:
                self.reason_text.insert("1.0", self.reason)
        self._refresh_visuals()
        self.root.update_idletasks()
        self._reposition(force=True)
        if self._visible_for_focus:
            self._ensure_topmost()
            self.root.after(300, lambda: self._visible_for_focus and self._ensure_topmost())
            self.root.after(900, lambda: self._visible_for_focus and self._ensure_topmost())
        if payload.get("nav_switched") and self.nav_count > 1:
            self._flash_status(f"列表 {self.nav_index}/{self.nav_count}", self.OK, 1500)
        elif self.part_count > 1:
            self._flash_status(f"{self.part_label} {self.part_index}/{self.part_count}", self.OK, 1500)

    def _set_collapsed(self, collapsed):
        self.collapsed = bool(collapsed)
        if self.collapsed:
            if self._reason_dirty:
                self._flush_reason_async()
            if self.reason_open:
                self.reason_open = False
                self.drawer.pack_forget()
            self.bar_frame.pack_forget()
            self.pill_frame.pack()
        else:
            self.pill_frame.pack_forget()
            self.bar_frame.pack(fill="x")
        self.root.update_idletasks()
        self._reposition(force=True)
        self._refresh_visuals()

    def _on_drag_start(self, event):
        self._drag_start = (event.x_root - self.root.winfo_x(), event.y_root - self.root.winfo_y())

    def _on_drag_move(self, event):
        if not self._drag_start:
            return
        x = event.x_root - self._drag_start[0]
        y = event.y_root - self._drag_start[1]
        self._last_geom = (x, y)
        self.root.geometry(f"+{x}+{y}")

    def _on_drag_end(self, _event):
        self._drag_start = None
        rect = get_window_rect(self.mpv_hwnd)
        if rect:
            left, top, right, _bottom = rect
            w = self.root.winfo_width()
            self.custom_offset = (right - (self.root.winfo_x() + w), self.root.winfo_y() - top)

    def _position_initial(self):
        sw = self.root.winfo_screenwidth()
        w = self.root.winfo_reqwidth()
        self.root.geometry(f"+{max(16, sw - w - 24)}+48")

    def _reposition(self, force=False):
        rect = get_window_rect(self.mpv_hwnd)
        if not rect:
            return
        left, top, right, bottom = rect
        w = self.root.winfo_reqwidth()
        h = self.root.winfo_reqheight()
        if self.custom_offset:
            dx, dy = self.custom_offset
            x = right - w - dx
            y = top + dy
        else:
            x = right - w - self.s(18)
            y = top + self.s(46)
        x = int(max(left + 8, min(x, right - w - 8)))
        y = int(max(top + 8, min(y, bottom - h - 8)))
        pos = (x, y)
        if force or pos != self._last_geom:
            self._last_geom = pos
            self.root.geometry(f"+{x}+{y}")

    def _poll_mpv_window(self):
        if self.mpv_pid:
            if self.mpv_hwnd and not user32.IsWindow(self.mpv_hwnd):
                if self._visible_for_focus:
                    self._visible_for_focus = False
                    self.root.withdraw()
                self.mpv_hwnd = 0

            if not is_process_alive(self.mpv_pid):
                if self._visible_for_focus:
                    self._visible_for_focus = False
                    self.root.withdraw()
                self._flush_reason_sync_on_exit()
                self.root.destroy()
                return

            if not self.mpv_hwnd:
                hwnd = find_process_window(self.mpv_pid)
                if hwnd:
                    self.mpv_hwnd = hwnd
                    self._miss_ticks = 0
                else:
                    self._miss_ticks += 1

            if self.mpv_hwnd:
                visible_win = bool(user32.IsWindowVisible(self.mpv_hwnd))
                iconic = bool(user32.IsIconic(self.mpv_hwnd))
                fg = user32.GetForegroundWindow()
                fg_pid = ctypes.c_ulong(0)
                if fg:
                    user32.GetWindowThreadProcessId(fg, ctypes.byref(fg_pid))
                own_hwnd = user32.GetParent(self.root.winfo_id()) or self.root.winfo_id()
                active = (
                    (fg == self.mpv_hwnd)
                    or (fg == own_hwnd)
                    or (fg_pid.value in (self.mpv_pid, os.getpid()))
                    or self.reason_open
                )
                should_show = visible_win and (not iconic) and active
                if should_show:
                    if self._drag_start is None:
                        self._reposition(force=not self._visible_for_focus)
                    if not self._visible_for_focus:
                        self._visible_for_focus = True
                        self.root.deiconify()
                        self.root.attributes("-topmost", True)
                        self._ensure_topmost()
                        self._z_ticks = 0
                    else:
                        self._z_ticks += 1
                        if self._z_ticks >= 15:
                            self._z_ticks = 0
                            self._ensure_topmost()
                elif self._visible_for_focus:
                    self._visible_for_focus = False
                    self.root.withdraw()
        self.root.after(30, self._poll_mpv_window)

    def run(self):
        self.root.mainloop()


def main():
    parser = argparse.ArgumentParser(description="Peach MPV floating overlay")
    parser.add_argument("--asset-id", type=int, required=True)
    parser.add_argument("--mpv-pid", type=int, default=0)
    parser.add_argument("--item-json", default="")
    parser.add_argument("--ipc-pipe", default="")
    parser.add_argument("--part-index", type=int, default=1)
    parser.add_argument("--part-count", type=int, default=1)
    parser.add_argument("--part-label", default="卷")
    parser.add_argument("--nav-index", type=int, default=0)
    parser.add_argument("--nav-count", type=int, default=0)
    args = parser.parse_args()

    initial_item = None
    if args.item_json:
        try:
            initial_item = json.loads(args.item_json)
        except ValueError:
            initial_item = None

    app = PeachOverlay(
        args.asset_id,
        mpv_pid=args.mpv_pid,
        initial_item=initial_item,
        ipc_pipe=args.ipc_pipe,
        part_index=args.part_index,
        part_count=args.part_count,
        part_label=args.part_label,
        nav_index=args.nav_index,
        nav_count=args.nav_count,
    )
    app.run()


if __name__ == "__main__":
    try:
        main()
    except Exception:
        import traceback
        try:
            (ROOT / "overlay-error.log").write_text(traceback.format_exc(), encoding="utf-8")
        except Exception:
            pass
        raise
