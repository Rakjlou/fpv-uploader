"""Show a low-rate picture of the render between two columns of its flight data.

The picture is read from the local source video, not from ffmpeg's output. The values come from the
overlay renderer's telemetry at the same source time, so trimmed footage stays in step.
"""

import math
from dataclasses import dataclass
from pathlib import Path

from PIL import Image
from rich.text import Text
from textual.widgets import Static

from ..console import format_clock
from .widgets import AMBER, BLUE, GREEN, MUTED, gauge, thumbnail

PICTURE_SIZE = (320, 240)  # The overlay shows the video at 4:3, whatever its stored pixel shape.
BAR = 10


@dataclass(frozen=True)
class Telemetry:
    """Values at one source time. None means that the logs do not provide the value."""

    throttle: float | None = None  # 0..1
    yaw: float | None = None       # -1..1, as are roll_stick and pitch_stick
    roll_stick: float | None = None
    pitch_stick: float | None = None
    amps: float | None = None
    volts: float | None = None
    dbm: float | None = None
    roll: float | None = None      # degrees
    pitch: float | None = None     # degrees
    rate: float | None = None      # °/s
    gforce: float | None = None
    peak_rate: float | None = None
    peak_g: float | None = None
    rpm: tuple[float | None, ...] = (None,) * 4  # FL, FR, RL, RR


@dataclass(frozen=True)
class PreviewFrame:
    image: Image.Image | None
    seconds: float         # source video time
    output_seconds: float  # rendered video time, after trimming
    telemetry: Telemetry | None = None


def _number(value):
    value = float(value)
    return value if math.isfinite(value) else None


def _telemetry(frames, source_frame):
    from ..overlay import MOTOR_DISPLAY, TRAIL
    from ..overlay_osd import roll_pitch

    i = min(source_frame, frames.n_source - 1) + TRAIL
    data = frames.data
    yaw, throttle, roll_stick, pitch_stick = map(_number, data["sticks"][i])
    quat = data["quat"][i]
    roll = pitch = None
    if all(_number(value) is not None for value in quat):
        roll, pitch = map(math.degrees, roll_pitch(quat))
    return Telemetry(
        throttle, yaw, roll_stick, pitch_stick,
        *(_number(data[key][i]) for key in ("amps", "volts", "dbm")),
        roll, pitch, _number(data["rate"][i]), _number(data["gforce"][i]),
        _number(frames.peak_rate[i]), _number(frames.peak_g[i]),
        tuple(_number(data["rpm"][i][motor]) for motor, _ in MOTOR_DISPLAY),
    )


def snapshot(frames, output):
    """Map the current output time through the cuts before sampling telemetry."""
    if frames is None:
        return output, output, None
    seconds = frames.timeline.to_source(output) if frames.timeline is not None else output
    try:
        telemetry = _telemetry(frames, round(seconds * frames.fps))
    except (AttributeError, KeyError, IndexError, ValueError):
        telemetry = None
    return seconds, output, telemetry


def read_picture(source: Path, seconds: float) -> Image.Image | None:
    """Decode one small frame, or return None. Call this away from the UI and render threads."""
    try:
        import cv2

        capture = cv2.VideoCapture(str(source))
        try:
            capture.set(cv2.CAP_PROP_POS_MSEC, seconds * 1000)
            ok, frame = capture.read()
        finally:
            capture.release()
        if not ok:
            return None
        small = cv2.resize(frame, PICTURE_SIZE, interpolation=cv2.INTER_AREA)
        return Image.fromarray(cv2.cvtColor(small, cv2.COLOR_BGR2RGB))
    except Exception:  # The preview is optional. It must not disturb the render.
        return None


def _value(name, value, format_spec, unit=""):
    line = Text(f"{name:<6}", MUTED)
    return line.append("--" if value is None else f"{value:{format_spec}}{unit}", "" if value is None else "bold")


def _throttle(value):
    line = Text(f"{'THR':<6}", MUTED).append_text(gauge(max(0.0, value or 0.0), BAR, BLUE))
    return line.append("   --" if value is None else f" {value:4.0%}", "bold")


