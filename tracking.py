"""mpv IPC observations -> Peach activity. No token or signed URL is logged."""
import json
import math
import os
import queue
import subprocess
import sys
import threading
import time
import urllib.request
import uuid
from pathlib import Path
from urllib.parse import parse_qsl, quote, urlencode, urlsplit, urlunsplit

ROOT = Path(__file__).resolve().parent
CONFIG_FILE = ROOT / "config.json"


def _load_origin():
    env = os.environ.get("PEACH_ORIGIN", "").strip().rstrip("/")
    if env:
        return env
    if CONFIG_FILE.is_file():
        try:
            val = str(json.loads(CONFIG_FILE.read_text(encoding="utf-8")).get("peach_origin") or "").strip().rstrip("/")
            if val:
                return val
        except Exception:
            pass
    return "http://127.0.0.1:8900"


ORIGIN = _load_origin()
TOKEN_FILE = ROOT / "token.dpapi"
LAST_GROUP_FILE = ROOT / "last-group-part.json"


def _load_last_group_part(group_key):
    if not group_key or not LAST_GROUP_FILE.is_file():
        return None
    try:
        data = json.loads(LAST_GROUP_FILE.read_text(encoding="utf-8"))
        entry = data.get(group_key) if isinstance(data, dict) else None
        if isinstance(entry, dict) and entry.get("asset_id"):
            return int(entry["asset_id"])
    except Exception:
        pass
    return None


def _save_last_group_part(group_key, asset_id):
    if not group_key or not asset_id:
        return
    try:
        data = {}
        if LAST_GROUP_FILE.is_file():
            try:
                loaded = json.loads(LAST_GROUP_FILE.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    data = loaded
            except Exception:
                data = {}
        data[group_key] = {"asset_id": int(asset_id), "updated_at": time.time()}
        tmp = LAST_GROUP_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(LAST_GROUP_FILE)
    except Exception:
        pass


def load_token():
    # Windows DPAPI restricts decryption to the current Windows user.
    command = (
        "$ErrorActionPreference='Stop'; "
        "Import-Module ($PSHOME+'\\Modules\\Microsoft.PowerShell.Security\\Microsoft.PowerShell.Security.psd1'); "
        "[Console]::OutputEncoding=[System.Text.UTF8Encoding]::new($false); "
        "$s=ConvertTo-SecureString ([IO.File]::ReadAllText('"
        + str(TOKEN_FILE).replace("'", "''")
        + "').Trim()); $c=[System.Net.NetworkCredential]::new('', $s); [Console]::Write($c.Password)"
    )
    result = subprocess.run(["powershell.exe", "-NoProfile", "-Command", command],
                            capture_output=True, creationflags=0x08000000, timeout=15)
    if result.returncode or not result.stdout.strip():
        raise RuntimeError("Cannot decrypt Peach token; run setup again.")
    return result.stdout.decode("utf-8").strip()


class Client:
    def __init__(self, token):
        self.token = token
        self.opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())

    def request(self, path, body=None):
        request = urllib.request.Request(ORIGIN + path,
            data=None if body is None else json.dumps(body).encode(),
            headers={"X-Token": self.token, "Content-Type": "application/json"})
        with self.opener.open(request, timeout=5) as response:
            result = json.load(response)
        if isinstance(result, dict) and result.get("ok") is False:
            raise RuntimeError("Peach rejected activity")
        return result


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        raise RuntimeError("Refusing to redirect an authenticated Peach request")


class Progress:
    def __init__(self, asset_id):
        self.asset_id = asset_id
        self.position = self.duration = self.pending = self.total = 0.0
        self.seeks = 0
        self.ended = self.started = False
        self.observed = False
        self.uncertain = 0.0
        self.receipt = None
        self.verification = None
        self.resume_position = 0.0
        self.last = None

    def sample(self, now, state, jumped=False):
        position = state.get("time-pos")
        duration = state.get("duration")
        if isinstance(duration, (int, float)) and duration > 0:
            self.duration = duration
        if not isinstance(position, (int, float)) or position < 0:
            self.last = None
            return
        active = not any(state.get(k, True) for k in ("pause", "paused-for-cache", "seeking", "idle-active"))
        speed = max(float(state.get("speed") or 1), 0.01)
        if self.last is not None:
            previous_time, previous_pos, previous_active, previous_speed = self.last
            elapsed, advance = now - previous_time, position - previous_pos
            discontinuity = advance < -0.5 or advance > max(speed, previous_speed) * elapsed + 0.75
            if jumped or discontinuity:
                self.seeks += 1
            elif active and previous_active and 0 < elapsed <= 3 and advance > 0:
                # Count wall time, rather than multiplying watched seconds by playback speed.
                watched = min(elapsed, advance / max(speed, previous_speed))
                self.pending += watched
                self.total += watched
                self.started = True
        self.position = position
        self.observed = True
        self.ended = self.ended or bool(state.get("eof-reached"))
        self.last = now, position, active, speed

    def body(self):
        return dict(id=self.asset_id, position=self.position, duration=self.duration,
                    delta=self.pending, seeks=self.seeks, ended=self.ended)


