#!/usr/bin/env python3
"""Night infrared watch for the NVRs of one branch; the result goes to the admin server, which e-mails it.

A separate program, like a DLC service folder: copy this folder to a machine on the cameras'
network and run it there. It reads a list of NVRs (cameras.json: name, place, address, user, password of each NVR; the older cameras.txt, one rtsp:// line each, still works), looks at
every channel of each NVR all night, compares the cameras with their neighbours in the same
round (ir_night_check.py, the same judgement as the report) and POSTS what it found, with the
evidence pictures, to the admin server's API. The server builds and sends the e-mail: no mail
account, mail password or recipient list is kept on the branch machine.

    python ir_alert.py demo   --out ./demo      made-up NVRs and pictures -> a payload file; opens no connection
    python ir_alert.py check  --config config.json    reads the lists, shows the NVRs (no passwords)
    python ir_alert.py test-api --config config.json  one small test message to the API (no pictures, no e-mail)
    python ir_alert.py once   --config config.json    one night now (--hours/--every to shorten)
    python ir_alert.py run    --config config.json    runs for good: looks and analyses every night, keeps the results here, sends them once a week (Monday ~07:00; send.day "daily" = every morning)
    python ir_alert.py replay --dir <ir_night_check folder> --name N --host H [--post]
                                                the same, from pictures already taken (a trial)

Security: cameras.json, config.json and device.env must be readable by their owner only (chmod 600);
NVR passwords and the Device Key are never printed, logged, written into a report or sent to the
API; the API is HTTPS with a verified certificate (plain http only to this machine, for a trial);
each night's report waits in pending/ (owner-only) until the send day and is deleted once sent or
too old for the server (8 days): the pictures show shops and people, personal data (PDPA).
"""
from __future__ import annotations

import argparse
import signal
import traceback
import base64
import datetime as dt
import ipaddress
import json
import os
import random
import re
import shutil
import socket
import ssl
import sys
import time
import uuid
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import unquote, urlsplit

# ffmpeg inside OpenCV names the stream address, password and all, in its warnings: say nothing.
os.environ.setdefault("OPENCV_LOG_LEVEL", "SILENT")
os.environ.setdefault("OPENCV_FFMPEG_LOGLEVEL", "-8")
sys.path.insert(0, str(Path(__file__).resolve().parent))
import ir_night_check as core  # noqa: E402

import cv2  # noqa: E402
import numpy as np  # noqa: E402

HOST_RE = re.compile(r"^[A-Za-z0-9.-]{1,253}$")
LOCAL_HOSTS = {"127.0.0.1", "localhost", "::1"}
DAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
# The API contract is the server's: ai-camera-admin .../ir_check_service/docs/client-contract.md
PENDING_DAYS = 8             # the server refuses a night older than 8 days
RETRY_AFTER = (3600, 12 * 3600)   # seconds to wait after the 1st failed send, then after every later one (user, 4 Dec 2026):
                                  # a network that is down for a day is not asked every 5 minutes (a log full of it, and a
                                  # report of many pictures uploaded again and again when only the answer fails)
MAX_NVRS = 32                 # the contract: 1 to 32 NVRs in one call
MAX_IMAGE = 2_000_000         # the contract: at most 2 MB per picture, before base64
REASON = {"stuck_color_dark": "no_night_mode", "stuck_color_lit": "lights_on", "dead": "camera_dead", "frozen": "frozen_picture",
          "ir_glare": "ir_glare", "lens_blur": "lens_blur", "late_night_mode": "late_night_mode", "mode_flapping": "mode_flapping",
          "signal_drops": "signal_drops"}      # the server's word for a camera that never went grey
LIGHTS_SHARE = 0.5        # this share of a recorder's judged cameras lit all night = the shop left its lights on
LIGHTS_EXAMPLES = 4      # a recorder whose lights were left on shows at most this many pictures (all its cameras look the same)
HISTORY_NIGHTS = 21      # nights of each channel's own picture sharpness kept (numbers only), to tell a dirty lens from a usual one
CHECK_CODES = ("dead", "frozen", "ir_glare", "lens_blur", "late_night_mode", "mode_flapping", "signal_drops")   # the checks added after the first three
UNREADABLE_CODES = ("nosignal",)                    # could not be checked: no picture at all
UA = "ai-camera-ir-alert/1"   # urllib's own User-Agent is refused (403) by the server's front
ENV_KEYS = ("AI_CAMERA_ACTIVATION_CODE", "AI_CAMERA_DEVICE_KEY", "AI_CAMERA_API_TOKEN")
DEFAULTS = {
    "cameras_file": "cameras.json",
    "work_dir": "~/ir_alert_work",
    "keep_days": 2,
    "window": {"start": "22:00", "hours": 8, "every_min": 10},
    "days": None,                                  # the days a night STARTS. None = every night: each is analysed and kept on this machine until the send day
    "send": {"day": "mon", "at": "07:00", "jitter_min": 30},   # the program analyses every night but SENDS once a week: all the kept nights go out together
                                                   # that day at that time + 0-30 random minutes (52 branches must not arrive together). "daily" = every morning
    "report_codes": ["stuck_color_dark", "ir_dark", "ir_weak"],   # the minimum: every check in CHECK_CODES is reported too, unless it is named in "not_reported"
    "not_reported": [],                            # e.g. ["late_night_mode", "lens_blur"] to silence a check
    "channels": {},                                # {"192.0.2.10": "1-16"} to say it yourself
    "ignore": {},                                  # {"192.0.2.10": [14, 15, 16]} channels never reported
    "subtype": 0,
    "day_reference": {"at": "13:00", "hours": 4, "keep_days": 7},   # once a day in daylight: each channel's colour, as a reference for "grey at night". Numbers only, no picture is kept
    "auth": "auto",                                # "device_key" (Activation Code + Device Key), "token" (one API token), or "auto"
    "api": {"url": "", "timeout": 30},             # https://app.advice.th/ai-camera/api/ir-check ; the Device Key is in device.env
}


# --- configuration ---------------------------------------------------------------------------------
def require_private(path: Path) -> None:
    if path.stat().st_mode & 0o077:
        raise SystemExit(f"{path.name} can be read by other users; run: chmod 600 {path}")


def load_env_file(path: Path) -> None:
    """device.env next to config.json (optional, owner-only): AI_CAMERA_ACTIVATION_CODE and
    AI_CAMERA_DEVICE_KEY as KEY=VALUE lines, so a run nobody starts by hand has them. Nothing else
    is read; a variable already set in the environment wins."""
    if not path.is_file():
        return
    require_private(path)
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        if key.strip() in ENV_KEYS:
            os.environ.setdefault(key.strip(), value.strip().strip("'\""))


def load_config(path: str) -> dict:
    p = Path(path).expanduser()
    require_private(p)
    user = json.loads(p.read_text(encoding="utf-8"))
    cfg = json.loads(json.dumps(DEFAULTS))
    for k, v in user.items():
        if isinstance(v, dict) and isinstance(cfg.get(k), dict):
            cfg[k].update(v)
        else:
            cfg[k] = v
    cfg["_dir"] = p.parent
    load_env_file(p.parent / "device.env")
    return cfg


def check_api_cfg(cfg: dict) -> str:
    url = cfg["api"]["url"]
    sp = urlsplit(url)
    if not sp.hostname or sp.scheme not in ("https", "http"):
        raise SystemExit("api.url: the address of the admin server's API is needed (https://...)")
    if sp.scheme == "http" and sp.hostname not in LOCAL_HOSTS:
        raise SystemExit("api.url must be https (plain http only to this machine, for a trial)")
    return url


