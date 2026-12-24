"""Draw with terminal pixels what the synchronization computed for this flight.

The items of sync_trace.py are the only input. Optical flow takes long enough to follow live. The search,
refinement and verification finish within seconds, so they play in slow motion from the time each item
arrived, while the render goes on. A scene's position is a function of those times and the clock: a widget
that the view mounts again continues where the previous one stopped.
"""

from functools import lru_cache
from itertools import groupby
from textwrap import wrap

import numpy as np
from rich.segment import Segment
from rich.style import Style
from rich.text import Text
from textual.binding import Binding
from textual.containers import Vertical
from textual.screen import ModalScreen
from textual.strip import Strip
from textual.widgets import Static

from ..console import format_clock
from ..sync_trace import RefineTrace, SearchTrace, VerifyTrace
from .widgets import AMBER, BLUE, GREEN, MUTED, OSD_WHITE, RED, SURFACE

AXES = ("ROLL", "PITCH", "YAW")
# Keyed like TITLES: optical flow has no item.
SCENE_SECONDS = {type(None): 6, SearchTrace: 2.4, RefineTrace: 3.8, VerifyTrace: 2.8}
MIN_WIDTH, MIN_HEIGHT = 32, 7  # cells, below which the scope stays empty
LOCK_SECONDS = 1               # SYNC LOCK shows for the end of the verification scene
REFINE_HOLD = .20              # fraction of its scene during which the refined clock stays still
SEARCH_SCAN_STEPS = 12         # steps of the scan line across one drift rate
LIVE_FLOW_SECONDS = .25          # s between live repaints: more often slows the optical flow it shows
CURVE_POINTS = 2000            # motion samples drawn at most, more than the plot has dots
TITLES = {
    type(None): ("OPTICAL FLOW", "Measuring camera motion between frames"),
    SearchTrace: ("GLOBAL SEARCH", "Trying every offset at {} drift rates"),
    RefineTrace: ("REFINE", "Sliding the video onto the gyro"),
    VerifyTrace: ("VERIFY", "Checking each 10-second window on its own"),
}
DEEP_AMBER = "#5A3A00"
OUTLIER = "#AC706B"
BRAILLE_BITS = np.array(((1, 8), (2, 16), (4, 32), (64, 128)), np.uint8)
BRAILLE = np.array([chr(0x2800 + dots) if dots else " " for dots in range(256)])
GRAY_PALETTE = tuple(f"#{i:02x}{i:02x}{i:02x}" for i in range(0, 256, 8))
FLOW_PALETTE = (*GRAY_PALETTE, DEEP_AMBER, MUTED, AMBER)


def heat_palette():
    stops = (SURFACE, DEEP_AMBER, AMBER, OSD_WHITE)
    colors = [[int(color[i:i + 2], 16) for i in (1, 3, 5)] for color in stops]
    return tuple("#%02x%02x%02x" % tuple(rgb) for rgb in
                 np.rint([np.interp(np.linspace(0, 1, 32), (0, .35, .76, 1), channel)
                          for channel in zip(*colors)]).astype(int).T)


HEAT_PALETTE = heat_palette()


def raster(x, y, width, height):
    """Expand only the visible segments before reducing the dots to braille cells."""

    dots = np.zeros((height, width), bool)
    ok = np.isfinite(x) & np.isfinite(y)
    cols = np.rint(np.clip(np.nan_to_num(x), 0, width - 1)).astype(int)
    rows = np.rint(np.clip(np.nan_to_num(y), 0, height - 1)).astype(int)
    dots[rows[ok], cols[ok]] = True
    pairs = np.flatnonzero(ok[1:] & ok[:-1])
    dx, dy = np.diff(cols)[pairs], np.diff(rows)[pairs]
    count = np.maximum(np.abs(dx), np.abs(dy))
    segments = np.repeat(np.arange(len(pairs)), count)
    fraction = (np.arange(count.sum()) - np.repeat(np.cumsum(count) - count, count)) / count[segments]
    col = np.rint(cols[pairs[segments]] + dx[segments] * fraction).astype(int)
    row = np.rint(rows[pairs[segments]] + dy[segments] * fraction).astype(int)
    dots[row, col] = True
    return dots


