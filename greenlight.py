#!/usr/bin/env python3
"""
GREENLIGHT -- Auto-Green for NBA 2K27 (Virtual Controller)
===========================================================

What this is
------------
A vision-based auto-green helper for NBA 2K27 on Xbox Series X|S,
played through the Xbox app on a Windows PC (Remote Play). It is the
virtual-controller variant of the wired build (2k-vision-shooter-
example.py): instead of a Cronus Zen + Arduino Leonardo + serial
dongle, the PC drives a VIRTUAL Xbox 360 controller that the Xbox
app forwards to the console.

The split of jobs is the same as the wired build:
  - The HUMAN decides when to shoot (presses X) and plays the game.
  - The MACHINE decides only when to release (watches the meter).
Your son presses X like normal. This app holds the virtual X for
him, watches the shot meter on the PC screen, and releases at the
center of the green. The PC never presses X itself.

How the input relay works
-------------------------
  1. The real Xbox controller is plugged into the PC. This app reads
     it with pygame and forwards every button, stick and trigger to
     the virtual controller -- EXCEPT the shoot button (X).
  2. On the shoot button's rising edge, the app presses virtual X
     itself and holds it. Your son's thumb can come off; the virtual
     button stays held.
  3. The vision loop watches the meter. At green center (minus the
     tuned offset) it releases virtual X.
  4. Safety net: if the vision never fires, the relay releases
     virtual X after 900 ms, so the player is never stuck holding
     the ball. The release also happens on exit, crash path and
     disarm -- see _release_all().

Why HidHide matters
-------------------
The Xbox app must see ONLY the virtual controller. If it also sees
the real controller, every press reaches the console twice (once
raw, once through the relay) and the hold/release timing breaks.
HidHide hides the real controller from the Xbox app while letting
this app still read it. This app cannot configure HidHide itself --
that is a one-time manual step, shown in the setup checklist.

Libraries (all real, no invented APIs)
--------------------------------------
  - vgamepad  -- virtual Xbox 360 controller over the ViGEmBus
    driver. Verified against the project README
    (github.com/yannbouteiller/vgamepad): ``import vgamepad as vg``,
    ``vg.VX360Gamepad()``, ``press_button(button=vg.XUSB_BUTTON
    .XUSB_GAMEPAD_X)``, ``update()`` (reports are only sent on
    update), ``left_joystick_float(...)``, ``left_trigger_float(...)``,
    ``reset()``. ``pip install vgamepad`` runs the ViGEmBus driver
    installer on Windows. NOTE: an older package named ``pyvigem``
    is not used here; ``vgamepad`` is the maintained one.
  - pygame    -- reads the real controller (joystick API).
  - mss       -- screen capture of the Xbox app window (primary
    monitor; the game is fullscreen in the Xbox app).
  - opencv-python / numpy -- meter finding (HSV green-strip hunt,
    hardened: ROI tracking, shape priors, strip-inside-bar, a
    size-scaled green minimum, 2-of-3 temporal smoothing, and a
    low-confidence fallback band that is always marked as one).
    Two meter shapes: the flat bar, and the curved arc meter
    beside the shooter (the arc path finds the green chunk at the
    top of the arc, traces the arc band down from it, and measures
    the fill along the arc). See MeterFinder and README.md.
  - customtkinter -- the dark UI.
  - pytesseract (optional) -- reads the game's shot-feedback words
    for the self-tuning offset. Needs the Tesseract program too.

Offline only
------------
Offline MyCareer / MyCourt only. Automated input in online modes
can get an account flagged -- that risk is not worth a shooting
percentage. The UI says so on screen.

Demo mode (no hardware needed to look at it)
--------------------------------------------
If vgamepad or pygame is missing (for example on Linux, where
there is no ViGEmBus driver and no Xbox controller), the app still
launches in a clearly-bannered DEMO MODE: a simulated meter sweeps
across the bar and the "Simulate Shot" button runs the whole
hold -> watch -> release -> log cycle against it, so the UI can be
previewed without a console, a controller, or Windows. Demo shots
are labelled DEMO in the log. Nothing in demo mode touches a real
controller or the game.

Honest limits
-------------
  - UNPROVEN on real hardware as of writing: the ViGEmBus path, the
    HidHide behaviour, Remote Play window capture, relay timing at
    500 Hz, and the real green timing on 2K27 (the 40-60 ms window
    was measured on 2K26; 2K27 differs per build, hence the tuner).
  - Real 2K27 meter colours are unproven: the HSV band is tuned to
    2K's neon green, and Remote Play compression can wash out or
    shift that green. The replay harness (``--replay``) is the way
    to check it against real footage; it is validated on synthetic
    video only so far.
  - The arc meter is proven only on two still screenshots of a
    real MyCourt meter (green found, arc traced, fill read) and on
    synthetic arc video. No real 60 fps recording of a shot has
    been run through it yet. The fill is assumed to rise from the
    arc's bottom tip toward the green at the top; if a real
    recording shows otherwise, the arc path's fill direction is
    the first thing to re-check.
  - Remote Play adds stream latency that moves around; a steady
    delay can be tuned out, jitter cannot. Wired Ethernet (or 5 GHz
    Wi-Fi at worst) is strongly recommended over 2.4 GHz Wi-Fi.
  - Contested shots shrink the green window. Nothing greens every
    shot; the gym is where it gets locked in.
"""

import atexit
import csv
import os
import sys
import threading
import time

# ------------------------------------------------------------------ setup
# Fallback green band: used ONLY as a last resort, when the bar
# is still visible inside a locked ROI but the green strip is
# lost. Every fallback release is marked FALLBACK in the UI, the
# shot log and the snapshot -- never presented as a confident
# green. It is a hardcoded guess, not a measurement.
GREEN_START, GREEN_END = 0.62, 0.78

# Where the shot-feedback words flash after a shot, as fractions of
# the picture. Calibrate once by screenshotting a made/missed shot.
FEEDBACK_BOX = (0.40, 0.10, 0.60, 0.20)  # (left, top, right, bottom)

# Release a little early: the button press takes time to reach the game.
# This is the number FeedbackTuner adjusts after every shot.
RELEASE_EARLY_MS = 25
OFFSET_MIN_MS, OFFSET_MAX_MS = 0, 80
# How much one feedback verdict moves the offset (milliseconds).
TUNE_STEP_MS = 8

# Safety net: release the virtual shoot button if the vision never
# fires within this long, so the player is never stuck holding it.
SAFETY_MS = 900

# Every shot gets one line here: fill at release, feedback, offset.
SHOT_LOG = "shot-log-virtual.csv"

# Release snapshots land here: the exact frame each release was
# decided on, green strip boxed, fill edge marked. Keep the newest.
SNAPSHOT_DIR = "snapshots"
SNAPSHOT_KEEP = 20

# pygame joystick index of the shoot button (X on Xbox).
SHOOT_BUTTON_INDEX = 2

# How often the input relay polls the real controller (Hz).
RELAY_HZ = 500

# Colours (near-black + neon green + amber).
BG = "#0B0E11"
PANEL = "#14181D"
PANEL2 = "#1B2027"
GREEN = "#2BFF7A"
GREEN_DIM = "#1E7A46"
AMBER = "#FFB020"
RED = "#FF5252"
TEXT = "#E8ECEF"
MUTED = "#8A94A0"

# ---------------------------------------------------------------- imports
# Everything Windows-only or optional is guarded: the app must never
# crash on a missing dependency, it must say what is missing.
try:
    import cv2
except ImportError:
    cv2 = None
try:
    import numpy as np
except ImportError:
    np = None
try:
    import mss
except ImportError:
    mss = None
try:
    import pygame
except ImportError:
    pygame = None
try:
    import vgamepad as vg
except ImportError:
    vg = None
try:
    import pytesseract
except ImportError:
    pytesseract = None
try:
    import win32gui  # pywin32, optional: Xbox app window check
except ImportError:
    win32gui = None

try:
    import customtkinter as ctk
except ImportError:
    ctk = None


# --------------------------------------------------------- meter finder
# How much green counts as a meter strip, scaled to capture size:
# 0.05% of the frame's pixels, with an absolute floor of 80 px.
# At 1280x720 that is 460 px; at 1920x1080 it is 1036 px. A real
# meter strip is thousands of pixels, so this is still 3-5x below
# a real strip, but 23x above the old 20-px floor that let single
# bright specks through. One constant to tune if a real screen
# proves it too strict.
MIN_GREEN_FRAC = 0.0005
MIN_GREEN_FLOOR = 80
# Shape prior: the meter bar (and its green strip) is wide and
# short, roughly horizontal, and in the lower half of the frame.
# Jerseys, court logos and shot clocks are square-ish, vertical,
# or high up -- this is what kills them.
MIN_BAR_ASPECT = 4.0
MIN_STRIP_WIDTH_PX = 40
# A flat strip is wide and short; 2:1 still rejects square-ish
# blobs (jerseys, logos) while allowing a green segment that fills
# most of its bar's height. The BAR keeps the stricter 4:1 rule.
MIN_STRIP_ASPECT = 2.0
# Temporal smoothing: a detection must persist in 2 of the last 3
# frames before the finder reports a lock; the lock drops after 2
# consecutive missed frames. The ROI is abandoned after 5 misses
# and the search goes back to the full frame.
SMOOTH_WINDOW = 3
SMOOTH_NEED = 2
LOCK_DROP_MISSES = 2
ROI_DROP_MISSES = 5

# Version shown in the title bar, the header, and the console at
# startup, so the build running on Ian's PC can be told apart at a
# glance from a screenshot.
# v2.0 (Dec 10, 2026): green floor lowered to 0.0001 (207 px).
# v2.1 (Dec 10, 2026): live downscale to 1280x720 removed; live
#   now reads the screen at full resolution like the replay.
APP_VERSION = "2.1"
APP_BUILD = "Dec 10, 2026 - full-res live capture"

# Arc meter (the curved meter beside the shooter in 2K27's
# MyCourt): its green segment is a roughly square chunk at the top
# of a tall, thin, curved band -- the opposite shape to a flat
# bar. The flat prior (wide-short, lower half) rejects it outright,
# so the arc gets its own detection path (MeterFinder._detect_arc).
# Measured off Ian's own MyCourt screenshots (Dec 9, 2026): green
# segment ~33x38 px, HSV about (46, 185, 240), sitting at the top
# of an arc of radius ~3.5x the segment's width.
# Dec 10, 2026 clip measurement: in live Remote Play footage the
# tip is only ~21x27 px, 283-309 px area -- below the old 414 px
# floor, so the finder rejected it on nearly every frame (replay:
# 34 detections / 813 frames, 0 releases). Floor lowered to
# 0.0001 (207 px at 1080p): still above the 171-175 px specks
# seen in the same frames, and the arc-trace shape check below
# is what rejects non-arc green, not this floor.
ARC_MIN_GREEN_FRAC = 0.0001  # green segment is small: ~0.01% of frame
ARC_MIN_GREEN_FLOOR = 40     # px, at any capture size
ARC_MIN_ASPECT = 0.35        # green chunk: roughly square, not a strip
ARC_MAX_ASPECT = 2.8
ARC_MIN_LEN_FACTOR = 3.0     # traced arc must be >= 3x the green chunk
ARC_BRIGHT_GRAY = 140        # arc pixel brighter than this counts filled
ARC_MIN_CURVE_DEG = 20.0     # the traced path must bend this much
ARC_MAX_STEPS = 80


