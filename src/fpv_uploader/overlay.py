"""Telemetry panels on either side of the 4:3 video on a 1920 x 1080 canvas.

The left panel shows the sticks (mode 2), followed by scrolling POWER (A / V) and SIGNAL (dBm) graphs.
The right panel shows the drone's 3D attitude, rotation rate, load factor, all four motor speeds, and peaks.
Each frame depends only on its timestamp, so rendering is reproducible.
"""
import math
from collections.abc import Iterator
from pathlib import Path

import numpy as np
from PIL import Image, ImageDraw, ImageFont

from .flightdata import Flight, true_runs
from .sync import ClockModel
from .trim import Timeline

FPS = 30
W, H = 1920, 1080
VIDEO_W = 1440
PANEL = (W - VIDEO_W) // 2
BG = (13, 15, 18)
FG = (225, 230, 235)
DIM = (95, 102, 110)
GRID = (40, 44, 50)
ACC = (255, 140, 40)
CYAN = (60, 200, 255)
GREEN = (120, 230, 140)
GREY = (170, 176, 184)
TRAIL = 8
GRAPH_S = 10.0
RPM_FULL_SCALE = 55000
FONT_PATH = Path(__file__).with_name("assets") / "Barlow-Medium.ttf"


# ---------------------------------------------------------------------------------------------- 3D drone
def _cyl(cx, cy, r, z0, z1, n=20):
    faces = []
    for k in range(n):
        a0, a1 = 2 * math.pi * k / n, 2 * math.pi * (k + 1) / n
        faces.append([(cx + r * math.cos(a0), cy + r * math.sin(a0), z0), (cx + r * math.cos(a1), cy + r * math.sin(a1), z0),
                      (cx + r * math.cos(a1), cy + r * math.sin(a1), z1), (cx + r * math.cos(a0), cy + r * math.sin(a0), z1)])
    return faces


def _box(x0, x1, y0, y1, z0, z1):
    v = [(x, y, z) for x in (x0, x1) for y in (y0, y1) for z in (z0, z1)]
    idx = [(0, 1, 3, 2), (4, 6, 7, 5), (0, 4, 5, 1), (2, 3, 7, 6), (0, 2, 6, 4), (1, 5, 7, 3)]
    return [[v[i] for i in f] for f in idx]


ARM = 0.55
DUCT_R = 0.42
DUCT_TOP = 0.12
BODY_BOX = (-0.32, 0.32, -0.22, 0.22, -0.06, 0.06)
CAMERA_BOX = (0.18, 0.40, -0.10, 0.10, 0.06, 0.24)
LENS_BOX = (0.40, 0.43, -0.05, 0.05, 0.12, 0.20)
BOX_FRONT_FACE = 1  # The +x face in the order returned by _box.
# Body axes point forward (x), left (y), and up (z)
MESH: list[tuple[np.ndarray, tuple[int, int, int]]] = []
for _sx, _sy in [(1, 1), (1, -1), (-1, 1), (-1, -1)]:
    MESH += [(np.array(f), ACC if _sx > 0 else GREY) for f in _cyl(_sx * ARM, _sy * ARM, DUCT_R, -0.08, DUCT_TOP)]
MESH += [(np.array(f), (60, 64, 70)) for f in _box(*BODY_BOX)]
MESH += [(np.array(f), (40, 40, 44)) for f in _box(*CAMERA_BOX)]
MESH += [(np.array(f), CYAN) for f in _box(*LENS_BOX)]
# Betaflight quad X motor order is 0 rear right, 1 front right, 2 rear left, 3 front left
PROPS = [(sx * ARM, sy * ARM) for sx, sy in [(-1, -1), (1, -1), (-1, 1), (1, 1)]]
_ANGLES = 2 * np.pi * np.arange(20) / 20
DISCS = np.array([[(px + 0.36 * math.cos(a), py + 0.36 * math.sin(a), 0.02) for a in _ANGLES] for px, py in PROPS])
MESH_FACES = np.array([face for face, _ in MESH])                 # (faces, 4, 3)
MESH_COLOURS = np.array([colour for _, colour in MESH], dtype=float)

