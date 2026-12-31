"""Happy Hare state as the MMU pages need it, built from Moonraker status updates.

Targets Happy Hare v4.2 (``moggieuk/Happy-Hare`` ``main``, QidiBox profile; fixtures from the
X-Max3, ``tests/mmu/fixtures/*_v42.json``) and still reads v3.42 as installed by Bunny-Box (fork
``Wazzup77/Happy-Hare``). ``printer.mmu`` keeps its field names, so only the configuration
differs: :func:`_build_config` reads both layouts and :func:`box_objects` accepts the short
object names of v4.2. Where a field changes meaning, :func:`_normalise` is the one place to
translate.

Copied from FreeDi v2 (branch ``mmu``, ``freedi/mmu/model.py``). Change: the box climate
objects come from Happy Hare's ``[mmu_machine]`` first, ``freedi.cfg`` only overrides them
(:class:`BoxObjects`).
"""

from __future__ import annotations

import ast
import logging
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any

from mmu.settings import MmuSettings

logger = logging.getLogger()

# printer.mmu.filament_pos (Happy Hare FILAMENT_POS_*)
POS_UNKNOWN = -1
POS_UNLOADED = 0
POS_HOMED_EXTRUDER = 6  # from here on the filament is at or in the extruder
POS_LOADED = 10

# printer.mmu.gate_status
GATE_UNKNOWN = -1
GATE_EMPTY = 0
GATE_AVAILABLE = 1
GATE_AVAILABLE_FROM_BUFFER = 2

# printer.mmu.gate / tool when the bypass (FreeDi: "rack") is selected
TOOL_GATE_BYPASS = -2

IDLE_ACTIONS = ("Idle", "")

#: ``operation`` while a print is paused: Happy Hare's ``PAUSE`` wrapper parks the toolhead with
#: this reason (``MmuWrapperPauseCommand``, ``mmu_controller.py`` v4.2) and keeps it until
#: ``RESUME``/``CLEAR_PAUSE``. It is no MMU work: counting it as busy turned Klipper's runout
#: sensor off for the whole pause in the bypass and locked loading in a pause (X-Max3 2026-12-09).
PAUSE_OPERATION = "pause"
DRYING_RUNNING = ("active", "queued")


@dataclass(frozen=True)
class Gate:
    """One gate of the MMU.

    :param color: ``rrggbb`` in lower case, or ``""`` if Happy Hare has no colour for it.
    """

    index: int
    status: int = GATE_UNKNOWN
    material: str = ""
    color: str = ""
    name: str = ""
    temperature: int = 0
    spool_id: int = -1

    @property
    def empty(self) -> bool:
        return self.status == GATE_EMPTY

    @property
    def available(self) -> bool:
        return self.status in (GATE_AVAILABLE, GATE_AVAILABLE_FROM_BUFFER)


