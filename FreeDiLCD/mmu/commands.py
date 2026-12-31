"""G-code lines for the MMU pages. Pure functions, no I/O.

The traps these builders avoid (Happy Hare v3.42 as installed by Bunny-Box):

* ``MMU_GATE_MAP`` without ``TEMP`` resets the gate temperature to the default (200), so
  :func:`gate_map` always sends it.
* ``MMU_GATE_MAP RESET=1`` clears the *whole* gate map, even with ``GATES=``. Nothing here
  ever sends it; resetting the assignment uses :func:`reset_assignment`.
* ``MMU_ENDLESS_SPOOL`` does nothing but print a message while Endless Spool is switched off,
  so every call that changes groups carries ``ENABLE=1``.
* Klipper cuts a line at ``;`` even inside quotes, only ``"..."`` protects spaces, and an
  unpaired quote aborts the command. Names are therefore filtered by :func:`clean_name`.
* ``MMU_HEATER DRY=0`` does not stop a cycle, it only reports it; stopping is ``STOP=1``.

Copied from FreeDi v2 (branch ``mmu``, ``freedi/mmu/commands.py``) unchanged.
"""

from __future__ import annotations

import re
from collections.abc import Sequence

NAME_MAX = 32  # also the limit of the keyboard page
MATERIAL_MAX = 32

UNLOAD = "MMU_UNLOAD"
RECOVER = "MMU_RECOVER"
#: Tell Happy Hare nothing is loaded (the filament was pulled out by hand).
RECOVER_EMPTY = "MMU_RECOVER LOADED=0"
#: Gear and selector motors off, the gears of the box then let go of nothing (they hold the
#: filament stromless), but the user can pull after loosening the tube.
MOTORS_OFF = "MMU_MOTORS_OFF"
#: Klipper keeps the extruder motor on after a failed unload; it holds the filament as well.
EXTRUDER_OFF = "SET_STEPPER_ENABLE STEPPER=extruder ENABLE=0"
UNLOCK = "MMU_UNLOCK"
CHECK_GATES = "MMU_CHECK_GATE ALL=1"
HOME = "MMU_HOME"
SELECT_BYPASS = "MMU_SELECT_BYPASS"
LOAD = "MMU_LOAD"
DRY_STOP = "MMU_HEATER STOP=1"


def change_tool(gate: int) -> str:
    """Load ``gate``, unloading whatever is loaded first.

    One command for load and change: ``MMU_SELECT`` refuses while filament is loaded. The gate
    needs a tool assigned, otherwise Happy Hare answers "No tool associated with gate".
    """
    return f"MMU_CHANGE_TOOL GATE={gate}"


def unload_macro(temp: int | None = None) -> str:
    """Klipper's own unload macro (heats to ``temp`` and retracts), for filament Happy Hare does
    not know about: ``MMU_UNLOAD`` answers "Filament not loaded" when its ``filament_pos`` says
    unloaded, and ``MMU_EJECT`` in the bypass only clears what Happy Hare thinks is loaded.

    Without ``temp`` the macro uses its own default - exactly what Home's Unload sends on a
    printer without an MMU."""
    return "UNLOAD_FILAMENT" if temp is None else f"UNLOAD_FILAMENT TEMP={temp}"


def preheat(temp: int) -> str:
    """Heat (without waiting) to the material's temperature before ``MMU_LOAD``, which would
    otherwise take Happy Hare's own default for the bypass."""
    return f"M104 S{temp}"


#: Happy Hare's commands that heat by themselves.
MMU_HEATS = (LOAD, UNLOAD, "MMU_CHANGE_TOOL", "MMU_EJECT")


#: Words that never heat: FreeDi's own ones for restart and network (``seitenbau/kit.py::
#: WITHOUT_KLIPPER``, most of them never reach Klipper) and Klipper's "all heaters off".
NEVER_HEATS = frozenset((
    "RESTART", "FIRMWARE_RESTART", "SHUTDOWN", "REBOOT", "NET_REFRESH", "WLAN_SCAN",
    "WLAN_CONNECT", "WLAN_DISCONNECT", "TURN_OFF_HEATERS"))


#: Start or go on with a print: it heats for itself.
PRINT_STARTS = ("SDCARD_PRINT_FILE", "M24", "RESUME")


