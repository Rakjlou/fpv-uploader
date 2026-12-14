"""Draw Betaflight-style telemetry as premultiplied RGBA side panels.

The pixel font, seven-segment digits and wireframes use hard-edged pixels.
Draw at half resolution and outline all strokes together so adjacent strokes
stay visible. At full resolution, add the pulsing camera REC lights and apply
analog damage, including a rolling hum band. FFmpeg composites the panels over
dark, blurred mirrors of the video edges. The video frame index drives the
pulse and band and seeds the noise and jitter.
"""

import math

import numpy as np
from PIL import Image, ImageDraw, ImageFilter

from .overlay import (
    ARM, BODY_BOX, BOX_FRONT_FACE, CAMERA_BOX, DUCT_R, DUCT_TOP, EL, GRAPH_BOTTOM, GRAPH_TICK_FRACTIONS, GRAPH_TOP,
    GRAPH_X0, GRAPH_X1, GRAPHS, H, LENS_BOX, MOTOR_DISPLAY, PANEL, PROPS, RPM_FULL_SCALE, STICK_R, STICK_REACH,
    STICKS_Y, TRAIL, W, OverlayRenderer, _box, attitude_matrix, finite_runs,
)

WHITE = (245, 245, 245, 255)
GREY = (150, 150, 150, 255)
GHOST = (255, 255, 255, 34)

# The layout uses full-resolution pixels. Font and digit dimensions are in layer pixels.
SCALE = 2
FONT_HEIGHT = 7
FONT_WIDTH = 5
FONT_GAP = 1
DIGIT_BIG = (9, 17)
DIGIT_SMALL = (6, 11)
DIGIT_STROKE = 2
DIGIT_GAP = 3
POINT_ADVANCE = 3

STICKS_TITLE_Y = ATTITUDE_TITLE_Y = 40
STICK_BRACKET_PX = 16
STICK_TICK_PX = STICK_CURSOR_PX = 6  # Half-widths.
STICK_LABEL_OFFSET_PX = 16
GRAPH_TICK_PX = 6
GRAPH_SCALE_GAP_PX = 4
GRAPH_TITLE_OFFSET_PX = 10
GRAPH_VALUE_OFFSET_PX = 16
GRAPH_SAMPLE_FRAMES = {"amps": 8, "volts": 6, "dbm": 6}
GRAPH_INSET_PX = {"amps": 6, "volts": 4, "dbm": 0}
AMP_BAR_BASE_GAP_PX = 2

REAR_Y, SIDE_Y = 140, 270
ROLL_X, PITCH_X = 62, 178  # From the left edge of the right panel.
ANGLE_Y, ROTATION_Y, GFORCE_Y = 400, 510, 620
VALUE_OFFSET_PX, UNIT_OFFSET_PX, PEAK_OFFSET_PX = 20, 28, 38  # Below the label center.
ANGLE_UNIT_GAP_PX, VALUE_UNIT_GAP_PX = 4, 8
PEAK_GAP_PX = 14  # From the chevron to the peak digits.
PEAK_CHEVRON_PX = ((0, 52), (5, 44), (10, 52))  # From the unit x and the label y.
MOTORS_Y, TOP_VIEW_Y, RPM_CAPTION_Y = 762, 892, 1040

# Drone views use the same normalized model coordinates as the solid mesh.
ARM_ROOT_X, ARM_ROOT_Y = 0.25, 0.18
HUB_RADIUS = 0.06
HUB_Z = 0.02
RING_EDGES = 16
VIEW_SCALE_PX = 70  # Pixels per model unit.
PERSPECTIVE = 0.12  # Inverse model units.
FAR_DEPTH = 0.15  # Model units from the camera plane through the origin.
HORIZON_DASHES = 12
HORIZON_STEP_PX, HORIZON_DASH_PX = 18, 9

