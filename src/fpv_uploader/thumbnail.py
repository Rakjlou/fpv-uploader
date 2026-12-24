"""Choose a sharp in-flight frame and crop its display image to 16:9.

Compare consecutive frames to prefer flight motion. Betaflight's STATS screen
can appear mid-recording, and its sharp text can outscore a motion-blurred
flight frame. Downscale with area averaging to suppress analog DVR noise
before measuring motion and sharpness.

Draw the playlist title, flight number and rear drone view on the OSD pixel
grid, then enlarge the graphics over the shaded frame. Use a fixed seed for
analog noise and row jitter so the same frame and title produce the same image.
"""

import subprocess
from collections.abc import Callable
from io import BytesIO
from pathlib import Path
from statistics import median

import numpy as np
from PIL import Image

from . import overlay_osd as osd
from .config import Config, parse_aspect, title_lines
from .errors import FpvError
from .media import video_duration

OUT_WIDTH_PX, OUT_HEIGHT_PX = 1280, 720

TITLE_LEFT_LAYER_PX = 28
TITLE_TOPS_LAYER_PX = (26, 66)
TITLE_SCALE = 4  # Layer pixels per native font pixel.
NUMBER_LEFT_LAYER_PX, NUMBER_TOP_LAYER_PX = 20, 122
NUMBER_SCALE = 8  # Layer pixels per native digit pixel.
VIEW_SIZE_NATIVE_PX = (110, 70)
VIEW_SCALE = 3  # Layer pixels per native drawing pixel.
VIEW_RIGHT_MARGIN_LAYER_PX = 6
VIEW_Y_OFFSET_LAYER_PX = 20  # Below the vertical center.
VIEW_ROLL_RAD = 0.45

SHADE_BASE_GAIN = 1.05
SHADE_LEFT_DROP = 0.75
SHADE_MIN_GAIN = 0.25
BOTTOM_FADE_PX = 140  # Output rows that cover the DVR's bottom OSD line.
BOTTOM_EDGE_GAIN = 0.15
SCANLINE_GAIN_OFFSET = 0.1  # The DVR background already has scanlines.
DAMAGE_SEED = 0

FRAME_CANDIDATES = 15
FRAME_START_FRACTION, FRAME_END_FRACTION = 0.10, 0.90
FRAME_ANALYSIS_SIZE_PX = (160, 120)
JPEG_QUALITY = 90  # Pillow's JPEG quality scale.


def _stamp(size: tuple[int, int], draw: Callable[[osd.OsdLayer], None], scale: int) -> Image.Image:
    layer = osd.OsdLayer(size)
    draw(layer)
    # Outlining the translucent ghost segments would put black blocks over the photo.
    outlined = layer.outlined(outline_ghosts=False)
    width, height = size
    return outlined.resize((width * scale, height * scale), Image.Resampling.NEAREST)


