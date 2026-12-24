"""Sort Klipper console messages into what the MMU pages have to react to.

Outside a print Happy Hare reports a failed load or unload *only* as a console message: it
sets no status field, ``action`` and ``operation`` simply return to idle. The prefix alone does
not tell errors from notices either:

* ``!! `` is used for errors (``MMU issue: ...``), for refusals (``Operation not possible``)
  and for notices (``Alert: Automatically heating extruder ...``).
* Some refusals come as ``// `` (``Filament already loaded``, ``MMU already in filament drying
  cycle``).
* Messages may contain HTML (``<b><span style="color:...">``) and span several lines; a
  multi-line message is one event, only its first line carries the prefix.

Copied from FreeDi v2 (branch ``mmu``, ``freedi/mmu/console.py``) unchanged.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from enum import Enum


class Kind(Enum):
    MMU_ERROR = "mmu_error"  # banner on the main page, recover button
    REFUSED = "refused"  # dialog if FreeDi sent the command
    KLIPPER_ERROR = "klipper_error"  # the queue gets the same error as HTTP answer
    ALERT = "alert"  # notice in the path text
    RUNOUT = "runout"  # EndlessSpool swap started after a runout: notice in the path text
    ALREADY_LOADED = "already_loaded"
    GATE_EJECTED = "gate_ejected"  # "The filament in gate n can be removed": pushed out of the box
    DRYING_REFUSED = "drying_refused"
    DRYING_STARTED = "drying_started"  # start or status report of a cycle
    DRYING_STOPPED = "drying_stopped"
    DRYING_DEFAULT = "drying_default"  # which temperature "Auto" picked
    OTHER = "other"


@dataclass(frozen=True)
class ConsoleMessage:
    """A classified console message.

    :param text: Message without prefix and HTML, lines joined by a space.
    :param minutes_left: Remaining minutes of a drying cycle, parsed from
        ``(remaining: 4 hours 59 minutes)``; ``None`` if the message has none.
    :param cycle_minutes: Total minutes of the cycle from ``Cycle time: 5 hours``.
    """

    kind: Kind
    text: str
    minutes_left: int | None = None
    cycle_minutes: int | None = None
    #: Happy Hare's gate number (counted from 0) of a failed pickup (``MMU_ERROR``) or of an
    #: ejected gate (``GATE_EJECTED``); ``None`` otherwise.
    gate: int | None = None


_TAG = re.compile(r"<[^>]+>")
_PREFIX = re.compile(r"^(!!|//|echo:)\s?")
_CYCLE = re.compile(r"Cycle time:\s*([^(\n]+)")
_REMAINING = re.compile(r"remaining:\s*([^)\n]+)")
_PICKUP = re.compile(r"Couldn't pick up filament at gate (\d+)")
_EJECTED = re.compile(r"^The filament in gate (\d+) can be removed")
_HOURS = re.compile(r"(\d+)\s*hours?")
_MINUTES = re.compile(r"(\d+)\s*minutes?")


def _unescape(text: str) -> str:
    """``html.unescape``, imported on the first line that has an ``&``: ``html.entities`` holds the
    table of 2231 named entities (≈ 0.45 MB) and most console lines have none (plan step O17)."""
    if "&" not in text:
        return text
    import html

    return html.unescape(text)


def clean(message: str) -> str:
    """Remove prefixes of every line, HTML tags and entities; join lines with a space."""
    lines = []
    for line in message.splitlines():
        line = _PREFIX.sub("", _unescape(_TAG.sub("", line)).strip())
        if line:
            lines.append(line)
    return " ".join(lines)


def classify(message: str) -> ConsoleMessage:
    """Classify one ``notify_gcode_response`` message."""
    first = message.lstrip()
    error = first.startswith("!!")
    text = clean(message)
    if error and text.startswith("MMU issue"):
        pickup = _PICKUP.search(text)
        return ConsoleMessage(
            Kind.MMU_ERROR,
            _strip_label(text, "MMU issue"),
            gate=int(pickup.group(1)) if pickup else None,
        )
    ejected = _EJECTED.match(text)
    if ejected:
        return ConsoleMessage(Kind.GATE_EJECTED, text, gate=int(ejected.group(1)))
    if error and text.startswith("Operation not possible"):
        return ConsoleMessage(Kind.REFUSED, text)
    if error and text.startswith("Error on"):
        return ConsoleMessage(Kind.KLIPPER_ERROR, text)
    if error and text.startswith("A runout has been detected"):
        # Happy Hare logs the start of an EndlessSpool swap as an error
        # (``mmu_controller.py::_runout``, v4.2 ``c096ee21``), but nothing failed: it unloads and
        # loads the next gate by itself. A runout that needs the user raises ``MMU issue`` instead.
        return ConsoleMessage(Kind.RUNOUT, text)
    if error and text.startswith("Alert"):
        return ConsoleMessage(Kind.ALERT, _strip_label(text, "Alert"))
    if text.startswith("Filament already loaded"):
        return ConsoleMessage(Kind.ALREADY_LOADED, text)
    if text.startswith("MMU already in filament drying cycle"):
        return ConsoleMessage(Kind.DRYING_REFUSED, text)
    if "filament drying cycle" in text and ("started" in text or "MMU is in" in text):
        return ConsoleMessage(
            Kind.DRYING_STARTED,
            text,
            minutes_left=_minutes(_REMAINING, text),
            cycle_minutes=_minutes(_CYCLE, text),
        )
    if text.startswith(("Cancelled drying cycle", "Filament drying stopped")):
        return ConsoleMessage(Kind.DRYING_STOPPED, text)
    if text.startswith("Defaulting to lowest drying temperature"):
        return ConsoleMessage(Kind.DRYING_DEFAULT, text)
    return ConsoleMessage(Kind.OTHER, text)


def _strip_label(text: str, label: str) -> str:
    return text[len(label) :].lstrip(" :")


def _minutes(pattern: re.Pattern[str], text: str) -> int | None:
    """Parse ``4 hours 59 minutes``, ``5 hours`` or ``30 minutes`` behind ``pattern``."""
    match = pattern.search(text)
    if not match:
        return None
    part = match.group(1)
    hours = _HOURS.search(part)
    minutes = _MINUTES.search(part)
    if not hours and not minutes:
        return None
    return (int(hours.group(1)) if hours else 0) * 60 + (int(minutes.group(1)) if minutes else 0)