def status(session, progress, result):
    # Each session has its own file. No access token, ticket, or URL is included.
    path = ROOT / ("session-" + session + ".json")
    data = dict(asset_id=progress.asset_id, position=progress.position,
                duration=progress.duration, watched_wall_seconds=progress.total,
                unsent_seconds=progress.pending, result=result,
                uncertain_seconds=progress.uncertain, resume_position=progress.resume_position,
                server_receipt=progress.receipt, server_verification=progress.verification,
                updated_at=time.strftime("%Y-%m-%d %H:%M:%S"))
    temp = path.with_suffix(".tmp")
    temp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    temp.replace(path)


def resume_position(item):
    duration = item.get("duration")
    ratio = item.get("leave_ratio")
    if not isinstance(duration, (int, float)) or not isinstance(ratio, (int, float)):
        return 0.0
    if not math.isfinite(duration) or not math.isfinite(ratio) or duration <= 0 or not 0 < ratio < 1:
        return 0.0
    position = duration * ratio
    return position if duration - position > 3 else 0.0


def upload(client, progress, first_report, final=False):
    """Save position even after a paused seek; play count requires actual playback."""
    if not progress.observed or progress.duration <= 0:
        return first_report, "No playback position observed"
    if first_report and progress.started:
        first_report = False  # Never retry an ambiguous play-count increment.
        try:
            client.request("/api/play", {"id": progress.asset_id})
        except Exception:
            pass  # Position is independent of the optional play-count increment.
    try:
        receipt = client.request("/api/activity", progress.body())
        if not isinstance(receipt, dict) or receipt.get("ok") is not True:
            raise RuntimeError("Invalid activity receipt")
        progress.receipt = {k: receipt.get(k) for k in ("leave_ratio", "play_seconds", "seek_count")}
    except Exception as exc:
        # No retry of additive seconds after an uncertain response. Keep tracking;
        # a later position-only/fresh-delta report can still save the final position.
        progress.uncertain += progress.pending
        progress.pending = 0.0
        progress.seeks = 0
        code = getattr(exc, "code", None)
        return first_report, "Upload failed (" + type(exc).__name__ + (f" HTTP {code}" if code else "") + "); ambiguous seconds not retried"
    progress.pending = 0.0
    progress.seeks = 0
    if final:
        try:
            item = client.request(f"/api/item?id={progress.asset_id}")
            expected = 1.0 if progress.ended else min(progress.position / progress.duration, 1.0)
            ratio = item.get("leave_ratio")
            verified = isinstance(ratio, (int, float)) and abs(ratio - expected) <= 0.5 / progress.duration
            progress.verification = dict(leave_ratio=ratio, expected_ratio=expected,
                                         position=(ratio * progress.duration if isinstance(ratio, (int, float)) else None),
                                         matched=verified)
            return first_report, "Uploaded; server position verified" if verified else "Uploaded; server position differs (another player may have overwritten it)"
        except Exception as exc:
            return first_report, "Uploaded; read-back failed (" + type(exc).__name__ + ")"
    return first_report, "Uploaded"


def _overlay_python():
    exe = Path(sys.executable)
    if exe.name.lower() == "python.exe":
        pythonw = exe.with_name("pythonw.exe")
        if pythonw.is_file():
            return str(pythonw)
    return str(exe)


def _slim_item(item):
    if not isinstance(item, dict):
        return {}
    return {
        k: item.get(k)
        for k in ("rating", "liked", "like_reason", "o_count", "disposal", "display_code", "display_title", "name")
        if k in item
    }


