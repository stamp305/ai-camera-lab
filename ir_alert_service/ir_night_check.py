#!/usr/bin/env python3
"""Which cameras of one Dahua NVR do not turn their infrared on at night, like their neighbours do?

Run it on a machine that can reach the NVR, from the evening until the morning, and read
report.html when it is done:

    caffeinate -i python tools/ir_night_check.py run --host <nvr ip> --user <user> --hours 10 --every 10

It asks for the password (or reads IR_CHECK_PASS), so the password is never in the shell
history, in a file or in the report. It needs only opencv and numpy.

What it does
    Every --every minutes it takes one picture from every channel (RTSP, over TCP, one channel
    at a time) and measures four things on it:
      colour      how much colour the picture has: the 90th percentile of the LAB chroma (under 2.5 is
                  grey) and the share of coloured pixels (a grey night picture has under 10%, even
                  when a lit window leaves a tint in one corner).
      brightness  the mean grey level. Under 35 is dark.
      noise       the sensor noise in grey levels. A dark picture the camera brightens by itself is noisy.
      hotspot     the middle of the picture over its corners. Infrared light leaves a bright middle.
    Each picture then falls in one of six classes:
      ir_lit      grey and bright    night mode, infrared lights the scene     (what a healthy camera does)
      ir_dark     grey and dark      night mode, but nothing lights the scene  (infrared not shining)
      color_dark  colour and dark    never left day mode, nothing lights it    (infrared not used)
      color_lit   colour and bright  lights are on, or it is day, or it is meant to stay in colour
      black       no picture at all  lens covered or no video
    A camera that is grey and bright enough but has no bright middle (hotspot <= 1.0) and is clearly
    darker than its healthy neighbours gets the verdict ir_weak: the infrared is shining badly.
      no_signal   the NVR did not answer
    The question is asked against the neighbours: a slot of time is "night" when at least half of
    the cameras are in night mode. Over those slots a camera that is still in colour, or in grey
    but dark, differs from the others. The report says which, since when, and shows the pictures.

Pictures show the shop and people: the folder is private (0700), and should be deleted when the
report has been read. Nothing is sent anywhere.

Other commands
    report --dir <folder>     rebuild the report from the pictures taken so far (also every 6 rounds)
    demo --out <folder>       made-up pictures, to see what the report looks like before a real run
"""
from __future__ import annotations

import argparse
import base64
import csv
import datetime as dt
import getpass
import html
import json
import os
import re
import sys
import time
import urllib.parse
import urllib.request
from pathlib import Path

os.environ.setdefault("OPENCV_FFMPEG_CAPTURE_OPTIONS", "rtsp_transport;tcp|stimeout;8000000")
import cv2  # noqa: E402
import numpy as np  # noqa: E402

# --- what counts as what (all can be changed with the options of `report`) ---------------------------
IR_CHROMA = 2.5         # surely grey: 1.4-2.2 in real night pictures of 16 channels
IR_CHROMA_MAX = 6.0     # a night picture with a colour cast (lit window, tint) may reach this ...
COLOUR_PX = 8.0         # a pixel counts as coloured when its LAB chroma is above this
GREY_COLOUR_SHARE = 0.10  # ... and a grey picture has fewer than this share of coloured pixels (night 0-7%, day 20-55%)
WEAK_HOTSPOT = 1.0      # infrared that shines leaves a bright middle; at or under 1.0 the middle is not brighter than the corners
WEAK_LUMA = 0.8         # ... and a weak one is also clearly darker than the healthy neighbours (share of their median)
GLARE_HOTSPOT = 2.5     # infrared bounced back into the lens (insect, web, a wall right in front): the middle is this many times brighter than the corners ...
GLARE_LUMA = 140.0      # ... and the whole picture is bright, or this share of pixels is white
GLARE_SAT = 0.25
FROZEN_DIFF = 0.05      # two night pictures of a frozen camera are the same pixels: mean difference under this (grey levels, overlay bands left out)
FROZEN_PAIRS = 6        # compare at least this many pairs, spread over the night, before saying frozen
LATE_REPORT_MIN = 30    # minutes later than the neighbours into night mode, over the whole night, before it is worth a line
FLAP_MIN = 6            # changes between grey and colour in one night: the camera cannot make up its mind
DROP_SHARE = 0.15       # a camera whose picture is black in this share of its night pictures (and fine in the rest) loses its signal on and off
BLUR_RATIO = 0.4        # tonight's sharpness under this share of the camera's own usual: dirty, fogged or out of focus
FALLBACK_HOURS = (0, 4)  # no moment had half the cameras in night mode: judge each camera alone on the pictures taken from 00:00 to 04:00
COLOUR_LEFT = 0.005    # a weak camera that ALSO keeps a patch of colour all night (median share of coloured pixels): the infrared-cut filter never fully went out
IR_DROP = 0.6           # ... and counts as grey only when it fell below this share of the channel's own daytime chroma
DAY_BASE_MIN = 8.0      # a channel's own colour (chroma) counts as a daytime reference only from here: a coloured daytime
                        # picture is far above it; a night-only reference (grey, or a lit window's green cast) stays under it,
                        # and "fell below 0.6 of itself" can never be true for that (U PM ch07, 5 Dec 2026)
LIT_MIN = 35.0          # mean grey level (0-255) from which a picture counts as lit
BLACK_SHARE = 0.995     # a picture with this share of black pixels has no picture in it
BLACK_NOISE = 0.3       # ... or is dark and has no sensor noise at all
VERDICT_SHARE = 0.6     # a camera is judged by what 60% or more of its night pictures are
MIN_FRAMES = 3          # fewer night pictures than this: not enough to judge
NIGHT_SHARE = 0.5       # a slot is night when this share of the cameras with a picture are in night mode
MIN_CAMERAS = 2
LATE_MIN = 20           # minutes later than the first night round: flagged in the table

CLASSES = ("ir_lit", "ir_dark", "color_dark", "color_lit", "black", "no_signal")
CLASS_COLOUR = {"ir_lit": "#2e7d32", "ir_dark": "#f9a825", "color_dark": "#c62828",
                "color_lit": "#90a4ae", "black": "#212121", "no_signal": "#e0e0e0"}
CLASS_TEXT = {"ir_lit": "ขาวดำ สว่าง (อินฟาเรดทำงาน)", "ir_dark": "ขาวดำ แต่มืด (ไฟอินฟาเรดไม่ส่อง)",
              "color_dark": "ภาพสี และมืด (ยังไม่เข้าโหมดกลางคืน)", "color_lit": "ภาพสี สว่าง (มีไฟส่อง/กลางวัน)",
              "black": "ภาพดำ", "no_signal": "ไม่มีสัญญาณ"}