def _stick(name, value):
    cells = ["─"] * (BAR + 1)
    cells[BAR // 2] = "┼"
    if value is not None:
        cells[round((min(1.0, max(-1.0, value)) + 1) * BAR / 2)] = "█"
    line = Text(f"{name:<6}", MUTED).append("".join(cells), BLUE if value is not None else MUTED)
    return line.append("  --" if value is None else f" {value * 100:+4.0f}", "bold")


def _panels(frame, height):
    """Build the two columns. Blank lines separate the groups only when they all fit."""
    t = frame.telemetry
    clock = Text(format_clock(int(frame.seconds)), f"bold {AMBER}")
    if format_clock(int(frame.seconds)) != format_clock(int(frame.output_seconds)):
        clock.append(f"  out {format_clock(int(frame.output_seconds))}", MUTED)
    left = [
        [clock],
        [_throttle(t.throttle), _stick("YAW", t.yaw), _stick("ROLL", t.roll_stick), _stick("PITCH", t.pitch_stick)],
        [_value("AMP", t.amps, ".1f", " A"), _value("BATT", t.volts, ".2f", " V"),
         _value("RSSI", t.dbm, ".0f", " dBm")],
    ]
    rate = _value("RATE", t.rate, ".0f", "°/s")
    gforce = _value("G", t.gforce, ".1f", " g")
    for line, peak, format_spec in ((rate, t.peak_rate, ".0f"), (gforce, t.peak_g, ".1f")):
        if peak is not None:
            line.append(f"  ▲{peak:{format_spec}}", MUTED)
    motors = ["--" if value is None else f"{value / 1000:.0f}" for value in t.rpm]
    right = [
        [Text("FLIGHT DATA", f"bold {GREEN}")],
        [_value("ROLL", t.roll, "+.0f", "°"), _value("PITCH", t.pitch, "+.0f", "°"), rate, gforce],
        [Text("MOTORS  RPM x1000", MUTED), Text(f"FL {motors[0]:>3}    FR {motors[1]:>3}"),
         Text(f"RL {motors[2]:>3}    RR {motors[3]:>3}")],
    ]

    def column(groups):
        spaced = sum(map(len, groups)) + len(groups) - 1 <= height
        lines = []
        for group in groups:
            if lines and spaced:
                lines.append(Text())
            lines.extend(group)
        return lines

    return column(left), column(right)


def compose_preview(frame: PreviewFrame, width: int, height: int) -> Text:
    """Lay out the picture between the data columns, within width x height cells."""
    side, gap = (22, 1) if width < 110 else (28, 3)
    panels = frame.telemetry is not None and width >= 2 * (side + gap) + 16
    room = width - 2 * (side + gap) if panels else width
    if frame.image is None:
        picture = [Text("No picture".center(min(room, 30)), MUTED)]
    else:
        picture = list(thumbnail(frame.image, room, height).split("\n"))
    picture_w = max(line.cell_len for line in picture)
    columns = [(picture, picture_w)]
    if panels:
        left, right = _panels(frame, height)
        columns = [(left, side), *columns, (right, side)]
    used = sum(w for _, w in columns) + gap * (len(columns) - 1)
    margin = " " * max(0, (width - used) // 2)
    tops = [max(0, (height - len(lines)) // 2) for lines, _ in columns]

    result = Text(no_wrap=True, overflow="crop", end="")
    for y in range(height):
        if y:
            result.append("\n")
        result.append(margin)
        for n, ((lines, w), top) in enumerate(zip(columns, tops)):
            cell = lines[y - top].copy() if 0 <= y - top < len(lines) else Text()
            cell.truncate(w, pad=True)
            if n:
                result.append(" " * gap)
            result.append_text(cell)
    return result


class RenderPreview(Static):
    """Show record.render_frame. The app calls paint() on its timer."""

    def __init__(self, record, **kwargs):
        super().__init__(**kwargs)
        self.record = record
        self.shown = Text()
        self._painted = None, None  # frame and size

    def on_resize(self):
        self.paint()

    def paint(self):
        frame, size = self.record.render_frame, self.content_size
        if not size or (self._painted[0] is frame and self._painted[1] == size):
            return
        self._painted = frame, size
        self.shown = Text() if frame is None else compose_preview(frame, *size)
        self.update(self.shown, layout=False)