@dataclass(frozen=True)
class MmuState:
    """Snapshot of ``printer.mmu``. Immutable, so any thread may keep a reference.

    :param pause_hint: What to do about ``reason_for_pause`` (Happy Hare v4.2 only, else ``""``).
    """

    enabled: bool = False
    num_gates: int = 0
    gate: int = -1
    tool: int = -1
    filament: str = "Unknown"
    filament_pos: int = POS_UNKNOWN
    bowden_progress: int = -1
    action: str = "Idle"
    operation: str = ""
    print_state: str = ""
    reason_for_pause: str = ""
    pause_hint: str = ""
    is_paused: bool = False
    is_locked: bool = False
    ttg_map: tuple[int, ...] = ()
    endless_spool_enabled: bool = False
    endless_spool_groups: tuple[int, ...] = ()
    gates: tuple[Gate, ...] = ()
    drying_state: tuple[str, ...] = ()
    spoolman_support: str = "off"
    has_pre_gate_sensor: bool = False
    #: Nozzle temperature of the filament last printed or loaded (``filament_remaining_temp``,
    #: Happy Hare v4.2; 0 = unknown or older Happy Hare) and its material. Happy Hare heats a
    #: load outside a print up to this value to flush the rest ([[hh-residual-heating]]).
    remaining_temp: int = 0
    remaining_material: str = ""
    #: Sensor behind the Y piece, the same for every gate (``mmu_shared_exit``, v3.42 ``mmu_gate``)
    #: and the entry sensor of the *selected* gate. ``None``: not fitted, switched off or not
    #: reported.
    shared_exit: bool | None = None
    entry: bool | None = None

    @property
    def busy(self) -> bool:
        """``operation`` stays set from the first to the last status packet of a load,
        unload or tool change; ``action`` covers commands that do not park the toolhead. The
        park of a paused print (:data:`PAUSE_OPERATION`) is not work."""
        working = bool(self.operation) and self.operation != PAUSE_OPERATION
        return working or self.action not in IDLE_ACTIONS

    @property
    def drying(self) -> bool:
        """A drying cycle runs. With a single heater every gate shows ``active``, even
        empty ones, so this is only usable as a global flag."""
        return any(s in DRYING_RUNNING for s in self.drying_state)

    @property
    def bypass_selected(self) -> bool:
        return self.gate == TOOL_GATE_BYPASS

    @property
    def filament_in_path(self) -> bool:
        """Something may be in the path: everything except "parked in the gate"."""
        return self.filament_pos != POS_UNLOADED

    @property
    def loaded_gate(self) -> int | None:
        """Gate loaded up to the nozzle, :data:`TOOL_GATE_BYPASS` for the rack, else None."""
        if self.filament_pos == POS_LOADED and self.gate != -1:
            return self.gate
        return None

    def tools_of_gate(self, gate: int) -> list[int]:
        """Tools that pull from ``gate``, ascending. A gate may carry several tools."""
        return [t for t, g in enumerate(self.ttg_map) if g == gate]

    def gate_of_tool(self, tool: int) -> int | None:
        if 0 <= tool < len(self.ttg_map):
            return self.ttg_map[tool]
        return None

    def group_of(self, gate: int) -> int | None:
        if 0 <= gate < len(self.endless_spool_groups):
            return self.endless_spool_groups[gate]
        return None


@dataclass(frozen=True)
class Filament:
    """Filament FreeDi keeps itself: the rack's, which Happy Hare has no gate for.

    Stored in the Moonraker database, namespace ``freedi``.

    :param present: A spool hangs there. The rack has no sensor, so the user sets it in the
        gate editor; without a record the rack counts as empty, never as unknown.
    """

    material: str = ""
    color: str = ""
    name: str = ""
    temperature: int = 220
    present: bool = False


@dataclass(frozen=True)
class Environment:
    """Box climate from the configured environment objects; ``None`` = no reading."""

    temperature: float | None = None
    humidity: float | None = None
    heater_temperature: float | None = None
    heater_target: float | None = None

    @property
    def has_sensor(self) -> bool:
        return self.temperature is not None or self.humidity is not None


@dataclass(frozen=True)
class BoxObjects:
    """Klipper objects that describe the box climate; ``""`` = none."""

    temperature: str = ""
    humidity: str = ""
    heater: str = ""

    def names(self) -> tuple[str, ...]:
        """The objects without empty entries and without duplicates, in this order."""
        return tuple(dict.fromkeys(o for o in (self.temperature, self.humidity, self.heater) if o))


# Klipper sensor types that report ``humidity`` next to ``temperature``. Klipper registers the
# AHT2X under ``aht10`` (X-Max3: ``aht10 box1_env`` next to ``temperature_sensor box1_env``).
HUMIDITY_TYPES = ("aht10", "bme280", "htu21d", "sht3x")


def humidity_object(sensor: str, objects: Iterable[str]) -> str:
    """The object with the humidity of ``sensor``, ``""`` if there is none.

    A ``[temperature_sensor box1_env]`` with ``sensor_type: AHT2X`` shows up in Klipper twice:
    as ``temperature_sensor box1_env`` (temperature only) and as ``aht10 box1_env`` (with
    ``humidity``). The second one has the same name behind a sensor type.
    """
    _, _, name = sensor.partition(" ")
    if not name:
        return ""
    for kind in HUMIDITY_TYPES:
        if f"{kind} {name}" in objects:
            return f"{kind} {name}"
    return ""


def _full_name(name: str, kind: str, present: frozenset[str]) -> str:
    """``name`` as a Klipper object: v3.42 writes the full ``temperature_sensor box1_env``,
    v4.2 the short ``box1_Env`` ("accepts a full or short name"), so a short name gets ``kind``
    in front when that object exists. ``name`` itself is returned if there is no such object."""
    if not name or name in present:
        return name
    full = f"{kind} {name}"
    return full if full in present else name