@dataclass
class Nvr:
    name: str
    host: str
    port: int
    user: str = field(repr=False)
    password: str = field(repr=False)
    location: str = ""


def parse_cameras(text: str) -> list[Nvr]:
    """One NVR per distinct host: `rtsp://user:password@host:554/...  | optional name | optional location`. The
    password may hold "@" (rtsp://USER:PASSWORD@192.0.2.10:554/...): the host follows the
    LAST "@"; the channel in the line is not used, every channel of the NVR is looked at."""
    out: dict[tuple, Nvr] = {}
    for n, raw in enumerate(text.splitlines(), 1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        url, _, rest = line.partition(" | ")
        name, _, location = rest.partition(" | ")
        try:
            sp = urlsplit(url.strip())
            host, port = sp.hostname, sp.port or 554
        except ValueError:
            raise SystemExit(f"cameras.txt line {n}: not a valid address")
        if sp.scheme.lower() != "rtsp" or not host or not HOST_RE.match(host) or not sp.username:
            raise SystemExit(f"cameras.txt line {n}: expected rtsp://user:password@host:port/...")
        key = (host, port, unquote(sp.username))
        out.setdefault(key, Nvr(name.strip() or host, host, port, unquote(sp.username), unquote(sp.password or ""),
                                location.strip()))
    if not out:
        raise SystemExit("cameras.txt has no NVR")
    return list(out.values())


def parse_cameras_json(text: str) -> list[Nvr]:
    """cameras.json: a list of NVRs (or {"nvrs": [...]}), each {"name", "location", "host", "user", "password",
    "port"}; only host and user are required. The password is written as it is (an "@" needs no escaping)."""
    try:
        data = json.loads(text)
    except ValueError as e:
        raise SystemExit(f"cameras.json is not valid JSON: {e}")
    items = data.get("nvrs") if isinstance(data, dict) else data
    if not isinstance(items, list):
        raise SystemExit('cameras.json: a list of NVRs is needed ([{"host": ..., "user": ..., "password": ...}, ...])')
    out: dict[tuple, Nvr] = {}
    for n, it in enumerate(items, 1):
        if not isinstance(it, dict):
            raise SystemExit(f"cameras.json NVR {n}: an object is needed")
        def text_of(key: str, default: str = "") -> str:
            v = it.get(key, default)
            if v is None:
                return default
            if not isinstance(v, str):
                raise SystemExit(f"cameras.json NVR {n}: {key} must be text")
            return v.strip()
        host, user = text_of("host") or text_of("ip"), text_of("user")
        port = it.get("port", 554)
        if not HOST_RE.match(host) or not user:
            raise SystemExit(f"cameras.json NVR {n}: host (an address) and user are needed")
        if type(port) is not int or not 1 <= port <= 65535:
            raise SystemExit(f"cameras.json NVR {n}: port must be a number 1-65535")
        out.setdefault((host, port, user), Nvr(text_of("name") or host, host, port, user, text_of("password"),
                                              text_of("location")))
    if not out:
        raise SystemExit("cameras.json has no NVR")
    return list(out.values())


def load_nvrs(cfg: dict) -> list[Nvr]:
    p = Path(cfg["cameras_file"]).expanduser()
    p = p if p.is_absolute() else cfg["_dir"] / p
    if not p.exists() and p.suffix == ".json" and p.with_suffix(".txt").exists():
        p = p.with_suffix(".txt")        # a machine set up before cameras.json existed keeps working
    require_private(p)
    text = p.read_text(encoding="utf-8")
    return parse_cameras_json(text) if p.suffix == ".json" else parse_cameras(text)


def slug(text: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]+", "_", text)[:60] or "nvr"


# --- one NVR ---------------------------------------------------------------------------------------
def _cgi(nvr: Nvr, path: str) -> str | None:
    mgr = urllib.request.HTTPPasswordMgrWithDefaultRealm()
    mgr.add_password(None, f"http://{nvr.host}/", nvr.user, nvr.password)
    opener = urllib.request.build_opener(urllib.request.HTTPDigestAuthHandler(mgr))
    try:
        return opener.open(f"http://{nvr.host}/cgi-bin/{path}", timeout=6).read().decode(errors="replace")
    except Exception:
        return None


MAX_SCAN = 32          # how far a scan looks when the NVR will not say how many channels it has
SCAN_GIVE_UP = 8       # ... and it stops after this many channels in a row that gave no picture


def port_open(nvr: Nvr, timeout: float = 3.0) -> bool:
    """A quick look whether anything answers on the stream port, so a machine that is not there costs seconds, not minutes."""
    try:
        with socket.create_connection((nvr.host, nvr.port), timeout=timeout):
            return True
    except OSError:
        return False


def scan_channels(nvr: Nvr, subtype: int, grab=None) -> list[int]:
    """The channels that really give a picture: try 1.. until SCAN_GIVE_UP in a row give none (or MAX_SCAN)."""
    grab = grab or core.grab
    found, misses = [], 0
    for ch in range(1, MAX_SCAN + 1):
        try:
            frame = grab(nvr.host, nvr.user, nvr.password, ch, subtype)
        except Exception:
            frame = None
        if frame is not None:
            found.append(ch)
            misses = 0
        else:
            misses += 1
            if misses >= SCAN_GIVE_UP:
                break
    return found


def discover_channels(nvr: Nvr, cfg: dict) -> tuple[list[int], str]:
    """(channels, how). Said in the config, else asked of the NVR (two Dahua questions), else FOUND by looking:
    no fixed number. An NVR that cannot be reached, or gives no picture on any channel, has no channels ([], "none")."""
    said = cfg["channels"].get(nvr.host)
    if said:
        return core.parse_channels(said), "config"
    if not port_open(nvr):
        return [], "none"
    count = core.nvr_channel_count(nvr.host, nvr.user, nvr.password)
    if not count:
        text = _cgi(nvr, "configManager.cgi?action=getConfig&name=ChannelTitle") or ""
        found = {int(i) for i in re.findall(r"ChannelTitle\[(\d+)\]", text)}
        count = max(found) + 1 if found else None
    if count:
        return list(range(1, count + 1)), "nvr"
    found = scan_channels(nvr, cfg["subtype"])
    return found, ("scan" if found else "none")


# --- the daylight reference ---------------------------------------------------------------------------
# At night alone a channel's colour has nothing to be compared with (a lit window's green cast looked like
# "colour mode": PM ch07, 5 Dec 2026). So once a day, in daylight, one round is measured per NVR. Only the
# numbers are kept (reference/<nvr>.json): no picture of the shop or of people is stored (PDPA).
def reference_file(cfg: dict, host: str) -> Path:
    return Path(cfg["work_dir"]).expanduser() / "reference" / f"{slug(host)}.json"


def day_reference_rows(cfg: dict, host: str) -> list[dict]:
    """The kept daylight numbers of this NVR as sample rows marked "day"; none when absent, old or unreadable."""
    path = reference_file(cfg, host)
    try:
        if time.time() - path.stat().st_mtime > cfg["day_reference"]["keep_days"] * 86400:
            return []
        rows = json.loads(path.read_text(encoding="utf-8"))
        return [{"round": 0, "t": r["t"], "ch": int(r["ch"]), "m": r["m"], "day": True}
                for r in rows if isinstance(r, dict) and isinstance(r.get("m"), dict)]
    except (OSError, ValueError, KeyError, TypeError):
        return []


def reference_due(cfg: dict, nvrs: list[Nvr], now: dt.datetime) -> list[Nvr]:
    """The NVRs without today's reference, while it is the reference hours of the day."""
    d = cfg["day_reference"]
    if not d.get("hours"):
        return []
    hh, mm = (int(x) for x in str(d["at"]).split(":"))
    begin = now.replace(hour=hh, minute=mm, second=0, microsecond=0)
    if not begin <= now < begin + dt.timedelta(hours=float(d["hours"])):
        return []
    out = []
    for n in nvrs:
        try:
            taken_today = dt.datetime.fromtimestamp(reference_file(cfg, n.host).stat().st_mtime).date() == now.date()
        except OSError:
            taken_today = False
        if not taken_today:
            out.append(n)
    return out


def take_reference(cfg: dict, nvr: Nvr, log=print) -> None:
    channels, how = discover_channels(nvr, cfg)
    rows = []
    for ch in channels:
        try:
            frame = core.grab(nvr.host, nvr.user, nvr.password, ch, cfg["subtype"])
        except Exception:
            frame = None
        if frame is not None and frame.size:
            rows.append({"t": dt.datetime.now().isoformat(timespec="seconds"), "ch": ch, "m": core.measure(frame)})
    if not rows:
        log(f"{nvr.name}: no daylight reference (no picture)")
        return
    path = core.private_dir(reference_file(cfg, nvr.host).parent) / reference_file(cfg, nvr.host).name
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(rows), encoding="utf-8")
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)
    log(f"{nvr.name}: daylight reference of {len(rows)}/{len(channels)} channels")