def start_overlay(asset_id, mpv_pid, item=None, ipc_pipe="", part_index=1, part_count=1, part_label="卷", nav_index=0, nav_count=0):
    if os.environ.get("PEACH_MPV_NO_OVERLAY"):
        return None
    script = ROOT / "overlay.py"
    if not script.is_file():
        return None
    cmd = [
        _overlay_python(), str(script),
        "--asset-id", str(int(asset_id)),
        "--mpv-pid", str(int(mpv_pid)),
        "--part-index", str(max(1, int(part_index))),
        "--part-count", str(max(1, int(part_count))),
        "--part-label", str(part_label or "卷"),
        "--nav-index", str(max(0, int(nav_index))),
        "--nav-count", str(max(0, int(nav_count))),
    ]
    if ipc_pipe:
        cmd.extend(["--ipc-pipe", str(ipc_pipe)])
    if isinstance(item, dict):
        cmd.extend(["--item-json", json.dumps(_slim_item(item), ensure_ascii=False)])
    try:
        return subprocess.Popen(
            cmd,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            shell=False,
            creationflags=0x08000000,
        )
    except Exception:
        return None


def _mpv_rpc_once(address, commands):
    """Send one or more commands synchronously on a short-lived IPC pipe connection."""
    if not address or not commands:
        return False
    for attempt in range(5):
        try:
            with open(address, "r+b", buffering=0) as h:
                rid = 500
                for cmd in commands:
                    rid += 1
                    h.write((json.dumps({"command": cmd, "request_id": rid}) + "\n").encode("utf-8"))
                    t_end = time.monotonic() + 5.0
                    while time.monotonic() < t_end:
                        line = h.readline()
                        if not line:
                            break
                        try:
                            msg = json.loads(line)
                        except ValueError:
                            continue
                        if msg.get("request_id") == rid:
                            break
            return True
        except OSError:
            if attempt < 4:
                time.sleep(0.04)
    return False


def extract_nav_ids(url):
    """Extract optional peach_nav=id1,id2,... query param and return (clean_url, nav_ids)."""
    parsed = urlsplit(url)
    if not parsed.query:
        return url, []
    pairs = parse_qsl(parsed.query, keep_blank_values=True)
    nav_ids = []
    kept = []
    for k, v in pairs:
        if k == "peach_nav":
            seen = set()
            for tok in v.split(","):
                tok = tok.strip()
                if tok.isdigit():
                    aid = int(tok)
                    if aid > 0 and aid not in seen:
                        seen.add(aid)
                        nav_ids.append(aid)
        else:
            kept.append((k, v))
    if not nav_ids and len(kept) == len(pairs):
        return url, []
    clean_query = urlencode(kept, doseq=True)
    clean_url = urlunsplit((parsed.scheme, parsed.netloc, parsed.path, clean_query, parsed.fragment))
    return clean_url, nav_ids


def _send_mpv_cmd(address, command):
    if not address:
        return
    payload = (json.dumps({"command": command}) + "\n").encode("utf-8")
    for attempt in range(4):
        try:
            with open(address, "wb", buffering=0) as h:
                h.write(payload)
            return
        except OSError:
            if attempt < 3:
                time.sleep(0.03)


def _send_overlay_cmd(overlay_proc, line):
    if overlay_proc is None or overlay_proc.poll() is not None or overlay_proc.stdin is None:
        return
    try:
        overlay_proc.stdin.write((line + "\n").encode("utf-8"))
        overlay_proc.stdin.flush()
    except OSError:
        pass


def format_window_title(item, part_index=1, part_count=1, part_label="卷"):
    if not isinstance(item, dict):
        return f"[{part_label} {part_index}/{part_count}]" if part_count > 1 else ""
    code = str(item.get("display_code") or "").strip()
    raw_perfs = item.get("performers")
    perfs = []
    if isinstance(raw_perfs, list):
        perfs = [str(p).strip() for p in raw_perfs if str(p).strip()]
    elif isinstance(item.get("performer_entities"), list):
        perfs = [str(p.get("name") or "").strip() for p in item["performer_entities"] if isinstance(p, dict) and str(p.get("name") or "").strip()]
    title = ""
    for key in ("display_title", "catalog_title", "original_title", "name"):
        val = str(item.get(key) or "").strip()
        if val:
            title = val
            break
    # Clean control chars / newlines
    def clean(s):
        return " ".join(s.replace("\r", " ").replace("\n", " ").split())
    code = clean(code)
    perf_str = clean(" / ".join(perfs[:5]))
    title = clean(title)
    if len(title) > 80:
        title = title[:79].rstrip() + "…"
    parts = []
    if code and part_count > 1:
        parts.append(f"[{code} · {part_label} {part_index}/{part_count}]")
    elif code:
        parts.append(f"[{code}]")
    elif part_count > 1:
        parts.append(f"[{part_label} {part_index}/{part_count}]")
    if perf_str:
        parts.append(perf_str)
    if title:
        parts.append(title)
    return " · ".join(parts) if parts else ""


