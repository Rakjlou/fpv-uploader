"""Small terminal widgets for the OSD treatment and fast row selection."""

from functools import lru_cache
from pathlib import Path

from PIL import Image
from rich.text import Text
from textual.widgets import Checkbox as TextualCheckbox
from textual.widgets import DataTable, Static

from fpv_uploader.osd_font import FONT
from model import duration

AMBER, GREEN, RED, MUTED = "#FFBB00", "#5FD38D", "#FF4B3E", "#8B8D8A"
OSD_WHITE, SURFACE = "#ECEAE2", "#1A1C1F"
CLIP_COLORS = ("#6CB6FF", "#E58CFF", "#FFB37A", "#7FE0D0")


def checked(value):
    return "■" if value else "□"


class Checkbox(TextualCheckbox):
    def render(self):
        return Text(checked(self.value), GREEN if self.value else MUTED).append(" " + self.label.plain)


class Rows(DataTable):
    """Make a single click select a row, even when the cursor started elsewhere."""

    def __init__(self, columns, rows, widths=None, **kwargs):
        super().__init__(show_row_labels=False, cursor_type="row", **kwargs)
        self.headings, self.cells = columns, rows
        self.widths = widths or (None,) * len(columns)
        self.clicked_column = None

    def on_mount(self):
        for heading, width in zip(self.headings, self.widths):
            self.add_column(heading, width=width)
        for key, cells in self.cells:
            self.add_row(*cells, key=key)

    def on_click(self, event):
        row, column = event.style.meta.get("row", -1), event.style.meta.get("column", -1)
        if 0 <= row < self.row_count and column >= 0:
            self.clicked_column = column
            self.move_cursor(row=row, scroll=False)
            self.post_message(self.RowSelected(self, row, self.ordered_rows[row].key))
            event.prevent_default()
            event.stop()


@lru_cache(maxsize=64)
def pixels(value):
    glyphs = [FONT[char].split() for char in value]
    bitmap = ["0".join(glyph[row] for glyph in glyphs) for row in range(7)]
    bitmap.append("0" * len(bitmap[0]))
    return "\n".join(
        "".join(" ▄▀█"[2 * int(top) + int(bottom)] for top, bottom in zip(a, b))
        for a, b in zip(bitmap[::2], bitmap[1::2])
    )


class Readout(Static):
    def __init__(self, value="", color="", **kwargs):
        super().__init__(**kwargs)
        self.value, self.color = value, color

    def show(self, value, color):
        if (value, color) != (self.value, self.color):
            self.value, self.color = value, color
            self.refresh(layout=True)

    def on_resize(self):
        self.refresh(layout=True)

    def render(self):
        value = self.value
        if not value:
            return ""
        if (self.size.width or self.app.size.width - 6) >= len(value) * 6 - 1:
            return Text(pixels(value), self.color)
        return Text(value, f"bold {self.color}")


@lru_cache(maxsize=8)
def thumbnail(width, height):
    path = Path(__file__).resolve().parents[2] / "docs" / "overlay.jpg"
    if not path.is_file():
        return Text()
    with Image.open(path) as source:
        # A terminal cell is about twice as tall as it is wide.
        width = min(width, round(height * 2 * source.width / source.height))
        height = min(height, max(1, round(width * source.height / (2 * source.width))))
        image = source.convert("RGB").resize((width, 2 * height), Image.Resampling.LANCZOS)
    result = Text(no_wrap=True)
    for y in range(0, image.height, 2):
        for x in range(image.width):
            top, bottom = (image.getpixel((x, row)) for row in (y, y + 1))
            result.append("▀", "#%02x%02x%02x on #%02x%02x%02x" % (*top, *bottom))
        if y + 2 < image.height:
            result.append("\n")
    return result


class Thumbnail(Static):
    def on_resize(self):
        self.refresh()

    def render(self):
        return thumbnail(*self.size) if self.size.width and self.size.height else ""


def timeline(percent, recording, width):
    """Keep chapter breaks and trimmed footage legible without implying groups of kept segments."""

    idle, seconds = recording.idle, recording.clip.seconds
    cuts = [any(start <= i * seconds / width < end for start, end in idle) for i in range(width)]
    kept = [i for i, cut in enumerate(cuts) if not cut]
    head = kept[round((len(kept) - 1) * percent / 100)] if kept and percent is not None else -1
    chapters = {}
    for i, (start, _) in enumerate(recording.chapter_starts, 1):
        column = next((col for col in kept if col >= round(start * width / seconds)), None)
        if column is not None:
            chapters[column] = str(i)
    trimmed = sum(end - start for start, end in idle)
    line = Text("FLIGHT TIMELINE", "bold").append(f"  kept {duration(seconds - trimmed)} · trimmed {duration(trimmed)}\n")
    for i, cut in enumerate(cuts):
        if i == head:
            line.append("│", AMBER)
        elif cut:
            line.append("·", MUTED)
        elif i in chapters:
            line.append(chapters[i], AMBER)
        else:
            line.append("█", GREEN)
    return line.append("\n").append("█", GREEN).append(" kept  ").append("·", MUTED).append(
        " trimmed  ").append(f"1-{len(recording.chapter_starts)}", AMBER).append(" chapters")
