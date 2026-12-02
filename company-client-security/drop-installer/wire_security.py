"""Connects the Security files (live_agent, branch_features, lan_probe, siren_setup) to client_logic.py,
requirements.txt and build_cython.py of ONE client folder. Safe to run twice (it skips what is there),
and it changes nothing at all unless every spot it needs is found.

  python3 wire_security.py <client folder>            apply
  python3 wire_security.py <client folder> --check    only say whether it would work
"""
import re
import sys
from pathlib import Path

root = Path(sys.argv[1])
check = "--check" in sys.argv
MARK = "# CCTV Streaming for the Alitech portal (live_agent)"

IMPORTS = '''# CCTV Streaming for the Alitech portal (live_agent) and what this branch is ready for
# (branch_features). Either one failing to load only turns its own feature off.
try:
    import live_agent
except Exception as e:  # pragma: no cover - defensive import guard
    logger.warning(f"[CLIENT_LOGIC] live_agent import failed, live camera disabled: {type(e).__name__}")
    live_agent = None
try:
    import branch_features
except Exception as e:  # pragma: no cover - defensive import guard
    logger.warning(f"[CLIENT_LOGIC] branch_features import failed, readiness not reported: {type(e).__name__}")
    branch_features = None
# Siren (Hardware Integration): the loopback setup page the portal drives through siren_call,
# and the "is this browser on the shop's network?" check (lan_probe).
try:
    from siren_setup import app as siren_setup
except Exception as e:  # pragma: no cover - defensive import guard
    logger.warning(f"[CLIENT_LOGIC] siren_setup import failed, siren setup disabled: {type(e).__name__}")
    siren_setup = None
try:
    import lan_probe
except Exception as e:  # pragma: no cover - defensive import guard
    logger.warning(f"[CLIENT_LOGIC] lan_probe import failed, LAN check disabled: {type(e).__name__}")
    lan_probe = None
_lan_probe_started = False

'''

CONNECT = '''        def _on_connect(_origin=effective_url):
            connect()
            if live_agent is not None:
                live_agent.reattach(_origin)          # streams waiting for this link send again

        sio.on('connect', _on_connect)

        def _on_disconnect(*_args, _origin=effective_url):
            disconnect()
            if live_agent is not None:
                # A short drop must not end what people are watching: this link's streams wait
                # live_agent.RECONNECT_GRACE seconds for it (the admin keeps the viewers too).
                live_agent.detach(_origin)

        sio.on('disconnect', _on_disconnect)
'''

EVENTS = '''        if live_agent is not None:
            # Live/playback video for the Alitech portal: ffmpeg relays one NVR channel to the
            # admin on THIS link (MPEG-TS chunks over Socket.IO). The NVR login stays here.
            sio.on('live_cameras', live_agent.on_live_cameras)
            sio.on('live_start', lambda data, _origin=effective_url, _sio=sio:
                   live_agent.on_live_start(data, _origin, _sio.emit))
            sio.on('live_stop', live_agent.on_live_stop)
            sio.on('live_extend', live_agent.on_live_extend)
            sio.on('live_resolve', live_agent.on_live_resolve)
            sio.on('live_status', live_agent.on_live_status)
            sio.on('live_record_days', live_agent.on_live_record_days)
            sio.on('live_record_spans', live_agent.on_live_record_spans)
            sio.on('siren_call', live_agent.on_siren_call)
        if lan_probe is not None:
            # The portal's "same network?" check: the admin hands us a one-use ticket first.
            sio.on('lan_ticket', lan_probe.add_ticket)
'''

IDENT = '''            "live": live_agent is not None,
            # Name / region / province of the shop, so the portal can group branches by region.
            "store": live_agent.store_info() if live_agent is not None else {},
            # What the Alitech portal may offer for this branch (yes/no only).
            "features": branch_features.current() if branch_features is not None else {},
'''

IDENTIFIED = '''    _start_siren_setup()
    _start_lan_probe()
    _start_features_reporter()
'''