def _is_watched(item):
    if not isinstance(item, dict):
        return False
    return bool(
        (item.get("play_count") or 0) > 0
        or (item.get("play_seconds") or 0) > 0
        or (item.get("leave_ratio") or 0) > 0
        or (item.get("max_reached") or 0) > 0
    )


def pick_resume_index(entries, clicked_id, group_key=""):
    """Pick the best starting volume/version for a multi-part or multi-version group:
    1. If we saved the exact volume/version active on last exit for this group, resume that one.
    2. Else if any volume has an unfinished resume position (start > 0), pick the most recently played (or latest index).
    3. Else if some volumes were already watched to the end, pick the next unwatched volume after the last watched one.
    4. Else fall back to the volume the user clicked.
    """
    if not entries:
        return 0
    clicked_idx = 0
    for i, e in enumerate(entries):
        if int(e["asset_id"]) == int(clicked_id):
            clicked_idx = i
            break
    if len(entries) == 1:
        return 0

    last_id = _load_last_group_part(group_key)
    if last_id is not None:
        for i, e in enumerate(entries):
            if int(e["asset_id"]) == int(last_id):
                return i

    in_progress = []
    for i, e in enumerate(entries):
        if e.get("start", 0.0) > 0:
            lp = str((e.get("item") or {}).get("last_played") or "")
            in_progress.append((lp, i))
    if in_progress:
        in_progress.sort()
        return in_progress[-1][1]

    watched_indices = [i for i, e in enumerate(entries) if _is_watched(e.get("item"))]
    if watched_indices:
        last_watched = watched_indices[-1]
        if last_watched + 1 < len(entries):
            return last_watched + 1
        return clicked_idx

    return clicked_idx


def build_playlist_entries(client, clicked_id, clicked_url, clicked_item):
    single = [{
        "asset_id": int(clicked_id),
        "url": clicked_url,
        "item": clicked_item,
        "start": resume_position(clicked_item) if isinstance(clicked_item, dict) else 0.0,
    }]
    if not isinstance(clicked_item, dict):
        return single, 0, "卷", ""

    item_ids = []
    part_label = "卷"
    group_key = ""

    # 1. Multi-part group (part_group)
    pg = clicked_item.get("part_group")
    if isinstance(pg, dict) and isinstance(pg.get("item_ids"), list) and len(pg["item_ids"]) > 1:
        seen = set()
        for x in pg["item_ids"]:
            try:
                aid = int(x)
            except (TypeError, ValueError):
                continue
            if aid not in seen:
                seen.add(aid)
                item_ids.append(aid)
        if int(clicked_id) not in seen:
            item_ids = []
        elif len(item_ids) > 1:
            group_key = "part:" + str(pg.get("key") or min(item_ids))

    # 2. Multi-version group (same exact code, active video assets)
    if len(item_ids) <= 1:
        code = str(clicked_item.get("code") or "").strip()
        if code:
            try:
                res = client.request(f"/api/items?q={quote(code)}&limit=50")
                cand = res.get("items") if isinstance(res, dict) else res
                if isinstance(cand, list):
                    target_code = code.upper()
                    ver_ids = sorted({
                        int(x["id"])
                        for x in cand
                        if isinstance(x, dict)
                        and x.get("id") is not None
                        and x.get("medium") == "video"
                        and x.get("disposal") is None
                        and str(x.get("code") or "").strip().upper() == target_code
                    })
                    if len(ver_ids) > 1 and int(clicked_id) in ver_ids:
                        item_ids = ver_ids
                        part_label = "版"
                        group_key = "code:" + target_code
            except Exception:
                pass

    if len(item_ids) <= 1:
        return single, 0, "卷", ""

    entries = []
    for aid in item_ids:
        if aid == int(clicked_id):
            it = clicked_item
            u = clicked_url
        else:
            try:
                it = client.request(f"/api/item?id={aid}")
                if not isinstance(it, dict) or it.get("disposal") is not None:
                    continue
                ep = client.request(f"/api/external-playback?id={aid}", {})
                rel_u = ep.get("url") if isinstance(ep, dict) else ""
                if not rel_u:
                    continue
                u = rel_u if rel_u.startswith(("http://", "https://")) else (ORIGIN + rel_u)
            except Exception:
                continue
        entries.append({
            "asset_id": aid,
            "url": u,
            "item": it,
            "start": resume_position(it) if isinstance(it, dict) else 0.0,
        })
    if len(entries) <= 1:
        return single, 0, "卷", ""
    start_idx = pick_resume_index(entries, clicked_id, group_key=group_key)
    return entries, start_idx, part_label, group_key