REC_Z_OFFSET = 0.03  # Model units above the center of the camera's back face.
REC_POINT = (CAMERA_BOX[0], 0.0, (CAMERA_BOX[4] + CAMERA_BOX[5]) / 2 + REC_Z_OFFSET)
REC_PAD_RADIUS = 1  # Layer pixels on each side of the center pixel.
REC_CORE = (255, 150, 130)
REC_RED = (255, 30, 20)
REC_HALO_SIGMA_PX = 6  # Full-resolution pixels.
REC_HALO_RADIUS_PX = 3 * REC_HALO_SIGMA_PX
REC_MIN, REC_MAX = 0.15, 0.85  # Light intensity at the pulse trough and peak.
REC_PERIOD_FRAMES = 60

TOP_SCALE_PX = 108  # Pixels per model unit.
RING_WIDTH_PX = 10
RING_DOTS = 32
ARC_SEGMENTS = 64  # Per revolution.
ARM_GAP_PX = 2
MOTOR_NAME_OFFSET_PX, MOTOR_VALUE_OFFSET_PX = -11, 1
RPM_PER_DISPLAY_UNIT = 1000

# Damage is applied at full resolution, after the shapes have been composited.
SMEAR_WEIGHTS = (0.55, 0.30, 0.15)  # Weights for pixels 0, 1, and 2 places to the left.
RED_SHIFT_PX, BLUE_SHIFT_PX = 2, -1
SCANLINE_GAIN = 0.8
BAND_DEPTH = 0.15  # Maximum darkening at the hum band's center.
BAND_PX = 360  # Full height of the hum band in output pixels.
BAND_PERIOD_FRAMES = 150  # One pass from above the top to below the bottom.
NOISE_SIGMA = 7.0  # In 8-bit intensity levels.
JITTER_ROWS = 40  # Per frame.
JITTER_SHIFT_PX = 2

FONT = {
    "A": "01110 10001 10001 11111 10001 10001 10001",
    "B": "11110 10001 10001 11110 10001 10001 11110",
    "C": "01111 10000 10000 10000 10000 10000 01111",
    "D": "11110 10001 10001 10001 10001 10001 11110",
    "E": "11111 10000 10000 11110 10000 10000 11111",
    "F": "11111 10000 10000 11110 10000 10000 10000",
    "G": "01111 10000 10000 10111 10001 10001 01111",
    "H": "10001 10001 10001 11111 10001 10001 10001",
    "I": "11111 00100 00100 00100 00100 00100 11111",
    "J": "00111 00010 00010 00010 00010 10010 01100",
    "K": "10001 10010 10100 11000 10100 10010 10001",
    "L": "10000 10000 10000 10000 10000 10000 11111",
    "M": "10001 11011 10101 10101 10001 10001 10001",
    "N": "10001 11001 10101 10011 10001 10001 10001",
    "O": "01110 10001 10001 10001 10001 10001 01110",
    "P": "11110 10001 10001 11110 10000 10000 10000",
    "Q": "01110 10001 10001 10001 10101 10010 01101",
    "R": "11110 10001 10001 11110 10100 10010 10001",
    "S": "01111 10000 10000 01110 00001 00001 11110",
    "T": "11111 00100 00100 00100 00100 00100 00100",
    "U": "10001 10001 10001 10001 10001 10001 01110",
    "V": "10001 10001 10001 10001 10001 01010 00100",
    "W": "10001 10001 10001 10101 10101 11011 10001",
    "X": "10001 10001 01010 00100 01010 10001 10001",
    "Y": "10001 10001 01010 00100 00100 00100 00100",
    "Z": "11111 00001 00010 00100 01000 10000 11111",
    "0": "01110 10001 10001 10001 10001 10001 01110",
    "1": "00100 01100 00100 00100 00100 00100 01110",
    "2": "01110 10001 00001 00010 00100 01000 11111",
    "3": "11110 00001 00001 01110 00001 00001 11110",
    "4": "00010 00110 01010 10010 11111 00010 00010",
    "5": "11111 10000 10000 11110 00001 00001 11110",
    "6": "01110 10000 10000 11110 10001 10001 01110",
    "7": "11111 00001 00010 00100 01000 01000 01000",
    "8": "01110 10001 10001 01110 10001 10001 01110",
    "9": "01110 10001 10001 01111 00001 00001 01110",
    " ": "00000 00000 00000 00000 00000 00000 00000",
    ".": "00000 00000 00000 00000 00000 11000 11000",
    "-": "00000 00000 00000 11100 00000 00000 00000",
    "+": "00000 00100 00100 11111 00100 00100 00000",
    "/": "00001 00001 00010 00100 01000 10000 10000",
    "°": "01100 10010 10010 01100 00000 00000 00000",
    "%": "11001 11010 00010 00100 01000 01011 10011",
    ":": "00000 11000 11000 00000 11000 11000 00000",
}
FONT_POINTS = {
    char: [(x, y) for y, row in enumerate(bitmap.split()) for x, bit in enumerate(row) if bit == "1"]
    for char, bitmap in FONT.items()
}
# The graph scales have room for a three-digit dBm value with its sign.
FONT_ADVANCE = {char: (3 if char in ".-:" else FONT_WIDTH) + FONT_GAP for char in FONT}
SEGMENTS = {
    "0": "abcdef", "1": "bc", "2": "abdeg", "3": "abcdg", "4": "bcfg", "5": "acdfg",
    "6": "acdefg", "7": "abc", "8": "abcdefg", "9": "abcdfg", "-": "g", " ": "",
}