VERDICTS = {  # code: (text, colour, is it a difference from the neighbours)
    "ok": ("ปกติ — เปิดอินฟาเรดเหมือนเพื่อน", "#2e7d32", False),
    "stuck_color_dark": ("ผิดปกติ — ไม่เข้าโหมดกลางคืน ภาพสีและมืด ไฟอินฟาเรดไม่ทำงาน", "#c62828", True),
    "ir_dark": ("ผิดปกติ — เข้าโหมดขาวดำแล้ว แต่ภาพมืด ไฟอินฟาเรดไม่ส่อง", "#c62828", True),
    "stuck_color_lit": ("ต่างจากเพื่อน — ยังเป็นภาพสี แต่ภาพสว่างพอ (มีไฟส่อง หรือตั้งกล้องเป็นโหมดสี)", "#ef6c00", True),
    "ir_weak": ("ต้องสงสัย — ขาวดำแต่ไฟอินฟาเรดอ่อน (กลางภาพไม่สว่างกว่ามุม และมืดกว่าเพื่อนชัด)", "#ef6c00", True),
    "black": ("ภาพดำ — เลนส์ถูกบัง หรือกล้องไม่ส่งภาพ", "#212121", True),
    "mixed": ("สลับไปมา — ต้องดูภาพเอง", "#f9a825", True),
    "few": ("ข้อมูลช่วงกลางคืนไม่พอจะตัดสิน", "#757575", False),
    "nosignal": ("ไม่มีสัญญาณเลย", "#757575", True),
    "dead": ("ผิดปกติ — ภาพดำทั้งคืน แต่กลางวันมีภาพปกติ (สายหลุด ไฟดับ หรือเลนส์ถูกบัง)", "#c62828", True),
    "frozen": ("ผิดปกติ — ภาพนิ่งค้าง ภาพเหมือนเดิมทุกพิกเซลทั้งคืน", "#c62828", True),
    "ir_glare": ("ต้องสงสัย — ภาพสว่างจ้า ไฟอินฟาเรดสะท้อนเข้าเลนส์ (แมลง ใยแมงมุม หรือผนังใกล้เลนส์)", "#ef6c00", True),
    "lens_blur": ("ต้องสงสัย — ภาพเบลอกว่าปกติของกล้องตัวนี้ (เลนส์เปื้อน ฝ้า หรือโฟกัสเพี้ยน)", "#ef6c00", True),
    "late_night_mode": ("ต้องสงสัย — เข้าโหมดกลางคืนช้ากว่าเพื่อนเกินเกณฑ์", "#ef6c00", True),
    "signal_drops": ("ผิดปกติ — สัญญาณภาพขาดๆ หายๆ ภาพดำเป็นช่วงระหว่างคืน", "#c62828", True),
    "mode_flapping": ("ผิดปกติ — สลับโหมดสี/ขาวดำไปมาทั้งคืน", "#c62828", True),
}


# --- measuring one picture -------------------------------------------------------------------------
def noise_level(gray: np.ndarray) -> float:
    """Grey levels of sensor noise from the quieter half of the picture (Immerkaer), as in monitor_service."""
    f = gray.astype(np.float32)
    kernel = np.array([[1, -2, 1], [-2, 4, -2], [1, -2, 1]], np.float32)
    response = np.abs(cv2.filter2D(f, -1, kernel))[1:-1, 1:-1]
    edges = cv2.magnitude(cv2.Sobel(f, cv2.CV_32F, 1, 0), cv2.Sobel(f, cv2.CV_32F, 0, 1))[1:-1, 1:-1]
    level = cv2.blur(f, (5, 5))[1:-1, 1:-1]
    usable = (level > 8) & (level < 240)
    if usable.mean() < 0.05:
        usable[:] = True
    quiet = usable & (edges <= np.percentile(edges[usable], 50))
    if not quiet.any():
        return 0.0
    return float(np.sqrt(np.pi / 2) * response[quiet].mean() / 6)