def _norm_path(p):
    if not p:
        return ""
    if urlsplit(p).scheme in ("http", "https"):
        return p
    return os.path.normcase(os.path.normpath(p))


def track(player, url, asset_id, client, session, start=0.0, item=None):
    entries = [{"asset_id": int(asset_id), "url": url, "item": item, "start": float(start or 0.0)}]
    track_playlist(player, entries, 0, client, session, part_label="卷", group_key="", nav_ids=[], nav_idx=-1)


def _prepare_entries(entries, part_label):
    total_parts = len(entries)
    for i, e in enumerate(entries):
        e["title"] = format_window_title(e.get("item"), part_index=i + 1, part_count=total_parts, part_label=part_label)
        e["progress"] = Progress(int(e["asset_id"]))
        e["progress"].resume_position = float(e.get("start") or 0.0)
        e["first_report"] = True
        e["norm_url"] = _norm_path(e["url"])
    return {e["norm_url"]: i for i, e in enumerate(entries)}


def _entry_load_opts(entry):
    opts = {"start": f"{entry['start']:.6f}" if entry["start"] > 0 else "0"}
    if entry.get("title"):
        opts["force-media-title"] = entry["title"]
    return opts


def track_playlist(player, entries, start_idx, client, session, part_label="卷", group_key="", nav_ids=None, nav_idx=-1):
    address = r"\\.\pipe\peach-bridge-" + session
    nav_ids = list(nav_ids or [])
    total_parts = len(entries)
    start_idx = max(0, min(int(start_idx), total_parts - 1))
    url_to_idx = _prepare_entries(entries, part_label)
    initial_entry = entries[start_idx]

    mpv_cmd = [str(player), "--process-instance=multi", "--resume-playback=no",
               f"--start={initial_entry['start']:.6f}",
               "--input-ipc-server=" + address]
    if initial_entry["title"]:
        mpv_cmd.append("--force-media-title=" + initial_entry["title"])
        mpv_cmd.append("--title=" + initial_entry["title"])
    keys_script = ROOT / "peach_keys.lua"
    if keys_script.is_file():
        mpv_cmd.append("--script=" + str(keys_script))
    mpv_cmd.append(initial_entry["url"])

    process = subprocess.Popen(mpv_cmd, shell=False)
    nav_count = len(nav_ids) if len(nav_ids) > 1 and 0 <= nav_idx < len(nav_ids) else 0
    overlay_proc = start_overlay(
        initial_entry["asset_id"],
        process.pid,
        item=initial_entry.get("item"),
        ipc_pipe=address,
        part_index=start_idx + 1,
        part_count=total_parts,
        part_label=part_label,
        nav_index=(nav_idx + 1) if nav_count else 0,
        nav_count=nav_count,
    )
    cur_idx = start_idx
    handle = None
    try:
        deadline = time.monotonic() + 25
        while time.monotonic() < deadline and process.poll() is None:
            try:
                handle = open(address, "r+b", buffering=0)
                break
            except OSError:
                time.sleep(0.2)
        if handle is None:
            status(session, entries[cur_idx]["progress"], "IPC unavailable; playback was not recorded")
            return

        # Populate sibling parts into mpv's playlist synchronously on the primary IPC handle
        # before starting the reader thread, avoiding PIPE_BUSY races or out-of-order moves.
        if total_parts > 1:
            req_id = 100

            def _rpc(cmd):
                nonlocal req_id
                req_id += 1
                rid = req_id
                handle.write((json.dumps({"command": cmd, "request_id": rid}) + "\n").encode("utf-8"))
                t_end = time.monotonic() + 5.0
                while time.monotonic() < t_end:
                    line = handle.readline()
                    if not line:
                        return None
                    try:
                        msg = json.loads(line)
                    except ValueError:
                        continue
                    if msg.get("request_id") == rid:
                        return msg
                return None

            def _load_opts(entry):
                opts = {"start": f"{entry['start']:.6f}" if entry["start"] > 0 else "0"}
                if entry["title"]:
                    opts["force-media-title"] = entry["title"]
                return opts

            # Wait briefly until mpv has loaded the initial entry into its playlist.
            for _ in range(25):
                res = _rpc(["get_property", "playlist-count"])
                if res and res.get("error") == "success" and int(res.get("data") or 0) >= 1:
                    break
                time.sleep(0.05)

            # Each appended sibling carries its own explicit per-file "start" option
            # (either its resume position or "0"), so we must NOT clear global options/start
            # while the initial HTTP stream is still seeking to its start position.
            _rpc(["playlist-clear"])
            for e in entries[start_idx + 1 :]:
                _rpc(["loadfile", e["url"], "append", -1, _entry_load_opts(e)])
            cur_len = total_parts - start_idx
            for insert_pos, e in enumerate(entries[:start_idx]):
                res = _rpc(["loadfile", e["url"], "append", -1, _entry_load_opts(e)])
                if res and res.get("error") == "success":
                    _rpc(["playlist-move", cur_len, insert_pos])
                    cur_len += 1

        messages = queue.Queue()

        def overlay_reader():
            if overlay_proc is None or overlay_proc.stdout is None:
                return
            try:
                for raw in overlay_proc.stdout:
                    line = raw.decode("utf-8", errors="ignore").strip()
                    if line == "nav prev":
                        messages.put({"event": "peach-nav", "delta": -1})
                    elif line == "nav next":
                        messages.put({"event": "peach-nav", "delta": 1})
            except Exception:
                pass

        if overlay_proc is not None and overlay_proc.stdout is not None:
            threading.Thread(target=overlay_reader, daemon=True).start()

        def reader():
            try:
                with handle:
                    while True:
                        line = handle.readline()
                        if not line:
                            break
                        message = json.loads(line)
                        message["_observed_at"] = time.monotonic()
                        messages.put(message)
            except (OSError, ValueError):
                pass
            finally:
                messages.put(None)

        properties = ("time-pos", "duration", "pause", "paused-for-cache", "seeking",
                      "speed", "path", "eof-reached", "idle-active", "user-data/peach-key")
        for number, name in enumerate(properties):
            handle.write(json.dumps({"command": ["observe_property", number, name]}).encode() + b"\n")
        # Synchronous Windows pipe handles serialize I/O. Finish the subscriptions
        # before starting a blocking reader; separate short connections send commands.
        threading.Thread(target=reader, daemon=True).start()
        state = {}
        next_sample = time.monotonic() + 1
        next_report = time.monotonic() + 10
        jumped = False
        finished = False

        def flush_entry(idx, final=False):
            e = entries[idx]
            e["first_report"], last_result = upload(client, e["progress"], e["first_report"], final=final)
            status(session, e["progress"], last_result)

        def switch_to(new_idx):
            nonlocal cur_idx, jumped, next_report, idle_since
            if new_idx == cur_idx:
                return
            flush_entry(cur_idx, final=True)
            cur_idx = new_idx
            jumped = False
            idle_since = None
            state.pop("time-pos", None)
            state.pop("duration", None)
            state["eof-reached"] = False
            entries[cur_idx]["progress"].last = None
            next_report = time.monotonic() + 10
            new_e = entries[cur_idx]
            if group_key:
                _save_last_group_part(group_key, new_e["asset_id"])
            try:
                fresh = client.request(f"/api/item?id={new_e['asset_id']}")
                if isinstance(fresh, dict):
                    new_e["item"] = fresh
            except Exception:
                pass
            if new_e["title"]:
                _send_mpv_cmd(address, ["set_property", "title", new_e["title"]])
            payload = {
                "asset_id": new_e["asset_id"],
                "part_index": cur_idx + 1,
                "part_count": total_parts,
                "part_label": part_label,
                "nav_index": (nav_idx + 1) if nav_count else 0,
                "nav_count": nav_count,
                "item": _slim_item(new_e.get("item")),
            }
            _send_overlay_cmd(overlay_proc, "switch " + json.dumps(payload, ensure_ascii=False))

        nav_switching_until = 0.0

        def navigate_media(delta):
            nonlocal entries, total_parts, url_to_idx, cur_idx, part_label, group_key, nav_idx, jumped, next_report, idle_since, nav_switching_until
            if not nav_count:
                _send_overlay_cmd(overlay_proc, "status 无列表顺序")
                return
            target_nav_idx = nav_idx + delta
            if target_nav_idx < 0:
                _send_overlay_cmd(overlay_proc, "status 已是列表第一个")
                return
            if target_nav_idx >= len(nav_ids):
                _send_overlay_cmd(overlay_proc, "status 已是列表最后一个")
                return
            target_id = nav_ids[target_nav_idx]
            try:
                target_item = client.request(f"/api/item?id={target_id}")
                ep = client.request(f"/api/external-playback?id={target_id}", {})
                rel_u = ep.get("url") if isinstance(ep, dict) else ""
                if not rel_u:
                    raise RuntimeError("missing url")
                target_url = rel_u if rel_u.startswith(("http://", "https://")) else (ORIGIN + rel_u)
            except Exception:
                _send_overlay_cmd(overlay_proc, "status 切换媒体失败")
                return

            # Flush current asset before replacing playlist
            flush_entry(cur_idx, final=True)
            if group_key:
                _save_last_group_part(group_key, entries[cur_idx]["asset_id"])

            new_entries, new_start_idx, new_label, new_gkey = build_playlist_entries(
                client, target_id, target_url, target_item
            )
            new_url_to_idx = _prepare_entries(new_entries, new_label)
            new_total = len(new_entries)
            init_e = new_entries[new_start_idx]

            cmds = [
                ["loadfile", init_e["url"], "replace", -1, _entry_load_opts(init_e)],
            ]
            for e in new_entries[new_start_idx + 1 :]:
                cmds.append(["loadfile", e["url"], "append", -1, _entry_load_opts(e)])
            cur_len = new_total - new_start_idx
            for insert_pos, e in enumerate(new_entries[:new_start_idx]):
                cmds.append(["loadfile", e["url"], "append", -1, _entry_load_opts(e)])
                cmds.append(["playlist-move", cur_len, insert_pos])
                cur_len += 1
            if init_e["title"]:
                cmds.append(["set_property", "title", init_e["title"]])

            if not _mpv_rpc_once(address, cmds):
                _send_overlay_cmd(overlay_proc, "status 切换媒体失败")
                return

            entries = new_entries
            total_parts = new_total
            url_to_idx = new_url_to_idx
            cur_idx = new_start_idx
            part_label = new_label
            group_key = new_gkey
            nav_idx = target_nav_idx
            jumped = False
            idle_since = None
            nav_switching_until = time.monotonic() + 4.0
            state.pop("time-pos", None)
            state.pop("duration", None)
            state["eof-reached"] = False
            next_report = time.monotonic() + 10
            if group_key:
                _save_last_group_part(group_key, init_e["asset_id"])

            payload = {
                "asset_id": init_e["asset_id"],
                "part_index": cur_idx + 1,
                "part_count": total_parts,
                "part_label": part_label,
                "nav_index": nav_idx + 1,
                "nav_count": nav_count,
                "nav_switched": True,
                "item": _slim_item(init_e.get("item")),
            }
            _send_overlay_cmd(overlay_proc, "switch " + json.dumps(payload, ensure_ascii=False))

        idle_since = None
        while not finished and time.monotonic() < deadline + 12 * 3600:
            try:
                message = messages.get(timeout=max(0.01, next_sample - time.monotonic()))
            except queue.Empty:
                message = {}
            if message is None:
                finished = True
            elif message.get("event") == "peach-nav":
                navigate_media(int(message.get("delta") or 0))
                continue
            elif message.get("event") == "property-change":
                name, value = message.get("name"), message.get("data")
                if name == "user-data/peach-key" and isinstance(value, str):
                    parts = value.split(":")
                    if len(parts) >= 2 and parts[0] == "rate" and parts[1].isdigit():
                        _send_overlay_cmd(overlay_proc, f"rate {int(parts[1])}")
                    elif len(parts) >= 2 and parts[0] == "nav" and parts[1] in ("prev", "next"):
                        navigate_media(-1 if parts[1] == "prev" else 1)
                        continue
                # mpv clears time-pos while unloading. Preserve the final valid value.
                elif name != "time-pos" or isinstance(value, (int, float)):
                    prev_eof = bool(state.get("eof-reached"))
                    state[name] = value
                    if name == "eof-reached" and value and not prev_eof:
                        entries[cur_idx]["progress"].ended = True
                        flush_entry(cur_idx, final=True)
                if name == "seeking" and value:
                    jumped = True
            elif message.get("event") == "seek":
                jumped = True
            elif message.get("event") == "end-file":
                reason = message.get("reason")
                if time.monotonic() < nav_switching_until and reason != "quit":
                    continue
                if reason == "eof":
                    entries[cur_idx]["progress"].ended = True
                    flush_entry(cur_idx, final=True)
                    if total_parts == 1 and not nav_count:
                        finished = True
                elif reason == "quit":
                    finished = True
                elif total_parts == 1 and not nav_count:
                    finished = True

            current_path = state.get("path")
            matched_idx = url_to_idx.get(_norm_path(current_path)) if current_path else None
            if matched_idx is not None:
                nav_switching_until = 0.0
                if matched_idx != cur_idx:
                    switch_to(matched_idx)
            same_file = (matched_idx == cur_idx)
            now = time.monotonic()
            if current_path is not None and matched_idx is None and now >= nav_switching_until:
                finished = True  # Never attribute an unrelated file to this session.
            if any(e["progress"].started for e in entries) and state.get("idle-active") and now >= nav_switching_until:
                if idle_since is None:
                    idle_since = now
                elif now - idle_since >= 1.5 and not nav_count:
                    finished = True
            else:
                idle_since = None
            if not current_path and now > deadline:
                finished = True
            progress = entries[cur_idx]["progress"]
            # Capture positions immediately, including a seek immediately before quit.
            if same_file and isinstance(state.get("time-pos"), (int, float)):
                progress.position = state["time-pos"]
                progress.observed = True
                if isinstance(state.get("duration"), (int, float)) and state["duration"] > 0:
                    progress.duration = state["duration"]
            property_sample = message is not None and message.get("event") == "property-change" and message.get("name") in (
                "time-pos", "pause", "paused-for-cache", "seeking", "speed", "idle-active", "eof-reached")
            if now >= next_sample or finished or property_sample:
                if same_file:
                    progress.sample(message.get("_observed_at", now) if message else now, state, jumped)
                jumped = False
                next_sample = now + 1
            if now >= next_report or finished:
                flush_entry(cur_idx, final=finished)
                next_report = time.monotonic() + 10
        flush_entry(cur_idx, final=True)
        if group_key:
            _save_last_group_part(group_key, entries[cur_idx]["asset_id"])
    finally:
        # Do not terminate overlay while mpv is still running; overlay exits automatically when mpv exits.
        if overlay_proc is not None and overlay_proc.poll() is None and process.poll() is not None:
            try:
                overlay_proc.wait(timeout=2.5)
            except subprocess.TimeoutExpired:
                try:
                    overlay_proc.terminate()
                except OSError:
                    pass
            except OSError:
                pass