class MeterFinder:
    """Finds the shot meter, hardened against false positives.

    Two meter shapes, tried in order per frame (same HSV green
    hunt as the wired build, plus the guards the second opinion
    asked for, plus the arc path for the curved meter):
      1. Search inside the last known bar's ROI (padded ~20% each
         side) once locked; full frame while searching. 5 missed
         frames in a row drops back to full frame.
      2. Flat bar: largest connected green component = the strip
         candidate. It must clear the size-scaled green minimum,
         be wide and short (width >= 2x height), at least 40 px
         wide, and sit in the lower half of the frame.
      3. Bar first: in the strip's row band, find the meter band
         (bright fill or mid-gray bar background, plus the green
         itself) and take the largest component overlapping the
         strip. The bar must be wide and short (width >= 4x
         height), and the strip must lie inside it. The strip is
         never the bar by itself and the biggest green blob does
         not win on its own.
      4. Curved arc: if the flat bar finds nothing, look for a
         roughly square green chunk at the top of a tall thin arc,
         trace the arc band down from it (perpendicular scans for
         the band's centreline, circle-fit prediction, thin-band
         check so court lines don't hijack the trace), and measure
         the fill along the arc (bright = filled). The green zone
         is anchored to the arc's top tip so its measured position
         doesn't drift as the fill covers the green.
      5. Temporal smoothing: a detection only counts as a lock
         once it persists in 2 of the last 3 frames, with the bar
         staying in roughly the same place. Single-frame noise
         cannot fire a release.
      6. Fallback: if the strip is lost but the bar is still
         visible inside a locked ROI, report the bar with the
         hardcoded 0.62-0.78 band, flagged fallback at low
         confidence (flat bar); or trace the arc from its last
         known position and use the last-known green fractions
         (arc). It is a last resort, never a confident green.

    read() returns a dict or None:
      fill, green_start, green_end -- release math. For the flat
          bar, in the same strip-relative coordinates the wired
          build used, so the tuner is unaffected. (In fallback
          they are fractions of the true bar instead.) For the
          arc, fractions along the arc from its bottom tip (0)
          to its top tip (1), with the green at the top end.
      fallback -- True when the hardcoded band / last-known arc
          was used.
      confidence -- 0-100 (locked strip 90-100, locked arc
          70-95, fallback 30-40).
      bar / strip -- bounding boxes in frame coordinates, or None.
      points -- traced arc points (arc only), for snapshots.
      roi -- the search region used for this detection, or None.
    Attributes state_str ("searching" | "locked" | "fallback"),
    confidence, locked_frames and roi are kept current on every
    read() so the UI and the replay harness can show them.
    """

    def __init__(self):
        self.locked = False
        self.state_str = "searching"
        self.confidence = 0
        self.locked_frames = 0
        self.fallback = False
        self.roi = None
        self.last_bar = None
        self.last_strip = None
        self.last_arc = None   # last traced arc (green centre, dir,
                               # green fractions) for arc fallback
        self._history = []      # last SMOOTH_WINDOW raw readings
        self._misses = 0        # consecutive frames, no raw detection
        self._streak = 0        # consecutive frames with a raw detection

    # ------------------------------------------------------ public
    def read(self, frame):
        h, w, _ = frame.shape
        min_green = max(MIN_GREEN_FLOOR,
                        int(MIN_GREEN_FRAC * w * h))
        # Search region: locked ROI (padded) or the full frame.
        if self.roi is not None and self._misses < ROI_DROP_MISSES:
            rx0, ry0, rx1, ry1 = self.roi
            region = frame[ry0:ry1, rx0:rx1]
            ox, oy = rx0, ry0
        else:
            region = frame
            ox, oy = 0, 0
        raw = self._detect(frame, region, ox, oy, min_green)
        if raw is not None and raw.get("kind") != "arc":
            # Flat-bar raws still need fill measured; arc raws
            # already carry fill and green fractions.
            raw = self._measure(frame, raw)
        self._history.append(raw)
        self._history = self._history[-SMOOTH_WINDOW:]
        if raw is not None:
            self._misses = 0
            self._streak += 1
        else:
            self._misses += 1
            self._streak = 0
        # Lock acquisition / loss.
        if not self.locked:
            good = [r for r in self._history if r is not None]
            if len(good) >= SMOOTH_NEED and self._positions_agree(good):
                self.locked = True
                self.locked_frames = self._streak
        elif self._misses >= LOCK_DROP_MISSES:
            self.locked = False
            self.locked_frames = 0
            self.last_arc = None  # don't carry a stale green size
        else:
            self.locked_frames = self._streak
        if self._misses >= ROI_DROP_MISSES:
            self.roi = None
        # What to report: nothing until the lock is confirmed, and
        # never a release on a stale frame.
        if raw is None or not self.locked:
            self._refresh_status(None)
            return None
        self.last_bar = raw["bar"]
        self.last_strip = raw["strip"]
        self.fallback = bool(raw["fallback"])
        self._update_roi(raw, (h, w))
        self._refresh_status(raw)
        return raw

    # ------------------------------------------------------ helpers
    def _refresh_status(self, raw):
        """Keep the exposed state current after every read()."""
        if raw is not None:
            self.state_str = "fallback" if raw["fallback"] else "locked"
            self.confidence = raw["confidence"]
            self.fallback = bool(raw["fallback"])
        elif self.locked:
            # Brief dropout mid-lock: still locked, less sure.
            self.state_str = "locked"
            self.confidence = 50
            self.fallback = False
        else:
            self.state_str = "searching"
            self.confidence = 0
            self.fallback = False

    @staticmethod
    def _positions_agree(readings):
        """Bar centres of the recent detections must sit within
        30% of the bar width of each other -- the meter moves with
        the shooter, but it does not teleport between frames."""
        centres = [((r["bar"][0] + r["bar"][2]) / 2,
                    (r["bar"][1] + r["bar"][3]) / 2)
                   for r in readings]
        widths = [r["bar"][2] - r["bar"][0] + 1 for r in readings]
        scale = max(widths) if widths else 1
        for i in range(len(centres)):
            for j in range(i + 1, len(centres)):
                if (abs(centres[i][0] - centres[j][0]) > 0.3 * scale
                        or abs(centres[i][1] - centres[j][1])
                        > 0.3 * scale):
                    return False
        return True

    def _roi_for(self, bar, shape):
        """Search region for the next frame: the last bar box,
        padded ~20% on each side (vertical pad at least 20 px,
        because the bar is short and bobs a little)."""
        h, w = shape[0], shape[1]
        x0, y0, x1, y1 = bar
        bw = x1 - x0 + 1
        bh = y1 - y0 + 1
        pad_x = int(0.2 * bw)
        pad_y = max(20, int(0.2 * bh))
        return (max(0, x0 - pad_x), max(0, y0 - pad_y),
                min(w - 1, x1 + pad_x), min(h - 1, y1 + pad_y))

    def _update_roi(self, raw, shape):
        self.roi = self._roi_for(raw["bar"], shape)

    # ------------------------------------------------------ detection
    def _detect(self, frame, region, ox, oy, min_green):
        """One raw detection inside the search region, or None.
        Tries the flat bar first, then the curved arc meter, then
        the hardcoded fallback band (last resort, locked ROI
        only). The arc runs second because the flat path is cheaper
        and is the demo path; the arc's green segment is too small
        and too square for the flat strip test, so it never claims
        an arc by accident."""
        h, w, _ = frame.shape
        hsv = cv2.cvtColor(region, cv2.COLOR_BGR2HSV)
        green = cv2.inRange(hsv, np.array([35, 80, 80]),
                            np.array([85, 255, 255]))
        total_green = int(cv2.countNonZero(green))
        raw = None
        if total_green >= min_green:
            strip = self._find_strip(green, ox, oy, h, min_green)
            if strip is not None:
                bar = self._find_bar(region, ox, oy, strip)
                if bar is not None:
                    raw = {"kind": "bar", "strip": strip["box"],
                           "bar": bar, "area": strip["area"],
                           "fallback": False, "min_green": min_green,
                           "points": None}
        if raw is None:
            raw = self._detect_arc(frame, region, ox, oy, green)
        if raw is None:
            raw = self._detect_fallback(frame, region, ox, oy)
        return raw

    def _find_strip(self, green, ox, oy, frame_h, min_green):
        """Largest connected green component, with the shape prior.
        Returns {"box": (x0,y0,x1,y1), "area": n} in frame
        coordinates, or None."""
        n, _labels, stats, _cent = cv2.connectedComponentsWithStats(
            green, connectivity=8)
        if n <= 1:
            return None
        areas = stats[1:, cv2.CC_STAT_AREA]
        idx = 1 + int(np.argmax(areas))
        area = int(stats[idx, cv2.CC_STAT_AREA])
        # The biggest blob must clear half the minimum on its own
        # (a real strip is one connected blob; scattered specks
        # that only add up in total do not count).
        if area < max(MIN_GREEN_FLOOR, min_green // 2):
            return None
        sx0 = int(stats[idx, cv2.CC_STAT_LEFT]) + ox
        sy0 = int(stats[idx, cv2.CC_STAT_TOP]) + oy
        sw = int(stats[idx, cv2.CC_STAT_WIDTH])
        sh = int(stats[idx, cv2.CC_STAT_HEIGHT])
        # Shape prior: wide and short, lower half, not a speck.
        # The strip keeps a looser aspect than the bar (2:1): a
        # real green segment can fill most of its bar's height.
        if sw < MIN_STRIP_WIDTH_PX or sw < MIN_STRIP_ASPECT * sh:
            return None
        if (sy0 + sh / 2) <= 0.5 * frame_h:
            return None
        return {"box": (sx0, sy0, sx0 + sw - 1, sy0 + sh - 1),
                "area": area}

    def _find_bar(self, region, ox, oy, strip):
        """The bar around a strip candidate, from the meter band
        (bright fill or mid-gray bar background, plus the green
        itself) in the strip's row band. Returns the bar box in
        frame coordinates, or None if no wide-short band contains
        the strip."""
        sx0, sy0, sx1, sy1 = strip["box"]
        sh = sy1 - sy0 + 1
        pad = max(2, int(0.3 * sh))
        # Row band in region coordinates.
        ry0 = max(0, sy0 - pad - oy)
        ry1 = min(region.shape[0], sy1 + pad + 1 - oy)
        if ry1 <= ry0:
            return None
        band = region[ry0:ry1]
        gray = cv2.cvtColor(band, cv2.COLOR_BGR2GRAY)
        hsv = cv2.cvtColor(band, cv2.COLOR_BGR2HSV)
        green_b = cv2.inRange(hsv, np.array([35, 80, 80]),
                              np.array([85, 255, 255]))
        meter = ((gray > 150) | ((gray >= 30) & (gray <= 170))
                 | (green_b > 0)).astype(np.uint8) * 255
        n, _labels, stats, _cent = cv2.connectedComponentsWithStats(
            meter, connectivity=8)
        if n <= 1:
            return None
        # Largest component overlapping the strip. The component
        # box is in band coordinates, so the strip must be too
        # (region coords minus the band's top row).
        srx0, sry0 = sx0 - ox, sy0 - oy - ry0
        srx1, sry1 = sx1 - ox, sy1 - oy - ry0
        best = None
        for i in range(1, n):
            x = int(stats[i, cv2.CC_STAT_LEFT])
            y = int(stats[i, cv2.CC_STAT_TOP])
            wdt = int(stats[i, cv2.CC_STAT_WIDTH])
            hgt = int(stats[i, cv2.CC_STAT_HEIGHT])
            if (x > srx1 or x + wdt - 1 < srx0
                    or y > sry1 or y + hgt - 1 < sry0):
                continue
            if best is None or (stats[i, cv2.CC_STAT_AREA]
                                > stats[best, cv2.CC_STAT_AREA]):
                best = i
        if best is None:
            return None
        bx = int(stats[best, cv2.CC_STAT_LEFT])
        by = int(stats[best, cv2.CC_STAT_TOP])
        bw = int(stats[best, cv2.CC_STAT_WIDTH])
        bh = int(stats[best, cv2.CC_STAT_HEIGHT])
        if bw < MIN_STRIP_WIDTH_PX or bw < MIN_BAR_ASPECT * bh:
            return None
        bar = (bx + ox, by + ry0 + oy,
               bx + bw - 1 + ox, by + bh - 1 + ry0 + oy)
        # The strip must lie inside the bar (2 px tolerance).
        if not (bar[0] - 2 <= sx0 and sx1 <= bar[2] + 2
                and bar[1] - 2 <= sy0 and sy1 <= bar[3] + 2):
            return None
        return bar

    def _detect_fallback(self, frame, region, ox, oy):
        """Last resort, only inside an already-locked ROI: the bar
        is still visible but the green strip is lost (washed out by
        compression, wrong meter style). Returns a reading with the
        hardcoded band, flagged fallback, or None."""
        if not self.locked or self.roi is None:
            return None
        h, w, _ = frame.shape
        gray = cv2.cvtColor(region, cv2.COLOR_BGR2GRAY)
        hsv = cv2.cvtColor(region, cv2.COLOR_BGR2HSV)
        green = cv2.inRange(hsv, np.array([35, 80, 80]),
                            np.array([85, 255, 255]))
        meter = ((gray > 150) | ((gray >= 30) & (gray <= 170))
                 | (green > 0)).astype(np.uint8) * 255
        n, _labels, stats, _cent = cv2.connectedComponentsWithStats(
            meter, connectivity=8)
        if n <= 1:
            return None
        areas = stats[1:, cv2.CC_STAT_AREA]
        idx = 1 + int(np.argmax(areas))
        bw = int(stats[idx, cv2.CC_STAT_WIDTH])
        bh = int(stats[idx, cv2.CC_STAT_HEIGHT])
        if bw < MIN_STRIP_WIDTH_PX or bw < MIN_BAR_ASPECT * bh:
            return None
        bx0 = int(stats[idx, cv2.CC_STAT_LEFT]) + ox
        by0 = int(stats[idx, cv2.CC_STAT_TOP]) + oy
        bx1 = bx0 + bw - 1
        by1 = by0 + bh - 1
        if (by0 + bh / 2) <= 0.5 * h:
            return None
        # Anchor to where the bar was: the fallback band must
        # overlap the last known bar, or it is some other object.
        if self.last_bar is not None:
            lx0, ly0, lx1, ly1 = self.last_bar
            if bx0 > lx1 or bx1 < lx0 or by0 > ly1 or by1 < ly0:
                return None
        return {"kind": "bar", "strip": None, "bar": (bx0, by0, bx1, by1),
                "area": 0, "fallback": True, "min_green": 0,
                "points": None}

    # -------------------------------------------------- arc meter
    @staticmethod
    def _fit_circle(pts):
        """Algebraic least-squares circle fit. pts is an (N,2)
        float array. Returns (cx, cy, r, median_residual) or None."""
        if len(pts) < 6:
            return None
        A = np.column_stack([pts[:, 0], pts[:, 1], np.ones(len(pts))])
        b = -(pts[:, 0] ** 2 + pts[:, 1] ** 2)
        try:
            sol, *_ = np.linalg.lstsq(A, b, rcond=None)
        except np.linalg.LinAlgError:
            return None
        D, E, F = sol
        cx, cy = -D / 2, -E / 2
        r2 = (D * D + E * E) / 4 - F
        if r2 <= 0:
            return None
        r = float(np.sqrt(r2))
        resid = np.abs(np.hypot(pts[:, 0] - cx, pts[:, 1] - cy) - r)
        return float(cx), float(cy), r, float(np.median(resid))

    @staticmethod
    def _arc_band_mask(gray, hsv, green, include_green=False):
        """Neutral (low-saturation) pixels in the arc's gray range.
        The arc band is white / light gray / dark gray; the court
        is saturated blue and red, so saturation is what separates
        the meter from the floor. With include_green the green
        segment itself counts as band -- the trace needs that,
        because its first steps run through the segment; the
        initial direction is found on the mask without it."""
        S = hsv[:, :, 1].astype(np.int16)
        mask = (S < 70) & (gray >= 35) & (gray <= 250)
        if include_green:
            # The green segment is highly saturated, so it fails
            # the S < 70 test on its own: OR it in explicitly.
            mask = mask | (green > 0)
        else:
            mask = mask & (green == 0)
        return mask.astype(np.uint8) * 255

    @staticmethod
    def _arc_next(band, cx, cy, radius, px=None, py=None, dx=None,
                  dy=None):
        """Centroid of band pixels in the disk around (cx, cy),
        or None if the disk is empty. When a current point and a
        direction are given, only pixels ahead of the current point
        count -- otherwise the centroid gets pulled back onto the
        band already walked and the trace stalls."""
        H, W = band.shape
        x0 = max(0, int(cx - radius))
        x1 = min(W, int(cx + radius) + 1)
        y0 = max(0, int(cy - radius))
        y1 = min(H, int(cy + radius) + 1)
        if x1 <= x0 or y1 <= y0:
            return None
        sub = band[y0:y1, x0:x1]
        ys, xs = np.where(sub > 0)
        if len(xs) == 0:
            return None
        dxs = xs + x0 - cx
        dys = ys + y0 - cy
        inside = dxs * dxs + dys * dys <= radius * radius
        if px is not None:
            ahead = ((xs + x0 - px) * dx + (ys + y0 - py) * dy) > 0
            inside = inside & ahead
        if not inside.any():
            return None
        return (float(xs[inside].mean() + x0),
                float(ys[inside].mean() + y0))

    @staticmethod
    def _disk_gray(gray, green, cx, cy, radius):
        """Median gray in the disk around (cx, cy), excluding green
        pixels. Returns 0 when the disk is empty."""
        H, W = gray.shape
        x0 = max(0, int(cx - radius))
        x1 = min(W, int(cx + radius) + 1)
        y0 = max(0, int(cy - radius))
        y1 = min(H, int(cy + radius) + 1)
        if x1 <= x0 or y1 <= y0:
            return 0
        yy, xx = np.mgrid[y0:y1, x0:x1]
        disk = (xx - cx) ** 2 + (yy - cy) ** 2 <= radius * radius
        keep = disk & (green[y0:y1, x0:x1] == 0)
        vals = gray[y0:y1, x0:x1][keep]
        return int(np.median(vals)) if len(vals) else 0

    def _arc_initial_dir(self, band, sx, sy, step):
        """Direction the arc leaves the green segment: the centroid
        of band pixels in the disk just below the start, falling
        back to the disk around the start. Returns a unit
        (dx, dy) or None."""
        for cx, cy, rad in ((sx, sy + step, step * 1.2),
                            (sx, sy, step * 2)):
            nxt = self._arc_next(band, cx, cy, rad)
            if nxt is not None:
                d = np.array([nxt[0] - sx, nxt[1] - sy], dtype=float)
                n = np.linalg.norm(d)
                if n > 1e-6:
                    return d / n
        return None

    @staticmethod
    def _arc_scan(band, qx, qy, ux, uy, half_width, px, py, dx, dy,
                  min_run=4.0):
        """Band run nearest the probe point (qx, qy), found by
        scanning along the perpendicular (ux, uy). Returns the
        run's centre, or None. The run must be at least min_run
        px wide (the arc band is thick; a painted court line is a
        2-4 px sliver and is rejected), and its centre must lie
        ahead of (px, py) along (dx, dy). Scanning for a run --
        instead of averaging every band pixel in a disk -- keeps
        the trace on the arc's centreline when a bright paint edge
        sits a few pixels beside it."""
        ts = np.arange(-half_width, half_width + 0.5, 1.0)
        hits = []
        for t in ts:
            x = int(round(qx + ux * t))
            y = int(round(qy + uy * t))
            on = (0 <= y < band.shape[0] and 0 <= x < band.shape[1]
                  and band[y, x] > 0)
            hits.append((float(t), on))
        runs = []
        cur = []
        for t, on in hits:
            if on:
                cur.append(t)
            elif cur:
                runs.append(cur)
                cur = []
        if cur:
            runs.append(cur)
        runs = [r for r in runs if r[-1] - r[0] + 1 >= min_run]
        if not runs:
            return None
        run = min(runs, key=lambda r: min(abs(t) for t in r))
        cx = qx + ux * float(np.mean(run))
        cy = qy + uy * float(np.mean(run))
        if (cx - px) * dx + (cy - py) * dy <= 0:
            return None
        return (float(cx), float(cy))

    def _trace_arc(self, band, gray, green, start, direction, step):
        """Walk the arc band from `start`, one step at a time.
        Returns (points, brights, cumlen, d0) in region coords, or
        None if the band dies at once. points[0] is the green
        centre; brights[k] is the median gray at points[k]; d0 is
        the initial direction (needed for arc fallback)."""
        sx, sy = float(start[0]), float(start[1])
        if direction is None:
            return None
        d = np.array(direction, dtype=float)
        d0 = d.copy()
        points = [(sx, sy)]
        brights = [self._disk_gray(gray, green, sx, sy,
                                   max(3, int(step // 3)))]
        cumlen = [0.0]
        px, py = sx, sy
        for _ in range(ARC_MAX_STEPS):
            pred = None
            if len(points) >= 6:
                fit = self._fit_circle(np.array(points, dtype=float))
                if fit is not None:
                    cx, cy, r, resid = fit
                    if resid < 0.15 * r:
                        # Tangent at the last point, in the travel
                        # direction: the next point on the circle.
                        vx, vy = px - cx, py - cy
                        tx, ty = -vy, vx
                        if tx * d[0] + ty * d[1] < 0:
                            tx, ty = -tx, -ty
                        tl = max(1e-6, np.hypot(tx, ty))
                        pred = (px + tx / tl * step,
                                py + ty / tl * step)
            # Two guesses for the next point: the circle-fit
            # prediction (good when the arc bends hard) and the
            # straight-ahead step (good when the fit is still
            # nearly a line and its tangent is wrong). Each guess
            # is a perpendicular scan for the band run nearest the
            # probe point, so a bright paint edge beside the arc
            # cannot drag the centroid off the centreline. Take
            # the candidate that makes the most progress.
            ux, uy = -d[1], d[0]
            min_run = max(4.0, 0.35 * step)
            cands = []
            if pred is not None:
                nxt = self._arc_scan(band, pred[0], pred[1], ux, uy,
                                     step, px, py, d[0], d[1], min_run)
                if nxt is not None:
                    cands.append(nxt)
            nxt = self._arc_scan(band, px + d[0] * step,
                                 py + d[1] * step, ux, uy, step,
                                 px, py, d[0], d[1], min_run)
            if nxt is not None:
                cands.append(nxt)
            if not cands:
                nxt = self._arc_scan(band, px + d[0] * step,
                                     py + d[1] * step, ux, uy,
                                     step * 1.8, px, py, d[0], d[1],
                                     min_run)
                if nxt is not None:
                    cands.append(nxt)
            if not cands:
                break
            nx, ny = max(cands, key=lambda p: (p[0] - px) ** 2
                         + (p[1] - py) ** 2)
            if any((nx - qx) ** 2 + (ny - qy) ** 2 < (step * 0.6) ** 2
                   for qx, qy in points[:-1]):
                break
            seg = float(np.hypot(nx - px, ny - py))
            if seg < step * 0.3 or seg > step * 2.5:
                break
            nd = np.array([nx - px, ny - py], dtype=float)
            nd /= max(1e-6, np.linalg.norm(nd))
            d = 0.6 * d + 0.4 * nd
            d /= max(1e-6, np.linalg.norm(d))
            points.append((nx, ny))
            brights.append(self._disk_gray(
                gray, green, nx, ny, max(3, int(step // 3))))
            cumlen.append(cumlen[-1] + seg)
            px, py = nx, ny
        if len(points) < 6:
            return None
        return points, brights, cumlen, d0

    def _green_white_frac(self, gray, hsv, green, gc, d0, gs):
        """How much of the green segment (sampled from its near
        edge, where the fill arrives, to its far edge) has already
        turned white -- i.e. how far the fill front has travelled
        into the segment. 0.0 = still all green, 1.0 = all white."""
        n = 9
        white = 0
        for k in range(n):
            t = 0.5 - k / (n - 1)  # +0.5 near edge -> -0.5 far edge
            x = int(round(gc[0] + d0[0] * t * gs))
            y = int(round(gc[1] + d0[1] * t * gs))
            if not (0 <= y < gray.shape[0] and 0 <= x < gray.shape[1]):
                break
            if (int(gray[y, x]) > ARC_BRIGHT_GRAY
                    and int(hsv[y, x, 1]) < 70):
                white += 1
            else:
                break
        return white / n

    def _trace_and_measure(self, frame, region, gray, hsv, green, band,
                           band_g, ox, oy, gbox, area, arc_min, start_dir,
                           fallback=False, gs_ge=None):
        """Trace the arc from a green chunk and measure the fill
        along it. gbox is (gx, gy, gw, gh) in region coords.
        `band` (no green) finds the arc's initial direction;
        `band_g` (green included) is what the trace walks, because
        its first steps run through the green segment itself.
        Fill runs 0 at the arc's bottom tip to 1 at its top tip;
        the green segment sits at the top end. Returns a raw dict
        (kind "arc", frame coords) or None."""
        h, w, _ = frame.shape
        gx, gy, gw, gh = gbox
        gs = max(gw, gh)
        gc = (gx + gw / 2.0, gy + gh / 2.0)
        step = max(8.0, 0.45 * gs)
        if start_dir is None:
            direction = self._arc_initial_dir(band, gc[0], gc[1], step)
            if direction is None:
                return None
        else:
            direction = start_dir
        traced = self._trace_arc(band_g, gray, green, gc, direction, step)
        if traced is None:
            return None
        points, brights, cumlen, d0 = traced
        total = cumlen[-1]
        if total < ARC_MIN_LEN_FACTOR * gs:
            return None
        xs = [p[0] for p in points]
        ys = [p[1] for p in points]
        bw = max(xs) - min(xs)
        bh = max(ys) - min(ys)
        if bh < 0.7 * bw:
            return None
        d_first = np.array(points[1]) - np.array(points[0])
        d_last = np.array(points[-1]) - np.array(points[-2])
        cosang = float(np.dot(d_first, d_last)
                       / (np.linalg.norm(d_first)
                          * np.linalg.norm(d_last) + 1e-9))
        curve = float(np.degrees(np.arccos(max(-1.0, min(1.0, cosang)))))
        if curve < ARC_MIN_CURVE_DEG:
            return None
        fit = self._fit_circle(np.array(points, dtype=float))
        if fit is None:
            return None
        _cx, _cy, r, resid = fit
        if resid > 0.2 * r or not (1.5 * gs < r < 15 * gs):
            return None
        # Fill: bright points counted back from the bottom tip.
        total_full = total + gs / 2.0
        j = None
        for k in range(len(points) - 1, -1, -1):
            if brights[k] > ARC_BRIGHT_GRAY:
                j = k
            else:
                break
        if j is None:
            front = 0.0
        elif j == 0:
            # Front is inside the green segment (or past it).
            wf = self._green_white_frac(gray, hsv, green, gc, d0, gs)
            front = (total - gs / 2.0) + wf * gs
        else:
            front = total - cumlen[j]
        fill = max(0.0, min(1.0, front / total_full))
        # The green zone's true size: the visible green shrinks as
        # the white fill covers it from below, so remember the
        # largest green seen in this lock and anchor the zone to
        # the arc's top tip (which never moves). Without this the
        # release target drifts upward as the fill rises. Only
        # within a lock: last_arc is cleared when the lock drops.
        gs_full = gs
        if (self.locked and self.last_arc is not None
                and self.last_arc.get("gs_full", 0) > gs):
            gs_full = self.last_arc["gs_full"]
        if gs_ge is not None:
            gs_, ge_ = gs_ge
        else:
            gs_ = (total_full - gs_full) / total_full
            ge_ = 1.0
        if fallback:
            conf = 40
        else:
            conf = 70
            if total >= 5 * gs:
                conf += 10
            if resid < 0.08 * r:
                conf += 10
            conf = min(95, conf)
        bar = (int(min(min(xs), gx)) + ox, int(min(min(ys), gy)) + oy,
               int(max(max(xs), gx + gw - 1)) + ox,
               int(max(max(ys), gy + gh - 1)) + oy)
        strip = (int(gx) + ox, int(gy) + oy,
                 int(gx + gw - 1) + ox, int(gy + gh - 1) + oy)
        self.last_arc = {
            "green_center": (gc[0] + ox, gc[1] + oy),
            "gw": gw, "gh": gh,
            "direction": (float(d0[0]), float(d0[1])),
            "green_start": float(gs_), "green_end": float(ge_),
            "gs_full": float(gs_full),
        }
        return {"kind": "arc", "strip": strip, "bar": bar,
                "area": int(area), "fallback": bool(fallback),
                "min_green": int(arc_min),
                "fill": float(fill), "green_start": float(gs_),
                "green_end": float(ge_), "confidence": int(conf),
                "roi": self._roi_for(bar, (h, w, 3)),
                "arc_total": float(total_full),
                "points": [(float(x + ox), float(y + oy))
                           for x, y in points]}

    def _detect_arc(self, frame, region, ox, oy, green):
        """Curved-meter path. The green segment is a roughly square
        chunk at the top of a tall thin arc; find it, trace the arc
        band down from it, and measure the fill along the arc
        (bright = filled, dark = not yet filled). Returns a raw
        dict with kind "arc" (fill and green fractions already
        measured), or None. When the green is lost mid-lock, traces
        from the last known arc instead and marks it fallback."""
        h, w, _ = frame.shape
        gray = cv2.cvtColor(region, cv2.COLOR_BGR2GRAY)
        hsv = cv2.cvtColor(region, cv2.COLOR_BGR2HSV)
        band = self._arc_band_mask(gray, hsv, green)
        band_g = self._arc_band_mask(gray, hsv, green,
                                     include_green=True)
        arc_min = max(ARC_MIN_GREEN_FLOOR,
                      int(ARC_MIN_GREEN_FRAC * w * h))
        n, _labels, stats, _cent = cv2.connectedComponentsWithStats(
            green, connectivity=8)
        if n > 1:
            order = np.argsort(-stats[1:, cv2.CC_STAT_AREA]) + 1
            for idx in order[:3]:
                area = int(stats[idx, cv2.CC_STAT_AREA])
                if area < arc_min:
                    continue
                gx = int(stats[idx, cv2.CC_STAT_LEFT])
                gy = int(stats[idx, cv2.CC_STAT_TOP])
                gw = int(stats[idx, cv2.CC_STAT_WIDTH])
                gh = int(stats[idx, cv2.CC_STAT_HEIGHT])
                if gw < 12 or gh < 12 or gw > 300 or gh > 300:
                    continue
                if not (ARC_MIN_ASPECT <= gw / max(1, gh)
                        <= ARC_MAX_ASPECT):
                    continue
                raw = self._trace_and_measure(
                    frame, region, gray, hsv, green, band, band_g,
                    ox, oy, (gx, gy, gw, gh), area, arc_min, None)
                if raw is not None:
                    return raw
        # Green lost mid-lock: trace from the last known arc.
        if self.locked and self.last_arc is not None:
            la = self.last_arc
            gcx, gcy = la["green_center"]
            rx, ry = gcx - ox, gcy - oy
            if 0 <= rx < region.shape[1] and 0 <= ry < region.shape[0]:
                raw = self._trace_and_measure(
                    frame, region, gray, hsv, green, band, band_g,
                    ox, oy,
                    (int(rx - la["gw"] / 2), int(ry - la["gh"] / 2),
                     la["gw"], la["gh"]), 0, arc_min,
                    la["direction"], fallback=True,
                    gs_ge=(la["green_start"], la["green_end"]))
                if raw is not None:
                    return raw
        return None

    def _measure(self, frame, raw):
        """Fill + green fractions for a raw detection, and its
        confidence. The strip path keeps the proven strip-relative
        coordinates (strip widened 80% each side) so the release
        math and the tuner are unchanged; the fallback path uses
        fractions of the true bar."""
        h, w, _ = frame.shape
        bar = raw["bar"]
        if raw["fallback"]:
            x0, y0, x1, y1 = bar
            gs, ge = GREEN_START, GREEN_END
            conf = 30
        else:
            sx0, sy0, sx1, sy1 = raw["strip"]
            pad_x = int((sx1 - sx0) * 0.8)
            x0 = max(0, sx0 - pad_x)
            x1 = min(w, sx1 + pad_x)
            y0, y1 = sy0, sy1
            gs = (sx0 - x0) / max(1, (x1 - x0))
            ge = (sx1 - x0) / max(1, (x1 - x0))
            conf = 90 + int(10 * min(1.0, raw["area"]
                                     / max(1, 10 * raw["min_green"])))
        slice_ = frame[y0:y1 + 1, x0:x1]
        if slice_.size == 0:
            return None
        gray = cv2.cvtColor(slice_, cv2.COLOR_BGR2GRAY)
        bright = (gray > 150).astype(float)
        col_fill = bright.mean(axis=0)
        fill = float((col_fill > 0.5).sum()) / max(1, len(col_fill))
        raw.update({"fill": fill, "green_start": float(gs),
                    "green_end": float(ge), "confidence": int(conf),
                    "roi": self._roi_for(bar, (h, w, 3))})
        return raw


# -------------------------------------------------------- feedback tuner
class FeedbackTuner:
    """Learns the true release delay from the game's own feedback.

    Same rules as the wired build: after every shot the game flashes
    Excellent / Slightly Early / Slightly Late / Very Early /
    Very Late (Shot Feedback must be ON). "Early" means we released
    too soon (release later next time, smaller offset); "Late" means
    too late (bigger offset). "Very" verdicts move double. If OCR is
    not installed the tuner logs "unread" and the offset stays where
    you set it by hand.
    """

    def __init__(self):
        self.ocr = pytesseract  # None if not installed

    def read(self, frame):
        """Read the feedback verdict out of one frame, or None."""
        if self.ocr is None:
            return None
        h, w, _ = frame.shape
        x0, y0, x1, y1 = (int(FEEDBACK_BOX[0] * w), int(FEEDBACK_BOX[1] * h),
                         int(FEEDBACK_BOX[2] * w), int(FEEDBACK_BOX[3] * h))
        crop = frame[y0:y1, x0:x1]
        text = self.ocr.image_to_string(crop, config="--psm 7").lower()
        for verdict in ("very early", "slightly early", "early",
                        "excellent",
                        "very late", "slightly late", "late"):
            if verdict in text:
                return verdict
        return None

    def adjust(self, verdict, offset_ms):
        """Nudge the release offset from one verdict. Returns new offset."""
        if verdict is None or verdict == "excellent":
            return offset_ms
        step = TUNE_STEP_MS * (2 if verdict.startswith("very") else 1)
        if "early" in verdict:
            return max(OFFSET_MIN_MS, offset_ms - step)
        if "late" in verdict:
            return min(OFFSET_MAX_MS, offset_ms + step)
        return offset_ms


# ------------------------------------------------------- demo frame maker
class DemoFrame:
    """Draws a fake 2K-style meter bar so the real MeterFinder can
    run on it in demo mode. Bar with a white fill that sweeps left
    to right and a darker green strip for the green zone (drawn on
    top of the fill, as in the real meter)."""

    WIDTH, HEIGHT = 960, 540

    def __init__(self):
        self.fill = 0.0  # 0.0-1.0, advanced by the vision loop

    def frame(self):
        img = np.zeros((self.HEIGHT, self.WIDTH, 3), dtype=np.uint8)
        img[:] = (16, 18, 22)  # near-black backdrop
        # Bar geometry. The bar sits in the lower half of the
        # frame (centre y 320 of 540) so the finder's shape prior
        # accepts it, exactly as a real meter would sit.
        bx0, bx1 = 180, 780
        by0, by1 = 300, 340
        img[by0:by1, bx0:bx1] = (48, 48, 48)  # dark bar
        # White fill up to the current fill level.
        fx = int(bx0 + self.fill * (bx1 - bx0))
        if fx > bx0:
            img[by0:by1, bx0:fx] = (240, 240, 240)
        # Green strip (the green zone) on top, middle band of the bar.
        gx0 = int(bx0 + GREEN_START * (bx1 - bx0))
        gx1 = int(bx0 + GREEN_END * (bx1 - bx0))
        img[by0 + 12:by1 - 12, gx0:gx1] = (0, 200, 90)
        return img


# ------------------------------------------------------------ gamepads
# pygame joystick button index -> vgamepad XUSB button. The shoot
# button (index 2, X) is NOT in this map: it is held and released
# by the vision, never forwarded raw.
_PYGAME_TO_XUSB = None  # built lazily once vgamepad is available


def _build_button_map():
    return {
        0: vg.XUSB_BUTTON.XUSB_GAMEPAD_A,
        1: vg.XUSB_BUTTON.XUSB_GAMEPAD_B,
        3: vg.XUSB_BUTTON.XUSB_GAMEPAD_Y,
        4: vg.XUSB_BUTTON.XUSB_GAMEPAD_LEFT_SHOULDER,
        5: vg.XUSB_BUTTON.XUSB_GAMEPAD_RIGHT_SHOULDER,
        6: vg.XUSB_BUTTON.XUSB_GAMEPAD_BACK,
        7: vg.XUSB_BUTTON.XUSB_GAMEPAD_START,
        8: vg.XUSB_BUTTON.XUSB_GAMEPAD_LEFT_THUMB,
        9: vg.XUSB_BUTTON.XUSB_GAMEPAD_RIGHT_THUMB,
        10: vg.XUSB_BUTTON.XUSB_GAMEPAD_GUIDE,
    }


class VirtualPad:
    """The virtual Xbox 360 controller, via vgamepad / ViGEmBus.

    Every state change must be followed by update() -- vgamepad only
    sends the report to the system on update(). All methods are
    safe to call from any thread (callers hold the pad lock).
    """

    def __init__(self):
        self.pad = vg.VX360Gamepad()  # connects on creation
        self._buttons = _build_button_map()
        self._prev_dpad = (0, 0)

    def press_shoot(self):
        self.pad.press_button(button=vg.XUSB_BUTTON.XUSB_GAMEPAD_X)
        self.pad.update()

    def release_shoot(self):
        self.pad.release_button(button=vg.XUSB_BUTTON.XUSB_GAMEPAD_X)
        self.pad.update()

    def set_button(self, pygame_index, pressed):
        btn = self._buttons.get(pygame_index)
        if btn is None:
            return
        if pressed:
            self.pad.press_button(button=btn)
        else:
            self.pad.release_button(button=btn)
        self.pad.update()

    def set_hat(self, hat):
        """D-pad hat (x, y) from pygame -> DPAD buttons."""
        x, y = hat
        want = {
            vg.XUSB_BUTTON.XUSB_GAMEPAD_DPAD_UP: y == 1,
            vg.XUSB_BUTTON.XUSB_GAMEPAD_DPAD_DOWN: y == -1,
            vg.XUSB_BUTTON.XUSB_GAMEPAD_DPAD_LEFT: x == -1,
            vg.XUSB_BUTTON.XUSB_GAMEPAD_DPAD_RIGHT: x == 1,
        }
        prev = self._prev_dpad
        prev_want = {
            vg.XUSB_BUTTON.XUSB_GAMEPAD_DPAD_UP: prev[1] == 1,
            vg.XUSB_BUTTON.XUSB_GAMEPAD_DPAD_DOWN: prev[1] == -1,
            vg.XUSB_BUTTON.XUSB_GAMEPAD_DPAD_LEFT: prev[0] == -1,
            vg.XUSB_BUTTON.XUSB_GAMEPAD_DPAD_RIGHT: prev[0] == 1,
        }
        changed = False
        for btn, state in want.items():
            if state != prev_want[btn]:
                if state:
                    self.pad.press_button(button=btn)
                else:
                    self.pad.release_button(button=btn)
                changed = True
        if changed:
            self.pad.update()
        self._prev_dpad = (x, y)

    def set_axes(self, lx, ly, lt, rx, ry, rt):
        """Sticks -1..1 (pygame: up is -1, so Y is inverted here),
        triggers -1..1 at rest (mapped to 0..1)."""
        dz = 0.08

        def dead(v):
            return 0.0 if abs(v) < dz else v

        self.pad.left_joystick_float(
            x_value_float=dead(lx), y_value_float=dead(-ly))
        self.pad.right_joystick_float(
            x_value_float=dead(rx), y_value_float=dead(-ry))
        self.pad.left_trigger_float(value_float=max(0.0, (lt + 1.0) / 2.0))
        self.pad.right_trigger_float(value_float=max(0.0, (rt + 1.0) / 2.0))
        self.pad.update()

    def release_all(self):
        try:
            self.pad.reset()
            self.pad.update()
        except Exception:
            pass

    def close(self):
        self.release_all()


class FakePad:
    """Demo-mode stand-in: records what the real pad would do, so
    the hold -> watch -> release cycle can be exercised with no
    hardware. Nothing here touches a real controller."""

    def __init__(self):
        self.shoot_held = False
        self.log = []

    def press_shoot(self):
        self.shoot_held = True
        self.log.append("press X")

    def release_shoot(self):
        self.shoot_held = False
        self.log.append("release X")

    def set_button(self, *a):
        pass

    def set_hat(self, *a):
        pass

    def set_axes(self, *a):
        pass

    def release_all(self):
        self.shoot_held = False
        self.log.append("release all")

    def close(self):
        self.release_all()


# ------------------------------------------------------------- shared state
class State:
    """Everything the threads and the UI share, behind one lock."""

    def __init__(self):
        self.lock = threading.Lock()
        self.running = False      # vision + relay threads active
        self.armed = False        # vision controls the shoot release
        self.holding = False      # virtual X currently held
        self.hold_started = 0.0
        self.fill = 0.0
        self.green_start, self.green_end = GREEN_START, GREEN_END
        self.meter_visible = False
        self.fill_speed = 1.0 / 0.6  # guess: meter fills in ~0.6 s
        self.fps = 0.0
        self.status = "Stopped"
        self.offset_ms = RELEASE_EARLY_MS
        self.shots = []           # list of dicts, newest last (max 8)
        self.shot_count = 0
        self.demo = False
        # Detection state, copied from MeterFinder every frame:
        # "searching" | "locked" | "fallback", 0-100, frames held.
        self.det_state = "searching"
        self.det_confidence = 0
        self.det_locked_frames = 0
        self.snapshots_saved = 0  # release snapshots written, this run
        self.demo_shot = False    # a simulated shot is sweeping
        self.missing = []         # human-readable missing-dependency notes
        self.checks = {}          # checklist name -> (state, note)
        self.warn_multi_pad = False

    def snapshot(self):
        with self.lock:
            return {
                "running": self.running, "armed": self.armed,
                "holding": self.holding, "fill": self.fill,
                "green_start": self.green_start,
                "green_end": self.green_end,
                "meter_visible": self.meter_visible,
                "fps": self.fps, "status": self.status,
                "offset_ms": self.offset_ms,
                "shots": list(self.shots),
                "demo": self.demo, "missing": list(self.missing),
                "checks": dict(self.checks),
                "warn_multi_pad": self.warn_multi_pad,
                "det_state": self.det_state,
                "det_confidence": self.det_confidence,
                "det_locked_frames": self.det_locked_frames,
                "snapshots_saved": self.snapshots_saved,
            }


def _dashed_rect(img, x0, y0, x1, y1, color, dash=12):
    """Outline a rectangle with dashed edges (used for the fallback
    band in release snapshots)."""
    for x in range(x0, x1, dash * 2):
        cv2.line(img, (x, y0), (min(x + dash, x1), y0), color, 2)
        cv2.line(img, (x, y1), (min(x + dash, x1), y1), color, 2)
    for y in range(y0, y1, dash * 2):
        cv2.line(img, (x0, y), (x0, min(y + dash, y1)), color, 2)
        cv2.line(img, (x1, y), (x1, min(y + dash, y1)), color, 2)


# -------------------------------------------------------------- the app core
class Greenlight:
    """Owns the pad, the threads and the shot logic. The UI is a
    thin view over State; all decisions live here."""

    def __init__(self, state):
        self.state = state
        self.pad = None
        self.pad_lock = threading.Lock()
        self._stop = threading.Event()
        self._threads = []
        self.finder = MeterFinder() if (cv2 is not None and np is not None) else None
        self.tuner = FeedbackTuner()
        self.demo_frame = DemoFrame() if np is not None else None
        self._log_file = os.path.join(
            os.path.dirname(os.path.abspath(__file__)), SHOT_LOG)
        self._vision_thread = None
        self._relay_thread = None
        self._sct = None  # persistent mss screen-capture handle
        self._real_joy = None
        self._prev_shoot = False
        self._prev_buttons = {}
        self._prev_axes = None
        self._prev_hat = (0, 0)

    # ---------------------------------------------------------- lifecycle
    def start(self):
        """Start vision + relay. Safe to call twice (no-op the 2nd)."""
        with self.state.lock:
            if self.state.running:
                return
            self.state.running = True
            self.state.status = "Watching..."
        self._stop.clear()
        self._vision_thread = threading.Thread(
            target=self._vision_loop, name="vision", daemon=True)
        self._vision_thread.start()
        if not self.state.demo:
            self._relay_thread = threading.Thread(
                target=self._relay_loop, name="relay", daemon=True)
            self._relay_thread.start()
        self._refresh_checks()

    def stop(self):
        with self.state.lock:
            self.state.running = False
            self.state.status = "Stopped"
        self._stop.set()
        self._release_all("stopped")

    def arm(self, armed):
        with self.state.lock:
            self.state.armed = armed
            self.state.status = ("Armed — vision controls the release"
                                 if armed else
                                 "Disarmed — X passes straight through")
        if not armed:
            self._release_all("disarmed")

    # ---------------------------------------------------------- pad safety
    def _release_all(self, why):
        """Release the virtual shoot button, whatever the state is.
        Called on stop, disarm, safety timeout, exit and crash path.
        Never raises."""
        with self.pad_lock:
            if self.pad is not None:
                try:
                    self.pad.release_all()
                except Exception:
                    pass
        with self.state.lock:
            if self.state.holding:
                self.state.holding = False
                self.state.status = f"Released ({why})"

    def _press_shoot(self):
        with self.pad_lock:
            if self.pad is not None:
                self.pad.press_shoot()
        with self.state.lock:
            self.state.holding = True
            self.state.hold_started = time.time()
            self.state.status = "Holding — waiting for green..."

    def _release_shoot(self, why):
        with self.pad_lock:
            if self.pad is not None:
                self.pad.release_shoot()
        with self.state.lock:
            self.state.holding = False
            self.state.status = why

    # ---------------------------------------------------------- checklist
    def _refresh_checks(self):
        """Setup checklist. HidHide cannot be detected by software,
        so it is always a manual step -- the UI says exactly what
        to do. The virtual pad counts as one controller in Windows,
        so the multi-pad warning only fires for extra REAL pads:
        the virtual pad presents as an "Xbox 360 Controller", real
        Series/One pads do not."""
        checks = {}
        if self.pad is not None and not isinstance(self.pad, FakePad):
            checks["virtual_pad"] = ("ok", "Virtual controller connected")
        elif self.state.demo:
            checks["virtual_pad"] = ("off", "Demo mode — no virtual pad")
        else:
            checks["virtual_pad"] = ("off", "Virtual pad missing — "
                                     "pip install vgamepad")
        if self.state.demo:
            checks["real_pad"] = ("off", "Demo mode — simulated input")
        elif self._real_joy is not None:
            checks["real_pad"] = ("ok", "Real controller found")
        else:
            checks["real_pad"] = ("off", "No real controller found — "
                                  "plug the Xbox pad into the PC")
        checks["hidhide"] = ("warn", "HidHide: hide the real controller, "
                             "allow only GREENLIGHT (manual step)")
        if win32gui is not None:
            found = self._find_xbox_window()
            checks["xbox_app"] = (("ok", "Xbox app window found") if found
                                  else ("warn", "Xbox app window not seen "
                                        "— open the Xbox app fullscreen"))
        else:
            checks["xbox_app"] = ("warn", "Xbox app window: check manually "
                                  "(pywin32 not installed)")
        if self.tuner.ocr is not None:
            checks["ocr"] = ("ok", "Feedback reading on (Tesseract)")
        else:
            checks["ocr"] = ("warn", "Feedback tuning manual — "
                             "install Tesseract for auto-tune")
        with self.state.lock:
            self.state.checks = checks

    @staticmethod
    def _find_xbox_window():
        try:
            found = []

            def _cb(hwnd, _):
                try:
                    title = win32gui.GetWindowText(hwnd) or ""
                except Exception:
                    return True
                if "xbox" in title.lower():
                    found.append(title)
                return True

            win32gui.EnumWindows(_cb, None)
            return bool(found)
        except Exception:
            return False

    # ---------------------------------------------------------- vision loop
    def _grab_frame(self):
        """One frame from the screen (real mode) or the simulator
        (demo mode). Returns a BGR numpy frame, or None."""
        if self.state.demo:
            if self.demo_frame is None:
                return None
            return self.demo_frame.frame()
        if mss is None or self.finder is None:
            return None
        try:
            # One persistent mss handle: opening a new one per frame
            # would cost a connection setup on every single frame.
            if self._sct is None:
                self._sct = mss.mss()
            mon = self._sct.monitors[1]  # primary monitor
            shot = self._sct.grab(mon)
            frame = np.array(shot)  # BGRA
            frame = cv2.cvtColor(frame, cv2.COLOR_BGRA2BGR)
        except Exception:
            return None
        # No downscale (2026-12-10): the live loop used to shrink
        # 1920x1080 to 1280x720 "for speed", but the arc meter's
        # green tip is only ~21x27 px at full res. At 720p the
        # measured fill capped at ~0.80, below the ~0.88 green
        # centre, so live never released even though the replay
        # harness (full res, no downscale) released dead-on from
        # the same footage. Keep full res; the ROI lock shrinks
        # the search region after the first lock.
        return frame

    def _vision_loop(self):
        prev_t = time.time()
        fps_ema = 0.0
        while not self._stop.is_set():
            loop_t = time.time()
            frame = self._grab_frame()
            if frame is None:
                time.sleep(0.05)
                continue

            # In demo mode the fill sweeps while a simulated shot runs,
            # and eases back to empty between shots. Time-based, not
            # per-iteration, so the sweep takes ~0.6 s at any fps.
            if self.state.demo:
                now_d = time.time()
                dt_d = max(0.0, now_d - getattr(self, "_demo_t", now_d))
                self._demo_t = now_d
                if self.state.demo_shot:
                    self.demo_frame.fill = min(
                        1.0, self.demo_frame.fill + dt_d / 0.6)
                else:
                    self.demo_frame.fill = max(
                        0.0, self.demo_frame.fill - dt_d / 0.3)

            reading = self.finder.read(frame) if self.finder else None
            # Sync the detection state into State every frame, so
            # the UI pill and the replay harness see it even when
            # this frame produced no reading.
            if self.finder is not None:
                with self.state.lock:
                    self.state.det_state = self.finder.state_str
                    self.state.det_confidence = self.finder.confidence
                    self.state.det_locked_frames = self.finder.locked_frames
            with self.state.lock:
                holding = self.state.holding
                offset_ms = self.state.offset_ms
                armed = self.state.armed
            if reading is None:
                with self.state.lock:
                    self.state.meter_visible = False
                    self.state.fill = 0.0
                # Meter vanished mid-hold: safety release.
                if holding and time.time() - self.state.hold_started > SAFETY_MS / 1000.0:
                    self._release_shoot("Safety release (meter lost)")
                time.sleep(0.01)
                continue

            fill = reading["fill"]
            gs = reading["green_start"]
            ge = reading["green_end"]
            fb = bool(reading["fallback"])
            now = time.time()
            dt = max(1e-3, now - prev_t)
            with self.state.lock:
                prev_fill = getattr(self, "_prev_fill", fill)
                speed = (fill - prev_fill) / dt
                if 0 < speed < 5:  # sane range; ignore wild jumps
                    self.state.fill_speed = (0.7 * self.state.fill_speed
                                             + 0.3 * speed)
                self._prev_fill = fill
                self.state.fill = fill
                self.state.green_start, self.state.green_end = gs, ge
                self.state.meter_visible = True
                fill_speed = self.state.fill_speed
            prev_t = now

            if holding and armed:
                target = (gs + ge) / 2
                release_at = target - fill_speed * (offset_ms / 1000.0)
                if fill >= release_at:
                    self._release_shoot("Released at green"
                                        + (" (fallback)" if fb else ""))
                    self._finish_shot(fill, frame, fallback=fb,
                                      reading=reading)
            elif holding:
                # Holding but disarmed mid-shot: let go at once.
                self._release_shoot("Released (disarmed)")

            # FPS (EMA).
            fps_ema = 0.9 * fps_ema + 0.1 * (1.0 / max(1e-3, time.time() - loop_t)) \
                if fps_ema else 1.0 / max(1e-3, time.time() - loop_t)
            with self.state.lock:
                self.state.fps = fps_ema
            # ~60 fps target; the loop itself is the timing budget.
            time.sleep(0.005)

    def _save_release_snapshot(self, frame, fill_at_release, reading=None):
        """Save the exact frame the release was decided on: ROI box,
        bar box, green strip boxed, fill edge marked, and the
        confidence / fallback state in the label. This is the
        validation tool: open the PNG after a gym session and you
        can SEE whether the fill line sat inside the green box at
        the moment of release, instead of trusting the log alone.
        A fallback release draws its guessed band dashed in red
        with a "fallback - unverified" label, so it can never be
        mistaken for a confident green. Kept to the newest
        SNAPSHOT_KEEP shots. Never raises."""
        if cv2 is None or np is None or frame is None:
            return
        try:
            snap_dir = os.path.join(
                os.path.dirname(os.path.abspath(__file__)), SNAPSHOT_DIR)
            os.makedirs(snap_dir, exist_ok=True)
            img = frame.copy()
            h, w, _ = img.shape
            conf = 0
            state_txt = "unknown"
            fb = False
            if reading is not None:
                conf = reading.get("confidence", 0)
                fb = bool(reading.get("fallback"))
                state_txt = "FALLBACK" if fb else "LOCKED"
                # ROI box (thin cyan) -- where the finder looked.
                roi = reading.get("roi")
                if roi is not None:
                    rx0, ry0, rx1, ry1 = roi
                    cv2.rectangle(img, (max(0, rx0), max(0, ry0)),
                                  (min(w - 1, rx1), min(h - 1, ry1)),
                                  (255, 255, 0), 1)
                    cv2.putText(img, "ROI", (max(0, rx0) + 4,
                                             max(0, ry0) + 14),
                                cv2.FONT_HERSHEY_SIMPLEX, 0.5,
                                (255, 255, 0), 1, cv2.LINE_AA)
                # Bar box (white) and green strip box (white).
                bar = reading.get("bar")
                strip = reading.get("strip")
                if bar is not None:
                    cv2.rectangle(img, (bar[0], bar[1]),
                                  (bar[2], bar[3]), (255, 255, 255), 2)
                if strip is not None:
                    cv2.rectangle(img, (strip[0], strip[1]),
                                  (strip[2], strip[3]),
                                  (255, 255, 255), 2)
                # Fill edge: for a flat bar a vertical orange line
                # in the release coordinate system; for an arc, an
                # orange dot on the traced arc at the fill front.
                pts = reading.get("points")
                if pts:
                    for a, b in zip(pts, pts[1:]):
                        cv2.line(img, (int(a[0]), int(a[1])),
                                 (int(b[0]), int(b[1])),
                                 (255, 255, 255), 2)
                    total_full = reading.get("arc_total") or 0.0
                    if total_full > 0:
                        # Walk the trace back from the bottom tip.
                        want = fill_at_release * total_full
                        acc = 0.0
                        dot = pts[-1]
                        for k in range(len(pts) - 1, 0, -1):
                            seg = float(np.hypot(
                                pts[k][0] - pts[k - 1][0],
                                pts[k][1] - pts[k - 1][1]))
                            if acc + seg >= want:
                                f = (want - acc) / max(1e-6, seg)
                                dot = (pts[k][0] + f * (pts[k - 1][0]
                                                        - pts[k][0]),
                                       pts[k][1] + f * (pts[k - 1][1]
                                                        - pts[k][1]))
                                break
                            acc += seg
                        else:
                            dot = pts[0]
                        cv2.circle(img, (int(dot[0]), int(dot[1])),
                                   7, (0, 165, 255), -1)
                    if fb and strip is not None:
                        # Arc fallback: the green is gone, so its
                        # last-known box is dashed red + labelled.
                        _dashed_rect(img, strip[0], strip[1],
                                     strip[2], strip[3], (0, 0, 255))
                        cv2.putText(img, "fallback - unverified",
                                    (strip[0], max(16, strip[1] - 8)),
                                    cv2.FONT_HERSHEY_SIMPLEX, 0.6,
                                    (0, 0, 255), 2, cv2.LINE_AA)
                elif fb and bar is not None:
                    lx0, lx1, ly0, ly1 = bar[0], bar[2], bar[1], bar[3]
                    fx = int(lx0 + fill_at_release * max(1, lx1 - lx0))
                    cv2.line(img, (fx, max(0, ly0 - 12)),
                             (fx, min(h, ly1 + 12)), (0, 165, 255), 2)
                elif strip is not None:
                    sx0, sy0, sx1, sy1 = strip
                    pad_x = int((sx1 - sx0) * 0.8)
                    lx0 = max(0, sx0 - pad_x)
                    lx1 = min(w, sx1 + pad_x)
                    ly0, ly1 = sy0, sy1
                    fx = int(lx0 + fill_at_release * max(1, lx1 - lx0))
                    cv2.line(img, (fx, max(0, ly0 - 12)),
                             (fx, min(h, ly1 + 12)), (0, 165, 255), 2)
                if fb and bar is not None and not pts:
                    # Dashed red fallback band + label (flat bar
                    # only; an arc fallback draws its band dashed
                    # below via the arc polyline instead).
                    lx0, lx1, ly0, ly1 = bar[0], bar[2], bar[1], bar[3]
                    gx0 = int(lx0 + GREEN_START * (lx1 - lx0))
                    gx1 = int(lx0 + GREEN_END * (lx1 - lx0))
                    _dashed_rect(img, gx0, ly0, gx1, ly1, (0, 0, 255))
                    cv2.putText(img, "fallback - unverified",
                                (gx0, max(16, ly0 - 8)),
                                cv2.FONT_HERSHEY_SIMPLEX, 0.6,
                                (0, 0, 255), 2, cv2.LINE_AA)
            else:
                # No reading supplied: keep the old behaviour and
                # re-detect the green strip in this frame so the
                # snapshot still shows something.
                hsv = cv2.cvtColor(frame, cv2.COLOR_BGR2HSV)
                green = cv2.inRange(hsv, np.array([35, 80, 80]),
                                    np.array([85, 255, 255]))
                ys, xs = np.where(green > 0)
                if len(xs) >= 20:
                    x0, x1 = int(xs.min()), int(xs.max())
                    y0, y1 = int(ys.min()), int(ys.max())
                    pad_x = int((x1 - x0) * 0.8)
                    bx0 = max(0, x0 - pad_x)
                    bx1 = min(w, x1 + pad_x)
                    cv2.rectangle(img, (x0, y0), (x1, y1),
                                  (255, 255, 255), 2)
                    fx = int(bx0 + fill_at_release * max(1, bx1 - bx0))
                    cv2.line(img, (fx, max(0, y0 - 12)),
                             (fx, min(h, y1 + 12)), (0, 165, 255), 2)
            with self.state.lock:
                # Runs before _finish_shot increments the count, so
                # this shot's number is count + 1 (matches the log).
                n = self.state.shot_count + 1
                off = self.state.offset_ms
            label = (f"shot {n}  fill {fill_at_release:.2f}  "
                     f"offset {off} ms  conf {conf}%  {state_txt}")
            cv2.putText(img, label, (12, 28),
                        cv2.FONT_HERSHEY_SIMPLEX, 0.8, (0, 255, 0), 2,
                        cv2.LINE_AA)
            cv2.imwrite(os.path.join(snap_dir, f"shot-{n:03d}.png"), img)
            with self.state.lock:
                self.state.snapshots_saved += 1
            snaps = sorted(os.listdir(snap_dir))
            for old in snaps[:-SNAPSHOT_KEEP]:
                try:
                    os.remove(os.path.join(snap_dir, old))
                except Exception:
                    pass
        except Exception:
            pass

    def _finish_shot(self, fill_at_release, frame, fallback=False,
                     reading=None):
        """After a release: read the feedback, tune the offset, log.
        A fallback release is marked as one everywhere -- in the
        shot entry, the CSV and the UI -- so it is never mistaken
        for a confident green."""
        # Snapshot first: `frame` is the release frame, before the
        # 0.8 s wait for the feedback words below.
        self._save_release_snapshot(frame, fill_at_release, reading)
        with self.state.lock:
            self.state.demo_shot = False
        verdict = None
        if self.state.demo:
            # Simulated verdict: how close was the release to green
            # center? (Demo only -- clearly labelled in the log.)
            center = (self.state.green_start + self.state.green_end) / 2
            err = fill_at_release - center
            if abs(err) < 0.03:
                verdict = "excellent"
            elif err < 0:
                verdict = "slightly early"
            else:
                verdict = "slightly late"
            verdict += " (demo)"
        else:
            time.sleep(0.8)  # let the feedback words appear
            frame2 = self._grab_frame()
            if frame2 is not None:
                verdict = self.tuner.read(frame2)
        with self.state.lock:
            base = (verdict or "").replace(" (demo)", "")
            new_offset = self.tuner.adjust(base, self.state.offset_ms)
            self.state.offset_ms = new_offset
            self.state.shot_count += 1
            display = ((verdict or "unread")
                       + (" (fallback)" if fallback else ""))
            entry = {"n": self.state.shot_count,
                     "fill": round(fill_at_release, 3),
                     "verdict": display,
                     "offset": new_offset,
                     "fallback": fallback}
            self.state.shots.append(entry)
            self.state.shots = self.state.shots[-8:]
            self.state.status = f"Shot {entry['n']}: {display} " \
                                f"(offset now {new_offset} ms)"
        try:
            write_header = not os.path.exists(self._log_file)
            with open(self._log_file, "a", newline="") as f:
                w = csv.writer(f)
                if write_header:
                    w.writerow(["shot", "fill_at_release", "verdict",
                                "offset_ms", "fallback"])
                w.writerow([entry["n"], entry["fill"], entry["verdict"],
                            entry["offset"],
                            1 if entry["fallback"] else 0])
        except Exception:
            pass
        time.sleep(0.3)  # let the shot resolve before re-arming

    # ---------------------------------------------------------- relay loop
    def _relay_loop(self):
        """Polls the real controller at ~500 Hz and forwards
        everything except the shoot button. The shoot button's
        rising edge (while armed) presses virtual X and hands the
        release decision to the vision loop."""
        if pygame is None:
            return
        try:
            pygame.init()
            pygame.joystick.init()
            if pygame.joystick.get_count() == 0:
                with self.state.lock:
                    self.state.status = "No real controller found"
                return
            # Pick the real pad: the virtual pad presents as an
            # "Xbox 360 Controller"; a real Series/One pad does not.
            # (If the real pad IS a 360 pad, this picks the first
            # one -- see README.)
            joy = None
            real_names = []
            for i in range(pygame.joystick.get_count()):
                j = pygame.joystick.Joystick(i)
                name = j.get_name() or ""
                if "360" not in name:
                    real_names.append(name)
                    if joy is None:
                        joy = j
            if joy is None:
                joy = pygame.joystick.Joystick(0)
            joy.init()
            self._real_joy = joy
            with self.state.lock:
                self.state.warn_multi_pad = len(real_names) > 1
            self._refresh_checks()
        except Exception:
            with self.state.lock:
                self.state.status = "Controller init failed"
            return

        period = 1.0 / RELAY_HZ
        while not self._stop.is_set():
            t0 = time.time()
            try:
                pygame.event.pump()
                shoot = bool(joy.get_button(SHOOT_BUTTON_INDEX))
                with self.state.lock:
                    armed = self.state.armed
                    holding = self.state.holding
                    hold_started = self.state.hold_started
                # Safety watchdog: never hold longer than SAFETY_MS.
                if holding and (time.time() - hold_started) > SAFETY_MS / 1000.0:
                    self._release_shoot("Safety release (900 ms)")
                    holding = False
                # Shoot button rising edge.
                if shoot and not self._prev_shoot:
                    if armed:
                        self._press_shoot()
                    else:
                        with self.pad_lock:
                            if self.pad is not None:
                                self.pad.set_button(SHOOT_BUTTON_INDEX, True)
                # Shoot button falling edge: only forward it when we
                # are NOT holding for the vision (pass-through mode).
                if not shoot and self._prev_shoot and not holding:
                    with self.pad_lock:
                        if self.pad is not None:
                            self.pad.set_button(SHOOT_BUTTON_INDEX, False)
                self._prev_shoot = shoot
                # Forward every other button on change.
                for idx in range(joy.get_numbuttons()):
                    if idx == SHOOT_BUTTON_INDEX:
                        continue
                    pressed = bool(joy.get_button(idx))
                    if self._prev_buttons.get(idx) != pressed:
                        self._prev_buttons[idx] = pressed
                        with self.pad_lock:
                            if self.pad is not None:
                                self.pad.set_button(idx, pressed)
                # Forward the D-pad hat on change.
                try:
                    hat = joy.get_hat(0)
                except Exception:
                    hat = (0, 0)
                if hat != self._prev_hat:
                    self._prev_hat = hat
                    with self.pad_lock:
                        if self.pad is not None:
                            self.pad.set_hat(hat)
                # Forward sticks + triggers.
                try:
                    axes = tuple(joy.get_axis(a)
                                 for a in range(joy.get_numaxes()))
                except Exception:
                    axes = ()
                if len(axes) >= 6 and axes != self._prev_axes:
                    self._prev_axes = axes
                    with self.pad_lock:
                        if self.pad is not None:
                            self.pad.set_axes(*axes[:6])
            except Exception:
                # Controller lost mid-game: let go of everything.
                self._release_all("controller lost")
                time.sleep(0.5)
            dt = time.time() - t0
            if dt < period:
                time.sleep(period - dt)

    # ---------------------------------------------------------- demo shot
    def simulate_shot(self):
        """Demo mode only: run one full hold -> watch -> release
        cycle against the simulated meter."""
        if not self.state.demo:
            return
        with self.state.lock:
            if not self.state.armed or self.state.holding:
                return
            self.state.demo_shot = True
        if self.demo_frame is not None:
            self.demo_frame.fill = 0.0
        self._press_shoot()


# ------------------------------------------------------------ demo detection
def detect_mode(state):
    """Decide real vs demo. Demo if the virtual pad cannot be
    created (no vgamepad / no ViGEmBus driver) or pygame is
    missing. Returns (pad, missing_notes)."""
    missing = []
    pad = None
    if vg is None:
        missing.append("vgamepad not installed — pip install vgamepad "
                       "(installs the ViGEmBus driver)")
    elif cv2 is None or np is None:
        missing.append("opencv-python / numpy missing — "
                       "pip install opencv-python numpy")
    else:
        try:
            pad = VirtualPad()
        except Exception as exc:  # no driver, no perms, wrong platform
            missing.append(f"virtual pad could not start ({exc}) — "
                           "install vgamepad / the ViGEmBus driver")
            pad = None
    if pad is None:
        if pygame is None:
            missing.append("pygame not installed — pip install pygame")
        state.demo = True
        state.missing = missing
        return FakePad(), missing
    if pygame is None:
        missing.append("pygame not installed — pip install pygame "
                       "(real-controller relay needs it)")
        state.demo = True
        state.missing = missing
        return FakePad(), missing
    if mss is None:
        missing.append("mss not installed — pip install mss "
                       "(screen capture needs it)")
        state.demo = True
        state.missing = missing
        return FakePad(), missing
    state.demo = False
    state.missing = []
    return pad, []


# ---------------------------------------------------------------------- UI
class GreenlightApp:
    """One window, one job: arm it, watch the meter, read the log.
    Nothing here that does not earn its space."""

    def __init__(self, core, state):
        self.core = core
        self.state = state
        ctk.set_appearance_mode("dark")
        ctk.set_default_color_theme("green")
        self.root = ctk.CTk()
        self.root.title("GREENLIGHT — Auto-Green for NBA 2K27 "
                        f"(Virtual Controller) — v{APP_VERSION}")
        self.root.geometry("980x820")
        self.root.minsize(860, 740)
        self.root.configure(fg_color=BG)
        self.root.protocol("WM_DELETE_WINDOW", self._on_close)

        self._shot_labels = []
        self._check_labels = {}
        self._build()
        self._refresh_ui()

    # ------------------------------------------------------------ layout
    def _build(self):
        snap = self.state.snapshot()

        # Demo banner (only in demo mode).
        if snap["demo"]:
            banner = ctk.CTkLabel(
                self.root, text="DEMO MODE — no virtual controller / "
                "hardware connected. Simulated meter only.",
                fg_color=AMBER, text_color="#000000",
                font=ctk.CTkFont(size=13, weight="bold"),
                corner_radius=0)
            banner.pack(fill="x", padx=0, pady=0)

        # Header: name + armed pill.
        header = ctk.CTkFrame(self.root, fg_color=BG)
        header.pack(fill="x", padx=16, pady=(12, 0))
        title = ctk.CTkLabel(header, text="GREENLIGHT",
                             font=ctk.CTkFont(size=30, weight="bold"),
                             text_color=GREEN)
        title.pack(side="left")
        sub = ctk.CTkLabel(header,
                           text="Auto-Green for NBA 2K27 · Virtual Controller"
                                f" · v{APP_VERSION}",
                           font=ctk.CTkFont(size=13), text_color=MUTED)
        sub.pack(side="left", padx=(10, 0), pady=(10, 0))
        self.pill = ctk.CTkLabel(header, text="DISARMED",
                                 font=ctk.CTkFont(size=15, weight="bold"),
                                 fg_color=PANEL2, text_color=MUTED,
                                 corner_radius=14, width=130, height=34)
        self.pill.pack(side="right")

        warn = ctk.CTkLabel(
            self.root,
            text="Offline MyCareer / MyCourt only — automated input "
                 "online can get an account flagged.",
            font=ctk.CTkFont(size=13, weight="bold"), text_color=AMBER)
        warn.pack(fill="x", padx=16, pady=(4, 0))

        if snap["missing"]:
            miss = ctk.CTkLabel(
                self.root, text="Missing: " + "  ·  ".join(snap["missing"]),
                font=ctk.CTkFont(size=12), text_color=AMBER,
                wraplength=940, justify="left")
            miss.pack(fill="x", padx=16, pady=(4, 0))

        # Live meter panel.
        meter_frame = ctk.CTkFrame(self.root, fg_color=PANEL,
                                   corner_radius=12)
        meter_frame.pack(fill="x", padx=16, pady=(10, 0))
        self.meter_canvas = ctk.CTkCanvas(
            meter_frame, height=86, bg=PANEL, highlightthickness=0)
        self.meter_canvas.pack(fill="x", padx=10, pady=(10, 0))
        meter_bottom = ctk.CTkFrame(meter_frame, fg_color=PANEL)
        meter_bottom.pack(fill="x", padx=10, pady=(2, 4))
        # Detection row: one compact line under the meter bar.
        det_row = ctk.CTkFrame(meter_frame, fg_color=PANEL)
        det_row.pack(fill="x", padx=10, pady=(0, 10))
        self.det_pill = ctk.CTkLabel(
            det_row, text="SEARCHING",
            font=ctk.CTkFont(size=13, weight="bold"),
            fg_color=AMBER, text_color="#000000",
            corner_radius=10, width=110, height=26)
        self.det_pill.pack(side="left", padx=(2, 12))
        self.det_conf = ctk.CTkLabel(
            det_row, text="Confidence —",
            font=ctk.CTkFont(size=13), text_color=TEXT)
        self.det_conf.pack(side="left", padx=(0, 16))
        self.det_locked = ctk.CTkLabel(
            det_row, text="Locked 0 frames",
            font=ctk.CTkFont(size=13), text_color=MUTED)
        self.det_locked.pack(side="left", padx=(0, 16))
        self.det_snaps = ctk.CTkLabel(
            det_row, text="Snapshots 0",
            font=ctk.CTkFont(size=13), text_color=MUTED)
        self.det_snaps.pack(side="left")
        self.fill_label = ctk.CTkLabel(
            meter_bottom, text="Fill 0%",
            font=ctk.CTkFont(size=28, weight="bold"), text_color=TEXT)
        self.fill_label.pack(side="left")
        self.status_label = ctk.CTkLabel(
            meter_bottom, text="Stopped",
            font=ctk.CTkFont(size=14), text_color=MUTED)
        self.status_label.pack(side="left", padx=(16, 0))
        self.fps_label = ctk.CTkLabel(
            meter_bottom, text="— fps",
            font=ctk.CTkFont(size=14), text_color=MUTED)
        self.fps_label.pack(side="right")

        # Offset slider.
        slider_frame = ctk.CTkFrame(self.root, fg_color=PANEL,
                                    corner_radius=12)
        slider_frame.pack(fill="x", padx=16, pady=(10, 0))
        self.offset_label = ctk.CTkLabel(
            slider_frame,
            text=f"Release offset: {snap['offset_ms']} ms  "
                 "(bigger = release earlier)",
            font=ctk.CTkFont(size=14, weight="bold"), text_color=TEXT)
        self.offset_label.pack(anchor="w", padx=12, pady=(10, 0))
        self.slider = ctk.CTkSlider(
            slider_frame, from_=OFFSET_MIN_MS, to=OFFSET_MAX_MS,
            number_of_steps=OFFSET_MAX_MS - OFFSET_MIN_MS,
            command=self._on_slider, progress_color=GREEN,
            button_color=GREEN, button_hover_color=GREEN_DIM)
        self.slider.set(snap["offset_ms"])
        self.slider.pack(fill="x", padx=12, pady=(6, 12))

        # Middle row: shot log + checklist.
        middle = ctk.CTkFrame(self.root, fg_color=BG)
        middle.pack(fill="both", expand=True, padx=16, pady=(10, 0))

        log_frame = ctk.CTkFrame(middle, fg_color=PANEL, corner_radius=12)
        log_frame.pack(side="left", fill="both", expand=True, padx=(0, 5))
        ctk.CTkLabel(log_frame, text="Last shots",
                     font=ctk.CTkFont(size=14, weight="bold"),
                     text_color=TEXT).pack(anchor="w", padx=12, pady=(8, 2))
        for _ in range(8):
            lab = ctk.CTkLabel(log_frame, text="—",
                               font=ctk.CTkFont(size=13),
                               text_color=MUTED, anchor="w")
            lab.pack(anchor="w", padx=12)
            self._shot_labels.append(lab)

        check_frame = ctk.CTkFrame(middle, fg_color=PANEL, corner_radius=12)
        check_frame.pack(side="right", fill="both", expand=True, padx=(5, 0))
        ctk.CTkLabel(check_frame, text="Setup checklist",
                     font=ctk.CTkFont(size=14, weight="bold"),
                     text_color=TEXT).pack(anchor="w", padx=12, pady=(8, 2))
        for key, label in (
                ("virtual_pad", "Virtual controller"),
                ("real_pad", "Real controller"),
                ("hidhide", "HidHide"),
                ("xbox_app", "Xbox app window"),
                ("ocr", "Feedback reading")):
            row = ctk.CTkFrame(check_frame, fg_color=PANEL)
            row.pack(fill="x", padx=12, pady=1)
            dot = ctk.CTkLabel(row, text="○", width=20,
                               font=ctk.CTkFont(size=14, weight="bold"),
                               text_color=MUTED)
            dot.pack(side="left")
            txt = ctk.CTkLabel(row, text=label, anchor="w",
                               font=ctk.CTkFont(size=13), text_color=TEXT)
            txt.pack(side="left", fill="x", expand=True)
            self._check_labels[key] = (dot, txt)
        self.multi_warn = ctk.CTkLabel(
            check_frame, text="", font=ctk.CTkFont(size=12, weight="bold"),
            text_color=AMBER, wraplength=380, justify="left")
        self.multi_warn.pack(anchor="w", padx=12, pady=(4, 0))

        # Buttons.
        btn_frame = ctk.CTkFrame(self.root, fg_color=BG)
        btn_frame.pack(fill="x", padx=16, pady=(12, 0))
        self.start_btn = ctk.CTkButton(
            btn_frame, text="Start", font=ctk.CTkFont(size=16, weight="bold"),
            fg_color=GREEN, text_color="#000000",
            hover_color=GREEN_DIM, height=44, command=self._on_start_stop)
        self.start_btn.pack(side="left", fill="x", expand=True, padx=(0, 5))
        self.arm_btn = ctk.CTkButton(
            btn_frame, text="Arm", font=ctk.CTkFont(size=16, weight="bold"),
            fg_color=PANEL2, text_color=TEXT,
            hover_color="#2A313A", height=44, command=self._on_arm)
        self.arm_btn.pack(side="left", fill="x", expand=True, padx=(5, 0))
        if snap["demo"]:
            self.sim_btn = ctk.CTkButton(
                btn_frame, text="Simulate Shot",
                font=ctk.CTkFont(size=16, weight="bold"),
                fg_color=AMBER, text_color="#000000",
                hover_color="#D18F00", height=44,
                command=self._on_simulate)
            self.sim_btn.pack(side="left", fill="x", expand=True,
                              padx=(5, 0))

        foot = ctk.CTkLabel(
            self.root,
            text="No Zen, no Leonardo, no dongle — the PC drives a "
                 "virtual controller through ViGEmBus. Tune in MyCourt: "
                 "shoot ~12 open standstills and watch Excellent cluster.",
            font=ctk.CTkFont(size=12), text_color=MUTED,
            wraplength=940, justify="left")
        foot.pack(fill="x", padx=16, pady=(10, 12))

    # ------------------------------------------------------------ events
    def _on_slider(self, value):
        ms = int(round(float(value)))
        with self.state.lock:
            self.state.offset_ms = ms
        self.offset_label.configure(
            text=f"Release offset: {ms} ms  (bigger = release earlier)")

    def _on_start_stop(self):
        snap = self.state.snapshot()
        if snap["running"]:
            self.core.stop()
        else:
            self.core.start()
        # Button text syncs from state in _refresh_ui, so it stays
        # right even when start/stop comes from elsewhere.

    def _on_arm(self):
        snap = self.state.snapshot()
        self.core.arm(not snap["armed"])

    def _on_simulate(self):
        self.core.simulate_shot()

    def _on_close(self):
        try:
            self.core.stop()
        finally:
            self.root.destroy()

    # ------------------------------------------------------------ refresh
    def _refresh_ui(self):
        snap = self.state.snapshot()
        # Start/Stop button follows the real state, not just clicks.
        if snap["running"]:
            self.start_btn.configure(text="Stop", fg_color=RED,
                                     text_color="#FFFFFF")
        else:
            self.start_btn.configure(text="Start", fg_color=GREEN,
                                     text_color="#000000")
        # Armed pill.
        if snap["armed"]:
            self.pill.configure(text="ARMED", fg_color=GREEN,
                                text_color="#000000")
            self.arm_btn.configure(text="Disarm", fg_color=AMBER,
                                   text_color="#000000")
        else:
            self.pill.configure(text="DISARMED", fg_color=PANEL2,
                                text_color=MUTED)
            self.arm_btn.configure(text="Arm", fg_color=PANEL2,
                                   text_color=TEXT)
        # Offset slider follows the tuner: if a verdict moved the
        # offset, the slider and its label move with it.
        if int(round(self.slider.get())) != snap["offset_ms"]:
            self.slider.set(snap["offset_ms"])
        self.offset_label.configure(
            text=f"Release offset: {snap['offset_ms']} ms  "
                 "(bigger = release earlier)")
        # Status + fps.
        self.status_label.configure(text=snap["status"])
        self.fps_label.configure(text=f"{snap['fps']:.0f} fps")
        self.fill_label.configure(
            text=f"Fill {snap['fill'] * 100:.0f}%")
        self._draw_meter(snap)
        # Detection row: pill + confidence + lock count + snapshots.
        det = snap["det_state"]
        if det == "locked":
            self.det_pill.configure(text="LOCKED", fg_color=GREEN,
                                    text_color="#000000")
        elif det == "fallback":
            self.det_pill.configure(text="FALLBACK", fg_color=RED,
                                    text_color="#FFFFFF")
        else:
            self.det_pill.configure(text="SEARCHING", fg_color=AMBER,
                                    text_color="#000000")
        self.det_conf.configure(
            text=f"Confidence {snap['det_confidence']}%")
        self.det_locked.configure(
            text=f"Locked {snap['det_locked_frames']} frames")
        self.det_snaps.configure(
            text=f"Snapshots {snap['snapshots_saved']}")
        # Shot log.
        shots = snap["shots"]
        for i, lab in enumerate(self._shot_labels):
            if i < len(shots):
                s = shots[len(shots) - 1 - i]  # newest first
                verdict = s["verdict"]
                # A fallback shot is red, whatever the verdict was.
                colour = (RED if s.get("fallback")
                          else GREEN if verdict.startswith("excellent")
                          else AMBER if "early" in verdict or "late" in verdict
                          else MUTED)
                lab.configure(
                    text=f"Shot {s['n']} · fill {s['fill']:.2f} · "
                         f"{verdict} · offset {s['offset']} ms"
                         + (" · FALLBACK" if s.get("fallback") else ""),
                    text_color=colour)
            else:
                lab.configure(text="—", text_color=MUTED)
        # Checklist.
        for key, (dot, txt) in self._check_labels.items():
            state, note = snap["checks"].get(key, ("off", "—"))
            if state == "ok":
                dot.configure(text="✓", text_color=GREEN)
                txt.configure(text=note, text_color=TEXT)
            elif state == "warn":
                dot.configure(text="!", text_color=AMBER)
                txt.configure(text=note, text_color=AMBER)
            else:
                dot.configure(text="✗", text_color=RED)
                txt.configure(text=note, text_color=RED)
        if snap["warn_multi_pad"]:
            self.multi_warn.configure(
                text="More than one real controller is visible — "
                     "the Xbox app may see double input. Check HidHide.")
        else:
            self.multi_warn.configure(text="")
        self.root.after(50, self._refresh_ui)

    def _draw_meter(self, snap):
        c = self.meter_canvas
        c.delete("all")
        w = c.winfo_width()
        if w < 50:  # not laid out yet
            w = 900
        h = 86
        x0, x1 = 20, w - 20
        y0, y1 = 26, 60
        # Track.
        c.create_rectangle(x0, y0, x1, y1, fill="#20262E", outline="")
        # Green zone.
        gx0 = x0 + snap["green_start"] * (x1 - x0)
        gx1 = x0 + snap["green_end"] * (x1 - x0)
        c.create_rectangle(gx0, y0, gx1, y1, fill="#14532A",
                           outline=GREEN, width=2)
        # Fill.
        fx = x0 + snap["fill"] * (x1 - x0)
        if fx > x0:
            c.create_rectangle(x0, y0, fx, y1, fill=GREEN, outline="")
            # Re-draw the green zone outline on top of the fill.
            c.create_rectangle(gx0, y0, gx1, y1, fill="",
                               outline=GREEN, width=2)
        # Release marker: green center minus the offset in fill terms.
        speed = 1.0 / 0.6
        center = (snap["green_start"] + snap["green_end"]) / 2
        marker = center - speed * (snap["offset_ms"] / 1000.0)
        mx = x0 + max(0.0, min(1.0, marker)) * (x1 - x0)
        c.create_line(mx, y0 - 8, mx, y1 + 8, fill=AMBER, width=3)
        c.create_text(mx, y0 - 12, text="release", fill=AMBER,
                      font=("Segoe UI", 9, "bold"))
        # Labels.
        c.create_text(x0, y1 + 16, text="0%", fill=MUTED,
                      font=("Segoe UI", 9), anchor="w")
        c.create_text(x1, y1 + 16, text="100%", fill=MUTED,
                      font=("Segoe UI", 9), anchor="e")
        c.create_text((gx0 + gx1) / 2, y1 + 16, text="GREEN",
                      fill=GREEN, font=("Segoe UI", 9, "bold"))

    def run(self):
        # Headless self-test hook (used by the developer only):
        # GREENLIGHT_SELFTEST=1 auto-starts, arms, simulates a shot
        # and quits after ~10 s, printing what happened.
        if os.environ.get("GREENLIGHT_SELFTEST") == "1":
            self.root.after(800, self._selftest)
        self.root.mainloop()

    def _selftest(self):
        print("SELFTEST: starting", flush=True)
        self.core.start()
        self.core.arm(True)
        self.root.after(1200, self._selftest_shoot)

    def _selftest_shoot(self):
        print("SELFTEST: simulating shot", flush=True)
        self.core.simulate_shot()
        self.root.after(8000, self._selftest_end)

    def _selftest_end(self):
        snap = self.state.snapshot()
        print(f"SELFTEST: shots={snap['shots']} status={snap['status']} "
              f"demo={snap['demo']} fps={snap['fps']:.1f}", flush=True)
        print("SELFTEST: done", flush=True)
        self._on_close()


# ------------------------------------------------------------ replay mode
def run_replay(path):
    """Headless replay harness: run the same MeterFinder over a
    recorded video, frame by frame, and write replay-results.csv
    next to the script. No window, no pad, no controller needed.

    How to use it (see README): record the Xbox app window with
    Windows Game Bar (Win+G) at 60 fps while a human presses X and
    releases manually on green, then replay that footage here.
    The CSV shows, per frame, the fill the finder measured, the
    green band it saw, whether it would have released, and its
    confidence -- so you can compare where the finder WOULD have
    released against where the human DID release, and see the real
    Remote Play latency in the numbers instead of guessing.
    A "shot" starts when the fill rises above 0.05 and ends when
    it drops back below it; the first frame the fill reaches the
    release point counts as the release for that shot."""
    if cv2 is None or np is None:
        print("ERROR: opencv-python / numpy are needed for replay.\n"
              "Run:  pip install opencv-python numpy",
              file=sys.stderr)
        return 1
    if not os.path.exists(path):
        print(f"ERROR: no such file: {path}", file=sys.stderr)
        return 1
    cap = cv2.VideoCapture(path)
    if not cap.isOpened():
        print(f"ERROR: could not open video: {path}", file=sys.stderr)
        return 1
    fps = cap.get(cv2.CAP_PROP_FPS) or 60.0
    finder = MeterFinder()
    out_path = os.path.join(
        os.path.dirname(os.path.abspath(__file__)), "replay-results.csv")
    fill_speed = 1.0 / 0.6  # same starting guess as the live loop
    prev_fill = None
    shot_active = False
    released_this_shot = False
    frames = 0
    detections = 0
    releases = 0
    release_fills = []
    confidences = []
    with open(out_path, "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["frame", "timestamp_s", "fill", "green_start",
                    "green_end", "release_decision", "confidence"])
        while True:
            ok, frame = cap.read()
            if not ok:
                break
            t = frames / fps
            reading = finder.read(frame)
            if reading is not None:
                fill = reading["fill"]
                gs = reading["green_start"]
                ge = reading["green_end"]
                conf = reading["confidence"]
                detections += 1
            else:
                fill = 0.0
                gs, ge = GREEN_START, GREEN_END
                conf = finder.confidence
            confidences.append(conf)
            if prev_fill is not None and reading is not None:
                dt = 1.0 / fps
                speed = (fill - prev_fill) / dt
                if 0 < speed < 5:  # sane range; ignore wild jumps
                    fill_speed = 0.7 * fill_speed + 0.3 * speed
            prev_fill = fill
            if not shot_active and fill > 0.05:
                shot_active = True
                released_this_shot = False
            decision = 0
            if shot_active and reading is not None \
                    and not released_this_shot:
                target = (gs + ge) / 2
                release_at = target - fill_speed * (RELEASE_EARLY_MS
                                                    / 1000.0)
                if fill >= release_at:
                    decision = 1
                    released_this_shot = True
                    releases += 1
                    release_fills.append(fill)
            if shot_active and fill < 0.05:
                shot_active = False
            w.writerow([frames, round(t, 3), round(fill, 3),
                        round(gs, 3), round(ge, 3), decision,
                        int(conf)])
            frames += 1
    cap.release()
    mean_rel = (sum(release_fills) / len(release_fills)
                if release_fills else 0.0)
    mean_conf = (sum(confidences) / len(confidences)
                 if confidences else 0.0)
    print(f"Replay done: {frames} frames, {detections} detections, "
          f"{releases} release(s)")
    print(f"Mean fill at release: {mean_rel:.2f} | "
          f"mean confidence: {mean_conf:.0f}%")
    print(f"Results: {out_path}")
    return 0


# ---------------------------------------------------------------------- main
def main():
    print(f"GREENLIGHT v{APP_VERSION} ({APP_BUILD})")
    args = sys.argv[1:]
    if "--replay" in args:
        idx = args.index("--replay")
        if idx + 1 >= len(args):
            print("Usage: python greenlight.py --replay <video-file>",
                  file=sys.stderr)
            return 2
        return run_replay(args[idx + 1])
    if ctk is None:
        print("ERROR: customtkinter is not installed.\n"
              "Run:  pip install customtkinter\n"
              "Then run this file again:  python greenlight.py",
              file=sys.stderr)
        try:
            import tkinter as tk
            from tkinter import messagebox
            r = tk.Tk()
            r.withdraw()
            messagebox.showerror(
                "GREENLIGHT",
                "customtkinter is not installed.\n\n"
                "Run:  pip install customtkinter\n"
                "Then run greenlight.py again.")
            r.destroy()
        except Exception:
            pass
        return 1

    state = State()
    pad, missing = detect_mode(state)
    core = Greenlight(state)
    core.pad = pad
    atexit.register(core._release_all, "exit")

    # Seed the checklist before the window opens.
    core._refresh_checks()
    if state.demo:
        with state.lock:
            state.status = "Demo mode — press Start, then Simulate Shot"

    app = GreenlightApp(core, state)
    try:
        app.run()
    finally:
        try:
            core.stop()
        except Exception:
            pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