def compose(frame: Image.Image, number: int, cfg: Config) -> Image.Image:
    """Draw the thumbnail on a centered crop of the frame at its display aspect."""
    # DVR files store 720x576 pixels. Correct the display aspect and scale to cover in one resize.
    display_width = frame.height * float(parse_aspect(cfg.aspect))
    cover = max(OUT_WIDTH_PX / display_width, OUT_HEIGHT_PX / frame.height)
    size = (round(display_width * cover), round(frame.height * cover))
    scaled = frame.convert("RGB").resize(size, Image.Resampling.LANCZOS)
    left = (scaled.width - OUT_WIDTH_PX) // 2
    top = (scaled.height - OUT_HEIGHT_PX) // 2
    crop = scaled.crop((left, top, left + OUT_WIDTH_PX, top + OUT_HEIGHT_PX))
    bg = np.asarray(crop, dtype=np.float32)
    shade = np.clip(SHADE_BASE_GAIN - np.linspace(SHADE_LEFT_DROP, 0.0, OUT_WIDTH_PX), SHADE_MIN_GAIN, 1.0)
    bg *= shade[None, :, None]
    # The crop cuts the original bottom OSD line in half. Fade it into the background.
    bg[-BOTTOM_FADE_PX:] *= np.linspace(1.0, BOTTOM_EDGE_GAIN, BOTTOM_FADE_PX)[:, None, None]

    layer = Image.new("RGBA", (OUT_WIDTH_PX // osd.SCALE, OUT_HEIGHT_PX // osd.SCALE))
    inset = osd.OUTLINE_NATIVE_PX * osd.SCALE  # OsdLayer takes canvas coordinates.
    for line, y in zip(title_lines(cfg), TITLE_TOPS_LAYER_PX):
        width = osd.OsdLayer.text_width(line) // osd.SCALE + 2 * osd.OUTLINE_NATIVE_PX
        size = (width, osd.FONT_HEIGHT + 2 * osd.OUTLINE_NATIVE_PX)
        text_y = inset + osd.FONT_HEIGHT // 2 * osd.SCALE
        text = _stamp(size, lambda stamp: stamp.text(inset, text_y, line, "left"), TITLE_SCALE)
        layer.alpha_composite(text, (TITLE_LEFT_LAYER_PX, y))

    view_width, view_height = VIEW_SIZE_NATIVE_PX
    view = _stamp(
        VIEW_SIZE_NATIVE_PX,
        lambda stamp: osd.draw_view(stamp, view_width * osd.SCALE // 2, view_height * osd.SCALE // 2,
                                    VIEW_ROLL_RAD, rear=True),
        VIEW_SCALE,
    )
    view_x = layer.width - view.width - VIEW_RIGHT_MARGIN_LAYER_PX
    view_y = (layer.height - view.height) // 2 + VIEW_Y_OFFSET_LAYER_PX

    digits = str(number)
    width = osd.OsdLayer.seven_width(digits, osd.DIGIT_BIG) // osd.SCALE + 2 * osd.OUTLINE_NATIVE_PX
    # The bottom segment extends one row beyond the nominal digit height.
    height = osd.DIGIT_BIG[1] + 1 + 2 * osd.OUTLINE_NATIVE_PX
    scale = min(NUMBER_SCALE, (view_x - NUMBER_LEFT_LAYER_PX) // width)
    if scale < 1:
        raise FpvError(f"Flight number {number} is too wide for the thumbnail.")
    digit_stamp = _stamp((width, height), lambda stamp: stamp.seven(inset, inset, digits, osd.DIGIT_BIG), scale)
    layer.alpha_composite(digit_stamp, (NUMBER_LEFT_LAYER_PX, NUMBER_TOP_LAYER_PX))
    layer.alpha_composite(view, (view_x, view_y))

    # Damage the combined color signal so the graphics and flight frame share the same scanlines.
    overlay = np.asarray(layer.resize((OUT_WIDTH_PX, OUT_HEIGHT_PX), Image.Resampling.NEAREST), dtype=np.float32)
    alpha = overlay[..., 3:] / 255  # Convert 8-bit alpha to a blend weight.
    signal = bg * (1 - alpha) + overlay[..., :3] * alpha
    rng = np.random.default_rng(DAMAGE_SEED)
    rows, shifts = osd._jitter(rng, OUT_HEIGHT_PX)
    return Image.fromarray(osd._image_damage(signal, rng, rows, shifts, osd.SCANLINE_GAIN + SCANLINE_GAIN_OFFSET))


def _choose(candidates: list[tuple[float, float, float]]) -> float:
    """Return the sharpest timestamp among candidates at or above median motion."""
    median_motion = median(motion for _, motion, _ in candidates)
    eligible = (candidate for candidate in candidates if candidate[1] >= median_motion)
    timestamp, _, _ = max(eligible, key=lambda candidate: candidate[2])
    return timestamp


def _extract_frames(ffmpeg: Path, source: Path, seconds: float, output_options: list[str]) -> bytes:
    # Input -ss seeks by timestamps. Accurate seek decodes and drops any lead-in.
    command = [
        ffmpeg, "-nostdin", "-hide_banner", "-loglevel", "error", "-ss", f"{seconds:f}", "-i", source,
        "-map", "0:v:0", *output_options, "pipe:1",
    ]
    try:
        return subprocess.run(command, capture_output=True, check=True).stdout
    except subprocess.CalledProcessError as exc:
        stderr = exc.stderr.decode("utf-8", errors="replace").strip()
        raise FpvError(f"ffmpeg could not extract a thumbnail frame from {source}: {stderr}") from exc
    except OSError as exc:
        raise FpvError(f"Cannot run ffmpeg ({ffmpeg}): {exc}") from exc


def video_frame(
    ffmpeg: Path, ffprobe: Path, source: Path, duration: float | None = None,
    *, to_source: Callable[[float], float] | None = None,
) -> Image.Image:
    """Decode the sharpest frame at or above median motion at its stored size.

    For a trimmed flight, duration is the output's and to_source maps its times to the source.
    """
    if duration is None:
        duration = video_duration(ffprobe, source)
    timestamps = np.linspace(duration * FRAME_START_FRACTION, duration * FRAME_END_FRACTION, FRAME_CANDIDATES)
    width, height = FRAME_ANALYSIS_SIZE_PX
    pair_bytes = 2 * width * height  # Raw gray uses one byte per pixel.
    analysis_options = [
        # The scale filter's area flag averages pixels to dampen analog DVR noise.
        "-vf", f"scale={width}:{height}:flags=area,format=gray",
        # Passthrough keeps consecutive source frames without duplication or dropping.
        "-fps_mode", "passthrough", "-frames:v", "2", "-f", "rawvideo", "-pix_fmt", "gray",
    ]
    candidates = []
    for seconds in timestamps:
        if to_source is not None:
            seconds = to_source(seconds)
        raw = _extract_frames(ffmpeg, source, seconds, analysis_options)
        if len(raw) < pair_bytes:
            continue  # A seek near the end can return fewer than two frames.
        frames = np.frombuffer(raw, dtype=np.uint8, count=pair_bytes).reshape(2, height, width)
        # Convert before subtracting so negative pixel differences do not wrap.
        first, second = frames.astype(np.float32)
        motion = float(np.abs(second - first).mean())
        sharpness = sum(float(np.diff(first, axis=axis).var()) for axis in (0, 1))
        candidates.append((float(seconds), motion, sharpness))

    if not candidates:
        raise FpvError(f"No thumbnail frames found in {source}.")
    png = _extract_frames(ffmpeg, source, _choose(candidates), [
        "-frames:v", "1", "-c:v", "png", "-f", "image2pipe",
    ])
    try:
        with Image.open(BytesIO(png)) as image:
            return image.convert("RGB")
    except OSError as exc:
        raise FpvError(f"Cannot read a thumbnail frame from {source}: {exc}") from exc


def write(
    ffmpeg: Path, ffprobe: Path, source: Path, number: int, cfg: Config, path: Path, duration: float | None = None,
    *, to_source: Callable[[float], float] | None = None,
) -> None:
    frame = video_frame(ffmpeg, ffprobe, source, duration, to_source=to_source)
    image = compose(frame, number, cfg)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        # Pillow's default chroma subsampling keeps these JPEGs within YouTube's 2 MiB Movies limit.
        image.save(path, format="JPEG", quality=JPEG_QUALITY)
    except OSError as exc:
        raise FpvError(f"Cannot write thumbnail {path}: {exc}") from exc
