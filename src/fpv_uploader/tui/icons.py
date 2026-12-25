"""Terminal sprites for the SD card and drone on the Import screen."""

from functools import lru_cache

from rich.text import Text

from .widgets import GREEN

# Two square pixels per terminal cell. Dots preserve the silhouette's margins.
DRONE = """..gggg..........gggg..
.g....g........g....g.
g......g......g......g
g..gg..g......g..gg..g
g..ggg.g......g.ggg..g
g...ggg........ggg...g
.g...ggg.gggg.ggg...g.
..gggg.gggggggg.gggg..
........ggWWgg........
........gggggg........
..gggg.gggggggg.gggg..
.g...ggg.gggg.ggg...g.
g...ggg........ggg...g
g..ggg.g......g.ggg..g
g..gg..g......g..gg..g
g......g......g......g
.g....g........g....g.
..gggg..........gggg.."""
CARD = """....ggggggggg.
...gYYgYYgYYgg
..ggYYgYYgYYgg
.gggYYgYYgYYgg
gggggggggggggg
gggggggggggggg
.ggssssssssssg
.ggssssssssssg
gggsWWWsWWsssg
gggsWsssWsWssg
gggsWWWsWsWssg
gggsssWsWsWssg
gggsWWWsWWsssg
gggssssssssssg
gggssssssssssg
gggggggggggggg
.ssssssssssss."""

INK = {"g": GREEN, "s": "#20634c", "W": "#f0f5ff", "Y": "#ffda80"}
DIM = {"g": "#67737c", "s": "#39434b", "W": "#939da5", "Y": "#929da7"}


@lru_cache(maxsize=4)
def sprite(pattern, connected):
    colors = INK if connected else DIM
    rows = pattern.splitlines()
    if len(rows) % 2:
        rows.append("." * len(rows[0]))
    result = Text(no_wrap=True)
    for y in range(0, len(rows), 2):
        if y:
            result.append("\n")
        for top, bottom in zip(rows[y], rows[y + 1], strict=True):
            if top == ".":
                result.append(" " if bottom == "." else "▄", colors.get(bottom, ""))
            elif bottom == ".":
                result.append("▀", colors[top])
            else:
                result.append("▀", f"{colors[top]} on {colors[bottom]}")
    return result