EL = math.radians(22)
CAM = np.array([-math.cos(EL), 0, math.sin(EL)]) * 4.2
FWD = -CAM / np.linalg.norm(CAM)
RIGHT = np.array([0, -1.0, 0])
UP = np.cross(RIGHT, FWD)
LIGHT = np.array([-0.3, 0.4, 0.85]) / np.linalg.norm([-0.3, 0.4, 0.85])
_RING = np.array([[1.6 * math.cos(2 * math.pi * k / 48), 1.6 * math.sin(2 * math.pi * k / 48), -0.9] for k in range(48)])


def attitude_matrix(qx: float, qy: float, qz: float) -> np.ndarray:
    """Convert the Betaflight quaternion (w >= 0) to a body-to-Earth matrix, removing heading to keep the rear view."""
    qw = math.sqrt(max(0.0, 1 - qx * qx - qy * qy - qz * qz))
    r = np.array([
        [1 - 2 * (qy * qy + qz * qz), 2 * (qx * qy - qw * qz), 2 * (qx * qz + qw * qy)],
        [2 * (qx * qy + qw * qz), 1 - 2 * (qx * qx + qz * qz), 2 * (qy * qz - qw * qx)],
        [2 * (qx * qz - qw * qy), 2 * (qy * qz + qw * qx), 1 - 2 * (qx * qx + qy * qy)]])
    yaw = math.atan2(r[1, 0], r[0, 0])
    c, s = math.cos(-yaw), math.sin(-yaw)
    return np.array([[c, -s, 0], [s, c, 0], [0, 0, 1]]) @ r


def _project(points: np.ndarray, centre: float, scale: float):
    """Project chase camera points (..., 3) to pixel coordinates (..., 2) and depth."""
    rel = points - CAM
    z = rel @ FWD
    return np.stack([centre + scale * (rel @ RIGHT) / z, centre - scale * (rel @ UP) / z], -1), z


DRONE_SIZE = 230


def _ground_layer(size: int) -> Image.Image:
    """Draw a fixed ground ring in the Earth frame once."""
    layer = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    d = ImageDraw.Draw(layer)
    c, scale = size / 2, size * 1.05
    ring, _ = _project(_RING, c, scale)
    centre, _ = _project(np.array([[0, 0, -0.9]]), c, scale)
    d.line([tuple(p) for p in ring] + [tuple(ring[0])], fill=(60, 66, 74, 255), width=2)
    for k in range(0, len(ring), 6):
        d.line([tuple(centre[0]), tuple(ring[k])], fill=(38, 42, 48, 255), width=1)
    return layer