HELPERS = '''def _start_siren_setup():  # pragma: no cover - network side effect
    """The siren setup page on 127.0.0.1:8767 (once; a taken port only turns it off)."""
    if siren_setup is None:
        return
    try:
        if not siren_setup.start():
            logger.warning("[CLIENT_LOGIC] siren setup port busy, siren setup disabled")
    except Exception as e:
        logger.warning(f"[CLIENT_LOGIC] siren setup not started: {type(e).__name__}")


def _admin_url() -> str:
    """The first admin link this branch talks to (for the LAN route; nothing is sent there)."""
    try:
        return str((_sio.servers[0] or {}).get("url") or "")
    except Exception:
        return ""


def _start_lan_probe():  # pragma: no cover - network side effect
    """Serve the LAN check and report this branch's LAN address to the admin (now, then hourly)."""
    global _lan_probe_started
    if lan_probe is None:
        return
    try:
        if not _lan_probe_started:
            store_code = (lambda: str((live_agent.store_info() or {}).get("code") or "")) if live_agent else (lambda: "")
            if not lan_probe.start(store_code):
                logger.warning("[CLIENT_LOGIC] LAN check port busy, LAN check disabled")
                return
            lan_probe.start_reporter(lambda info: _sio.emit('branch_net', info), lambda: _sio.connected,
                                     _admin_url())
            _lan_probe_started = True
        lan_probe.wake()
    except Exception as e:
        logger.warning(f"[CLIENT_LOGIC] LAN check not started: {type(e).__name__}")


def _start_features_reporter():  # pragma: no cover - network side effect
    """Tell the admin what this branch is ready for (live / alerts / siren), now and on change."""
    if branch_features is None:
        return
    try:
        branch_features.start_reporter(live_agent, lambda f: _sio.emit('branch_features', f),
                                       lambda: _sio.connected)
    except Exception as e:
        logger.warning(f"[CLIENT_LOGIC] readiness report not started: {type(e).__name__}")


'''


def once(text, pattern, repl, what, flags=0):
    found = list(re.finditer(pattern, text, flags))
    if len(found) != 1:
        raise SystemExit(f"STOP: {what}: expected 1 place, found {len(found)} (nothing was changed)")
    m = found[0]
    return text[:m.start()] + repl(m) + text[m.end():]


def wired(path):
    s = path.read_text()
    if MARK in s:
        return s, False
    s = once(s, r"^logger = setup_logging\(\)\n", lambda m: m.group(0) + "\n" + IMPORTS.rstrip("\n") + "\n", "logger line", re.M)
    s = once(s, r"^( *)sio\.on\('connect', connect\)\n *sio\.on\('disconnect', disconnect\)\n", lambda m: CONNECT, "connect/disconnect handlers", re.M)
    s = once(s, r"^ *sio\.on\('trigger_build', on_trigger_build\)\n", lambda m: m.group(0) + EVENTS, "trigger_build handler", re.M)
    s = once(s, r'^( *)"version": current_version', lambda m: IDENT + m.group(0), "identify payload", re.M)
    s = once(s, r"^    _IDENTIFIED\.set\(\)\n    _save_assigned_version\(data\)\n", lambda m: m.group(0) + IDENTIFIED, "on_identified", re.M)
    s = once(s, r"^def _save_assigned_version\(data\):", lambda m: HELPERS + m.group(0), "_save_assigned_version", re.M)
    return s, True


def reqs(path):
    s = path.read_text()
    if "tuya-device-sharing-sdk" in s:
        return s, False
    add = "# Siren setup (siren_setup/): Tuya QR pairing\nqrcode==8.2\ntuya-device-sharing-sdk==0.2.15\npaho-mqtt==2.2.0\n"
    return s.rstrip("\n") + "\n" + add, True


def cython(path):
    if not path.exists():
        return None, False
    s = path.read_text()
    if "live_agent.py" in s:
        return s, False
    if '"data_service", "frontend_web"]' in s:
        s = s.replace('"data_service", "frontend_web"]', '"data_service", "frontend_web", "siren_setup"]', 1)
    if '"legacy_clone.py",' in s:
        s = s.replace('"legacy_clone.py",', '"legacy_clone.py",\n    "live_agent.py", "branch_features.py", "lan_probe.py",', 1)
    return s, True


out = {}
for name, fn in (("client_logic.py", wired), ("requirements.txt", reqs), ("build_cython.py", cython)):
    p = root / name
    if not p.exists():
        if name == "build_cython.py":
            continue
        raise SystemExit(f"STOP: {name} is not in {root}")
    text, changed = fn(p)
    out[p] = (text, changed)

if check:
    for p, (_, changed) in out.items():
        print(("would change " if changed else "already done   ") + p.name)
    sys.exit(0)
for p, (text, changed) in out.items():
    if changed:
        p.write_text(text)
    print(("changed  " if changed else "already  ") + p.name)