def box_objects(settings: MmuSettings, config: MmuConfig, objects: Iterable[str]) -> BoxObjects:
    """Box objects: ``freedi.cfg`` first, else Happy Hare's own configuration (F8 D).

    Happy Hare names them in ``[mmu_machine]`` (v3.42) or ``[mmu_unit <unit>]`` (v4.2, short
    names). Only objects Klipper actually has are returned, so a wrong name costs no
    subscription.
    """
    present = frozenset(objects)
    temperature = settings.env_temp or _full_name(
        config.environment_sensor, "temperature_sensor", present
    )
    humidity = settings.env_humidity or humidity_object(temperature, present)
    heater = settings.heater or _full_name(config.filament_heater, "heater_generic", present)
    return BoxObjects(
        temperature=temperature if temperature in present else "",
        humidity=humidity if humidity in present else "",
        heater=heater if heater in present else "",
    )


@dataclass(frozen=True)
class MmuConfig:
    """Values from ``configfile.settings`` that the status does not carry.

    :param drying_data: Material (lower case, as in Happy Hare's ``drying_data``) to
        (temperature °C, duration in minutes).
    """

    heater_max_temp: float | None = None
    heater_default_dry_temp: float | None = None
    drying_data: Mapping[str, tuple[float, float]] = field(default_factory=dict)
    pre_gate_pins: bool = False
    selector_type: str = ""
    environment_sensor: str = ""
    filament_heater: str = ""
    extruder_to_nozzle: float | None = None
    gate_parking: float | None = None
    #: Klipper's limit of the hotend: a target above it is refused.
    extruder_max_temp: float | None = None
    vendor: str = ""
    unload_margin: float | None = None
    #: Happy Hare v4.2 only: the first unit (``box1`` on the X-Max3) and its preload limits,
    #: which the MMU setup's gate check shortens for its run (`mmu/setup_flow.py`, Q-PL1).
    unit: str = ""
    preload_homing_max: float | None = None
    preload_attempts: float | None = None

    @property
    def has_selector(self) -> bool:
        """``VirtualSelector`` (type-B MMUs such as the QidiBox) has nothing to home."""
        return bool(self.selector_type) and self.selector_type != "VirtualSelector"