def maybe_take_references(cfg: dict, now: dt.datetime, log=print) -> None:
    try:
        nvrs = reference_due(cfg, load_nvrs(cfg), now)
        if not nvrs:
            return
        with ThreadPoolExecutor(max_workers=min(4, len(nvrs))) as pool:
            list(pool.map(lambda n: take_reference(cfg, n, log), nvrs))
    except Exception as exc:       # the reference is a help: never stop the program for it
        log(f"daylight reference failed ({type(exc).__name__})")


def capture_round(nvr: Nvr, folder: Path, rd: int, channels: list[int], subtype: int) -> int:
    ok = 0
    for ch in channels:
        try:
            frame = core.grab(nvr.host, nvr.user, nvr.password, ch, subtype)
        except Exception:
            frame = None
        ok += core.store(folder, rd, dt.datetime.now(), ch, frame)["m"] is not None
    return ok


def night_picture(folder: Path, a: dict, ch: int) -> bytes | None:
    """ONE picture of the channel, the same way for every channel: the typical night frame (the middle one of its most
    common kind), 640 px wide, JPEG. No second picture to compare with, no caption: the mail says which channel and why."""
    info = a["by_ch"][ch]
    best = max(core.CLASSES[:5], key=lambda c: info["count"][c])
    mine = core.middle_of([r for r in info["night"] if r["cls"] == best] or info["night"])
    img = core.read_frame(folder, mine) if mine else None
    if img is None:
        return None
    for width, quality in ((640, 75), (480, 65), (360, 55)):   # the contract caps one picture at 2 MB
        jpg = base64.b64decode(core.jpeg_b64(img, width, quality))
        if jpg and len(jpg) <= MAX_IMAGE:
            return jpg
    return None


def report_set(cfg: dict) -> set:
    """The codes that go in the report: report_codes (the minimum), every later check, less what the shop silenced."""
    return (set(cfg["report_codes"]) | set(CHECK_CODES)) - set(cfg.get("not_reported") or [])


def history_file(cfg: dict, host: str) -> Path:
    return Path(cfg["work_dir"]).expanduser() / "history" / f"{slug(host)}.json"