def heats_nozzle(text: str, known: bool = False) -> bool:
    """Whether G-code may switch the nozzle on. A macro counts (loading, calibrating, presets):
    what it does is not known here. Plain G and M commands, ``SET_...`` and the rest of Happy Hare's
    do not.

    :param known: only what heats for certain, no macro (it may as well be ``LIGHT_ON``)."""
    for line in text.upper().splitlines():
        word, _, rest = line.strip().partition(" ")
        if word in NEVER_HEATS:
            continue
        if word in ("M104", "M109", "SET_HEATER_TEMPERATURE", "PID_CALIBRATE"):
            if "HEATER=" in rest and not re.search(r"HEATER=\"?EXTRUDER", rest):
                continue
            target = re.search(r"(?:\bS|\bTARGET=)\s*([\d.]+)", rest)
            if target is not None and float(target[1]) > 0:
                return True
        elif word in MMU_HEATS + PRINT_STARTS or (
                not known and word and not re.match(r"[GMT]\d|SET_|MMU_", word)):
            return True
    return False


def select_gate(gate: int) -> str:
    return f"MMU_SELECT GATE={gate}"


def eject(gate: int) -> str:
    return f"MMU_EJECT GATE={gate}"


def clean_name(text: str) -> str:
    """Make a filament name safe for ``NAME="..."``: drop ``;``, ``"``, ``\\`` and line
    breaks, trim, cut to :data:`NAME_MAX` characters. ``#`` and ``'`` stay, they are harmless
    inside quotes."""
    for char in ';"\\\r\n':
        text = text.replace(char, "")
    return text.strip()[:NAME_MAX].strip()


def clean_material(text: str) -> str:
    """Material as a bare parameter value: like :func:`clean_name`, but without spaces (it is
    sent unquoted) and in upper case, as Happy Hare stores it."""
    return "".join(clean_name(text).split()).upper()[:MATERIAL_MAX]


def gate_map(
    gate: int,
    *,
    material: str,
    color: str,
    name: str,
    temperature: int,
    available: int | None = None,
) -> str:
    """Store what is in ``gate``.

    :param color: ``rrggbb``; empty leaves the colour out.
    :param available: Only for MMUs without pre-gate sensors; ``None`` leaves it out.
    """
    parts = [f"MMU_GATE_MAP GATE={gate}"]
    material = clean_material(material)
    if material:
        parts.append(f"MATERIAL={material}")
    if color:
        parts.append(f"COLOR={color.lower()}")
    parts.append(f'NAME="{clean_name(name)}"')
    parts.append(f"TEMP={int(temperature)}")
    if available is not None:
        parts.append(f"AVAILABLE={int(available)}")
    return " ".join(parts)


def gate_availability(gate: int, available: int) -> str:
    """Only availability, for Spoolman in ``pull`` mode where the rest comes from Spoolman."""
    return f"MMU_GATE_MAP GATE={gate} AVAILABLE={int(available)}"


def ttg_map(gate_of_tool: Sequence[int]) -> str:
    """The complete tool-to-gate map in one atomic command: position = tool, value = gate."""
    return "MMU_TTG_MAP MAP=" + ",".join(str(g) for g in gate_of_tool)


def endless_groups(group_of_gate: Sequence[int]) -> str:
    """Endless Spool groups, one entry per *gate*; also switches Endless Spool on."""
    return "MMU_ENDLESS_SPOOL ENABLE=1 GROUPS=" + ",".join(str(g) for g in group_of_gate)


def endless_enable(on: bool) -> str:
    return f"MMU_ENDLESS_SPOOL ENABLE={int(on)}"


def reset_assignment() -> list[str]:
    """Tool map and Endless Spool groups back to the defaults.

    ``ENABLE=1`` because the Endless Spool reset aborts before resetting while the feature is
    off; the reset then sets the switch back to its config value anyway.
    """
    return ["MMU_TTG_MAP RESET=1", "MMU_ENDLESS_SPOOL ENABLE=1 RESET=1"]


def dry_start(
    temperature: float | None = None,
    minutes: int | None = None,
    max_temperature: float | None = None,
) -> str:
    """Start a drying cycle.

    Without ``temperature`` Happy Hare picks one itself (profile "Auto"). A ``TEMP`` above the
    box limit is rejected by Klipper, so it is capped at ``max_temperature``.

    :param minutes: Duration; ``TIMER`` is in minutes.
    """
    parts = ["MMU_HEATER DRY=1"]
    if temperature is not None:
        if max_temperature is not None:
            temperature = min(temperature, max_temperature)
        parts.append(f"TEMP={round(temperature)}")
    if minutes is not None:
        parts.append(f"TIMER={int(minutes)}")
    return " ".join(parts)
