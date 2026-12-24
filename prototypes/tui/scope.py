"""Draw the captured sync evidence with terminal pixels and the mock's job clock."""

from functools import lru_cache
from itertools import groupby
from time import monotonic

import numpy as np
from rich.segment import Segment
from rich.style import Style
from rich.text import Text
from textual.binding import Binding
from textual.containers import Vertical
from textual.screen import ModalScreen
from textual.strip import Strip
from textual.widgets import Static

from model import SYNC_SCENE_SECONDS, TRACE_PATH, duration
from widgets import AMBER, GREEN, MUTED, OSD_WHITE, RED, SURFACE

BLUE = "#6CB6FF"
AXES = ("ROLL", "PITCH", "YAW")
SCENES = ("OPTICAL FLOW", "GLOBAL SEARCH", "REFINE", "VERIFY")
CAPTIONS = ("Measuring camera motion between frames", "Trying every offset at 21 drift rates",
            "Sliding the video onto the gyro", "Checking each 10-second window on its own")
LOCK_SECONDS = 1
REFINE_HOLD = .20
SEARCH_SCAN_STEPS = 12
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


def load_trace():
    try:
        with np.load(TRACE_PATH, allow_pickle=False) as archive:
            return dict(archive)
    except FileNotFoundError:
        return None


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


def frame_pixels(trace, index, width, height):
    gray = trace["frames_gray"][index]
    source_h, source_w = gray.shape
    y = (np.arange(height * 2) + .5) / (height * 2)
    x = (np.arange(width) + .5) / width
    low, high = np.percentile(gray, (2, 98))
    sample = gray[(y * source_h).astype(int)[:, None], (x * source_w).astype(int)]
    image = np.rint(np.clip((sample - low) / max(high - low, 1), 0, 1) * (len(GRAY_PALETTE) - 1))
    mask_start, mask_end = trace["mask_bounds"]
    image[(y < mask_start) | (y >= mask_end)] *= .55
    image = image.astype(np.uint8)

    p0, p1 = (trace[key][index] for key in ("frames_p0", "frames_p1"))
    inlier = trace["frames_inlier"][index]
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


def axis_rows(height):
    return np.diff(np.linspace(0, height, 4, dtype=int))


def axis_plot(height, width, x, primary, *, label_w=6, other_x=None, secondary=None, correlation=None):
    rows = []
    plot_w = width - label_w
    for i, (name, h) in enumerate(zip(AXES, axis_rows(height))):
        if not h:
            continue
        axis_title = name if correlation is None else f"{name}  r {correlation[i]:.2f}"
        span = 3 if secondary is None else max(3, np.nanmax(np.abs((primary[i], secondary[i]))))

        def dots(t, values):
            return raster(t * (plot_w * 2 - 1), (.5 - values[i] / (2 * span)) * (h * 4 - 1), plot_w * 2, h * 4)

        graph = braille(dots(x, primary), None if secondary is None else dots(other_x, secondary))
        for j, row in enumerate(graph):
            label = Text(f"{axis_title if j == 0 else '':<{label_w}}", "bold", end="")
            if j == 0 and correlation is not None:
                label.stylize(MUTED, len(name), len(axis_title))
            rows.append(label.append_text(row))
    return rows