def bits(dots):
    h, w = dots.shape
    return (dots.reshape(h // 4, 4, w // 2, 2) * BRAILLE_BITS[None, :, None, :]).sum(axis=(1, 3))


def styled(cells, colors):
    """Join consecutive runs so Textual gets one span for each uninterrupted color."""

    result = Text(no_wrap=True, end="")
    start = 0
    for i, color in enumerate(colors):
        if color != colors[start]:
            result.append("".join(cells[start:i]), colors[start])
            start = i
    if len(cells):
        result.append("".join(cells[start:]), colors[start])
    return result


def braille(primary, secondary=None, color=AMBER, other=BLUE, overlap=OSD_WHITE):
    primary = bits(primary)
    if secondary is None:
        return [Text("".join(BRAILLE[row]), color, end="") for row in primary]
    secondary = bits(secondary)
    return [styled(BRAILLE[a | b], np.where(b == 0, color, np.where(a == 0, other, overlap)).tolist())
            for a, b in zip(primary, secondary)]


@lru_cache(maxsize=2304)
def half_style(top, bottom):
    return Style(color=top, bgcolor=bottom)


def half_rows(values, palette):
    colored = [[palette[i] for i in row] for row in values]
    rows = []
    for top, bottom in zip(colored[::2], colored[1::2]):
        styles = [half_style(a, b) for a, b in zip(top, bottom)]
        rows.append(styled("▀" * len(top), styles))
    return rows


def frame_pixels(sample, width, height):
    """Palette indices of the frame and its tracked points, two pixels per terminal row."""
    gray = sample.frame
    source_h, source_w = gray.shape
    y = (np.arange(height * 2) + .5) / (height * 2)
    x = (np.arange(width) + .5) / width
    low, high = np.percentile(gray, (2, 98))
    scaled = gray[(y * source_h).astype(int)[:, None], (x * source_w).astype(int)]
    image = np.rint(np.clip((scaled - low) / max(high - low, 1), 0, 1) * (len(GRAY_PALETTE) - 1))
    mask_start, mask_end = sample.mask
    image[(y < mask_start) | (y >= mask_end)] *= .55
    image = image.astype(np.uint8)

    p0, p1, inlier = sample.p0, sample.p1, sample.inlier
    scale = np.array((width / source_w, height * 2 / source_h))
    valid = np.isfinite(p0).all(axis=1) & np.isfinite(p1).all(axis=1)
    valid &= ((p1 >= 0) & (p1 < (source_w, source_h))).all(axis=1)
    order = np.flatnonzero(valid)
    order = order[np.argsort(~inlier[order], kind="stable")]
    end = (p1[order] * scale).astype(int)
    # Keep one current point per 2×2 terminal cells, with inliers first: points thinned for display.
    _, first = np.unique((end[:, 1] // 4) * ((width + 1) // 2) + end[:, 0] // 2, return_index=True)
    end, order = end[first], order[first]
    start = np.clip((p0[order] * scale).astype(int), 0, (width - 1, height * 2 - 1))
    colors = len(GRAY_PALETTE)
    for a, b in zip(start, end):
        length = int(max(abs(a - b)))
        if length > 1:
            cols, rows = np.rint(np.linspace(a, b, length, endpoint=False)).astype(int).T
            image[rows, cols] = colors
    image[end[:, 1], end[:, 0]] = colors + np.where(inlier[order], 2, 1)
    return image


def legend(*labels):
    return Text("  ·  ", end="").join(Text(name, color, end="") for name, color in labels)


def moments(values, present):
    """Mean and deviation of each axis over the samples `present`."""
    count = np.maximum(present.sum(axis=1, keepdims=True), 1)
    mean = np.where(present, values, 0).sum(axis=1, keepdims=True) / count
    deviation = np.sqrt(np.where(present, (values - mean) ** 2, 0).sum(axis=1, keepdims=True) / count)
    return mean, np.maximum(deviation, 1e-12)


def normalise(values):
    """Zero mean and unit deviation on each axis. Missing samples stay missing."""
    mean, deviation = moments(values, np.isfinite(values))
    return (values - mean) / deviation


def axis_rows(height):
    return np.diff(np.linspace(0, height, 4, dtype=int))


def axis_plot(height, width, x, primary, *, label_w=6, other_x=None, secondary=None, correlation=None):
    rows = []
    plot_w = width - label_w
    for i, (name, h) in enumerate(zip(AXES, axis_rows(height))):
        if not h:
            continue
        axis_title = name if correlation is None else f"{name}  r {correlation[i]:.2f}"
        span = 3
        if secondary is not None:
            values = np.abs((primary[i], secondary[i]))
            span = max(span, values[np.isfinite(values)].max(initial=0))

        def dots(t, values):
            return raster(t * (plot_w * 2 - 1), (.5 - values[i] / (2 * span)) * (h * 4 - 1), plot_w * 2, h * 4)

        graph = braille(dots(x, primary), None if secondary is None else dots(other_x, secondary))
        for j, row in enumerate(graph):
            label = Text(f"{axis_title if j == 0 else '':<{label_w}}", "bold", end="")
            if j == 0 and correlation is not None:
                label.stylize(MUTED, len(name), len(axis_title))
            rows.append(label.append_text(row))
    return rows


def playback(later, now):
    """Return the index of the scene on screen at `now` and its progress from 0 to 1.

    A scene starts when the previous one ends, or when its item arrives if that is later.
    """
    end = later[0][0]
    for i, (at, item) in enumerate(later):
        begin = max(end, at)
        if now < begin:
            return i - 1, 1.0
        end = begin + SCENE_SECONDS[type(item)]
        if now < end:
            return i, (now - begin) / (end - begin)
    return len(later) - 1, 1.0


class SyncScope(Static):
    """Change only this widget when a scene advances, keeping the checklist and GO in place."""

    def __init__(self, record, **kwargs):
        super().__init__(markup=False, **kwargs)
        self.trace = record.trace
        self.shown = None  # the arguments of state(), kept for a resize
        self.last = None
        self.heat = {}
        self.verify_shown = 0
        self.live_drawn = float("-inf")
        self.strips = []

    def play(self, now, *, error="", synced=False):
        """Follow a render: the latest flow sample, then the other scenes in slow motion.

        `synced` says that the render has left the sync stages. After an `error` the last real scene stays.
        """
        later = self.trace.later
        if not later:
            if self.trace.samples and (error or now - self.live_drawn >= LIVE_FLOW_SECONDS):
                self.live_drawn = now
                self.state(None, 1.0, error=error)
            return
        index, progress = (len(later) - 1, 1.0) if error else playback(later, now)
        last = len(later) - 1
        behind = (index, progress) != (last, 1.0) and (synced or index < last)
        self.state(later[index][1], progress, note="Replay in slow motion" if behind else "", error=error)

    def state(self, item, progress, *, note="", error=""):
        """Show the scene of `item`, or optical flow when it is None, at `progress` from 0 to 1."""
        self.shown = item, min(1.0, max(0.0, progress)), note, error
        self.refresh_frame()

    def on_resize(self):
        self.last = None
        self.refresh_frame()

    def refresh_frame(self):
        if self.shown is None:
            return
        item, p, note, error = self.shown
        width, height = self.content_size
        if width < MIN_WIDTH or height < MIN_HEIGHT:
            self.last, self.strips = None, []
            self.refresh()
            return
        animation = self.app.animation_level != "none"
        p = p if animation else 1.0
        windows = flash_from = 0
        lock = False
        if item is None:
            samples = self.trace.samples
            position = len(samples), min(len(samples) - 1, int(p * len(samples)))
        elif isinstance(item, SearchTrace):
            sweep_steps = len(item.drifts) * SEARCH_SCAN_STEPS
            position = (*divmod(min(sweep_steps, int(p / .85 * sweep_steps)), SEARCH_SCAN_STEPS), p >= .90)
        elif isinstance(item, RefineTrace):
            position = round(min(1 - REFINE_HOLD, p) * 100)
        else:
            seconds = SCENE_SECONDS[VerifyTrace]
            verify_time = p * seconds
            lock_at = seconds - LOCK_SECONDS
            lock = item.sd is not None and not error and verify_time >= lock_at
            # Leave two normal repaint intervals between the last landing and the lock.
            windows = min(len(item.windows), int(verify_time / (lock_at - .24) * len(item.windows)))
            flash_from = min(windows, self.verify_shown) if animation and not lock else windows
            position = windows, flash_from, lock
        self.verify_shown = windows
        key = width, height, id(item), position, note, error
        if key == self.last:
            return
        self.last = key

        name, caption = TITLES[type(item)]
        if isinstance(item, SearchTrace):
            caption = caption.format(len(item.drifts))
        title = Text(name, "bold", end="")
        if item is not None and item.cycles > 1:
            title.append(f"  ·  Power cycle {item.cycle}/{item.cycles}", AMBER)
        if note:
            title.append(f"  ·  {note}", MUTED)
        if len(title) + len(caption) + 5 <= width:
            title.append("  ·  " + caption)

        failure = [Text(row, RED, end="") for row in wrap(error, width, max_lines=3)]
        if height - len(failure) < MIN_HEIGHT:
            failure = []  # the checklist shows the error in full
        height -= len(failure)
        if item is None:
            body = self.optical(width, height - 2, position[1])
        elif isinstance(item, SearchTrace):
            body = self.search(item, width, height - 1, *position)
        elif isinstance(item, RefineTrace):
            body = self.refine(item, width, height - 2, position / 100)
        else:
            body = self.verify(item, width, height - 1, windows, flash_from, lock)
        # The plots already use terminal coordinates. Give Textual rows directly to skip text layout.
        style, console = self.rich_style, self.app.console
        self.strips = [
            Strip(Segment.apply_style(row.render(console), style + console.get_style(row.style)))
            if isinstance(row, Text) else Strip(Segment.apply_style(row, style))
            for row in (title, *body, *failure)
        ]
        self.refresh()

    def render(self):
        return Text("\n".join(strip.text for strip in self.strips), no_wrap=True, overflow="crop", end="")

    def render_line(self, y):
        if y < len(self.strips):
            return self.strips[y].adjust_cell_length(self.content_size.width, self.rich_style)
        return Strip.blank(self.content_size.width, self.rich_style)

    def optical(self, width, height, index):
        sample = self.trace.samples[index]
        source_h, source_w = sample.frame.shape
        aspect = 2 * source_w / source_h
        image_w = min(int(width * .55), round(height * aspect))
        image_h = min(height, max(1, round(image_w / aspect)))
        pixels = frame_pixels(sample, image_w, image_h).tolist()
        image = [
            [Segment("▀" * sum(1 for _ in run), half_style(FLOW_PALETTE[a], FLOW_PALETTE[b]))
             for (a, b), run in groupby(zip(top, bottom))]
            for top, bottom in zip(pixels[::2], pixels[1::2])
        ]
        labels = legend(("Video inliers", AMBER), ("Rejected", MUTED))
        motion = (f"dx {sample.dx:+.1f} px  dy {sample.dy:+.1f} px  roll {sample.roll:+.1f}°"
                  if np.isfinite(sample.dx) else "No affine motion")
        detail = f"   Video {sample.time:.2f} s   {motion}"
        if len(labels) + len(detail) <= width:
            labels.append(detail)
        times = self.trace.times
        # Up to the sampled pair, whose motion is missing when it had none.
        end = np.searchsorted(times, sample.times[-1:].max(initial=sample.time), side="right")
        stride = max(1, -(-end // CURVE_POINTS))
        curves = axis_plot(height, width - image_w - 2, times[:end:stride] / max(sample.time, 1e-9),
                           normalise(self.trace.rates[:, :end:stride]))
        top = (height - image_h) // 2
        style = Style.null()
        blank = [Segment(" " * image_w, style)]
        image = [blank] * top + image + [blank] * (height - image_h - top)
        console = self.app.console
        return [labels, *(
            [*row, Segment("  ", style),
             *Segment.apply_style(curve.render(console), console.get_style(curve.style))]
            for row, curve in zip(image, curves)
        )]

    def search(self, t, width, height, scored, edge, done):
        drifts, edges = t.drifts, t.edges
        n = len(drifts)
        label_w = 7
        columns = width - label_w
        profile_h = 4 if height >= n + 7 else 3 if 2 * (height - 6) >= n else 1
        pixels = 2 * max(1, height - profile_h - 3)
        if (id(t), columns) not in self.heat:
            low, high = float(np.median(t.heat)), float(t.heat.max())
            strength = np.clip((t.heat - low) / max(high - low, 1e-9), 0, 1)
            # Max-pool to the display columns so even the narrowest peak remains visible.
            if columns <= strength.shape[1]:
                starts = (np.arange(columns) * strength.shape[1] + columns - 1) // columns
                strength = np.maximum.reduceat(strength, starts, axis=1)
            else:
                strength = strength[:, np.arange(columns) * strength.shape[1] // columns]
            self.heat[id(t), columns] = strength
        strength = self.heat[id(t), columns]
        heat = np.rint((len(HEAT_PALETTE) - 1) * strength ** 1.65).astype(np.uint8)
        heat[scored:] = 0
        peak = np.max(strength[:scored], axis=0, initial=0)
        if scored < n:
            head = (columns - 1) * edge // (SEARCH_SCAN_STEPS - 1)
            heat[scored, :head] = np.rint((len(HEAT_PALETTE) - 1) * strength[scored, :head] ** 1.65)
            heat[scored, head] = len(HEAT_PALETTE) - 1
            peak[:head] = np.maximum(peak[:head], strength[scored, :head])

        if pixels >= n:
            drift_bins = np.arange(pixels) * n // pixels
            display = heat[drift_bins]

            def drift_y(i):
                return (np.searchsorted(drift_bins, i) + np.searchsorted(drift_bins, i + 1) - 1) // 2
        else:
            starts = (np.arange(pixels) * n + pixels - 1) // pixels
            display = np.maximum.reduceat(heat, starts, axis=0)

            def drift_y(i):
                return i * pixels // n

        def offset_x(offset):
            return min(columns - 1, max(0, int((offset - edges[0]) / (edges[-1] - edges[0]) * columns)))

        heading = Text("ms/s   ", MUTED, end="")
        runner_row, runner_col = -1, -1
        if done:
            offset, _, score = t.winner
            col = offset_x(offset)
            label = f"{offset:+.1f} s  score {score:.2f}"
            if col + 3 + len(label) <= columns:
                heading.append(" " * col + "▼  " + label, f"bold {OSD_WHITE}")
            else:
                heading.append(label.rjust(col - 2) + "  ▼", f"bold {OSD_WHITE}")
            if t.rival:
                rival, drift = t.rival
                runner_row = drift_y(np.argmin(np.abs(drifts - drift))) // 2
                runner_col = offset_x(rival)

        lines = [heading]
        # The ends of the axis win over its middle when only two rows are left.
        drift_labels = {drift_y(n // 2) // 2: "0", 0: f"{drifts[0] * 1000:+.0f}",
                        pixels // 2 - 1: f"{drifts[-1] * 1000:+.0f}"}
        for i, row in enumerate(half_rows(display, HEAT_PALETTE)):
            if i == runner_row:
                background = HEAT_PALETTE[min(display[2 * i:2 * i + 2, runner_col])]
                row = row[:runner_col].append("▾", half_style(MUTED, background)).append_text(row[runner_col + 1:])
            lines.append(Text(f"{drift_labels.get(i, ''):>4}   ", MUTED, end="").append_text(row))

        peak_dots = raster(np.arange(columns) * 2 + .5, (1 - peak) * (profile_h * 4 - 1),
                           columns * 2, profile_h * 4)
        for i, row in enumerate(braille(peak_dots)):
            lines.append(Text(f"{'Best' if i == 0 else '':>4}   ", MUTED, end="").append_text(row))
        first, middle, last = (f"{offset:+.1f} s" for offset in edges[[0, len(edges) // 2, -1]])
        ticks = first.ljust((columns - len(middle)) // 2) + middle
        ticks += last.rjust(columns - len(ticks))
        lines.append(Text(" " * label_w + ticks, MUTED, end=""))
        if done:
            summary = Text(f"Ratio {t.ratio:.2f}, needs {t.min_ratio:.2f}",
                           RED if t.ratio < t.min_ratio else "", end="")
            if runner_col >= 0:
                summary.append("   ▾ Runner-up", MUTED)
        else:
            summary = Text(f"{scored} / {n} drift rates scored", end="")
        return [*lines, summary]

    def shift_scores(self, t):
        """The verification's scores around the clock for the window shown in the refinement, if it got there."""
        for _, item in self.trace.later:
            if isinstance(item, VerifyTrace) and item.cycle == t.cycle:
                i = int(np.argmin(np.abs(item.windows[:, 0] - t.start)))
                if np.isfinite(item.scores[i]).any():
                    return item.shifts, item.scores[i]
        return None

    def refine(self, t, width, height, progress):
        label_w = 15
        final_offset, final_drift, final_score = t.candidates[-1]
        seconds = (t.end - t.start) * (1 + final_drift)
        gyro_x = (t.times - t.start) / (t.end - t.start)
        seed_offset, seed_drift, _ = t.candidates[0]
        correction = np.abs((final_offset - seed_offset) + (final_drift - seed_drift) * np.array([t.start, t.end]))
        # A correction smaller than two dots cannot be seen: show the scores around the clock first.
        scores = self.shift_scores(t)
        sweep = .45 if scores and max(correction) * (2 * (width - label_w)) / seconds < 2 else 0
        curve = None
        if progress < sweep and height >= 4:
            i = int(progress / sweep * (len(scores[0]) - 1))
            shift, score = scores[0][i], scores[1][i]
            offset, drift = final_offset + shift, final_drift
            status = f"Verification sweep  {shift * 1000:+.0f} ms  ·  Score {score:.3f}"
            curve = self.shift_curve(width, *scores, i)
        else:
            fraction = np.clip((progress - sweep) / (1 - REFINE_HOLD - sweep), 0, 1)
            offset, drift, score = t.candidates[min(len(t.candidates) - 1, int(fraction * len(t.candidates)))]
            status = f"Offset {offset:+.3f} s  Drift {drift * 1000:+.2f} ms/s  Score {score:.3f}"
        x = gyro_x + ((offset - final_offset) + (drift - final_drift) * t.times) / seconds
        video, gyro, correlation = self.refine_values(t, x, gyro_x)
        names = ("Video", AMBER), ("Gyro", BLUE), ("Overlap", OSD_WHITE)
        labels = legend(*names)
        if len(labels) + len(status) + 2 > width:
            labels = legend(*names[:2])  # the numbers matter more than the third color
        labels.append("  " + status)
        window = f"   {format_clock(round(t.start))}–{format_clock(round(t.end))} video time"
        if len(labels) + len(window) <= width:
            labels.append(window, MUTED)
        lines = axis_plot(height - bool(curve), width, x, video, label_w=label_w,
                          other_x=gyro_x, secondary=gyro, correlation=correlation)
        return [labels, *lines, *([] if curve is None else [curve])]

    @staticmethod
    def refine_values(t, x, gyro_x):
        # Compare the drawn curves at common times, using the recorded gyro samples.
        aligned = np.array([np.interp(x, gyro_x, axis, left=np.nan, right=np.nan) for axis in t.gyro])
        covered = np.isfinite(t.image) & np.isfinite(aligned)
        image = normalise(np.where(covered, t.image, np.nan))
        mean, deviation = moments(aligned, covered)
        r = np.nansum(image * np.where(covered, (aligned - mean) / deviation, np.nan), axis=1)
        r /= np.maximum(covered.sum(axis=1), 1)
        video = np.where((x >= 0) & (x <= 1), image * np.where(r < 0, -1, 1)[:, None], np.nan)
        # The gyro curve stays put while the video slides over it.
        return video, (t.gyro - mean) / deviation, np.minimum(1, np.abs(r))

    @staticmethod
    def shift_curve(width, shifts, scores, cursor):
        label = "Shift score  "
        width -= len(label)
        x = (shifts - shifts[0]) / (shifts[-1] - shifts[0]) * (width * 2 - 1)
        dots = raster(x, 3 * (1 - scores / np.nanmax(scores)), width * 2, 4)
        marker = np.zeros_like(dots)
        marker[:, int(round(x[cursor]))] = True
        return Text(label, MUTED, end="").append_text(braille(dots, marker, MUTED, AMBER, AMBER)[0])

    def verify(self, t, width, height, shown, flash_from, lock):
        windows = t.windows  # in chronological order, as the verification went
        end = t.video_end
        limit = t.limit * 1000
        done = shown == len(windows)
        label_w = 20 if width >= len(windows) + 20 else 8
        no_peak = "too smooth to judge"
        header = legend(("● agree", AMBER), ("× outlier", OUTLIER))
        if label_w < len(no_peak):
            header.append("  ·  ╵ " + no_peak, MUTED)
        if lock:
            header = Text("SYNC LOCK".center(width), f"bold {GREEN} on #19362A", end="")
        w, h = width - label_w, height - 3

        def residual_y(ms):
            return np.rint(np.clip((60 - ms) / 120, 0, 1) * (h - 1)).astype(int)

        upper, zero, lower = residual_y(np.array([limit, 0, -limit]))
        ws, we, residual = windows.T
        use = np.abs(residual) <= t.limit
        columns = np.clip(np.rint((ws + we) / 2 / end * (w - 1)).astype(int), 0, w - 1)
        if w >= len(windows):
            # Spread colliding windows by the nearest available columns in time order.
            order = np.arange(len(windows))
            columns = np.maximum.accumulate(np.clip(columns - order, 0, w - len(windows))) + order
        y = np.where(np.isfinite(residual), residual_y(np.nan_to_num(residual) * 1000), h)
        plot = np.full((h + 1, w), " ", dtype="<U1")
        plot[[upper, lower]] = "─"
        plot[zero] = "┄"
        marks = np.where(y == h, "╵", np.where(use, "●", "×"))
        plot[y[:shown], columns[:shown]] = marks[:shown]
        backgrounds = [SURFACE if i < upper or i > lower else "#22252A" for i in range(h + 1)]
        colors = [[f"{'#4A504F' if i == zero else '#42464B'} on {bg}"] * w
                  for i, bg in enumerate(backgrounds)]
        for i in range(shown):
            row = y[i]
            color = MUTED if row == h else OSD_WHITE if i >= flash_from else AMBER if use[i] else OUTLIER
            colors[row][columns[i]] = half_style(color, backgrounds[row])

        rows = [header]
        labels = {upper: f"+{limit:.0f} ms", zero: "0", lower: f"−{limit:.0f} ms"}
        tick_label = no_peak if label_w >= len(no_peak) else "No peak"
        for i, row in enumerate(plot):
            name = tick_label.ljust(label_w) if i == h else labels.get(i, "").rjust(label_w - 2) + "  "
            label = Text(name, MUTED, end="")
            rows.append(label.append_text(styled(row, colors[i])))
        no_peak_count = np.count_nonzero(~np.isfinite(residual))
        if not done:
            summary = f"{shown} / {len(windows)} windows checked"
        else:
            verdict = ("Verification failed" if t.sd is None else
                       f"{t.agreeing} windows agree · sd {t.sd * 1000:.1f} ms")
            summary = f"{verdict} · {no_peak_count} {no_peak}"
        rows.append(Text(summary, end=""))
        return rows


class SyncReplay(ModalScreen[None]):
    """Use the same scenes as Render while giving the viewer control over playback."""

    BINDINGS = [
        Binding("left", "previous", show=False), Binding("right", "next", show=False),
        Binding("space", "pause", show=False), Binding("escape", "dismiss", show=False),
    ]

    def __init__(self, record):
        super().__init__()
        self.record = record
        self.trace = record.trace  # a later render of the recording starts a new list
        self.scene, self.elapsed, self.paused = 0, 0.0, False

    def compose(self):
        with Vertical(id="replay-dialog"):
            yield Static(f"SYNC REPLAY · {self.record.display_name}", classes="section", markup=False)
            yield SyncScope(self.record, id="replay-scope")
            yield Static(id="replay-controls")

    def on_mount(self):
        self.clock = self.app.station.clock()
        self.set_interval(.1, self.tick)
        self.controls()
        self.call_after_refresh(self.paint)

    def scenes(self):
        return [None] * bool(self.trace.samples) + [item for _, item in self.trace.later]

    def tick(self):
        now = self.app.station.clock()
        if not self.paused and self.app.animation_level != "none":
            self.elapsed += now - self.clock
            scenes = self.scenes()
            seconds = SCENE_SECONDS[type(scenes[self.scene])]
            if self.elapsed >= seconds and self.scene < len(scenes) - 1:
                self.elapsed -= seconds
                self.scene += 1
        self.clock = now
        self.paint()

    def paint(self):
        scenes = self.scenes()
        item = scenes[self.scene]
        last = self.record.trace is self.trace and self.scene == len(scenes) - 1
        self.query_one(SyncScope).state(
            item, self.elapsed / SCENE_SECONDS[type(item)], note="Replay",
            error=self.record.sync_error if last else "")

    def controls(self):
        status = "Paused" if self.paused else "Playing"
        self.query_one("#replay-controls", Static).update(
            f"←/→  Scene   Space  Pause/resume   Esc  Close   ·   {status}", layout=False)

    def change(self, step):
        self.scene = min(len(self.scenes()) - 1, max(0, self.scene + step))
        self.elapsed = 0
        self.paint()

    def action_previous(self):
        self.change(-1)

    def action_next(self):
        self.change(1)

    def action_pause(self):
        self.paused = not self.paused
        self.controls()