class HappyHareBackend:
    """Collects the MMU objects from Moonraker and keeps an immutable snapshot of them.

    Moonraker sends only the fields that changed, so the raw fields are merged here and a
    new :class:`MmuState` is built after every update.

    The box objects are only known once ``configfile`` has arrived (they come from Happy
    Hare's ``[mmu_machine]``). :meth:`wanted` therefore changes after that update; the caller
    compares it with what it subscribed and subscribes again if it differs (Moonraker replaces
    a subscription with every new ``subscribe``, so always the whole list).

    Threads: :meth:`update` and :meth:`set_object_list` run in the runtime thread - the
    controller (``mmu/controller.py``) hands Moonraker's messages over. :attr:`state`,
    :attr:`environment`, :attr:`config` and :attr:`box` are replaced as a whole, never
    modified, so reading them elsewhere is safe.
    """

    def __init__(self, settings: MmuSettings) -> None:
        self._settings = settings
        self._raw: dict[str, Any] = {}
        self._env_raw: dict[str, dict[str, Any]] = {}
        self._objects: frozenset[str] = frozenset()
        self.state: MmuState | None = None
        self.environment = Environment()
        self.config = MmuConfig()
        self.box = BoxObjects()

    # -- subscription ------------------------------------------------------------------

    @property
    def present(self) -> bool:
        """``mmu`` is among the printer objects and Happy Hare reports itself enabled."""
        return "mmu" in self._objects and self.state is not None and self.state.enabled

    def set_object_list(self, objects: Iterable[str]) -> dict[str, list[str] | None]:
        """Remember the printer objects and return what to subscribe for the MMU.

        :return: :meth:`wanted`; empty without ``mmu``, so a printer without MMU sees no
            further request.
        """
        self._objects = frozenset(objects)
        self._raw.clear()
        self._env_raw.clear()
        self.state = None
        self.environment = Environment()
        self.box = box_objects(self._settings, self.config, self._objects)
        return self.wanted()

    def wanted(self) -> dict[str, list[str] | None]:
        """Objects for ``printer.objects.subscribe``: ``mmu`` and the box objects.

        ``configfile`` is not in it: it is read once after connecting, not subscribed.
        """
        if not self._settings.enabled or "mmu" not in self._objects:
            return {}
        wanted: dict[str, list[str] | None] = {"mmu": None}
        for name in self.box.names():
            wanted[name] = None
        return wanted

    def has_object(self, obj: str) -> bool:
        """``obj`` is among the printer objects, e.g. the configured box heater."""
        return bool(obj) and obj in self._objects

    def handles(self, obj: str) -> bool:
        return obj == "mmu" or obj == "configfile" or obj in self.box.names()

    # -- updates -----------------------------------------------------------------------

    def update(self, obj: str, fields: Mapping[str, Any]) -> None:
        """Merge one object of a status update."""
        if obj == "mmu":
            self._raw.update(fields)
            self.state = _build_state(_normalise(self._raw), self.config)
        elif obj == "configfile":
            settings = fields.get("settings")
            if isinstance(settings, Mapping):
                self.config = _build_config(settings)
                self.box = box_objects(self._settings, self.config, self._objects)
                if self._raw:
                    self.state = _build_state(_normalise(self._raw), self.config)
        elif obj in self.box.names():
            self._env_raw.setdefault(obj, {}).update(fields)
            self.environment = self._build_environment()

    def _build_environment(self) -> Environment:
        box = self.box
        temp = _number(self._env_raw.get(box.temperature, {}).get("temperature"))
        hum_obj = self._env_raw.get(box.humidity, {})
        humidity = _number(hum_obj.get("humidity"))
        if temp is None:
            temp = _number(hum_obj.get("temperature"))
        heater = self._env_raw.get(box.heater, {})
        return Environment(
            temperature=temp,
            humidity=humidity,
            heater_temperature=_number(heater.get("temperature")),
            heater_target=_number(heater.get("target")),
        )


def _normalise(raw: Mapping[str, Any]) -> Mapping[str, Any]:
    """Translate other Happy Hare versions to the v3.42 field layout.

    Nothing to do for v3.42. For v4 this is where renamed fields would be mapped, so the rest
    of the MMU code never branches on the version.
    """
    return raw


def _build_state(raw: Mapping[str, Any], config: MmuConfig) -> MmuState:
    num_gates = _int(raw.get("num_gates"), 0)
    status = _int_list(raw.get("gate_status"))
    material = _str_list(raw.get("gate_material"))
    color = _str_list(raw.get("gate_color"))
    color_rgb = raw.get("gate_color_rgb") or []
    name = _str_list(raw.get("gate_filament_name"))
    temperature = _int_list(raw.get("gate_temperature"))
    spool = _int_list(raw.get("gate_spool_id"))
    gates = tuple(
        Gate(
            index=i,
            status=_at(status, i, GATE_UNKNOWN),
            material=_at(material, i, ""),
            color=_gate_color(_at(color, i, ""), _at(color_rgb, i, None)),
            name=_at(name, i, ""),
            temperature=_at(temperature, i, 0),
            spool_id=_at(spool, i, -1),
        )
        for i in range(num_gates)
    )
    sensors = raw.get("sensors") or {}
    return MmuState(
        enabled=bool(raw.get("enabled", False)),
        num_gates=num_gates,
        gate=_int(raw.get("gate"), -1),
        tool=_int(raw.get("tool"), -1),
        filament=str(raw.get("filament", "Unknown")),
        filament_pos=_int(raw.get("filament_pos"), POS_UNKNOWN),
        bowden_progress=_int(raw.get("bowden_progress"), -1),
        action=str(raw.get("action", "Idle")),
        operation=str(raw.get("operation") or ""),
        print_state=str(raw.get("print_state", "")),
        reason_for_pause=str(raw.get("reason_for_pause") or ""),
        pause_hint=str(raw.get("pause_hint") or ""),
        is_paused=bool(raw.get("is_paused", False)),
        is_locked=bool(raw.get("is_locked", False)),
        ttg_map=tuple(_int_list(raw.get("ttg_map"))),
        endless_spool_enabled=bool(raw.get("endless_spool_enabled", False)),
        endless_spool_groups=tuple(_int_list(raw.get("endless_spool_groups"))),
        gates=gates,
        drying_state=tuple(_str_list(raw.get("drying_state"))),
        spoolman_support=str(raw.get("spoolman_support", "off")),
        remaining_temp=_int(raw.get("filament_remaining_temp"), 0),
        remaining_material=str(raw.get("filament_remaining_material") or ""),
        # sensors only lists the selected gate, but its keys tell whether the MMU has
        # pre-gate sensors at all; the config tells it even before the first gate change.
        has_pre_gate_sensor=config.pre_gate_pins
        or (
            isinstance(sensors, Mapping) and ("mmu_entry" in sensors or "mmu_pre_gate" in sensors)
        ),
        shared_exit=_sensor(sensors, "mmu_shared_exit", "mmu_gate"),
        entry=_sensor(sensors, "mmu_entry", "mmu_pre_gate"),
    )