class OsdLayer:
    """Draw fills on the pixel grid, with positions given in canvas pixels."""

    def __init__(self):
        self.fills = Image.new("RGBA", (W // SCALE, H // SCALE))
        self.draw = ImageDraw.Draw(self.fills)
        self.rec_lights: list[tuple[int, int]] = []  # Canvas pixels of each REC core's center.

    def line(self, points, fill=WHITE):
        self.draw.line([(int(x / SCALE), int(y / SCALE)) for x, y in points], fill=fill)

    def box(self, x0, y0, x1, y1, fill=WHITE):
        self.draw.rectangle(tuple(int(v / SCALE) for v in (x0, y0, x1, y1)), fill=fill)

    def dot(self, x, y, fill=GREY, width=1):
        """Draw a dot with a width in layer pixels."""
        px, py = int(x / SCALE), int(y / SCALE)
        self.draw.rectangle((px, py, px + width - 1, py), fill=fill)

    def polygon(self, points, fill=WHITE):
        self.draw.polygon([(int(x / SCALE), int(y / SCALE)) for x, y in points], fill=fill)

    @staticmethod
    def text_width(text):
        return (sum(FONT_ADVANCE[char] for char in text) - FONT_GAP) * SCALE

    def text(self, x, y, text, align="center", fill=WHITE):
        width = self.text_width(text)
        left = x - {"left": 0, "center": width / 2, "right": width}[align]
        px, py = int(left / SCALE), int(y / SCALE) - FONT_HEIGHT // 2
        pixels = []
        for char in text:
            pixels.extend((px + dx, py + dy) for dx, dy in FONT_POINTS[char])
            px += FONT_ADVANCE[char]
        self.draw.point(pixels, fill=fill)

    @staticmethod
    def seven_width(text, size=DIGIT_BIG):
        cw, _ = size
        return (sum(POINT_ADVANCE if char == "." else cw + DIGIT_GAP for char in text) - DIGIT_GAP) * SCALE

    def seven(self, x, y, text, size=DIGIT_BIG, fill=WHITE, point_fill=None):
        """Draw a digit field, including ghosts in blank leading cells."""
        px, py = round(x / SCALE), round(y / SCALE)
        cw, ch = size
        t, mid = DIGIT_STROKE, ch // 2
        for char in text:
            if char == ".":
                self.draw.rectangle((px - 1, py + ch - 1, px, py + ch), fill=point_fill or fill)
                px += POINT_ADVANCE
                continue
            left, right = px, px + cw - 1
            segments = (
                (left + 1, py, right - 1, py + t - 1),                             # a
                (right - t + 1, py + 1, right, py + mid - 1),                       # b
                (right - t + 1, py + mid + 1, right, py + ch - 1),                  # c
                (left + 1, py + ch - t + 1, right - 1, py + ch),                     # d
                (left, py + mid + 1, left + t - 1, py + ch - 1),                     # e
                (left, py + 1, left + t - 1, py + mid - 1),                          # f
                (left + 1, py + mid - t // 2, right - 1, py + mid - t // 2 + t - 1), # g
            )
            # Keep overlapping ends of lit segments bright.
            for name, rect in zip("abcdefg", segments):
                if name not in SEGMENTS[char]:
                    self.draw.rectangle(rect, fill=GHOST)
            for name, rect in zip("abcdefg", segments):
                if name in SEGMENTS[char]:
                    self.draw.rectangle(rect, fill=fill)
            px += cw + DIGIT_GAP

    def rec_light(self, x, y):
        """Draw the black LED housing on the layer grid and remember where its light goes."""
        lx, ly = int(x / SCALE), int(y / SCALE)
        r = REC_PAD_RADIUS
        self.draw.rectangle((lx - r, ly - r, lx + r, ly + r), fill=(0, 0, 0, 255))
        # The core covers an even number of pixels, so its center lies on a pixel corner.
        self.rec_lights.append((lx * SCALE + SCALE // 2, ly * SCALE + SCALE // 2))

    def flush(self, x: int) -> tuple[np.ndarray, np.ndarray, list[tuple[int, int]]]:
        """Return the full-resolution mono panel, its binary coverage mask, and the top-left corners of the
        REC sprites in panel pixels."""
        # The video area is empty, so only rasterize the part that will be composited.
        fills = self.fills.crop((x // SCALE, 0, (x + PANEL) // SCALE, H // SCALE))
        # A one-pixel dilation treats corners, text and overlapping strokes alike.
        alpha = fills.getchannel("A")
        coverage = alpha.filter(ImageFilter.MaxFilter(3)).point([0] + [255] * 255)
        layer = Image.new("RGBA", fills.size)
        layer.putalpha(coverage)
        layer.alpha_composite(fills)
        # Mask the grey channel at layer resolution. Nearest-neighbor scaling just duplicates those pixels.
        panel = Image.new("L", layer.size)
        panel.paste(layer.getchannel("G"), mask=coverage)
        corners = [(cx - x - REC_HALO_RADIUS_PX, cy - REC_HALO_RADIUS_PX) for cx, cy in self.rec_lights
                   if -REC_SPRITE.shape[2] < cx - x - REC_HALO_RADIUS_PX < PANEL]
        return _upscale(panel), _upscale(coverage), corners


def _upscale(image: Image.Image) -> np.ndarray:
    return np.asarray(image).repeat(SCALE, axis=0).repeat(SCALE, axis=1)


def _draw_sticks(osd: OsdLayer, renderer: OverlayRenderer, i: int):
    cx = PANEL // 2
    osd.text(cx, STICKS_TITLE_Y, "STICKS")
    trails, current = renderer.stick_history(i)
    for cy, label, trail, (px, py) in zip(STICKS_Y, ("THR YAW", "PIT ROL"), trails, current):
        for sx, sy in ((-1, -1), (1, -1), (-1, 1), (1, 1)):
            x, y = cx + sx * STICK_R, cy + sy * STICK_R
            osd.line([(x - sx * STICK_BRACKET_PX, y), (x, y), (x, y - sy * STICK_BRACKET_PX)])
        osd.text(cx, cy + STICK_R + STICK_LABEL_OFFSET_PX, label)
        for n, (tx, ty) in enumerate(trail):
            grey = int(80 + 120 * n / TRAIL)
            osd.dot(cx + tx * STICK_REACH, cy - ty * STICK_REACH, (grey, grey, grey, 255))
        osd.line([(cx - STICK_TICK_PX, cy), (cx + STICK_TICK_PX, cy)])
        osd.line([(cx, cy - STICK_TICK_PX), (cx, cy + STICK_TICK_PX)])
        x, y = cx + px * STICK_REACH, cy - py * STICK_REACH
        osd.box(x - STICK_CURSOR_PX, y - STICK_CURSOR_PX, x + STICK_CURSOR_PX, y + STICK_CURSOR_PX)


def _graph_runs(renderer: OverlayRenderer, key: str, i: int):
    """Thin the samples within each log segment so a gap always breaks the trace."""
    window, graph_x = renderer.graph_window(i)
    ys = renderer.curves[key][window]
    xs = np.asarray(graph_x)
    inset = GRAPH_INSET_PX[key]
    if inset:
        xs += inset * (1 - 2 * (xs - GRAPH_X0) / (GRAPH_X1 - GRAPH_X0))
    step = GRAPH_SAMPLE_FRAMES[key]
    for start, end in finite_runs(ys):
        indices = list(range(start, end, step))
        if key == "dbm" and indices[-1] != end - 1:
            indices.append(end - 1)
        yield list(zip(xs[indices], ys[indices]))


def _draw_graphs(osd: OsdLayer, renderer: OverlayRenderer, i: int):
    for (y, _, items), title in zip(GRAPHS, ("PWR", "RSSI")):
        top, bottom = y + GRAPH_TOP, y + GRAPH_BOTTOM
        osd.text(PANEL // 2, y + GRAPH_TITLE_OFFSET_PX, title)
        osd.line([(GRAPH_X0, top), (GRAPH_X0, bottom), (GRAPH_X1, bottom), (GRAPH_X1, top)])
        for fraction in GRAPH_TICK_FRACTIONS:
            yy = bottom - fraction * (bottom - top)
            osd.line([(GRAPH_X0, yy), (GRAPH_X0 + GRAPH_TICK_PX, yy)])
            osd.line([(GRAPH_X1 - GRAPH_TICK_PX, yy), (GRAPH_X1, yy)])
        for key, _, unit, side, decimals in items:
            left = side == "left"
            x, align = (GRAPH_X0, "left") if left else (GRAPH_X1, "right")
            value = renderer.data[key][i]
            text = f"{value:.{decimals}f}{unit.upper()}" if math.isfinite(value) else "--"
            osd.text(x, bottom + GRAPH_VALUE_OFFSET_PX, text, align)
            if key not in renderer.ranges:
                continue
            lo, hi = renderer.ranges[key]
            x, align = ((x - GRAPH_SCALE_GAP_PX, "right") if left else (x + GRAPH_SCALE_GAP_PX, "left"))
            for yy, bound in ((top, hi), (bottom, lo)):
                osd.text(x, yy, f"{bound:.{int(key == 'volts')}f}", align, WHITE if left else GREY)
            for points in _graph_runs(renderer, key, i):
                if key == "amps":
                    base = bottom - AMP_BAR_BASE_GAP_PX
                    for xx, yy in points:
                        if yy < bottom:
                            osd.box(xx, yy, xx, max(yy, base))
                elif key == "volts":
                    for xx, yy in points:
                        osd.dot(xx, yy, width=2)
                else:
                    stepped = [points[0]]
                    for (_, prev_y), (xx, yy) in zip(points, points[1:]):
                        stepped.extend(((xx, prev_y), (xx, yy)))
                    if len(stepped) == 1:
                        osd.dot(*stepped[0], fill=WHITE)
                    else:
                        osd.line(stepped)


def _wire_edges():
    edges = []
    circle = [(math.cos(a), math.sin(a)) for a in np.linspace(0, math.tau, RING_EDGES + 1)]
    for px, py in PROPS:
        sx, sy = px / ARM, py / ARM
        ring = [(px + DUCT_R * x, py + DUCT_R * y, DUCT_TOP) for x, y in circle]
        edges.extend(zip(ring, ring[1:]))
        arm_end = DUCT_R / math.sqrt(2)
        edges.append(((sx * ARM_ROOT_X, sy * ARM_ROOT_Y, 0), (px - sx * arm_end, py - sy * arm_end, 0)))
        edges.append(((px - HUB_RADIUS, py, HUB_Z), (px + HUB_RADIUS, py, HUB_Z)))
        edges.append(((px, py - HUB_RADIUS, HUB_Z), (px, py + HUB_RADIUS, HUB_Z)))
    for bounds in (BODY_BOX, CAMERA_BOX):
        for face in _box(*bounds):
            edges.extend(zip(face, face[1:] + face[:1]))
    lens = _box(*LENS_BOX)[BOX_FRONT_FACE]
    edges.extend(zip(lens, lens[1:] + lens[:1]))
    return np.array(list(dict.fromkeys(tuple(sorted(edge)) for edge in edges)))


WIRE_EDGES = _wire_edges()


def roll_pitch(quat) -> tuple[float, float]:
    """Return display angles in radians, positive for right roll and nose up."""
    r = attitude_matrix(*quat)
    roll = math.atan2(r[2, 1], r[2, 2])
    nose_down = math.asin(np.clip(-r[2, 0], -1, 1))
    return roll, -nose_down


def _project_view(vertices, rotation, cx, cy, *, rear):
    x, y, z = np.moveaxis(np.asarray(vertices) @ rotation.T, -1, 0)
    horizontal, forward = (-y, x) if rear else (x, y)
    ce, se = math.cos(EL), math.sin(EL)
    depth, up = forward * ce - z * se, z * ce + forward * se
    scale = VIEW_SCALE_PX / (1 + PERSPECTIVE * depth)
    return np.stack((cx + horizontal * scale, cy - up * scale), axis=-1), depth


def _draw_view(osd: OsdLayer, cx, cy, angle, *, rear):
    c, s = math.cos(angle), math.sin(angle)
    if rear:
        rotation = np.array([[1, 0, 0], [0, c, -s], [0, s, c]])
    else:
        rotation = np.array([[c, 0, s], [0, 1, 0], [-s, 0, c]])
    points, depth = _project_view(WIRE_EDGES, rotation, cx, cy, rear=rear)

    # Keep the horizon fixed and draw nearer edges last so the two views read as wireframes.
    start = cx - (HORIZON_DASHES * HORIZON_STEP_PX - HORIZON_STEP_PX + HORIZON_DASH_PX) // 2
    for k in range(HORIZON_DASHES):
        xx = start + k * HORIZON_STEP_PX
        osd.line([(xx, cy), (xx + HORIZON_DASH_PX, cy)], GREY)
    mid = depth.mean(1)
    for edge in np.argsort(-mid):
        osd.line(points[edge], GREY if mid[edge] > FAR_DEPTH else WHITE)

    (px, py), _ = _project_view(REC_POINT, rotation, cx, cy, rear=rear)
    osd.rec_light(px, py)


def _draw_attitude(osd: OsdLayer, renderer: OverlayRenderer, i: int, cx: int):
    quat = renderer.data["quat"][i]
    valid = np.isfinite(quat).all()
    roll, pitch = roll_pitch(quat) if valid else (0.0, 0.0)
    osd.text(cx, ATTITUDE_TITLE_Y, "ATTITUDE")
    _draw_view(osd, cx, REAR_Y, roll, rear=True)
    _draw_view(osd, cx, SIDE_Y, -pitch, rear=False)
    for x, label, angle in ((W - PANEL + ROLL_X, "ROLL", roll), (W - PANEL + PITCH_X, "PITCH", pitch)):
        text = (str(round(math.degrees(angle))) if valid else "--").rjust(3)
        width = osd.seven_width(text)
        left = x - (width + ANGLE_UNIT_GAP_PX + osd.text_width("°")) / 2
        osd.text(x, ANGLE_Y, label)
        osd.seven(left, ANGLE_Y + VALUE_OFFSET_PX, text)
        osd.text(left + width + ANGLE_UNIT_GAP_PX, ANGLE_Y + UNIT_OFFSET_PX, "°", "left")


def _draw_values(osd: OsdLayer, renderer: OverlayRenderer, i: int, cx: int):
    for y, label, key, unit, decimals, peak in (
        (ROTATION_Y, "ROTATION", "rate", "°/S", 0, renderer.peak_rate[i]),
        (GFORCE_Y, "G-FORCE", "gforce", "G", 1, renderer.peak_g[i]),
    ):
        value = renderer.data[key][i]
        valid = math.isfinite(value)
        # Keep the decimal position in an empty g-force field without lighting it.
        missing = "-.-" if decimals else "--"
        text = (f"{value:.{decimals}f}" if valid else missing).rjust(4)
        peak_text = f"{peak:.{decimals}f}" if math.isfinite(peak) else "--"
        width = osd.seven_width(text)
        side = max(osd.text_width(unit), PEAK_GAP_PX + osd.seven_width(peak_text, DIGIT_SMALL))
        left = cx - (width + VALUE_UNIT_GAP_PX + side) / 2
        unit_x = left + width + VALUE_UNIT_GAP_PX
        osd.text(cx, y, label)
        osd.seven(left, y + VALUE_OFFSET_PX, text, point_fill=None if valid else GHOST)
        osd.text(unit_x, y + UNIT_OFFSET_PX, unit, "left")
        osd.line([(unit_x + dx, y + dy) for dx, dy in PEAK_CHEVRON_PX], GREY)
        osd.seven(unit_x + PEAK_GAP_PX, y + PEAK_OFFSET_PX, peak_text, DIGIT_SMALL, GREY)


def _draw_motors(osd: OsdLayer, rpm: np.ndarray, cx: int):
    def project(x, y):
        return cx - TOP_SCALE_PX * y, TOP_VIEW_Y - TOP_SCALE_PX * x

    def circle(x, y, r, turn):
        a = math.tau * turn
        return x + r * math.sin(a), y - r * math.cos(a)

    osd.text(cx, MOTORS_Y, "MOTORS")
    radius = DUCT_R * TOP_SCALE_PX
    for index, name in MOTOR_DISPLAY:
        px, py = PROPS[index]
        x, y = project(px, py)
        bx, by = project(px / ARM * ARM_ROOT_X, py / ARM * ARM_ROOT_Y)
        direction = math.atan2(y - by, x - bx)
        end = radius + ARM_GAP_PX
        osd.line([(bx, by), (x - end * math.cos(direction), y - end * math.sin(direction))])
        value = rpm[index]
        valid = math.isfinite(value)
        fraction = min(1.0, max(0.0, value / RPM_FULL_SCALE)) if valid else 0.0
        for k in range(math.ceil(RING_DOTS * fraction), RING_DOTS):
            osd.dot(*circle(x, y, radius - RING_WIDTH_PX / 2, k / RING_DOTS))
        if fraction > 0:
            count = math.ceil(ARC_SEGMENTS * fraction)
            arc = [fraction * k / count for k in range(count + 1)]
            band = [circle(x, y, radius, turn) for turn in arc]
            band.extend(circle(x, y, radius - RING_WIDTH_PX, turn) for turn in reversed(arc))
            osd.polygon(band)
        osd.text(x, y + MOTOR_NAME_OFFSET_PX, name, fill=GREY)
        text = f"{value / RPM_PER_DISPLAY_UNIT:.0f}" if valid else "--"
        osd.seven(x - osd.seven_width(text, DIGIT_SMALL) / 2, y + MOTOR_VALUE_OFFSET_PX, text, DIGIT_SMALL)

    for x0, x1, y0, y1, *_ in (BODY_BOX, CAMERA_BOX):
        box = [project(x0, y0), project(x0, y1), project(x1, y1), project(x1, y0)]
        osd.line(box + box[:1])
    _, x, y0, y1, *_ = LENS_BOX
    osd.line([project(x, y0), project(x, y1)])
    osd.text(cx, RPM_CAPTION_Y, "RPM X1000", fill=GREY)


def _smear(panel: np.ndarray) -> np.ndarray:
    """Blur each row toward the right, like a slow analog luminance response."""
    signal = np.asarray(panel, dtype=np.float32)
    smear = signal * SMEAR_WEIGHTS[0]
    for shift, weight in enumerate(SMEAR_WEIGHTS[1:], 1):
        smear[:, shift:] += weight * signal[:, :-shift]
    return smear


def _rec_sprite() -> np.ndarray:
    """Return the REC light at full intensity, channel-first and already smeared (the smear is linear)."""
    radius = REC_HALO_RADIUS_PX
    offset = np.arange(-radius, radius, dtype=np.float32) + 0.5
    distance_squared = offset[:, None] ** 2 + offset ** 2
    halo = np.exp(-distance_squared / (2 * REC_HALO_SIGMA_PX ** 2))
    halo /= halo.max()
    sprite = halo[..., None] * np.asarray(REC_RED, dtype=np.float32)
    half_core = (2 * REC_PAD_RADIUS + 1) * SCALE // 2
    core = slice(radius - half_core, radius + half_core)
    sprite[core, core] += REC_CORE
    # Pad on the right so the smear can spill out of the halo square.
    sprite = np.pad(sprite, ((0, 0), (0, len(SMEAR_WEIGHTS) - 1), (0, 0)))
    return np.ascontiguousarray(_smear(sprite).transpose(2, 0, 1))


REC_SPRITE = _rec_sprite()


def _rec_level(k: int) -> float:
    """Breathing pulse of the REC light, from the video frame index only."""
    return REC_MIN + (REC_MAX - REC_MIN) * (0.5 - 0.5 * math.cos(math.tau * k / REC_PERIOD_FRAMES))


def _row_gain(k: int) -> np.ndarray:
    """Per-row gain: scanlines on odd rows, times a soft dark hum band rolling down from the frame index."""
    half_height = BAND_PX / 2
    center = (k % BAND_PERIOD_FRAMES) / BAND_PERIOD_FRAMES * (H + BAND_PX) - half_height
    distance = np.abs(np.arange(H, dtype=np.float32) - center) / half_height
    gain = np.where(distance < 1, 1 - BAND_DEPTH * (0.5 + 0.5 * np.cos(np.pi * distance)), 1).astype(np.float32)
    gain[1::2] *= SCANLINE_GAIN
    return gain


def _analog_damage(
    panel: np.ndarray, coverage: np.ndarray, lights: list[tuple[int, int]], sprite: np.ndarray,
    rng: np.random.Generator, rows, shifts, row_gain: np.ndarray,
) -> np.ndarray:
    """Return the damaged panel as channel-first float RGBA, premultiplied, ready to cast to uint8."""
    smear = _smear(panel)
    # Keep channels contiguous and smear coverage independently of the color shifts.
    rgba = np.zeros((4, *smear.shape), dtype=np.float32)
    rgb, alpha = rgba[:3], rgba[3]
    alpha[:] = _smear(coverage)
    rgb[0, :, RED_SHIFT_PX:] = smear[:, :-RED_SHIFT_PX]
    rgb[1] = smear
    rgb[2, :, :BLUE_SHIFT_PX] = smear[:, -BLUE_SHIFT_PX:]
    # Add the REC light after the color shifts so it stays red, clipped to the panel.
    for left, top in lights:
        x0, x1 = max(0, left), min(PANEL, left + sprite.shape[2])
        y0, y1 = max(0, top), min(H, top + sprite.shape[1])
        rgb[:, y0:y1, x0:x1] += sprite[:, y0 - top:y1 - top, x0 - left:x1 - left]

    # Darken the emitted light and, through alpha, the background visible behind the panel alike.
    gain = row_gain[:, None]
    rgb *= gain
    alpha[:] = 255 - gain * (255 - alpha)
    noise = rng.standard_normal(smear.shape, dtype=np.float32)
    noise *= NOISE_SIGMA
    rgb += noise
    for row, shift in zip(rows, shifts):
        rgba[:, row] = np.roll(rgba[:, row], shift, axis=1)
    np.clip(rgb, 0, 255, out=rgb)
    # FFmpeg's overlay skips pixels with alpha 0, which would drop the additive light and noise there.
    np.clip(alpha, 1, 255, out=alpha)
    return rgba.transpose(1, 2, 0)


def render_panels(renderer: OverlayRenderer, i: int, buf: np.ndarray) -> bytes:
    """Return premultiplied RGBA bytes with the left and right panels side by side."""
    osd = OsdLayer()
    _draw_sticks(osd, renderer, i)
    _draw_graphs(osd, renderer, i)
    cx = W - PANEL // 2
    _draw_attitude(osd, renderer, i, cx)
    _draw_values(osd, renderer, i, cx)
    _draw_motors(osd, renderer.data["rpm"][i], cx)

    k = i - TRAIL
    row_gain = _row_gain(k)
    sprite = _rec_level(k) * REC_SPRITE
    rng = np.random.default_rng(k)
    rows = rng.choice(H, JITTER_ROWS, replace=False)
    shifts = rng.integers(-JITTER_SHIFT_PX, JITTER_SHIFT_PX + 1, JITTER_ROWS)
    for n, x in enumerate((0, W - PANEL)):
        # Assigning the clipped floats truncates them like astype(np.uint8), without an intermediate array.
        buf[:, n * PANEL:(n + 1) * PANEL] = _analog_damage(*osd.flush(x), sprite, rng, rows, shifts, row_gain)
    return buf.tobytes()