class SyncScope(Static):
    """Change only this widget when a scene advances, keeping the checklist and GO in place."""

    def __init__(self, trace, *, replay=False, **kwargs):
        super().__init__(markup=False, **kwargs)
        self.trace, self.replay = trace, replay
        self.scene, self.progress, self.simulated = 0, 0.0, ""
        self.animation = True
        self.last = None
        self.heat = {}
        self.verify_windows = trace["verify_windows"][np.argsort(trace["verify_windows"][:, 0])]
        self.verify_shown = 0
        self.image_rates = self.normalise(trace["image_rates"])
        self.curve = trace["window_shift_curve"][np.argsort(trace["window_shift_curve"][:, 0])]
        self.strips = []

    @staticmethod
    def normalise(values):
        scalars = np.nanstd(values, axis=1, keepdims=True)
        return (values - np.nanmean(values, axis=1, keepdims=True)) / np.maximum(scalars, 1e-12)

    def state(self, scene, progress, simulated=""):
        self.scene, self.progress, self.simulated = scene, min(1.0, max(0.0, progress)), simulated
        self.animation = self.app.animation_level != "none"
        self.refresh_frame()

    def on_resize(self):
        self.last = None
        self.refresh_frame()

    def refresh_frame(self):
        width, height = self.content_size
        if width < 32 or height < 7:
            return
        t = self.trace
        p = self.progress if self.animation else 1.0
        frame = min(len(t["frames_gray"]) - 1, int(p * len(t["frames_gray"])))
        drifts = len(t["search_drifts"])
        sweep_steps = drifts * SEARCH_SCAN_STEPS
        scored, edge = divmod(min(sweep_steps, int(p / .85 * sweep_steps)), SEARCH_SCAN_STEPS)
        search_done = p >= .90
        refine_progress = min(1 - REFINE_HOLD, p)
        verify_time = p * SYNC_SCENE_SECONDS[3]
        lock_at = SYNC_SCENE_SECONDS[3] - LOCK_SECONDS
        lock = self.animation and verify_time >= lock_at
        # Leave two normal repaint intervals between the last landing and the lock.
        windows = min(len(self.verify_windows), int(verify_time / (lock_at - .24) * len(self.verify_windows)))
        flash_from = min(windows, self.verify_shown) if self.animation and not lock else windows
        self.verify_shown = windows if self.scene == 3 else 0
        position = (frame, (scored, edge, search_done), round(refine_progress * 100),
                    (windows, flash_from, lock))[self.scene]
        key = (width, height, self.scene, position, self.simulated)
        if key == self.last:
            return
        self.last = key
        title = Text(SCENES[self.scene], "bold", end="")
        if self.replay:
            title.append("  ·  Replay of a recorded flight", MUTED)
        caption = "  ·  " + CAPTIONS[self.scene]
        if not self.replay or len(title) + len(caption) <= width:
            title.append(caption)
        if self.simulated:
            title.append("   Simulated failure", RED)
        if self.scene == 0:
            body = self.optical(width, height - 2, frame)
        elif self.scene == 1:
            body = self.search(width, height - 1, scored, edge, search_done)
        elif self.scene == 2:
            body = self.refine(width, height - 2, refine_progress)
        else:
            body = self.verify(width, height - 1, windows, flash_from, lock)
        # The plots already use terminal coordinates. Give Textual rows directly to skip text layout.
        style, console = self.rich_style, self.app.console
        self.strips = [
            Strip(Segment.apply_style(row.render(console), style + console.get_style(row.style)))
            if isinstance(row, Text) else Strip(Segment.apply_style(row, style))
            for row in (title, *body)
        ]
        self.refresh()

    def render(self):
        return Text("\n".join(strip.text for strip in self.strips), no_wrap=True, overflow="crop", end="")

    def render_line(self, y):
        if y < len(self.strips):
            return self.strips[y]
        return Strip.blank(self.content_size.width, self.rich_style)

    def optical(self, width, height, index):
        t = self.trace
        source_h, source_w = t["frames_gray"].shape[1:]
        aspect = 2 * source_w / source_h
        image_w = min(int(width * .55), round(height * aspect))
        image_h = min(height, max(1, round(image_w / aspect)))
        pixels = frame_pixels(t, index, image_w, image_h).tolist()
        image = [
            [Segment("▀" * sum(1 for _ in run), half_style(FLOW_PALETTE[a], FLOW_PALETTE[b]))
             for (a, b), run in groupby(zip(top, bottom))]
            for top, bottom in zip(pixels[::2], pixels[1::2])
        ]
        time, _, dx, dy, angle = t["frames_motion"][index]
        labels = legend(("Video inliers", AMBER), ("Rejected", MUTED))
        motion = f"dx {dx:+.1f} px  dy {dy:+.1f} px  roll {angle:+.1f}°" if np.isfinite(dx) else "No affine motion"
        detail = f"   Video {time:.2f} s   {motion}"
        if len(labels) + len(detail) <= width:
            labels.append(detail)
        end = np.searchsorted(t["image_time"], time, side="right")
        x = t["image_time"][:end] / max(time, 1e-9)
        curves = axis_plot(height, width - image_w - 2, x, self.image_rates[:, :end])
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

    def search(self, width, height, scored, edge, done):
        t = self.trace
        drifts, edges = t["search_drifts"], t["search_edges"]
        n = len(drifts)
        label_w = 7
        columns = width - label_w
        profile_h = 4 if height >= n + 7 else 3 if 2 * (height - 6) >= n else 1
        pixels = 2 * max(1, height - profile_h - 3)
        if columns not in self.heat:
            scores = t["search_heat"]
            low, high = float(np.median(scores)), float(scores.max())
            strength = np.clip((scores - low) / max(high - low, 1e-9), 0, 1)
            # Max-pool to the display columns so even the narrowest peak remains visible.
            if columns <= scores.shape[1]:
                starts = (np.arange(columns) * scores.shape[1] + columns - 1) // columns
                strength = np.maximum.reduceat(strength, starts, axis=1)
            else:
                strength = strength[:, np.arange(columns) * scores.shape[1] // columns]
            self.heat[columns] = strength
        strength = self.heat[columns]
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
            drift_y = lambda i: (np.searchsorted(drift_bins, i) + np.searchsorted(drift_bins, i + 1) - 1) // 2
        else:
            starts = (np.arange(pixels) * n + pixels - 1) // pixels
            display = np.maximum.reduceat(heat, starts, axis=0)
            drift_y = lambda i: i * pixels // n

        def offset_x(offset):
            return min(columns - 1, int((offset - edges[0]) / (edges[-1] - edges[0]) * columns))

        heading = Text("ms/s   ", MUTED, end="")
        runner_row, runner_col = -1, -1
        if done:
            offset, _, score = t["winner"]
            col = offset_x(offset)
            label = f"{offset:+.1f} s  score {score:.2f}"
            if col + 3 + len(label) <= columns:
                heading.append(" " * col + "▼  " + label, f"bold {OSD_WHITE}")
            else:
                heading.append(label.rjust(col - 2) + "  ▼", f"bold {OSD_WHITE}")
            rival, drift, _ = t["rival"]
            if np.isfinite(rival):
                runner_row = drift_y(np.argmin(np.abs(drifts - drift))) // 2
                runner_col = offset_x(rival)

        lines = [heading]
        drift_labels = {0: "-5", drift_y(n // 2) // 2: "0", pixels // 2 - 1: "+5"}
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
            ratio = self.simulated or f"Ratio {float(t['ratio']):.2f}, needs {float(t['min_ratio']):.2f}"
            summary = Text(ratio, RED if self.simulated else "", end="")
            if runner_col >= 0:
                summary.append("   ▾ Runner-up", MUTED)
        else:
            summary = Text(f"{scored} / {n} drift rates scored", end="")
        return [*lines, summary]

    def refine(self, width, height, progress):
        t = self.trace
        times, candidates = t["window_time"], t["candidates"]
        start, end = float(t["window_start"]), float(t["window_end"])
        label_w = 15
        final_offset, final_drift = t["clock"]
        seconds = (end - start) * (1 + final_drift)
        gyro_x = (times - start) / (end - start)
        seed_offset, seed_drift, _ = candidates[0]
        correction = np.abs((final_offset - seed_offset) + (final_drift - seed_drift) * np.array([start, end]))
        sweep = .45 if max(correction) * (2 * (width - label_w)) / seconds < 2 else 0
        curve = None
        if progress < sweep and height >= 4:
            i = int(progress / sweep * (len(self.curve) - 1))
            shift, score = self.curve[i]
            offset, drift = final_offset + shift, final_drift
            status = f"Verification sweep  {shift * 1000:+.0f} ms  ·  Score {score:.3f}"
            curve = self.shift_curve(width, i)
        else:
            fraction = np.clip((progress - sweep) / (1 - REFINE_HOLD - sweep), 0, 1)
            i = min(len(candidates) - 1, int(fraction * len(candidates)))
            offset, drift, score = candidates[i]
            if i == len(candidates) - 1:
                offset, drift = final_offset, final_drift
            status = f"Offset {offset:+.3f} s   Drift {drift * 1000:+.2f} ms/s   Score {score:.3f}"
        x = gyro_x + ((offset - final_offset) + (drift - final_drift) * times) / seconds
        video, gyro, correlation = self.refine_values(x, gyro_x)
        labels = legend(("Video", AMBER), ("Gyro", BLUE), ("Overlap", OSD_WHITE)).append("   " + status)
        window = f"   {duration(start)}–{duration(end)} video time"
        if len(labels) + len(window) <= width:
            labels.append(window, MUTED)
        lines = axis_plot(height - bool(curve), width, x, video, label_w=label_w,
                          other_x=gyro_x, secondary=gyro, correlation=correlation)
        return [labels, *lines, *([] if curve is None else [curve])]

    def refine_values(self, x, gyro_x):
        image, gyro = (self.trace[key] for key in ("window_image", "window_gyro_final"))
        # Compare the drawn curves at common times, using the recorded gyro samples.
        aligned = np.array([np.interp(x, gyro_x, axis, left=np.nan, right=np.nan) for axis in gyro])
        covered = np.isfinite(image) & np.isfinite(aligned)
        paired = np.where(covered, image, np.nan)
        aligned = np.where(covered, aligned, np.nan)
        image_z = self.normalise(paired)
        gyro_z = self.normalise(aligned)
        r = np.nansum(image_z * gyro_z, axis=1) / covered.sum(axis=1)
        video = np.where((x >= 0) & (x <= 1), image_z * np.where(r < 0, -1, 1)[:, None], np.nan)
        normal_gyro = (gyro - np.nanmean(aligned, axis=1, keepdims=True)) / np.maximum(
            np.nanstd(aligned, axis=1, keepdims=True), 1e-12)
        return video, normal_gyro, np.minimum(1, np.abs(r))

    def shift_curve(self, width, cursor):
        shifts, scores = self.curve.T
        label = "Shift score  "
        width -= len(label)
        x = (shifts - shifts[0]) / (shifts[-1] - shifts[0]) * (width * 2 - 1)
        dots = raster(x, 3 * (1 - scores / np.nanmax(scores)), width * 2, 4)
        marker = np.zeros_like(dots)
        marker[:, int(round(x[cursor]))] = True
        return Text(label, MUTED, end="").append_text(braille(dots, marker, MUTED, AMBER, AMBER)[0])

    def verify(self, width, height, shown, flash_from, lock):
        t = self.trace
        windows = self.verify_windows
        end = float(t["video_end"])
        limit = float(t["verify_limit"]) * 1000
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
        ws, we, residual, use = windows.T
        columns = np.rint((ws + we) / 2 / end * (w - 1)).astype(int)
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
        summary = (f"{int(t['windows'])} windows agree · sd {float(t['sd']) * 1000:.1f} ms · {no_peak_count} {no_peak}"
                   if done else f"{shown} / {len(windows)} windows checked")
        rows.append(Text(summary, end=""))
        return rows


class SyncReplay(ModalScreen[None]):
    """Use the same scenes as Render while giving the viewer control over playback."""

    BINDINGS = [
        Binding("left", "previous", show=False), Binding("right", "next", show=False),
        Binding("space", "pause", show=False), Binding("escape", "dismiss", show=False),
    ]

    def __init__(self, trace, *, replay=False):
        super().__init__()
        self.trace, self.replay = trace, replay
        self.scene, self.elapsed, self.paused = 0, 0.0, False

    def compose(self):
        with Vertical(id="replay-dialog"):
            yield Static("SYNC REPLAY", classes="section")
            yield SyncScope(self.trace, replay=self.replay, id="replay-scope")
            yield Static(id="replay-controls")

    def on_mount(self):
        self.clock = monotonic()
        self.timer = self.set_interval(.1, self.tick)
        self.controls()
        self.paint()

    def on_unmount(self):
        self.timer.stop()

    def tick(self):
        now = monotonic()
        if not self.paused and self.app.animation_level != "none":
            self.elapsed += now - self.clock
            if self.elapsed >= SYNC_SCENE_SECONDS[self.scene] and self.scene < len(SCENES) - 1:
                self.elapsed -= SYNC_SCENE_SECONDS[self.scene]
                self.scene += 1
            self.paint()
        self.clock = now

    def paint(self):
        self.query_one(SyncScope).state(self.scene, self.elapsed / SYNC_SCENE_SECONDS[self.scene])

    def controls(self):
        status = "Paused" if self.paused else "Playing"
        self.query_one("#replay-controls", Static).update(f"←/→  Scene   Space  Pause/resume   Esc  Close   ·   {status}", layout=False)

    def change(self, step):
        self.scene = min(len(SCENES) - 1, max(0, self.scene + step))
        self.elapsed = 0
        self.paint()

    def action_previous(self):
        self.change(-1)

    def action_next(self):
        self.change(1)

    def action_pause(self):
        self.paused = not self.paused
        self.controls()