def _sensor(sensors: Any, *names: str) -> bool | None:
    """The first of ``names`` that has a value; ``None`` if none has."""
    if isinstance(sensors, Mapping):
        for name in names:
            if sensors.get(name) is not None:
                return bool(sensors[name])
    return None


def _unit_section(settings: Mapping[str, Any], prefix: str, unit: str) -> Mapping[str, Any]:
    """``[<prefix> <unit>]`` of the configuration; ``{}`` if it does not exist."""
    section = settings.get(f"{prefix} {unit}")
    return section if isinstance(section, Mapping) else {}


def _first_unit(settings: Mapping[str, Any]) -> str:
    """Name of the first Happy Hare v4 unit, ``""`` for v3.42 (which has none).

    FreeDi shows one box (:func:`_first`); a printer with several units shows the first.
    ``[mmu_machine] units`` gives the order, the sections the fallback.
    """
    machine = settings.get("mmu_machine")
    units = machine.get("units") if isinstance(machine, Mapping) else None
    for unit in _str_list(units):
        if f"mmu_unit {unit}" in settings:
            return unit
    for key in settings:
        if key.startswith("mmu_unit "):
            return key.removeprefix("mmu_unit ")
    return ""


def _build_config(settings: Mapping[str, Any]) -> MmuConfig:
    """:class:`MmuConfig` from ``configfile.settings`` of Happy Hare v3.42 or v4.2.

    v3.42 keeps everything in ``[mmu]``, ``[mmu_sensors]`` and ``[mmu_machine]``. v4.2 splits it
    per unit: ``[mmu_unit <u>]`` (selector, box objects), ``[mmu_unit_parameters <u>]`` (heater
    limits), ``[mmu_sensors <u>]``, and keeps ``drying_data`` in ``[mmu_parameters]``. Both are
    read here, so nothing else in FreeDi branches on the version.
    """
    unit = _first_unit(settings)
    if unit:
        params = _unit_section(settings, "mmu_unit_parameters", unit)
        general = settings.get("mmu_parameters") or {}
        sensors = _unit_section(settings, "mmu_sensors", unit)
        machine = _unit_section(settings, "mmu_unit", unit)
        return MmuConfig(
            heater_max_temp=_number(params.get("heater_max_temp")),
            heater_default_dry_temp=_number(params.get("heater_default_dry_temp")),
            drying_data=_parse_drying_data(general.get("drying_data")),
            pre_gate_pins=_has_pre_gate_pins(sensors),
            selector_type=str(machine.get("selector_type") or ""),
            environment_sensor=_first(
                machine.get("environment_sensor"), machine.get("environment_sensors")
            ),
            filament_heater=_first(machine.get("filament_heater"), machine.get("filament_heaters")),
            extruder_to_nozzle=_number(_toolhead_section(settings).get("toolhead_extruder_to_nozzle")),
            gate_parking=_abs(_number(params.get("gate_parking_distance"))),
            extruder_max_temp=_number((settings.get("extruder") or {}).get("max_temp")),
            vendor=str(machine.get("vendor") or ""),
            unload_margin=_number(params.get("toolhead_unload_safety_margin")),
            unit=unit,
            preload_homing_max=_number(params.get("gate_preload_homing_max")),
            preload_attempts=_number(params.get("gate_preload_attempts")),
        )
    mmu = settings.get("mmu") or {}
    sensors = settings.get("mmu_sensors") or {}
    machine = settings.get("mmu_machine") or {}
    return MmuConfig(
        heater_max_temp=_number(mmu.get("heater_max_temp")),
        heater_default_dry_temp=_number(mmu.get("heater_default_dry_temp")),
        drying_data=_parse_drying_data(mmu.get("drying_data")),
        pre_gate_pins=_has_pre_gate_pins(sensors),
        selector_type=str(machine.get("selector_type") or ""),
        environment_sensor=_first(
            machine.get("environment_sensor"), machine.get("environment_sensors")
        ),
        filament_heater=_first(machine.get("filament_heater"), machine.get("filament_heaters")),
        extruder_to_nozzle=_number(mmu.get("toolhead_extruder_to_nozzle")),
        gate_parking=_abs(_number(mmu.get("gate_parking_distance"))),
        extruder_max_temp=_number((settings.get("extruder") or {}).get("max_temp")),
        vendor=str(machine.get("mmu_vendor") or ""),
        unload_margin=_number(mmu.get("toolhead_unload_safety_margin")),
    )