def launch(player, url):
    url, nav_ids = extract_nav_ids(url)
    parsed = urlsplit(url)
    import re
    match = re.fullmatch(r"/external-stream/(\d+)", parsed.path)
    if parsed.scheme + "://" + parsed.netloc != ORIGIN or not match or not TOKEN_FILE.exists():
        subprocess.Popen([str(player), url], shell=False)
        return
    asset_id = int(match[1])
    nav_idx = nav_ids.index(asset_id) if asset_id in nav_ids else -1
    session = uuid.uuid4().hex
    try:
        client = Client(load_token())
    except Exception as exc:
        status(session, Progress(asset_id), "Token unavailable (" + type(exc).__name__ + "); playback only")
        subprocess.Popen([str(player), url], shell=False)
        return
    item = None
    try:
        item = client.request(f"/api/item?id={asset_id}")
    except Exception as exc:
        status(session, Progress(asset_id), "Resume lookup failed (" + type(exc).__name__ + "); starting from zero")
    entries, start_idx, part_label, group_key = build_playlist_entries(client, asset_id, url, item)
    if group_key:
        _save_last_group_part(group_key, entries[start_idx]["asset_id"])
    track_playlist(
        player, entries, start_idx, client, session,
        part_label=part_label, group_key=group_key,
        nav_ids=nav_ids, nav_idx=nav_idx,
    )


if __name__ == "__main__":
    # A read-only credential check; it never creates fake viewing activity.
    Client(load_token()).request("/api/items?limit=1")
    print("Peach authentication OK (read-only check)")
