"""Render quota segments for terminals and Qt AutoText widgets."""
import html
import os
from dataclasses import dataclass


SEPARATOR = " │ "
COLOR_OFF = "\x1b[22;39m"
# Mid-luminance hues keep small quota text legible on light and dark themes.
CONTEXT = "#7d65a9"
PROVIDERS = {
    "claude": "#b35b30",  # burnt orange
    "codex": "#008875",   # OpenAI green
    "mcode": "#da2a65",   # raspberry pink
    "agy": "#9060ce",     # Gemini violet
}
AGY_THIRD_PARTY = "#d97757"  # Anthropic orange
CUSTOM = {
    "magenta": "#aa4a9c",
    "green": "#518433",
    "red": "#c44453",
    "indigo": "#7b63ce",
    "orange": "#d16a00",
    "cyan": "#008d90",
    "olive": "#777c19",
    "slate": "#647891",
    "amber": "#927000",
}
_PLAIN_WIDGET = str.maketrans("<>&", "‹›＆")


@dataclass(frozen=True)
class Segment:
    text: str
    color: str
    label: str = ""


@dataclass(frozen=True)
class Block:
    key: str
    members: dict[str, Segment]
    rotates: bool = False
    slots: tuple[str, ...] = ()
    placeholder: Segment | None = None


def color_enabled() -> bool:
    # Status-line commands and widgets capture stdout through a pipe.
    return not os.environ.get("NO_COLOR")


def ansi_color(color: str) -> str:
    return "38;2;" + ";".join(str(int(color[i:i + 2], 16)) for i in (1, 3, 5))


def colorize(text: str, color: str) -> str:
    if not text or not color_enabled():
        return text
    return f"\x1b[{color}m{text}{COLOR_OFF}"


def render_segment(segment: Segment, *, panel: bool = False) -> str:
    if not color_enabled():
        text = f"{segment.label} {segment.text}" if segment.label else segment.text
        # AutoText can interpret tags and entities even with colors disabled.
        return text.translate(_PLAIN_WIDGET) if panel else text
    if panel:
        return f'<font color="{segment.color}">{html.escape(segment.text)}</font>'
    return colorize(segment.text, ansi_color(segment.color))