def _toolhead_section(settings: Mapping[str, Any]) -> Mapping[str, Any]:
    """``[mmu_toolhead <name>]`` of Happy Hare v4.2 (the X-Max3 has ``default``); empty if
    there is none."""
    for key, value in settings.items():
        if key.startswith("mmu_toolhead") and isinstance(value, Mapping):
            return value
    return {}


def _abs(value: float | None) -> float | None:
    """v3.42 writes the gate parking distance as a positive retraction, v4.2 with a sign
    (``-80``); the setup only needs how far behind the gate sensor the filament stops."""
    return None if value is None else abs(value)


def _has_pre_gate_pins(sensors: Mapping[str, Any]) -> bool:
    """A pre-gate switch is wired: ``pre_gate_switch_pin_n`` (v3.42), ``mmu_entry_switch_pin_n``
    (v4.2)."""
    return any(
        k.startswith(("pre_gate_switch_pin", "mmu_entry_switch_pin")) and bool(v)
        for k, v in sensors.items()
    )


def _first(single: Any, many: Any) -> str:
    """The single entry, else the first of the comma-separated list (one box)."""
    if single:
        return str(single).strip()
    if isinstance(many, (list, tuple)):
        many = ",".join(str(m) for m in many)
    return str(many or "").split(",")[0].strip()


def _parse_drying_data(value: Any) -> dict[str, tuple[float, float]]:
    """Parse ``drying_data`` as Klipper reports it: the raw text of a Python dict literal,
    e.g. ``{ 'pla': (45, 300), 'petg': (60, 300) }``."""
    if isinstance(value, str):
        try:
            value = ast.literal_eval(value)
        except (ValueError, SyntaxError):
            logger.warning(f"Cannot parse drying_data: {value!r}")
            return {}
    if not isinstance(value, Mapping):
        return {}
    result: dict[str, tuple[float, float]] = {}
    for material, pair in value.items():
        try:
            temp, minutes = pair
            result[str(material).lower()] = (float(temp), float(minutes))
        except (TypeError, ValueError):
            continue
    return result


def _gate_color(text: str, rgb: Any) -> str:
    """``rrggbb`` from ``gate_color_rgb`` (0-1 floats), which Happy Hare fills for colour
    names as well; ``""`` when ``gate_color`` itself is empty."""
    if not text:
        return ""
    try:
        r, g, b = (max(0, min(255, round(float(c) * 255))) for c in rgb)
    except (TypeError, ValueError):
        return text[:6].lower() if len(text) >= 6 else ""
    return f"{r:02x}{g:02x}{b:02x}"


def _at(values: Any, index: int, default: Any) -> Any:
    try:
        return values[index]
    except (IndexError, TypeError):
        return default


def _int(value: Any, default: int) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _number(value: Any) -> float | None:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _int_list(value: Any) -> list[int]:
    if not isinstance(value, (list, tuple)):
        return []
    return [_int(v, -1) for v in value]


def _str_list(value: Any) -> list[str]:
    if not isinstance(value, (list, tuple)):
        return []
    return ["" if v is None else str(v) for v in value]