def _draw_drone(img: Image.Image, ground: Image.Image, quat, motor, cx: int, cy: int) -> None:
    size = ground.size[0]
    layer = ground.copy()
    d = ImageDraw.Draw(layer)
    c, scale = size / 2, size * 1.05
    rot = attitude_matrix(*quat) if quat is not None else np.eye(3)
    world = MESH_FACES @ rot.T
    normal = np.cross(world[:, 1] - world[:, 0], world[:, 2] - world[:, 0])
    norm = np.linalg.norm(normal, axis=1)
    with np.errstate(invalid="ignore", divide="ignore"):
        shade = np.where(norm > 1e-9, 0.35 + 0.65 * np.abs(normal @ LIGHT) / norm, 0.5)
    pts, z = _project(world, c, scale)
    colours = (MESH_COLOURS * shade[:, None]).astype(int)
    polys = [(float(depth), face.tolist(), tuple(colour) + (255,), True)
             for depth, face, colour in zip(z.mean(1), pts, colours.tolist())]
    if motor is not None:
        disc_pts, disc_z = _project(DISCS @ rot.T, c, scale)
        for k in range(4):
            alpha = int(40 + 160 * min(1.0, motor[k]))
            polys.append((float(disc_z[k].mean()) + 0.01, disc_pts[k].tolist(), (120, 210, 255, alpha), False))
    for _, face, colour, opaque in sorted(polys, key=lambda poly: -poly[0]):
        face = [tuple(p) for p in face]
        if opaque:
            d.polygon(face, fill=colour, outline=(0, 0, 0, 255))
        else:
            over = Image.new("RGBA", layer.size, (0, 0, 0, 0))
            ImageDraw.Draw(over).polygon(face, fill=colour)
            layer.alpha_composite(over)
    img.paste(layer, (cx - size // 2, cy - size // 2), layer)


# ---------------------------------------------------------------------------------------------- renderer
def _nice(lo: float, hi: float, step: float) -> tuple[float, float]:
    a, b = math.floor(lo / step) * step, math.ceil(hi / step) * step
    return (a, b) if b > a else (a, a + step)


def finite_runs(values: np.ndarray) -> Iterator[tuple[int, int]]:
    """Return the start and exclusive end of each run of finite values."""
    return true_runs(np.isfinite(values))


def frame_count(duration: float) -> int:
    """Count source grid times k / FPS that fall before the video ends."""
    return math.ceil(duration * FPS - 1e-9)


GRAPH_X0, GRAPH_X1 = 46, 194
STICK_R = 85
STICKS_Y = (160, 390)
STICK_REACH = STICK_R - 14
GRAPH_TOP, GRAPH_BOTTOM = 46, 206  # Full-resolution pixels below the graph's y coordinate.
GRAPH_TICK_FRACTIONS = (0.25, 0.5, 0.75)
GRAPHS = (  # (y, title, [(series, color, unit, side, decimal places)])
    (540, "POWER", [("amps", ACC, "A", "left", 1), ("volts", CYAN, "V", "right", 2)]),
    (800, "SIGNAL", [("dbm", GREEN, "dBm", "left", 0)]),
)
BARS_X0, BARS_Y, BAR_W, BAR_H, BAR_STEP = 30, 590, 34, 260, 47
MOTOR_DISPLAY = ((3, "FL"), (1, "FR"), (2, "RL"), (0, "RR"))


class OverlayRenderer:
    """Frame-by-frame panels. Resample all data to the video frame rate at initialization."""

    fps = FPS
    size = (W, H)
    video_box = (PANEL, VIDEO_W, H)

    def __init__(self, flights: list[Flight], clock: ClockModel, duration: float, first_pts: float = 0.0,
                 *, style: str, timeline: Timeline | None = None):
        self.style = style
        self.n_source = frame_count(duration)
        self.timeline = timeline
        self._source_frames = np.arange(self.n_source) if timeline is None else timeline.source_frames()
        self.n_frames = len(self._source_frames)

        # Index i = source frame + TRAIL. The pre-roll fills stick trails at the start of the video.
        n = TRAIL + self.n_source
        fc = np.asarray(clock.to_fc(first_pts + np.arange(-TRAIL, self.n_source) / FPS))
        self.covered = np.zeros(n, dtype=bool)
        series = {"sticks": 4, "quat": 3, "motor": 4, "rpm": 4, "rate": 0, "gforce": 0,
                  "amps": 0, "volts": 0, "dbm": 0}
        self.data = {key: np.full((n, width) if width else n, np.nan) for key, width in series.items()}
        for f in flights:
            inside, nearest = f.samples_at(fc)
            self.covered |= inside
            for key in series:
                values = getattr(f, key)
                if values is not None:
                    self.data[key][inside] = values[nearest]

        # Exclude the stick pre-roll and keep peaks missing until the first measurement.
        def peak(values):
            v = values.copy()
            v[:TRAIL] = np.nan
            return np.fmax.accumulate(v)
        self.peak_rate, self.peak_g = peak(self.data["rate"]), peak(self.data["gforce"])

        # Compute the graphs' y coordinates in pixels once. Use NaN outside the logs.
        self.ranges, self.curves = {}, {}
        for y0, _, items in GRAPHS:
            top, bottom = y0 + GRAPH_TOP, y0 + GRAPH_BOTTOM
            for key, *_ in items:
                pool = [getattr(f, key) for f in flights if getattr(f, key) is not None]
                if not pool:
                    continue
                values = np.concatenate(pool)
                lo = 0.0 if key == "amps" else float(values.min())
                lo, hi = _nice(lo, float(values.max()), {"amps": 5.0, "volts": 0.2, "dbm": 10.0}[key])
                self.ranges[key] = (lo, hi)
                self.curves[key] = bottom - (np.clip(self.data[key], lo, hi) - lo) / (hi - lo) * (bottom - top)
        span = int(GRAPH_S * FPS)
        self.span = span
        self.graph_x = (GRAPH_X0 + np.arange(span + 1) / span * (GRAPH_X1 - GRAPH_X0)).tolist()

        self.ambient = style == "osd"
        if style == "current":
            self.f_lbl = ImageFont.truetype(str(FONT_PATH), 18)
            self.f_val = ImageFont.truetype(str(FONT_PATH), 30)
            self.f_small = ImageFont.truetype(str(FONT_PATH), 15)
            self.ground = _ground_layer(DRONE_SIZE)
            self.background = self._background()
        elif style == "osd":
            from .overlay_osd import render_panels

            self._render_osd = render_panels
            # Reused output buffer: both side panels, premultiplied RGBA.
            self._osd_buffer = np.empty((H, 2 * PANEL, 4), dtype=np.uint8)

    def covered_frames(self) -> int:
        return int(self.covered[TRAIL:].sum())

    # ------------------------------------------------------------------------------------------ static background
    def _background(self) -> Image.Image:
        img = Image.new("RGB", (W, H), BG)
        d = ImageDraw.Draw(img)
        cx = PANEL // 2
        d.text((cx, 40), "STICKS", font=self.f_lbl, fill=DIM, anchor="mm")
        for cy, label in zip(STICKS_Y, ("THR / YAW", "PITCH / ROLL")):
            r = STICK_R
            d.rounded_rectangle([cx - r, cy - r, cx + r, cy + r], radius=18, outline=DIM, width=2)
            d.line([cx - r + 10, cy, cx + r - 10, cy], fill=GRID, width=1)
            d.line([cx, cy - r + 10, cx, cy + r - 10], fill=GRID, width=1)
            d.text((cx, cy + r + 8), label, font=self.f_small, fill=DIM, anchor="mt")
        for y0, title, items in GRAPHS:
            top, bottom = y0 + GRAPH_TOP, y0 + GRAPH_BOTTOM
            d.text((cx, y0 + 10), title, font=self.f_lbl, fill=DIM, anchor="mm")
            d.rectangle([GRAPH_X0, top, GRAPH_X1, bottom], outline=GRID)
            for frac in GRAPH_TICK_FRACTIONS:
                y = bottom - frac * (bottom - top)
                d.line([GRAPH_X0 + 1, y, GRAPH_X1 - 1, y], fill=(28, 31, 36))
            for key, colour, unit, side, _ in items:
                if key not in self.ranges:
                    continue
                lo, hi = self.ranges[key]
                for frac in (0.0, 0.5, 1.0):
                    txt = f"{lo + frac * (hi - lo):.{1 if unit == 'V' else 0}f}"
                    y = bottom - frac * (bottom - top)
                    x, anchor = (GRAPH_X0 - 4, "rm") if side == "left" else (GRAPH_X1 + 4, "lm")
                    d.text((x, y), txt, font=self.f_small, fill=colour, anchor=anchor)
        x0 = W - PANEL
        rx = x0 + PANEL // 2
        for y, title in ((40, "ATTITUDE"), (345, "ROTATION"), (445, "G-FORCE"), (560, "MOTORS (RPM x1000)")):
            d.text((rx, y), title, font=self.f_lbl, fill=DIM, anchor="mm")
        for i, (_, name) in enumerate(MOTOR_DISPLAY):
            bx = x0 + BARS_X0 + i * BAR_STEP
            d.rectangle([bx, BARS_Y, bx + BAR_W, BARS_Y + BAR_H], outline=DIM, width=1)
            d.text((bx + BAR_W // 2, 862), name, font=self.f_small, fill=DIM, anchor="mt")
        return img

    # ------------------------------------------------------------------------------------------ frame
    def _stick_points(self, i: int):
        yaw, thr, roll, pitch = self.data["sticks"][i]
        return (yaw, thr * 2 - 1), (roll, pitch)

    def stick_history(self, i: int):
        has_sticks = self.covered[i] and np.isfinite(self.data["sticks"][i]).all()
        trails = ([], [])
        if has_sticks:
            for j in range(i - TRAIL + 1, i):
                if self.covered[j] and np.isfinite(self.data["sticks"][j]).all():
                    for trail, point in zip(trails, self._stick_points(j)):
                        trail.append(point)
        current = self._stick_points(i) if has_sticks else ((0.0, -1.0), (0.0, 0.0))
        return trails, current

    def graph_window(self, i: int):
        i0 = i - self.span
        first = max(i0, 0)
        return slice(first, i + 1), self.graph_x[first - i0:]

    def render(self, k: int) -> bytes:
        i = int(self._source_frames[k]) + TRAIL
        if self.style == "osd":
            return self._render_osd(self, i, self._osd_buffer)
        return self._render_current(i)

    def _render_current(self, i: int) -> bytes:
        live = bool(self.covered[i])
        img = self.background.copy()
        d = ImageDraw.Draw(img)
        cx = PANEL // 2

        # Sticks and trails
        trails, current = self.stick_history(i)
        for cy, trail, (px, py) in zip(STICKS_Y, trails, current):
            for n, (tx, ty) in enumerate(trail):
                a = (n + 1) / (len(trail) + 1)
                colour = tuple(int(BG[c] + (ACC[c] - BG[c]) * a * 0.6) for c in range(3))
                x, y = cx + tx * STICK_REACH, cy - ty * STICK_REACH
                d.ellipse([x - 3, y - 3, x + 3, y + 3], fill=colour)
            x, y = cx + px * STICK_REACH, cy - py * STICK_REACH
            d.ellipse([x - 11, y - 11, x + 11, y + 11], fill=ACC, outline=FG, width=2)

        # Scrolling graphs
        window, xs = self.graph_window(i)
        for y0, _, items in GRAPHS:
            bottom = y0 + GRAPH_BOTTOM
            for key, colour, unit, side, decimals in items:
                if key not in self.curves:
                    continue
                value = self.data[key][i]
                label = f"{value:.{decimals}f} {unit}" if np.isfinite(value) else "--"
                d.text((GRAPH_X0 if side == "left" else GRAPH_X1, bottom + 8), label, font=self.f_small,
                       fill=colour, anchor="lt" if side == "left" else "rt")
                ys = self.curves[key][window]
                for start, end in finite_runs(ys):
                    if end - start > 1:
                        d.line(list(zip(xs[start:end], ys[start:end].tolist())), fill=colour, width=2)

        # Right panel
        x0 = W - PANEL
        rx = x0 + PANEL // 2
        quat = self.data["quat"][i] if live and np.isfinite(self.data["quat"][i]).all() else None
        motor = self.data["motor"][i] if live and np.isfinite(self.data["motor"][i]).all() else None
        _draw_drone(img, self.ground, quat, motor, rx, 190)
        rate, gforce = self.data["rate"][i], self.data["gforce"][i]
        d.text((rx, 383), f"{rate:4.0f} °/s" if live else "--", font=self.f_val, fill=FG, anchor="mm")
        d.text((rx, 483), f"{gforce:.1f} g" if live and np.isfinite(gforce) else "--", font=self.f_val, fill=FG,
               anchor="mm")
        rpm = self.data["rpm"][i]
        for n, (m, _) in enumerate(MOTOR_DISPLAY):
            bx = x0 + BARS_X0 + n * BAR_STEP
            value = rpm[m] if live else np.nan
            fill = int((BAR_H - 4) * max(0.0, min(1.0, value / RPM_FULL_SCALE))) if np.isfinite(value) else 0
            if fill > 0:
                d.rectangle([bx + 2, BARS_Y + BAR_H - 2 - fill, bx + BAR_W - 2, BARS_Y + BAR_H - 2],
                            fill=ACC if m in (1, 3) else GREY)
            d.text((bx + BAR_W // 2, 885), f"{value / 1000:.0f}" if np.isfinite(value) else "-", font=self.f_small,
                   fill=FG, anchor="mt")
        # The current style displays zero until the first sample.
        peak_rate, peak_g = np.nan_to_num(self.peak_rate[i]), np.nan_to_num(self.peak_g[i])
        d.text((rx, 1030), f"PEAK {peak_rate:.0f}°/s  {peak_g:.1f}g", font=self.f_small, fill=DIM, anchor="mm")
        return img.tobytes()