def read_history(cfg: dict, host: str) -> dict:
    """{channel: {night date: median sharpness}} of the nights before: numbers only, no picture (owner-only file)."""
    try:
        data = json.loads(history_file(cfg, host).read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def write_history(cfg: dict, host: str, hist: dict) -> None:
    f = history_file(cfg, host)
    core.private_dir(f.parent)
    for ch in hist:
        for old in sorted(hist[ch])[:-HISTORY_NIGHTS]:
            del hist[ch][old]
    f.write_text(json.dumps(hist), encoding="utf-8")
    os.chmod(f, 0o600)


def analyse_nvr(nvr: Nvr, folder: Path, cfg: dict, how: str = "", tried: list[int] | None = None, update_history: bool = False) -> dict:
    """One NVR's night: counts, and one row for every channel. A picture is kept only for the rows
    to report (a code in `report_codes`, channel not ignored). When no picture came at all
    the NVR has no channels (the report says "none found": 0 checked) -- except channels the config named, which stay "nosignal"."""
    rows = core.load_samples(folder)
    if rows:
        rows += day_reference_rows(cfg, nvr.host)
    ignore = set(cfg["ignore"].get(nvr.host, []))
    res = {"name": nvr.name, "location": nvr.location, "host": nvr.host, "channels": 0, "night_rounds": 0, "first_night": None,
           "rows": [], "error": None, "how": how, "ok": 0, "ignored": 0}
    if not rows:
        res["error"] = "no_pictures"
        for ch in (tried if how == "config" else []):
            res["rows"].append({"ch": ch, "code": "nosignal", "n": 0, "first_ir": None, "median": {},
                                "ignored": ch in ignore, "reported": False, "image": None})
        res["channels"] = len(res["rows"])
        res["ignored"] = sum(w["ignored"] for w in res["rows"])
        return res
    a = core.analyse(rows)
    res.update(channels=len(a["channels"]), night_rounds=len(a["night"]), first_night=a["first_night"])
    hist = read_history(cfg, nvr.host)
    when = min(r["time"] for r in a["rows"]).date().isoformat() if a["rows"] else ""
    for ch in a["channels"]:
        info = a["by_ch"][ch]
        if info["code"] not in ("black", "dead", "nosignal", "few") and core.is_frozen(folder, info["night"]):
            info["code"] = "frozen"
        sharp = [r["m"]["sharp"] for r in info["night"] if r.get("m") and "sharp" in r["m"] and r["cls"].startswith("ir")]
        if sharp and when:
            today = float(np.median(sharp))
            before = [v for d, v in hist.get(str(ch), {}).items() if d != when]
            if info["code"] == "ok" and len(before) >= 3 and today < core.BLUR_RATIO * float(np.median(before)):
                info["code"] = "lens_blur"
            if update_history:
                hist.setdefault(str(ch), {})[when] = round(today, 1)
        row = {"ch": ch, "code": info["code"], "n": info["n"], "first_ir": info["first_ir"], "median": info["median"],
               "ignored": ch in ignore, "reported": False, "image": None}
        if row["ignored"]:
            res["ignored"] += 1
        else:
            res["ok"] += info["code"] == "ok"
            if info["code"] in report_set(cfg):
                row["reported"] = True
                row["image"] = night_picture(folder, a, ch)
        res["rows"].append(row)
    if update_history and hist:
        write_history(cfg, nvr.host, hist)
    # "lights left on": a lit camera on its own is usually an outdoor one under a floodlight (seen on real nights: car parks,
    # a wall lamp), so it is reported only when MOST of the recorder's judged cameras are lit, or when the shop asks for every
    # one ("report_lit_cameras": true). A recorder with all its cameras lit shows a few pictures as examples.
    judged = [w for w in res["rows"] if not w["ignored"] and w["code"] not in ("black", "dead", "nosignal", "few")]
    lit = [w for w in judged if w["code"] == "stuck_color_lit"]
    if lit and "stuck_color_lit" not in set(cfg.get("not_reported") or []) and \
            (cfg.get("report_lit_cameras") or (len(judged) >= 2 and len(lit) / len(judged) >= LIGHTS_SHARE)):
        for w in lit[:LIGHTS_EXAMPLES]:
            w["reported"], w["image"] = True, night_picture(folder, a, w["ch"])
    return res


# --- the report to the admin server ------------------------------------------------------------------
def nvr_address(host: str) -> str | None:
    """The contract wants a real IPv4/IPv6 address; a host name is resolved here, once."""
    try:
        return str(ipaddress.ip_address(host))
    except ValueError:
        pass
    try:
        return str(ipaddress.ip_address(socket.gethostbyname(host)))
    except (OSError, ValueError):
        return None


def clean_label(text: str) -> str:
    """A name or place for the e-mail: printable characters only, at most 60 (the server enforces the same)."""
    return "".join(c for c in text if c.isprintable())[:60].strip()


def build_payload(cfg: dict, results: list[dict], when: dt.datetime, started: dt.datetime | None = None,
                  log=print) -> dict:
    """The body of POST /ai-camera/api/ir-check, exactly as client-contract.md describes it: the night,
    and for every NVR its IP, channels checked, the night-mode time, and ONLY the channels with a
    problem. `abnormal` carries one picture (the channel on the left, a normal camera on the right);
    `unreadable` carries none. Only the NVR name and place the shop typed in cameras.json leave this
    machine (no password or stream address): the server learns the branch from the key. `night_of` is the date the night STARTED (Sunday night
    ends on Monday morning and still counts as Sunday)."""
    nvrs, seen = [], set()
    for r in results:
        ip = nvr_address(r["host"])
        if ip is None:
            log(f"{r['name']}: not an IP address and could not be resolved; left out of the report")
            continue
        if ip in seen:
            continue                      # the contract refuses a repeated nvr_ip
        seen.add(ip)
        channels = []
        for w in r["rows"]:
            if w["ignored"] or not 1 <= w["ch"] <= 256:
                continue
            if w["code"] in UNREADABLE_CODES or (w["reported"] and not w["image"]):
                channels.append({"channel": w["ch"], "status": "unreadable"})   # no picture, so it cannot be "abnormal"
            elif w["reported"]:
                reason = REASON.get(w["code"], w["code"])
                if w["code"] == "ir_weak" and (w["median"].get("colour") or 0) >= core.COLOUR_LEFT:
                    reason = "ir_weak_colour"          # weak infrared AND colour left all night: the filter did not go out
                channels.append({"channel": w["ch"], "status": "abnormal", "reason": reason,
                                 "image_jpeg_b64": base64.b64encode(w["image"]).decode()})
        checked = sum(1 for w in r["rows"] if not w["ignored"] and 1 <= w["ch"] <= 256)
        at = r["first_night"]
        entry = {"nvr_ip": ip, "checked": min(checked, 256), "night_mode_at": f"{at:%H:%M}" if at else None,
                 "channels": channels[:128]}
        # the name and place the shop wrote in cameras.json (the name stays out when it is just the address)
        if r["name"] and r["name"] != r["host"]:
            entry["nvr_name"] = clean_label(r["name"])
        if r.get("location"):
            entry["nvr_location"] = clean_label(r["location"])
        nvrs.append(entry)
    if len(nvrs) > MAX_NVRS:
        log(f"{len(nvrs)} NVRs: the API takes {MAX_NVRS}; the rest are left out")
        nvrs = nvrs[:MAX_NVRS]
    return {"night_of": f"{(started or when):%Y-%m-%d}", "nvrs": nvrs}


def auth_headers(cfg: dict) -> tuple[str, dict]:
    """(mode, headers) for the API, or ("", {}) when the credentials for the chosen mode are missing.

    device_key: X-Activation-Code + Authorization: Bearer <Device Key>  (what the server takes today)
    token:      Authorization: Bearer <API token> alone, no Activation Code (the server tells the branch from the token)
    auto:       the one that is set; both set = device_key, so a token left in device.env changes nothing by surprise.
    Nothing here is ever printed, logged or written to a report."""
    code, key, token = (os.environ.get(k, "") for k in ENV_KEYS)
    mode = str(cfg.get("auth", "auto")).strip().lower()
    if mode == "auto":
        mode = "device_key" if (code and key) or not token else "token"
    if mode == "token" and token:
        return "token", {"Authorization": "Bearer " + token}
    if mode == "device_key" and code and key:
        return "device_key", {"X-Activation-Code": code, "Authorization": "Bearer " + key}
    return "", {}


def post_report(cfg: dict, payload: dict, log=print) -> str:
    """"sent", "rejected" (do not send this body again: 400, 401, 413) or "later" (network, 429, 5xx)."""
    url = check_api_cfg(cfg)
    mode, creds = auth_headers(cfg)
    if not mode:
        log("the API needs AI_CAMERA_ACTIVATION_CODE + AI_CAMERA_DEVICE_KEY, or AI_CAMERA_API_TOKEN (device.env or the environment; see \"auth\" in config.json)")
        return "rejected"
    body = json.dumps(payload).encode()
    ctx = ssl.create_default_context()
    for wait in (0, 5, 30, 120):
        time.sleep(wait)
        req = urllib.request.Request(url, data=body, method="POST", headers={
            "Content-Type": "application/json", "User-Agent": UA, **creds})
        try:
            with urllib.request.urlopen(req, timeout=cfg["api"]["timeout"], context=ctx) as resp:
                try:
                    answer = json.loads(resp.read(2000).decode())
                except Exception:
                    answer = None
                if not (isinstance(answer, dict) and answer.get("ok") is True):
                    # a 200 that is not the server's {"ok": true, ...} (a firewall or proxy page) stored nothing
                    log(f"the API answered {resp.status} but not with ok: the report was not stored; trying again")
                    continue
                log(f"report sent ({resp.status}, ok: {answer.get('nvrs')} NVR, {answer.get('channels')} channel(s) stored)")
                return "sent"
        except urllib.error.HTTPError as e:   # the status and the server's error word only: never headers
            word = ""
            try:
                body_in = json.loads(e.read(2000).decode())
                word = re.sub(r"[^A-Za-z0-9_. ]", "", f"{body_in.get('error', '')} {body_in.get('field', '')}")[:80]
            except Exception:
                pass
            if e.code == 401:
                log(f"the {'API token' if mode == 'token' else 'Device Key'} was not accepted (401): this branch must be activated again")
                return "rejected"
            if e.code in (400, 413):
                log(f"the API refused the report ({e.code} {word}); it will not be sent again as it is")
                return "rejected"
            log(f"the API answered {e.code}; trying again")
        except (urllib.error.URLError, OSError, TimeoutError) as e:
            log(f"the API could not be reached ({type(e).__name__}); trying again")
    return "later"


def probe_api(cfg: dict) -> int:
    """A test that stores nothing: the real headers with a body the server refuses. 400 = the Device Key
    was accepted (the body is judged only after the key); 401 = it was not; 0 = no answer."""
    url = check_api_cfg(cfg)
    mode, creds = auth_headers(cfg)
    if not mode:
        return -1
    req = urllib.request.Request(url, data=b'{"night_of": "invalid", "nvrs": []}', method="POST", headers={
        "Content-Type": "application/json", "User-Agent": UA, **creds})
    try:
        with urllib.request.urlopen(req, timeout=cfg["api"]["timeout"], context=ssl.create_default_context()) as resp:
            return resp.status
    except urllib.error.HTTPError as e:
        return e.code
    except (urllib.error.URLError, OSError, TimeoutError):
        return 0


def pending_dir(cfg: dict) -> Path:
    return core.private_dir(Path(cfg["work_dir"]).expanduser() / "pending")


def pending_files(cfg: dict) -> list[Path]:
    return sorted(p for p in pending_dir(cfg).glob("????-??-??.json") if p.is_file())


def enqueue(cfg: dict, payload: dict, log=print) -> Path:
    """A night's report waits here (owner-only; it holds pictures: personal data, PDPA) until the send day.
    The same night again replaces the file. It is deleted when sent, refused for good, or too old for the server."""
    p = pending_dir(cfg) / f"{payload['night_of']}.json"
    p.write_text(json.dumps(payload), encoding="utf-8")
    os.chmod(p, 0o600)
    log(f"night {payload['night_of']} kept for the send day ({len(pending_files(cfg))} waiting)")
    return p


def drop_expired(cfg: dict, today: dt.date, log=print) -> None:
    for p in pending_files(cfg):
        if (today - dt.date.fromisoformat(p.stem)).days > PENDING_DAYS:
            p.unlink(missing_ok=True)
            log(f"night {p.stem} is too old for the server and was deleted unsent")


def flush_pending(cfg: dict, log=print) -> bool:
    """Send every waiting night (oldest first, one call each). True when none is left waiting for a retry."""
    for p in pending_files(cfg):
        try:
            payload = json.loads(p.read_text(encoding="utf-8"))
        except ValueError:
            p.unlink(missing_ok=True)
            continue
        log(f"sending night {p.stem}")
        if post_report(cfg, payload, log) == "later":
            return False
        p.unlink(missing_ok=True)      # sent, or refused for good (400/401/413): sending it again changes nothing
    return True


DAILY = ("daily", "every", "all", "*")


def send_daily(cfg: dict) -> bool:
    return str(cfg["send"]["day"]).strip().lower() in DAILY


def send_day_index(cfg: dict) -> int:
    return DAYS.index(str(cfg["send"]["day"]).strip().lower()[:3])


def latest_send_day(cfg: dict, now: dt.datetime) -> dt.date:
    if send_daily(cfg):
        return now.date()
    return now.date() - dt.timedelta(days=(now.weekday() - send_day_index(cfg)) % 7)    # today included


def start_marker(cfg: dict, now: dt.datetime) -> None:
    """A program started for the first time has not missed any send day: the week it starts in counts as done,
    so its first reports go out on the NEXT send day, not at once."""
    marker = Path(cfg["work_dir"]).expanduser() / "last_sent"
    if not marker.is_file():
        core.private_dir(marker.parent)
        marker.write_text(latest_send_day(cfg, now).isoformat(), encoding="utf-8")
        os.chmod(marker, 0o600)


def retry_file(cfg: dict) -> Path:
    return Path(cfg["work_dir"]).expanduser() / "retry_after"


def retry_waiting(cfg: dict, now: dt.datetime) -> bool:
    """True while the wait after a failed send has not passed (kept in a file: a restart does not forget it)."""
    try:
        state = json.loads(retry_file(cfg).read_text(encoding="utf-8"))
        return now < dt.datetime.fromisoformat(state["next"])
    except (OSError, ValueError, KeyError, TypeError):
        return False


def note_send_failed(cfg: dict, now: dt.datetime, log=print) -> None:
    f = retry_file(cfg)
    try:
        fails = int(json.loads(f.read_text(encoding="utf-8")).get("fails", 0))
    except (OSError, ValueError, AttributeError, TypeError):
        fails = 0
    fails += 1
    nxt = now + dt.timedelta(seconds=RETRY_AFTER[min(fails - 1, len(RETRY_AFTER) - 1)])
    core.private_dir(f.parent)
    f.write_text(json.dumps({"fails": fails, "next": nxt.isoformat(timespec="seconds")}), encoding="utf-8")
    os.chmod(f, 0o600)
    log(f"not sent (failed {fails} time(s) in a row); trying again at {nxt:%d/%m %H:%M}")


def maybe_send(cfg: dict, now: dt.datetime, log=print) -> None:
    """Send the waiting nights when it is time: on the send day from `send.at` plus this machine's own 0..jitter_min
    minutes (stable for the week), once a week. Also at once when the oldest waiting night would be refused tomorrow.
    A machine that was off on the send day sends on its next check."""
    drop_expired(cfg, now.date(), log)
    files = pending_files(cfg)
    if not files:
        return
    last = latest_send_day(cfg, now)
    hh, mm = (int(x) for x in cfg["send"]["at"].split(":"))
    jitter = random.Random(f"{uuid.getnode()}-{last}").randint(0, max(0, int(cfg["send"]["jitter_min"])))
    at = dt.datetime.combine(last, dt.time(hh, mm)) + dt.timedelta(minutes=jitter)
    marker = Path(cfg["work_dir"]).expanduser() / "last_sent"
    urgent = (now.date() - dt.date.fromisoformat(files[0].stem)).days >= PENDING_DAYS
    done = marker.is_file() and marker.read_text().strip() == last.isoformat()
    if not urgent and (done or now < at):
        return
    if retry_waiting(cfg, now):
        return
    if flush_pending(cfg, log):
        core.private_dir(marker.parent)
        marker.write_text(last.isoformat(), encoding="utf-8")
        os.chmod(marker, 0o600)
        retry_file(cfg).unlink(missing_ok=True)
    else:
        note_send_failed(cfg, now, log)


# --- the night -------------------------------------------------------------------------------------
def night_days(cfg: dict) -> list[str]:
    """The days a night may START on: config "days", or by default every day (each night is kept until the send day)."""
    if cfg.get("days"):
        return list(cfg["days"])
    return list(DAYS)


def next_window(now: dt.datetime, start: str, hours: float, days=DAYS, full: bool = False):
    """(begin, end) of the night in progress, or of the next one that starts on one of `days`; with
    full=True also the night's own start (its date is the night's date)."""
    hh, mm = (int(x) for x in start.split(":"))
    allowed = {DAYS.index(d.strip().lower()[:3]) for d in days}
    for back in range(1, -9, -1):
        s = (now - dt.timedelta(days=back)).replace(hour=hh, minute=mm, second=0, microsecond=0)
        e = s + dt.timedelta(hours=hours)
        if s.weekday() in allowed and now < e:
            return (max(s, now), e, s) if full else (max(s, now), e)
    raise AssertionError


def run_night(cfg: dict, nvrs: list[Nvr], end: dt.datetime, every_min: float, log=print) -> tuple[list[dict], Path]:
    """Look all night; returns the analysis of every NVR and the folder of the pictures."""
    work = core.private_dir(Path(cfg["work_dir"]).expanduser())
    day = core.private_dir(work / f"{dt.datetime.now():%Y%m%d_%H%M}")
    folders, chans, how = {}, {}, {}
    for n in nvrs:
        folders[n.host] = core.private_dir(day / slug(n.host))
        chans[n.host], how[n.host] = discover_channels(n, cfg)
        log(f"{n.name}: {len(chans[n.host])} channels ({how[n.host]})")
    rd = 0
    with ThreadPoolExecutor(max_workers=min(4, len(nvrs))) as pool:
        while True:
            began = time.time()
            for n in nvrs:       # an NVR that was not there at the start (or gave nothing) is looked for again every round
                if not chans[n.host]:
                    chans[n.host], how[n.host] = discover_channels(n, cfg)
                    if chans[n.host]:
                        log(f"{n.name}: {len(chans[n.host])} channels found ({how[n.host]})")
            got = list(pool.map(lambda n: capture_round(n, folders[n.host], rd, chans[n.host], cfg["subtype"]), nvrs))
            log(f"round {rd}: " + ", ".join(f"{n.name} {g}/{len(chans[n.host])}" for n, g in zip(nvrs, got)))
            rd += 1
            if dt.datetime.now() + dt.timedelta(minutes=every_min) > end:
                break
            time.sleep(max(1.0, began + every_min * 60 - time.time()))
    return [analyse_nvr(n, folders[n.host], cfg, how[n.host], chans[n.host], update_history=True) for n in nvrs], day


def clean_old(cfg: dict, log=print) -> None:
    work = Path(cfg["work_dir"]).expanduser()
    limit = time.time() - cfg["keep_days"] * 86400
    for d in work.glob("20??????_????"):
        if d.is_dir() and d.stat().st_mtime < limit:
            shutil.rmtree(d, ignore_errors=True)
            log(f"removed old pictures {d.name}")


def finish(cfg: dict, results: list[dict], when: dt.datetime, log=print, started: dt.datetime | None = None,
           send_now: bool = False) -> None:
    """The night is over: keep its report for the send day (or, for a trial, send it at once)."""
    payload = build_payload(cfg, results, when, started=started, log=log)
    if not payload["nvrs"]:
        log("no NVR to report; nothing kept")
        return
    enqueue(cfg, payload, log)
    if send_now:
        flush_pending(cfg, log)


LOG_FILE: Path | None = None
LOG_MAX = 1_000_000


def stamp_log(text: str) -> None:
    """To the screen and, once `open_log` ran, to work_dir/logs/ir_alert.log. Never a URL, password, key or picture."""
    line = f"{dt.datetime.now():%Y-%m-%d %H:%M:%S} {text}"
    print(line, flush=True)
    if LOG_FILE:
        try:
            if LOG_FILE.is_file() and LOG_FILE.stat().st_size > LOG_MAX:
                LOG_FILE.replace(LOG_FILE.with_suffix(".log.1"))
            with LOG_FILE.open("a", encoding="utf-8") as f:
                f.write(line + "\n")
            os.chmod(LOG_FILE, 0o600)
        except OSError:
            pass


def open_log(cfg: dict) -> None:
    global LOG_FILE
    LOG_FILE = core.private_dir(Path(cfg["work_dir"]).expanduser() / "logs") / "ir_alert.log"


def alive_file(cfg: dict) -> Path:
    return Path(cfg["work_dir"]).expanduser() / "alive"


def note_previous_run(cfg: dict) -> None:
    """The last run left `alive` behind = it did not stop cleanly (machine off, power cut, killed). Say so, with when it was last seen."""
    f = alive_file(cfg)
    if f.is_file():
        seen = dt.datetime.fromtimestamp(f.stat().st_mtime)
        stamp_log(f"the previous run did NOT stop cleanly: last seen alive {seen:%Y-%m-%d %H:%M} "
                  "(machine switched off or restarted, power cut, or the process was killed)")


def heartbeat(cfg: dict) -> None:
    f = alive_file(cfg)
    try:
        f.write_text(f"{dt.datetime.now().isoformat(timespec='seconds')}\n", encoding="utf-8")
        os.chmod(f, 0o600)
    except OSError:
        pass


def stop_reason(exc: BaseException) -> str:
    """Why the loop ended, without the message (an error text can carry a stream address) but with where."""
    if isinstance(exc, KeyboardInterrupt):
        return "stopped by the user (Ctrl+C or the window was closed)"
    if isinstance(exc, SystemExit):
        return f"stopped by a signal or exit ({exc.code})"
    tb = traceback.extract_tb(exc.__traceback__)
    where = f"{Path(tb[-1].filename).name}:{tb[-1].lineno}" if tb else "?"
    return f"stopped by an error: {type(exc).__name__} at {where}"


# --- commands --------------------------------------------------------------------------------------
def cmd_check(args) -> int:
    cfg = load_config(args.config)
    nvrs = load_nvrs(cfg)
    url = check_api_cfg(cfg)
    if any(str(d).strip().lower()[:3] not in DAYS for d in night_days(cfg)):
        raise SystemExit("days: a list of mon tue wed thu fri sat sun")
    if not send_daily(cfg) and str(cfg["send"]["day"]).strip().lower()[:3] not in DAYS:
        raise SystemExit("send.day: daily, or one of mon tue wed thu fri sat sun")
    print(f"{len(nvrs)} NVR(s):")
    for n in nvrs:
        print(f"  {n.name}  {n.host}:{n.port}  user {n.user}")
    mode, _ = auth_headers(cfg)
    missing = [] if mode else ["credentials for auth=" + str(cfg.get("auth", "auto"))]
    print(f"API: {urlsplit(url).scheme}://{urlsplit(url).netloc}; "
          + (f"MISSING {', '.join(missing)}" if missing else {"token": "API token present (sent alone)", "device_key": "Activation Code and Device Key present"}[mode]))
    print(f"nights starting on: {', '.join(night_days(cfg))}")
    print(f"looks every night; sends {'every morning' if send_daily(cfg) else 'once a week, on ' + str(cfg['send']['day'])} at {cfg['send']['at']} + 0-{cfg['send']['jitter_min']} min")
    print(f"window {cfg['window']['start']} for {cfg['window']['hours']} h, every {cfg['window']['every_min']} min")
    return 1 if missing else 0


def cmd_test_api(args) -> int:
    """Tests the address and the Device Key without storing anything (a body the server refuses on purpose)."""
    cfg = load_config(args.config)
    status = probe_api(cfg)
    msg = {-1: "no credentials for \"auth\" in config.json (device.env: AI_CAMERA_ACTIVATION_CODE + AI_CAMERA_DEVICE_KEY, or AI_CAMERA_API_TOKEN)",
           0: "the API could not be reached",
           400: "the API is reachable and the credentials were accepted (nothing was stored)",
           401: "the credentials were NOT accepted (401): this branch must be activated again"}.get(status, f"the API answered {status}")
    stamp_log(msg)
    return 0 if status == 400 else 1


def cmd_once(args) -> int:
    os.umask(0o077)
    cfg = load_config(args.config)
    nvrs = load_nvrs(cfg)
    check_api_cfg(cfg)
    w = cfg["window"]
    end = dt.datetime.now() + dt.timedelta(hours=args.hours if args.hours is not None else w["hours"])
    began = dt.datetime.now()
    results, _ = run_night(cfg, nvrs, end, args.every if args.every is not None else w["every_min"], stamp_log)
    finish(cfg, results, dt.datetime.now(), stamp_log, started=began, send_now=True)   # a trial sends at once
    clean_old(cfg, stamp_log)
    return 0


def sleep_until(cfg: dict, moment: dt.datetime) -> None:
    """Wait for `moment`, looking every few minutes whether it is time to send the week's reports."""
    while True:
        now = dt.datetime.now()
        heartbeat(cfg)
        maybe_send(cfg, now, stamp_log)
        if moment.date() == now.date():       # only on the day a night is looked at: 13 NVRs are not asked every day for nothing
            maybe_take_references(cfg, now, stamp_log)
        if now >= moment:
            return
        time.sleep(min(300.0, (moment - now).total_seconds()))


def cmd_run(args) -> int:
    """Runs for good: looks at the night before the send day (Sunday night), keeps its report, and sends it
    on the send day (Monday) at about 07:00. Why it stopped, or that it did not stop cleanly, goes to the log."""
    os.umask(0o077)
    cfg = load_config(args.config)
    check_api_cfg(cfg)
    core.private_dir(Path(cfg["work_dir"]).expanduser())
    open_log(cfg)
    note_previous_run(cfg)
    signal.signal(signal.SIGTERM, lambda *_: sys.exit("SIGTERM"))
    w = cfg["window"]
    stamp_log(f"started; looks at nights starting on {', '.join(night_days(cfg))}, sends {cfg['send']['day']} {cfg['send']['at']}")
    heartbeat(cfg)
    start_marker(cfg, dt.datetime.now())
    done_until = dt.datetime.min      # the end of the night just looked at: never look at the same night twice
    try:
        while True:
            nvrs = load_nvrs(cfg)    # read again each night: the list can be edited while it runs
            start, end, nominal = next_window(max(dt.datetime.now(), done_until), w["start"], w["hours"], night_days(cfg), full=True)
            stamp_log(f"next window {start:%d/%m %H:%M} - {end:%H:%M}")
            sleep_until(cfg, start)
            results, _ = run_night(cfg, nvrs, end, w["every_min"], stamp_log)
            finish(cfg, results, dt.datetime.now(), stamp_log, started=nominal)
            done_until = end              # else the few minutes left of this night would run again and REPLACE the whole night's report
            clean_old(cfg, stamp_log)
            maybe_send(cfg, dt.datetime.now(), stamp_log)
    except BaseException as exc:
        stamp_log(stop_reason(exc))
        alive_file(cfg).unlink(missing_ok=True)       # a clean stop: the next start will not complain
        if isinstance(exc, (KeyboardInterrupt, SystemExit)):
            return 0
        return 1
    return 0


def cmd_resend(args) -> int:
    """The WHOLE night again, from the pictures kept in work_dir (all NVRs of one night folder), judged with
    today's rules. One call carries every NVR: the server replaces the earlier send of the same night whole
    (client-contract.md), so a report with fewer NVRs would erase the others."""
    os.umask(0o077)
    cfg = load_config(args.config)
    nvrs = load_nvrs(cfg)
    folder = Path(args.dir).expanduser()
    results, taken, missing = [], [], []
    for n in nvrs:
        sub = folder / slug(n.host)
        if not (sub / "samples.jsonl").exists():
            missing.append(n.name)
            continue
        taken += [dt.datetime.fromisoformat(r["t"]) for r in core.load_samples(sub)]
        results.append(analyse_nvr(n, sub, cfg, "nvr"))
    if not results:
        stamp_log("resend: no NVR of the list has pictures in that folder")
        return 1
    if missing:
        print(f"no pictures for: {', '.join(missing)} (they will be missing from the night; the server REPLACES the night)")
        if args.post and not args.allow_missing:
            print("nothing sent: add --allow-missing to send anyway")
            return 1
    for r in results:
        rows = [w for w in r["rows"] if not w["ignored"]]
        blank = [w["ch"] for w in rows if w["code"] in ("black", "nosignal")]
        print(f"{r['name']}: {len(rows)} channels, no picture all night {blank or '-'}, "
              f"not judged {sum(w['code'] in ('few', 'mixed') for w in rows)}, "
              f"night mode {'at ' + format(r['first_night'], '%H:%M') if r['first_night'] else 'NEVER (nothing is judged)'}")
    payload = build_payload(cfg, results, dt.datetime.now(), started=min(taken) if taken else None, log=stamp_log)
    for n in payload["nvrs"]:
        print(f"{n.get('nvr_name') or n['nvr_ip']}: checked {n['checked']}, problems "
              f"{[(c['channel'], c['status'], c.get('reason')) for c in n['channels']]}")
    print(f"night_of {payload['night_of']}, {len(payload['nvrs'])} NVR(s)")
    if args.post:
        return 0 if post_report(cfg, payload, stamp_log) == "sent" else 1
    print("nothing sent (add --post)")
    return 0


def cmd_replay(args) -> int:
    """The judgement and the report from pictures already taken (an ir_night_check folder)."""
    cfg = json.loads(json.dumps(DEFAULTS))
    if args.config:
        cfg = load_config(args.config)
    folder = Path(args.dir).expanduser()
    res = analyse_nvr(Nvr(args.name, args.host, 554, "-", "-"), folder, cfg)
    taken = [dt.datetime.fromisoformat(r["t"]) for r in core.load_samples(folder)]
    payload = build_payload(cfg, [res], dt.datetime.now(), started=min(taken) if taken else None)
    if args.out:
        p = Path(args.out).expanduser()
        p.write_text(json.dumps(payload), encoding="utf-8")
        os.chmod(p, 0o600)
        print(f"payload: {p} ({len(json.dumps(payload)) // 1024} KB)")
    for n in payload["nvrs"]:
        print(f"{n['nvr_ip']}: night_of {payload['night_of']}, checked {n['checked']}, night mode {n['night_mode_at']}, "
              f"problems {[(c['channel'], c['status'], c.get('reason')) for c in n['channels']]}")
    if args.post:
        return 0 if post_report(cfg, payload, stamp_log) == "sent" else 1
    return 0


def cmd_demo(args) -> int:
    os.umask(0o077)
    out = core.private_dir(Path(args.out).expanduser())
    cfg = json.loads(json.dumps(DEFAULTS))
    rng = np.random.default_rng(7)
    plan = {  # NVR: {channel: class at night}; the rest are healthy
        "สาขาตัวอย่าง A": {"host": "10.0.0.11", "bad": {3: "ir_dark", 6: "color_dark"}},
        "สาขาตัวอย่าง B": {"host": "10.0.0.12", "bad": {}},
        "สาขาตัวอย่าง C": {"host": "10.0.0.13", "bad": {2: "color_dark"}},
    }
    results = []
    start = dt.datetime.now().replace(hour=20, minute=0, second=0, microsecond=0) - dt.timedelta(days=1)
    for name, p in plan.items():
        folder = core.private_dir(out / "work" / slug(p["host"]))
        (folder / "samples.jsonl").unlink(missing_ok=True)
        scenes = {ch: core._scene(hash((p["host"], ch)) % 1000) for ch in range(1, 9)}
        for rd in range(41):
            when = start + dt.timedelta(minutes=15 * rd)
            for ch in range(1, 9):
                cls = "color_lit" if 6 <= when.hour < 21 else p["bad"].get(ch, "ir_lit")
                core.store(folder, rd, when + dt.timedelta(seconds=ch * 3), ch, core._render(scenes[ch], cls, rng))
        results.append(analyse_nvr(Nvr(name, p["host"], 554, "demo", "demo"), folder, cfg))
    payload = build_payload(cfg, results, dt.datetime.now(), started=start)
    f = out / "payload_demo.json"
    f.write_text(json.dumps(payload), encoding="utf-8")
    os.chmod(f, 0o600)
    shutil.rmtree(out / "work", ignore_errors=True)
    print(f"payload: {f} ({f.stat().st_size // 1024} KB); nothing was sent")
    return 0


def cmd_fake(args) -> int:
    """A made-up night in which EVERY channel has a problem (pictures are drawn, not from a camera), to see the
    whole chain end to end: server storage and the e-mail. Without --post it only writes the file."""
    os.umask(0o077)
    out = core.private_dir(Path(args.out).expanduser())
    cfg = load_config(args.config) if args.config else json.loads(json.dumps(DEFAULTS))
    rng = np.random.default_rng(11)
    folder = core.private_dir(out / "work")
    (folder / "samples.jsonl").unlink(missing_ok=True)
    count = max(1, min(args.channels, 256))
    start = dt.datetime.now().replace(hour=20, minute=0, second=0, microsecond=0) - dt.timedelta(days=1)
    kinds = ["ir_dark", "color_dark", "ir_weak", "nosignal"]          # cycled over the channels
    scenes = {ch: core._scene(hash((args.host, ch)) % 1000) for ch in range(1, count + 1)}
    for rd in range(41):
        when = start + dt.timedelta(minutes=15 * rd)
        for ch in range(1, count + 1):
            cls = "color_lit" if 6 <= when.hour < 21 else ("ir_lit" if ch == count + 1 else
                  {"ir_dark": "ir_dark", "color_dark": "color_dark", "ir_weak": "ir_dark", "nosignal": "ir_dark"}[kinds[(ch - 1) % 4]])
            core.store(folder, rd, when + dt.timedelta(seconds=ch * 3), ch, core._render(scenes[ch], cls, rng))
    # a healthy neighbour must exist for the right-hand picture: the last channel stays healthy only when asked
    res = analyse_nvr(Nvr("fake", args.host, 554, "-", "-"), folder, cfg)
    spare = next((w["image"] for w in res["rows"] if w["image"]), None)
    for w in res["rows"]:
        kind = kinds[(w["ch"] - 1) % 4]
        if kind == "nosignal":
            w.update(code="nosignal", reported=False, image=None)
        else:
            w.update(code="stuck_color_dark" if kind == "color_dark" else kind, reported=True, image=w["image"] or spare)
    payload = build_payload(cfg, [res], dt.datetime.now(), started=start)
    f = out / "payload_fake.json"
    f.write_text(json.dumps(payload), encoding="utf-8")
    os.chmod(f, 0o600)
    shutil.rmtree(folder, ignore_errors=True)
    n = payload["nvrs"][0]
    kinds_sent = {}
    for c in n["channels"]:
        k = c.get("reason", c["status"])
        kinds_sent[k] = kinds_sent.get(k, 0) + 1
    print(f"payload: {f} ({f.stat().st_size // 1024} KB), night_of {payload['night_of']}, NVR {n['nvr_ip']}, "
          f"checked {n['checked']}, problems {kinds_sent}")
    if args.post:
        return 0 if post_report(cfg, payload, stamp_log) == "sent" else 1
    print("nothing was sent (add --post)")
    return 0


def cmd_fake_live(args) -> int:
    """Like `fake`, but the pictures are REAL: one frame of every channel of the NVRs in cameras.json, the channel on
    the left and the next working channel on the right. The verdicts are still made up (cycled over the channels
    that answered); a channel that gives no picture is reported "unreadable" for real. The pictures may show
    people: personal data."""
    os.umask(0o077)
    cfg = load_config(args.config)
    out = core.private_dir(Path(args.out).expanduser())
    kinds = ["ir_dark", "stuck_color_dark", "ir_weak"]
    results = []
    for nvr in load_nvrs(cfg):
        chans, how = discover_channels(nvr, cfg)
        def one(ch):
            try:
                return ch, core.grab(nvr.host, nvr.user, nvr.password, ch, cfg["subtype"])
            except Exception:
                return ch, None
        with ThreadPoolExecutor(max_workers=4) as pool:
            frames = dict(pool.map(one, chans))
        have = [c for c in chans if frames[c] is not None and frames[c].size]
        stamp_log(f"{nvr.name}: {len(have)}/{len(chans)} channels gave a picture")
        rows = []
        for ch in chans:
            if ch not in have:
                rows.append({"ch": ch, "code": "nosignal", "n": 0, "first_ir": None, "median": {}, "ignored": False, "reported": False, "image": None})
                continue
            code = kinds[have.index(ch) % 3]
            jpg = base64.b64decode(core.jpeg_b64(frames[ch], 640, 75))    # one picture of the channel, the same for all
            rows.append({"ch": ch, "code": code, "n": 9, "first_ir": None, "median": {}, "ignored": False, "reported": True, "image": jpg})
        results.append({"name": nvr.name, "location": nvr.location, "host": nvr.host, "channels": len(rows), "night_rounds": 0, "first_night": None,
                        "rows": rows, "error": None, "ok": 0, "ignored": 0})
    started = dt.datetime.now() - dt.timedelta(days=1)
    payload = build_payload(cfg, results, dt.datetime.now(), started=started)
    f = out / "payload_fake_live.json"
    f.write_text(json.dumps(payload), encoding="utf-8")
    os.chmod(f, 0o600)
    n = payload["nvrs"][0]
    print(f"payload {f.stat().st_size // 1024} KB, night_of {payload['night_of']}, checked {n['checked']}, "
          f"problems {[(c['channel'], c.get('reason', c['status'])) for c in n['channels']]}")
    if args.post:
        return 0 if post_report(cfg, payload, stamp_log) == "sent" else 1
    print("nothing was sent (add --post)")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name, fn in (("check", cmd_check), ("test-api", cmd_test_api), ("once", cmd_once), ("run", cmd_run)):
        p = sub.add_parser(name)
        p.add_argument("--config", default="config.json")
        if name == "once":
            p.add_argument("--hours", type=float)
            p.add_argument("--every", type=float, help="minutes between rounds")
        p.set_defaults(fn=fn)
    p = sub.add_parser("replay")
    p.add_argument("--dir", required=True)
    p.add_argument("--name", default="NVR")
    p.add_argument("--host", default="nvr")
    p.add_argument("--config")
    p.add_argument("--out")
    p.add_argument("--post", action="store_true")
    p.set_defaults(fn=cmd_replay)
    p = sub.add_parser("resend")
    p.add_argument("--dir", required=True, help="the night folder in work_dir, e.g. ~/ir_alert_work/20261205_2200")
    p.add_argument("--config", default="config.json")
    p.add_argument("--post", action="store_true")
    p.add_argument("--allow-missing", action="store_true")
    p.set_defaults(fn=cmd_resend)
    p = sub.add_parser("demo")
    p.add_argument("--out", default="demo_out")
    p.set_defaults(fn=cmd_demo)
    p = sub.add_parser("fake")
    p.add_argument("--out", default="fake_out")
    p.add_argument("--host", default="192.0.2.10", help="the nvr_ip to report")
    p.add_argument("--channels", type=int, default=16)
    p.add_argument("--config")
    p.add_argument("--post", action="store_true")
    p.add_argument("--live", action="store_true", help="real pictures from the NVRs in cameras.json (needs --config)")
    p.set_defaults(fn=lambda a: cmd_fake_live(a) if a.live else cmd_fake(a))
    args = ap.parse_args()
    return args.fn(args)


if __name__ == "__main__":
    sys.exit(main())