def measure(frame: np.ndarray) -> dict:
    h, w = frame.shape[:2]
    small = cv2.resize(frame, (640, max(1, int(640 * h / w))), interpolation=cv2.INTER_AREA) if w > 640 else frame
    lab = cv2.cvtColor(small, cv2.COLOR_BGR2LAB).astype(np.float32)
    chroma_px = np.hypot(lab[..., 1] - 128, lab[..., 2] - 128)
    chroma = float(np.percentile(chroma_px, 90))
    lit_px = lab[..., 0] > 25      # 8-bit LAB: L is 0-255; skip the black parts
    colour = float((chroma_px[lit_px] > COLOUR_PX).mean()) if lit_px.any() else 0.0
    gray = cv2.cvtColor(small, cv2.COLOR_BGR2GRAY)
    gh, gw = gray.shape
    centre = float(gray[gh // 3:2 * gh // 3, gw // 3:2 * gw // 3].mean())
    corners = float(np.mean([gray[:gh // 4, :gw // 4].mean(), gray[:gh // 4, -gw // 4:].mean(),
                             gray[-gh // 4:, :gw // 4].mean(), gray[-gh // 4:, -gw // 4:].mean()]))
    band = gray[int(gh * 0.12):int(gh * 0.82)]      # the date and the camera name burned in at the edges are left out
    sharp = float(cv2.Laplacian(cv2.GaussianBlur(band, (3, 3), 0), cv2.CV_32F).var()) if band.size else 0.0
    return {"chroma": round(chroma, 2), "colour": round(colour, 3), "luma": round(float(gray.mean()), 1), "dark": round(float((gray < 20).mean()), 3),
            "noise": round(noise_level(gray), 2), "hotspot": round(centre / max(corners, 1.0), 2),
            "sharp": round(sharp, 1), "sat": round(float((gray >= 250).mean()), 3)}


def classify(m: dict | None, ir_chroma: float = IR_CHROMA, lit_min: float = LIT_MIN, base: float | None = None) -> str:
    if not m:
        return "no_signal"
    if m["dark"] >= BLACK_SHARE or (m["luma"] < 18 and m["noise"] < BLACK_NOISE):
        return "black"
    few_colour = m.get("colour", 0.0) < GREY_COLOUR_SHARE
    if base is not None and base >= DAY_BASE_MIN:
        # a real daytime reference: grey = its colour fell well below the channel's own
        grey = m["chroma"] < ir_chroma or (m["chroma"] < IR_CHROMA_MAX and m["chroma"] < IR_DROP * base and few_colour)
    else:
        # no daytime to compare with (the program looks at nights only): a picture with little colour, in few pixels,
        # is grey. Judged against its own night it was "colour" for a lit window's green cast (PM ch07, 5 Dec 2026).
        grey = m["chroma"] < ir_chroma or (m["chroma"] < IR_CHROMA_MAX and few_colour)
    if grey:
        return "ir_lit" if m["luma"] >= lit_min else "ir_dark"
    return "color_lit" if m["luma"] >= lit_min else "color_dark"


# --- the verdict: against the neighbours, over the night -------------------------------------------
def load_samples(folder: Path) -> list[dict]:
    path = folder / "samples.jsonl"
    rows = []
    if path.exists():
        for line in path.read_text(encoding="utf-8").splitlines():
            try:
                rows.append(json.loads(line))
            except ValueError:
                pass  # a half-written last line after a crash
    return rows


def _scene_gray(img: np.ndarray) -> np.ndarray:
    g = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY) if img.ndim == 3 else img
    g = cv2.resize(g, (320, 180), interpolation=cv2.INTER_AREA).astype(np.float32)
    return g[int(180 * 0.12):int(180 * 0.82)]      # without the date and the camera name at the edges


def is_frozen(folder: Path, night_rows: list[dict]) -> bool:
    """True when the pictures of one channel, spread over the night, are the same pixels every time (a live camera,
    even of an empty room, never gives two identical pictures: sensor noise). Needs FROZEN_PAIRS pairs; a picture that
    cannot be read means "do not know", never "frozen"."""
    rows = [r for r in sorted(night_rows, key=lambda r: r["round"]) if r.get("file")]
    if len(rows) < FROZEN_PAIRS + 1:
        return False
    take = np.linspace(0, len(rows) - 1, min(len(rows), FROZEN_PAIRS * 2 + 1)).round().astype(int)
    frames = []
    for k in take:
        img = read_frame(folder, rows[int(k)])
        if img is None:
            return False
        frames.append(_scene_gray(img))
    diffs = [float(np.abs(a - b).mean()) for a, b in zip(frames, frames[1:])]
    return len(diffs) >= FROZEN_PAIRS and max(diffs) < FROZEN_DIFF


def analyse(rows: list[dict], ir_chroma: float = IR_CHROMA, lit_min: float = LIT_MIN) -> dict:
    """rows marked "day" are a daytime reference (colour of each channel in daylight): they set the
    base of a channel and are not part of the night."""
    day = [r for r in rows if r.get("day")]
    rows = [r for r in rows if not r.get("day")]
    base = {}
    for ch in {r["ch"] for r in rows}:
        c = [r["m"]["chroma"] for r in day if r["ch"] == ch and r.get("m") and r["m"]["dark"] < BLACK_SHARE and r["m"]["luma"] >= lit_min]
        if not c:
            c = [r["m"]["chroma"] for r in rows if r["ch"] == ch and r.get("m") and r["m"]["dark"] < BLACK_SHARE]
        base[ch] = float(np.percentile(c, 80)) if c and (day or len(c) >= 3) else None
    day_lit = {ch: any(r["ch"] == ch and r.get("m") and r["m"]["dark"] < BLACK_SHARE and r["m"]["luma"] >= lit_min for r in day)
               for ch in {r["ch"] for r in day}}      # had a real picture in daylight
    for r in rows:
        r["cls"] = classify(r.get("m"), ir_chroma, lit_min, base.get(r["ch"]))
        r["time"] = dt.datetime.fromisoformat(r["t"])
    rounds = sorted({r["round"] for r in rows})
    channels = sorted({r["ch"] for r in rows})
    night = []
    consensus = {}
    for rd in rounds:
        here = [r for r in rows if r["round"] == rd and r["cls"] not in ("no_signal", "black")]
        share = sum(r["cls"].startswith("ir") for r in here) / len(here) if here else 0.0
        consensus[rd] = (share, len(here))
        if len(here) >= MIN_CAMERAS and share >= NIGHT_SHARE:
            night.append(rd)
    fallback = False
    if not night:
        # Nobody to compare with (lights on all night, or every camera stuck in colour, or too few cameras): each camera
        # is judged ALONE on the small hours, by its own picture: colour and dark = never went to night mode, grey and
        # dark = infrared not shining, colour and bright = lights on (not reported), grey and bright = fine.
        lo, hi = FALLBACK_HOURS
        for rd in rounds:
            at = min(r["time"] for r in rows if r["round"] == rd)
            if lo <= at.hour < hi and any(r["round"] == rd and r["cls"] not in ("no_signal", "black") for r in rows):
                night.append(rd)
        fallback = bool(night)
    by_ch = {}
    for ch in channels:
        mine = [r for r in rows if r["ch"] == ch]
        tonight = [r for r in mine if r["round"] in night]
        count = {c: sum(r["cls"] == c for r in tonight) for c in CLASSES}
        n = len(tonight)
        seen = [r for r in mine if r["cls"] != "no_signal"]
        colour = (count["color_dark"] + count["color_lit"]) / n if n else 0.0
        if not seen:
            code = "nosignal"
        elif n < MIN_FRAMES:
            code = "few"
        elif count["black"] / n >= VERDICT_SHARE:
            code = "dead" if day_lit.get(ch) else "black"      # black at night but a picture by day: not an empty slot
        elif count["ir_lit"] / n >= VERDICT_SHARE:
            code = "ok"
        elif count["ir_dark"] / n >= VERDICT_SHARE:
            code = "ir_dark"
        elif colour >= VERDICT_SHARE:
            code = "stuck_color_dark" if count["color_dark"] >= count["color_lit"] else "stuck_color_lit"
        else:
            code = "mixed"
        first_ir = next((r["time"] for r in sorted(tonight, key=lambda r: r["round"]) if r["cls"].startswith("ir")), None)
        have = [r["m"] for r in tonight if r.get("m")]
        by_ch[ch] = {"rows": mine, "night": tonight, "count": count, "n": n, "code": code, "first_ir": first_ir,
                     "median": {k: (float(np.median([m[k] for m in have])) if have else None) for k in ("luma", "noise", "hotspot", "chroma", "colour")}}
    for i in by_ch.values():
        night_rows = sorted(i["night"], key=lambda r: r["round"])
        glare = [r for r in night_rows if r.get("m") and r["cls"] == "ir_lit"
                 and ((r["m"]["hotspot"] >= GLARE_HOTSPOT and r["m"]["luma"] >= GLARE_LUMA) or r["m"].get("sat", 0.0) >= GLARE_SAT)]
        flips = sum(1 for x, y in zip(night_rows, night_rows[1:]) if x["cls"] not in ("black", "no_signal") and y["cls"] not in ("black", "no_signal")
                    and x["cls"].startswith("ir") != y["cls"].startswith("ir"))
        if i["code"] not in ("black", "dead", "nosignal", "few") and i["n"] and i["count"]["black"] / i["n"] >= DROP_SHARE:
            i["code"] = "signal_drops"
        elif i["code"] in ("ok", "ir_weak", "mixed") and flips >= FLAP_MIN:
            i["code"] = "mode_flapping"
        elif i["code"] in ("ok", "ir_weak") and i["n"] and len(glare) / i["n"] >= VERDICT_SHARE:
            i["code"] = "ir_glare"
    healthy = [i["median"]["luma"] for i in by_ch.values() if i["code"] == "ok" and i["median"]["luma"] is not None]
    if len(healthy) >= 3:
        peer = float(np.median(healthy))
        for i in by_ch.values():
            md = i["median"]
            if i["code"] == "ok" and md["hotspot"] is not None and md["hotspot"] <= WEAK_HOTSPOT and md["luma"] < WEAK_LUMA * peer:
                i["code"] = "ir_weak"
    first_night = None
    if night and not fallback:
        first_night = min(r["time"] for r in rows if r["round"] == night[0])
        for i in by_ch.values():       # a camera that is fine but went to night mode much later than its neighbours
            if i["code"] == "ok" and i["first_ir"] and (i["first_ir"] - first_night).total_seconds() / 60 >= LATE_REPORT_MIN:
                i["code"] = "late_night_mode"
    elif fallback:   # no common night: the first moment any camera was in night mode, or none
        grey = [r["time"] for r in rows if r["cls"].startswith("ir")]
        first_night = min(grey) if grey else None
    return {"rows": rows, "rounds": rounds, "channels": channels, "night": night, "consensus": consensus,
            "by_ch": by_ch, "first_night": first_night, "fallback": fallback}


# --- pictures for the report -----------------------------------------------------------------------
def jpeg_b64(img: np.ndarray, width: int, quality: int = 80) -> str:
    h, w = img.shape[:2]
    if w > width:
        img = cv2.resize(img, (width, int(h * width / w)), interpolation=cv2.INTER_AREA)
    ok, buf = cv2.imencode(".jpg", img, [cv2.IMWRITE_JPEG_QUALITY, quality])
    return base64.b64encode(buf.tobytes()).decode() if ok else ""


def read_frame(folder: Path, row: dict) -> np.ndarray | None:
    return cv2.imread(str(folder / row["file"])) if row.get("file") else None


def caption(img: np.ndarray, lines: tuple, colour=(255, 255, 255)) -> np.ndarray:
    bar = np.zeros((18 + 24 * len(lines), img.shape[1], 3), np.uint8)
    for i, text in enumerate(lines):
        cv2.putText(bar, text, (8, 24 + 24 * i), cv2.FONT_HERSHEY_SIMPLEX, 0.6, colour, 1, cv2.LINE_AA)
    return np.vstack([bar, img])


def label_of(r: dict, who: str = "") -> tuple:
    m = r["m"]
    return (f"{who}ch{r['ch']:02d}  {r['time']:%H:%M}  {r['cls']}",
            f"colour {m['chroma']:.1f}  brightness {m['luma']:.0f}  noise {m['noise']:.1f}  hotspot {m['hotspot']:.2f}")


def middle_of(rows: list[dict]) -> dict | None:
    have = sorted((r for r in rows if r.get("m")), key=lambda r: r["m"]["luma"])
    return have[len(have) // 2] if have else None


def evidence(folder: Path, a: dict, ch: int) -> str | None:
    """The flagged camera's typical night picture beside a neighbour's, taken in the same round."""
    info = a["by_ch"][ch]
    pool = [r for r in info["night"] if r["cls"] == max(CLASSES[:5], key=lambda c: info["count"][c])]
    mine = middle_of(pool or info["night"])
    if not mine:
        return None
    img = read_frame(folder, mine)
    if img is None:
        return None
    friends = [r for c, i in a["by_ch"].items() if c != ch and i["code"] == "ok"
               for r in i["night"] if r["round"] == mine["round"] and r["cls"] == "ir_lit"]
    left = caption(cv2.resize(img, (640, int(640 * img.shape[0] / img.shape[1]))), label_of(mine), (80, 80, 255))
    if not friends:
        return jpeg_b64(left, 640)
    target = float(np.median([r["m"]["luma"] for r in friends]))
    ref = min(friends, key=lambda r: abs(r["m"]["luma"] - target))
    rimg = read_frame(folder, ref)
    if rimg is None:
        return jpeg_b64(left, 640)
    right = caption(cv2.resize(rimg, (640, int(640 * rimg.shape[0] / rimg.shape[1]))), label_of(ref, "NEIGHBOUR  "), (120, 255, 120))
    height = max(left.shape[0], right.shape[0])
    pad = lambda x: cv2.copyMakeBorder(x, 0, height - x.shape[0], 0, 0, cv2.BORDER_CONSTANT, value=(0, 0, 0))
    return jpeg_b64(np.hstack([pad(left), pad(right)]), 1280, 82)


# --- charts (plain SVG, no libraries) --------------------------------------------------------------
def svg_timeline(a: dict) -> str:
    rounds, channels = a["rounds"], a["channels"]
    cell = max(4.0, min(16.0, 900.0 / max(len(rounds), 1)))
    left, top, row = 60, 34, 20
    width = left + cell * len(rounds) + 10
    height = top + row * (len(channels) + 1) + 40
    idx = {rd: i for i, rd in enumerate(rounds)}
    when = {rd: min(r["time"] for r in a["rows"] if r["round"] == rd) for rd in rounds}
    out = [f'<svg viewBox="0 0 {width:.0f} {height}" width="100%" role="img" aria-label="timeline">']
    out.append(f'<text x="{left - 6}" y="{top + 13}" text-anchor="end" font-size="11" fill="currentColor">all</text>')
    for rd in rounds:
        share, _ = a["consensus"][rd]
        shade = int(235 - 170 * share)
        out.append(f'<rect x="{left + idx[rd] * cell:.1f}" y="{top}" width="{cell:.1f}" height="{row - 3}" fill="rgb({shade},{shade},255)"><title>{share:.0%} of the cameras in night mode</title></rect>')
    for i, ch in enumerate(channels):
        y = top + (i + 1) * row
        out.append(f'<text x="{left - 6}" y="{y + 13}" text-anchor="end" font-size="12" fill="currentColor">ch {ch:02d}</text>')
        seen = {r["round"]: r for r in a["by_ch"][ch]["rows"]}
        for rd in rounds:
            r = seen.get(rd)   # None: the run stopped in the middle of that round
            c = r["cls"] if r else "no_signal"
            out.append(f'<rect x="{left + idx[rd] * cell:.1f}" y="{y}" width="{cell:.1f}" height="{row - 3}" fill="{CLASS_COLOUR[c]}">'
                       f'<title>ch {ch:02d} {when[rd]:%H:%M} {CLASS_TEXT[c]}</title></rect>')
    last_hour = None
    for rd in rounds:
        t = when[rd]
        if t.hour != last_hour:
            last_hour = t.hour
            x = left + idx[rd] * cell
            y = top + (len(channels) + 1) * row
            out.append(f'<line x1="{x:.1f}" y1="{top}" x2="{x:.1f}" y2="{y}" stroke="currentColor" stroke-opacity=".15"/>')
            out.append(f'<text x="{x:.1f}" y="{y + 14}" font-size="11" text-anchor="middle" fill="currentColor">{t.hour:02d}:00</text>')
    out.append("</svg>")
    return "".join(out)


def svg_scatter(a: dict, lit_min: float, ir_chroma: float) -> str:
    w, h, ml, mb, mt = 640, 400, 52, 40, 14
    px = lambda luma: ml + (w - ml - 10) * min(max(luma, 0), 255) / 255
    py = lambda share: mt + (h - mt - mb) * (1 - (min(max(share, 0), 0.6) + 0.03) / 0.63)
    flagged = [c for c in a["channels"] if VERDICTS[a["by_ch"][c]["code"]][2]]
    palette = ["#c62828", "#6a1b9a", "#ef6c00", "#00838f", "#ad1457", "#4527a0", "#558b2f", "#4e342e"]
    colour = {c: palette[i % len(palette)] for i, c in enumerate(flagged)}
    out = [f'<svg viewBox="0 0 {w} {h}" width="100%" role="img" aria-label="scatter">']
    out.append(f'<rect x="{ml}" y="{mt}" width="{w - ml - 10}" height="{h - mt - mb}" fill="none" stroke="currentColor" stroke-opacity=".3"/>')
    out.append(f'<line x1="{px(lit_min):.1f}" y1="{mt}" x2="{px(lit_min):.1f}" y2="{h - mb}" stroke="currentColor" stroke-dasharray="4 3" stroke-opacity=".6"/>')
    out.append(f'<line x1="{ml}" y1="{py(GREY_COLOUR_SHARE):.1f}" x2="{w - 10}" y2="{py(GREY_COLOUR_SHARE):.1f}" stroke="currentColor" stroke-dasharray="4 3" stroke-opacity=".6"/>')
    for text, x, y in (("grey + dark", ml + 8, py(GREY_COLOUR_SHARE) + 16), ("grey + bright (healthy night)", px(lit_min) + 8, py(GREY_COLOUR_SHARE) + 16),
                       ("colour + dark", ml + 8, mt + 16), ("colour + bright", px(lit_min) + 8, mt + 16)):
        out.append(f'<text x="{x:.0f}" y="{y:.0f}" font-size="11" fill="currentColor" fill-opacity=".7">{text}</text>')
    rows = [r for r in a["rows"] if r.get("m") and r["round"] in a["night"]]
    for r in rows:
        if r["ch"] in colour:
            continue
        out.append(f'<circle cx="{px(r["m"]["luma"]):.1f}" cy="{py(r["m"].get("colour", 0.0)):.1f}" r="3" fill="#78909c" fill-opacity=".35"/>')
    for r in rows:
        if r["ch"] in colour:
            out.append(f'<circle cx="{px(r["m"]["luma"]):.1f}" cy="{py(r["m"].get("colour", 0.0)):.1f}" r="4" fill="{colour[r["ch"]]}" fill-opacity=".8"><title>ch {r["ch"]:02d} {r["time"]:%H:%M}</title></circle>')
    for i, c in enumerate(flagged):
        out.append(f'<circle cx="{ml + 10 + i * 62}" cy="{h - 12}" r="4" fill="{colour[c]}"/><text x="{ml + 18 + i * 62}" y="{h - 8}" font-size="11" fill="currentColor">ch {c:02d}</text>')
    out.append(f'<text x="{(ml + w) / 2:.0f}" y="{h - 22}" font-size="11" text-anchor="middle" fill="currentColor" fill-opacity=".7">brightness (mean grey level, 0-255)</text>')
    out.append(f'<text transform="translate(14,{(mt + h - mb) / 2:.0f}) rotate(-90)" font-size="11" text-anchor="middle" fill="currentColor" fill-opacity=".7">share of coloured pixels (0 = grey only)</text>')
    out.append("</svg>")
    return "".join(out)


def svg_bar(count: dict, n: int) -> str:
    if not n:
        return ""
    x, parts = 0.0, []
    for c in CLASSES:
        w = 220.0 * count[c] / n
        if w > 0:
            parts.append(f'<rect x="{x:.1f}" y="0" width="{w:.1f}" height="14" fill="{CLASS_COLOUR[c]}"><title>{CLASS_TEXT[c]} {count[c]}/{n}</title></rect>')
            x += w
    return f'<svg viewBox="0 0 220 14" width="220" height="14">{"".join(parts)}</svg>'


# --- the report ------------------------------------------------------------------------------------
CSS = """
:root{--bg:#fff;--fg:#1c2530;--mut:#5f6b7a;--card:#f4f6f9;--line:#d9dee5}
@media (prefers-color-scheme:dark){:root{--bg:#14181d;--fg:#e6e9ed;--mut:#9aa5b1;--card:#1d232a;--line:#2d3640}}
body{margin:0;background:var(--bg);color:var(--fg);font:15px/1.6 -apple-system,"Sarabun","Noto Sans Thai",sans-serif}
main{max-width:1100px;margin:0 auto;padding:24px 16px 64px}
h1{font-size:26px;margin:0 0 4px}h2{font-size:20px;margin:36px 0 10px}h3{font-size:16px;margin:0 0 6px}
.mut{color:var(--mut)}.card{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:14px 16px;margin:12px 0}
table{border-collapse:collapse;width:100%;font-size:13.5px}th,td{text-align:left;padding:6px 8px;border-bottom:1px solid var(--line);vertical-align:middle}
th{color:var(--mut);font-weight:600}.pill{display:inline-block;padding:1px 8px;border-radius:99px;color:#fff;font-size:12.5px}
img{max-width:100%;border-radius:6px}.grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(220px,1fr));gap:10px}
.sw{display:inline-block;width:12px;height:12px;border-radius:3px;margin-right:6px;vertical-align:-1px}
.legend span{margin-right:14px;white-space:nowrap;font-size:13px}.bad{border-left:5px solid #c62828}.warn{border-left:5px solid #ef6c00}
code{background:var(--card);padding:1px 5px;border-radius:4px}
"""


def pct(x: float) -> str:
    return f"{100 * x:.0f}%"


def add_missing_colour(folder: Path, rows: list[dict]) -> None:
    """Samples written before the colour share existed: measure it again from the saved picture."""
    for r in rows:
        if r.get("m") and "colour" not in r["m"] and r.get("file"):
            img = read_frame(folder, r)
            if img is not None:
                r["m"]["colour"] = measure(img)["colour"]


def build_report(folder: Path, ir_chroma: float = IR_CHROMA, lit_min: float = LIT_MIN, label: str = "NVR") -> Path:
    rows = load_samples(folder)
    add_missing_colour(folder, rows)
    out = folder / "report.html"
    if not rows:
        out.write_text("<meta charset=utf-8><p>ยังไม่มีข้อมูล</p>", encoding="utf-8")
        return out
    a = analyse(rows, ir_chroma, lit_min)
    by = a["by_ch"]
    flagged = [c for c in a["channels"] if VERDICTS[by[c]["code"]][2]]
    t0, t1 = min(r["time"] for r in rows), max(r["time"] for r in rows)
    h = [f"<!doctype html><html lang=th><meta charset=utf-8><meta name=viewport content='width=device-width,initial-scale=1'>"
         f"<title>IR night check</title><style>{CSS}</style><main>",
         f"<h1>รายงานตรวจอินฟาเรดตอนกลางคืน — {html.escape(label)}</h1>",
         f"<div class=mut>เก็บภาพ {t0:%d/%m/%Y %H:%M} – {t1:%d/%m/%Y %H:%M} · {len(a['rounds'])} รอบ · {len(a['channels'])} ช่อง · "
         f"รอบที่นับเป็นกลางคืน {len(a['night'])}</div>"]
    if a.get("fallback"):
        h.append("<div class='card warn'><b>ไม่มีช่วงที่กล้องส่วนใหญ่เข้าโหมดกลางคืนพร้อมกัน</b> — ตัดสินแต่ละกล้องจากภาพช่วง "
                 f"{FALLBACK_HOURS[0]:02d}:00–{FALLBACK_HOURS[1]:02d}:00 ด้วยตัวเอง (ภาพสีและมืด = ไม่เข้าโหมดกลางคืน, ขาวดำและมืด = อินฟาเรดไม่ส่อง, "
                 "ภาพสีและสว่าง = น่าจะเปิดไฟ ไม่นับเป็นปัญหา)</div>")
        if flagged:
            h.append(f"<div class='card bad'><h3>พบกล้องที่ผิดปกติ {len(flagged)} ช่อง: "
                     + ", ".join(f"ch {c:02d}" for c in flagged) + "</h3></div>")
    elif not a["night"]:
        h.append("<div class='card warn'><b>ไม่พบช่วงที่กล้องส่วนใหญ่เข้าโหมดกลางคืน</b> — อาจเก็บภาพตอนกลางวัน/ไฟร้านยังเปิด "
                 "หรือกล้องส่วนใหญ่ไม่เข้าโหมดขาวดำ จึงยังไม่มีเพื่อนให้เทียบ ดูตารางเวลาด้านล่างเพื่อตรวจ</div>")
    elif flagged:
        names = ", ".join(f"ch {c:02d}" for c in flagged)
        h.append(f"<div class='card bad'><h3>พบกล้องที่ต่างจากเพื่อน {len(flagged)} ช่อง: {names}</h3>"
                 f"<div class=mut>เพื่อนเริ่มเข้าโหมดกลางคืนราว {a['first_night']:%H:%M}</div></div>")
    else:
        h.append("<div class='card'><b>ทุกช่องที่มีข้อมูลทำงานเหมือนเพื่อน</b> ไม่พบกล้องที่ไม่เปิดอินฟาเรด</div>")
    # table
    h.append("<h2>สรุปรายช่อง</h2><table><tr><th>ช่อง<th>ผล<th>ภาพกลางคืน<th>สัดส่วนภาพ<th>เข้าโหมดกลางคืนเมื่อ<th>สว่างเฉลี่ย<th>noise<th>hotspot</tr>")
    for ch in a["channels"]:
        i = by[ch]
        text, colour, _ = VERDICTS[i["code"]]
        first = f"{i['first_ir']:%H:%M}" if i["first_ir"] else "ไม่เข้าเลย" if i["n"] else "-"
        late = (i["first_ir"] - a["first_night"]).total_seconds() / 60 if i["first_ir"] and a["first_night"] else 0
        if late >= LATE_MIN:
            first += f" <span style='color:#ef6c00'>(ช้ากว่าเพื่อน {late:.0f} นาที)</span>"
        m = i["median"]
        nums = (f"<td>{m['luma']:.0f}<td>{m['noise']:.1f}<td>{m['hotspot']:.2f}" if m["luma"] is not None
                else "<td>-<td>-<td>-")
        h.append(f"<tr><td><b>ch {ch:02d}</b><td><span class=pill style='background:{colour}'>{html.escape(text)}</span>"
                 f"<td>{i['n']}<td>{svg_bar(i['count'], i['n'])}<td>{first}{nums}</tr>")
    h.append("</table><div class=legend style='margin-top:8px'>" + "".join(
        f"<span><i class=sw style='background:{CLASS_COLOUR[c]}'></i>{CLASS_TEXT[c]}</span>" for c in CLASSES) + "</div>")
    # how it was separated
    h.append("<h2>แยกออกได้ยังไง</h2><div class=card>"
             "<p>ในแต่ละรอบ (ทุกช่องถ่ายภาพไล่กันภายในไม่กี่นาที) โปรแกรมวัดภาพละ 4 ค่า แล้วเทียบกับ <b>กล้องตัวอื่นในรอบเดียวกัน</b></p><ol>"
             f"<li><b>สี</b> กล้องที่เข้าโหมดกลางคืนจะส่งภาพขาวดำล้วน วัดสีของภาพ (chroma เปอร์เซ็นไทล์ที่ 90) ต่ำกว่า {ir_chroma} ถือว่าขาวดำแน่นอน "
             f"หรือต่ำกว่า {IR_CHROMA_MAX:.0f} ถ้าสีตกลงเหลือไม่ถึง {IR_DROP:.0%} ของตอนกลางวันของช่องนั้นเอง <b>และ</b>พิกเซลที่มีสีมีไม่ถึง {GREY_COLOUR_SHARE:.0%} ของภาพ "
             "(ภาพอินฟาเรดจริงได้ 0–7% ภาพกลางวันได้ 20–55%) แบบนี้ภาพขาวดำที่มีแสงสีปนอยู่แค่มุมหนึ่ง เช่น หน้าต่างที่เห็นไฟนอกร้าน จะไม่ถูกนับว่าเป็นภาพสี</li>"
             f"<li><b>ความสว่าง</b> ภาพที่เฉลี่ยต่ำกว่า {lit_min:.0f} (จาก 255) ถือว่ามืด ถ้าไฟอินฟาเรดส่องจริงภาพจะสว่างกว่านี้</li>"
             "<li><b>noise</b> ภาพมืดที่กล้องเร่งแสงเองจะมีเม็ดสัญญาณรบกวนมาก ส่วนภาพที่อินฟาเรดส่องสว่างจะเนียน</li>"
             "<li><b>hotspot</b> แสงอินฟาเรดทำให้กลางภาพสว่างกว่ามุมภาพ (มากกว่า 1) ภาพที่ไม่มีไฟส่องมักได้ประมาณ 1</li></ol>"
             f"<p>รอบหนึ่งนับเป็น <b>กลางคืน</b> เมื่อกล้องอย่างน้อยครึ่งหนึ่งเป็นขาวดำ ({int(NIGHT_SHARE * 100)}%) "
             f"จากนั้นดูกล้องแต่ละตัวในรอบกลางคืนเหล่านั้น ถ้า {int(VERDICT_SHARE * 100)}% ขึ้นไปของภาพเป็นแบบใดแบบหนึ่ง จะตัดสินตามนั้น:</p><ul>"
             "<li>ขาวดำและสว่าง → <b>ปกติ</b></li><li>ยังเป็นสี → <b>ไม่เข้าโหมดกลางคืน</b> (ถ้ามืดด้วย แปลว่าไฟอินฟาเรดไม่ทำงาน)</li>"
             "<li>ขาวดำแต่มืด → <b>เข้าโหมดแล้วแต่ไฟอินฟาเรดไม่ส่อง</b> (หลอด IR เสีย หรือถูกบัง)</li><li>ดำสนิท → เลนส์ถูกบัง/ไม่มีภาพ</li>"
             f"<li>ขาวดำและไม่มืดมาก แต่กลางภาพไม่สว่างกว่ามุม (hotspot ไม่เกิน {WEAK_HOTSPOT}) และมืดกว่ากล้องปกติเกิน {1 - WEAK_LUMA:.0%} → <b>อินฟาเรดอ่อน</b> "
             "(ต้องมีกล้องปกติอย่างน้อย 3 ตัวให้เทียบ ควรยืนยันที่หน้างานด้วยกล้องโทรศัพท์)</li></ul></div>")
    h.append("<h2>ตารางเวลา</h2><div class=mut>แถวบนสุดคือสัดส่วนกล้องทั้งหมดที่เข้าโหมดกลางคืน (ยิ่งเข้มยิ่งมาก) แถวถัดไปคือแต่ละช่อง วางเมาส์บนช่องสี่เหลี่ยมเพื่อดูรายละเอียด</div>")
    h.append(f"<div class=card>{svg_timeline(a)}</div>")
    h.append("<h2>ค่าที่วัดได้ของทุกภาพกลางคืน</h2><div class=mut>จุดเทาคือกล้องปกติ จุดสีคือกล้องที่ต่างจากเพื่อน ถ้ากล้องปกติอยู่ล่างขวา (ขาวดำ+สว่าง) กล้องที่ผิดจะแยกออกไปอยู่ซ้ายหรือบน</div>")
    h.append(f"<div class=card style='max-width:720px'>{svg_scatter(a, lit_min, ir_chroma)}</div>")
    # evidence
    h.append("<h2>หลักฐานของช่องที่ผิดปกติ</h2>")
    shown = 0
    for ch in flagged:
        text, colour, _ = VERDICTS[by[ch]["code"]]
        img = evidence(folder, a, ch)
        if not img:
            continue
        shown += 1
        i = by[ch]
        first = f"เข้าโหมดกลางคืนเมื่อ {i['first_ir']:%H:%M}" if i["first_ir"] else "ไม่เคยเข้าโหมดกลางคืนเลยในคืนนี้"
        h.append(f"<div class='card bad'><h3>ch {ch:02d} — {html.escape(text)}</h3><div class=mut>{first} · ภาพกลางคืน {i['n']} ภาพ</div>"
                 f"<img alt='ch {ch}' src='data:image/jpeg;base64,{img}'>"
                 "<div class=mut>ซ้าย: ช่องนี้ในรอบกลางคืน · ขวา: กล้องปกติตัวหนึ่งในรอบเดียวกัน</div></div>")
    if not shown:
        h.append("<div class=mut>ไม่มีช่องที่ต้องแสดงหลักฐาน</div>")
    # gallery
    h.append("<h2>ภาพกลางคืนของทุกช่อง</h2><div class=grid>")
    mid = a["night"][len(a["night"]) // 2] if a["night"] else (a["rounds"][len(a["rounds"]) // 2])
    for ch in a["channels"]:
        r = next((x for x in by[ch]["rows"] if x["round"] == mid and x.get("file")), None) or middle_of([x for x in by[ch]["rows"] if x.get("file")])
        img = read_frame(folder, r) if r else None
        text, colour, _ = VERDICTS[by[ch]["code"]]
        if img is None:
            h.append(f"<div class=card><b>ch {ch:02d}</b><div class=mut>ไม่มีภาพ</div></div>")
            continue
        h.append(f"<div><img alt='ch {ch}' src='data:image/jpeg;base64,{jpeg_b64(img, 360, 75)}'>"
                 f"<div><b>ch {ch:02d}</b> <span class=mut>{r['time']:%H:%M} · {r['cls']}</span></div></div>")
    h.append("</div>")
    h.append("<h2>ข้อควรรู้</h2><div class=card><ul>"
             "<li>กล้อง full-color (มีไฟขาวส่อง) จะเป็นภาพสีตลอดทั้งคืนโดยออกแบบมาอย่างนั้น ผลจึงออกเป็น <b>ต่างจากเพื่อน</b> ทั้งที่ไม่เสีย ต้องดูรุ่นกล้อง</li>"
             "<li>ถ้าไฟในร้านหรือไฟข้างนอกยังส่องมาก กล้องอาจไม่จำเป็นต้องเข้าโหมดขาวดำ ภาพจะออกเป็นสีสว่าง ไม่ใช่ความผิดพลาด</li>"
             "<li>ห้องกว้างมากหรือไกลเกินระยะอินฟาเรด (ประมาณ 20–30 เมตร) ภาพอาจมืดทั้งที่ไฟส่องอยู่ ให้ดู hotspot ประกอบ ถ้า &gt; 1.15 แปลว่ามีแสงส่อง</li>"
             "<li>ยืนยันที่หน้างาน: ตอนมืด มองเลนส์ผ่านกล้องโทรศัพท์ จะเห็นหลอดอินฟาเรดเรืองม่วงจาง ๆ ถ้าเป็นกล้องที่ผิด ไม่เห็นแสง</li>"
             "<li>ภาพในโฟลเดอร์นี้เห็นหน้าร้านและบุคคล เก็บไว้เฉพาะที่จำเป็น และลบทิ้งเมื่ออ่านรายงานแล้ว (PDPA)</li></ul></div>")
    h.append("</main></html>")
    out.write_text("".join(h), encoding="utf-8")
    with open(folder / "summary.csv", "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["channel", "verdict", "night_frames", *CLASSES, "entered_night_mode_at", "median_luma", "median_noise", "median_hotspot"])
        for ch in a["channels"]:
            i = by[ch]
            m = i["median"]
            w.writerow([ch, i["code"], i["n"], *[i["count"][c] for c in CLASSES], f"{i['first_ir']:%H:%M}" if i["first_ir"] else "",
                        *[("" if m[k] is None else round(m[k], 2)) for k in ("luma", "noise", "hotspot")]])
    os.chmod(out, 0o600)
    return out


# --- talking to the NVR ----------------------------------------------------------------------------
def rtsp_url(host: str, user: str, password: str, channel: int, subtype: int) -> str:
    # quote(): a password may hold "@" or ":" (a password such as "pass@1"), which would otherwise end the user part early
    return (f"rtsp://{urllib.parse.quote(user, safe='')}:{urllib.parse.quote(password, safe='')}@{host}:554"
            f"/cam/realmonitor?channel={channel}&subtype={subtype}")


def grab(host: str, user: str, password: str, channel: int, subtype: int, warmup: int = 6) -> np.ndarray | None:
    cap = cv2.VideoCapture(rtsp_url(host, user, password, channel, subtype), cv2.CAP_FFMPEG)
    try:
        if not cap.isOpened():
            return None
        frame = None
        for i in range(warmup + 2):   # the first pictures are the decoder starting up
            ok, f = cap.read()
            if not ok:
                break
            frame = f
        return frame
    finally:
        cap.release()


def nvr_channel_count(host: str, user: str, password: str) -> int | None:
    """How many cameras the NVR has (Dahua CGI, digest login); past that it streams its own screen."""
    mgr = urllib.request.HTTPPasswordMgrWithDefaultRealm()
    mgr.add_password(None, f"http://{host}/", user, password)
    opener = urllib.request.build_opener(urllib.request.HTTPDigestAuthHandler(mgr))
    for path, pattern in (("magicBox.cgi?action=getProductDefinition&name=MaxRemoteInputChannels", r"MaxRemoteInputChannels=(\d+)"),):
        try:
            text = opener.open(f"http://{host}/cgi-bin/{path}", timeout=6).read().decode(errors="replace")
        except Exception:
            continue
        m = re.search(pattern, text)
        if m and int(m.group(1)) > 0:
            return int(m.group(1))
    return None


def parse_channels(spec: str) -> list[int]:
    out = []
    for part in spec.split(","):
        part = part.strip()
        if "-" in part:
            a, b = part.split("-", 1)
            out += range(int(a), int(b) + 1)
        elif part:
            out.append(int(part))
    return sorted(set(out))


# --- storing and running ---------------------------------------------------------------------------
def private_dir(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(path, 0o700)
    return path


def store(folder: Path, rd: int, when: dt.datetime, ch: int, frame: np.ndarray | None) -> dict:
    row = {"round": rd, "t": when.isoformat(timespec="seconds"), "ch": ch, "m": None, "file": None}
    if frame is not None and frame.size:
        row["m"] = measure(frame)
        h, w = frame.shape[:2]
        small = cv2.resize(frame, (960, int(h * 960 / w)), interpolation=cv2.INTER_AREA) if w > 960 else frame
        d = private_dir(folder / "frames" / f"ch{ch:02d}")
        name = f"{when:%Y%m%d_%H%M%S}.jpg"
        cv2.imwrite(str(d / name), small, [cv2.IMWRITE_JPEG_QUALITY, 85])
        row["file"] = f"frames/ch{ch:02d}/{name}"
    with open(folder / "samples.jsonl", "a", encoding="utf-8") as f:
        f.write(json.dumps(row) + "\n")
    return row


def log(folder: Path, text: str) -> None:
    line = f"{dt.datetime.now():%Y-%m-%d %H:%M:%S} {text}"
    print(line, flush=True)
    with open(folder / "run.log", "a", encoding="utf-8") as f:   # never a URL or a password
        f.write(line + "\n")


def cmd_run(args) -> int:
    os.umask(0o077)
    password = os.environ.get("IR_CHECK_PASS") or getpass.getpass(f"Password of {args.user}@{args.host} (not shown, not saved): ")
    folder = private_dir(Path(args.out).expanduser())
    channels = parse_channels(args.channels) if args.channels != "auto" else []
    if not channels:
        count = nvr_channel_count(args.host, args.user, password)
        if not count:
            print("Could not read the NVR's channel count. Say them with --channels 1-16", file=sys.stderr)
            return 2
        channels = list(range(1, count + 1))
    if args.start_at:
        hh, mm = (int(x) for x in args.start_at.split(":"))
        now = dt.datetime.now()
        start = now.replace(hour=hh, minute=mm, second=0, microsecond=0)
        if start <= now:
            start += dt.timedelta(days=1)
        log(folder, f"waiting for {start:%H:%M}")
        time.sleep(max(0.0, (start - now).total_seconds()))
    prev = load_samples(folder)
    rd = max((r["round"] for r in prev), default=-1) + 1
    end = time.time() + args.hours * 3600
    log(folder, f"start: channels {channels[0]}-{channels[-1]} ({len(channels)}), every {args.every} min, for {args.hours} h")
    try:
        while True:
            began = time.time()
            ok = 0
            for ch in channels:
                frame = grab(args.host, args.user, password, ch, args.subtype)
                row = store(folder, rd, dt.datetime.now(), ch, frame)
                ok += row["m"] is not None
            log(folder, f"round {rd}: {ok}/{len(channels)} channels answered ({time.time() - began:.0f}s)")
            if rd % 6 == 5:
                build_report(folder, label=args.label)
            rd += 1
            if time.time() + args.every * 60 > end:
                break
            time.sleep(max(1.0, began + args.every * 60 - time.time()))
    except KeyboardInterrupt:
        log(folder, "stopped by the user; building the report")
    path = build_report(folder, label=args.label)
    log(folder, f"report: {path}")
    return 0


def cmd_report(args) -> int:
    path = build_report(Path(args.dir).expanduser(), args.ir_chroma, args.lit_min, args.label)
    print(path)
    return 0


# --- made-up pictures, to see the report ----------------------------------------------------------
def _scene(seed: int, size=(960, 540)) -> np.ndarray:
    rng = np.random.default_rng(seed)
    w, h = size
    img = np.zeros((h, w, 3), np.float32)
    img[:] = rng.uniform(80, 160, 3)
    img *= np.linspace(0.7, 1.1, h)[:, None, None]
    for _ in range(14):
        x, y = int(rng.integers(0, w - 120)), int(rng.integers(h // 3, h - 80))
        cv2.rectangle(img, (x, y), (x + int(rng.integers(40, 160)), y + int(rng.integers(40, 120))), [float(v) for v in rng.uniform(30, 255, 3)], -1)
    return img


def _render(scene: np.ndarray, cls: str, rng) -> np.ndarray:
    h, w = scene.shape[:2]
    yy, xx = np.mgrid[0:h, 0:w]
    vignette = 0.75 + 0.5 * np.exp(-(((xx - w / 2) / (w * 0.45)) ** 2 + ((yy - h / 2) / (h * 0.45)) ** 2))
    grey = scene.mean(axis=2)
    if cls == "ir_lit":
        g = np.clip(grey * 0.75 * vignette + rng.normal(0, 1.2, grey.shape), 0, 255)
        return cv2.cvtColor(g.astype(np.uint8), cv2.COLOR_GRAY2BGR)
    if cls == "ir_dark":
        g = np.clip(grey * 0.10 + 8 + rng.normal(0, 5, grey.shape), 0, 255)
        return cv2.cvtColor(g.astype(np.uint8), cv2.COLOR_GRAY2BGR)
    if cls == "color_dark":
        return np.clip(scene * 0.10 + 6 + rng.normal(0, 5, scene.shape), 0, 255).astype(np.uint8)
    return np.clip(scene * 1.1 + rng.normal(0, 1.0, scene.shape), 0, 255).astype(np.uint8)


def cmd_demo(args) -> int:
    folder = private_dir(Path(args.out).expanduser())
    for name in ("samples.jsonl", "report.html"):
        (folder / name).unlink(missing_ok=True)
    rng = np.random.default_rng(1)
    scenes = {ch: _scene(ch) for ch in range(1, 9)}
    start = dt.datetime.now().replace(hour=20, minute=0, second=0, microsecond=0) - dt.timedelta(days=1)
    for rd in range(41):
        when = start + dt.timedelta(minutes=15 * rd)
        for ch in range(1, 9):
            if 6 <= when.hour < 21:
                cls = "color_lit"            # shop lights on, or morning
            elif ch == 7:
                cls = "color_dark"           # never left day mode
            elif ch == 8:
                cls = "ir_dark"              # grey but the infrared does not shine
            elif ch == 3 and when < start.replace(hour=21, minute=45):
                cls = "color_dark"           # switches late
            else:
                cls = "ir_lit"
            frame = None if (ch == 5 and rd in (12, 13)) else _render(scenes[ch], cls, rng)
            store(folder, rd, when + dt.timedelta(seconds=ch * 3), ch, frame)
    print(build_report(folder, label="demo (made-up pictures)"))
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run", help="take pictures all night, then write the report")
    r.add_argument("--host", required=True)
    r.add_argument("--user", required=True)
    r.add_argument("--channels", default="auto", help="e.g. 1-16 (default: ask the NVR how many it has)")
    r.add_argument("--hours", type=float, default=10, help="how long to keep taking pictures (0 = one round)")
    r.add_argument("--every", type=float, default=10, help="minutes between rounds")
    r.add_argument("--subtype", type=int, default=0, help="0 = main stream, 1 = sub stream (smaller)")
    r.add_argument("--start-at", help="HH:MM, wait for this time first")
    r.add_argument("--out", default=f"~/ir_night_check_{dt.date.today():%Y%m%d}")
    r.add_argument("--label", default="NVR")
    r.set_defaults(fn=cmd_run)
    p = sub.add_parser("report", help="rebuild the report from the pictures taken so far")
    p.add_argument("--dir", required=True)
    p.add_argument("--ir-chroma", type=float, default=IR_CHROMA)
    p.add_argument("--lit-min", type=float, default=LIT_MIN)
    p.add_argument("--label", default="NVR")
    p.set_defaults(fn=cmd_report)
    d = sub.add_parser("demo", help="a report from made-up pictures")
    d.add_argument("--out", default="~/ir_night_check_demo")
    d.set_defaults(fn=cmd_demo)
    args = ap.parse_args()
    return args.fn(args)


if __name__ == "__main__":
    sys.exit(main())
