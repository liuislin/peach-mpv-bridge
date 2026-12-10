"""Repair Peach's potplayer URLs and open them in the installed mpv.net."""
import ctypes
import re
import subprocess
import sys
from pathlib import Path
from urllib.parse import urlsplit

def resolve_player():
    cfg_path = Path(__file__).resolve().parent / "config.json"
    if cfg_path.is_file():
        try:
            import json
            p = json.loads(cfg_path.read_text(encoding="utf-8")).get("player_path")
            if p and Path(p).is_file():
                return Path(p)
        except Exception:
            pass
    import os, shutil
    candidates = [
        Path(os.environ.get("LOCALAPPDATA", "")) / "Programs" / "mpv.net" / "mpvnet.exe",
        Path(os.environ.get("ProgramFiles", "")) / "mpv.net" / "mpvnet.exe",
    ]
    for c in candidates:
        if c.is_file():
            return c
    for exe in ("mpvnet", "mpv"):
        found = shutil.which(exe)
        if found:
            return Path(found)
    return candidates[0]


PLAYER = resolve_player()


def normalize(value):
    value = re.sub(r"^potplayer:(?://)?", "", value, count=1, flags=re.I)
    value = re.sub(r"^(https?)//", r"\1://", value, count=1, flags=re.I)
    if any(ord(c) < 32 for c in value) or '"' in value:
        raise ValueError("Invalid characters in playback URL.")
    parsed = urlsplit(value)
    if parsed.scheme.lower() not in ("http", "https") or not parsed.hostname:
        raise ValueError("Expected an HTTP or HTTPS playback URL.")
    return value


def self_test():
    suffix = "192.168.1.100:8900/external-stream/6244?ticket=test.a1&origin=http%3A%2F%2F192.168.1.100%3A8900"
    for scheme in ("http", "https"):
        expected = scheme + "://" + suffix
        for prefix in ("potplayer://" + scheme + "//", "potplayer://" + scheme + "://", scheme + "://"):
            assert normalize(prefix + suffix) == expected
    for bad in ("potplayer://file:///C:/test", "potplayer://--help", 'http://example.com/"', "http://example.com/\n"):
        try:
            normalize(bad)
        except ValueError:
            pass
        else:
            raise AssertionError("Unsafe URL accepted")
    assert PLAYER.is_file(), "mpv.net executable not found"
    print("PASS: URL repair, query preservation, invalid URL rejection, player path")


if __name__ == "__main__":
    if sys.argv[1:] == ["--self-test"]:
        self_test()
    else:
        try:
            if len(sys.argv) != 2:
                raise ValueError("Expected one playback URL.")
            url = normalize(sys.argv[1])
            if not PLAYER.is_file():
                raise FileNotFoundError("mpv.net executable not found.")
            # Pass one argument directly; never interpret URL query text as shell code.
            from tracking import launch
            launch(PLAYER, url)
        except Exception as exc:
            ctypes.windll.user32.MessageBoxW(None, str(exc), "Peach to mpv.net", 0x10)
            sys.exit(1)
