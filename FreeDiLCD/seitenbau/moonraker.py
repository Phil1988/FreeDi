"""The real printer for the live comparison: the same interface as `printer.Printer`.

The runtime only asks `namespace()`, calls `gcode()` and writes `console`/`log`. This
class fills the namespace from Moonraker instead of from an invented printer.

- **Status comes by push** (since 2026-12-03, plan step B10): a websocket subscribes to
  `OBJECTS` and, with an MMU, to what the MMU controller wants; `notify_status_update` merges
  into `status`, every `notify_gcode_response` message reaches the console and the MMU
  controller on its own. Polling `gcode_store` kept only the last line - a Happy Hare error
  followed 4 ms later by "Restoring toolhead position" was lost. After a lost connection the
  socket reconnects and subscribes anew. `namespace()` only reads the intermediate state.
- **HTTP stays for the rest**, in its own thread (every 0.5 s): file list and metadata,
  versions; G-code and the Moonraker database too.
- **G-code goes through its own queue** in a thread: `G28` only answers when
  the move is finished and must not stop the operation. The order is kept. Only the emergency
  stop (`M112`) bypasses it (`emergency_stop`).
- **Roles instead of fixed object names** (`roles.py`): which object is the chamber heater, the
  light, the fans and the runout sensor comes from `freedi.cfg`, the default names and Klipper's
  object list; they are subscribed in addition to `OBJECTS`. A missing one shows "?" and
  `available` is False, the menus lock its tile (UI gaps M6, N4, 2026-12-07).
- **File list**: re-read 1.5 s after Moonraker's `notify_filelist_changed` (a USB stick mounted
  under `gcodes/usb<n>`, an upload), as FreeDi v2 did; every 10 s anyway.
- **Notices** (`notices.py`): Klipper errors outside a print and the Wi-Fi result go to the
  question popup; `live.py` shows them.

Not reproduced, therefore empty in the live test: preview images (ColPic) come from the bridge.
"""
from __future__ import annotations

import json
import logging
import os
import queue
import re
import socket
import subprocess
import threading
import time
from collections.abc import Callable
from types import SimpleNamespace as NS
from typing import Any


from .httpclient import HttpError, Session
from .wsclient import WebSocketClient

from mmu.controller import CommandResult
from mmu.setup_rescue import Nozzle

from .notices import TITLE_WIFI_FAILED, TITLE_WIFI_OK, WIFI, Notices
from .printer import (  # noqa: F401  (_level for a later WLAN list)
    SHUTDOWN_S, SYMBOL, _duration, _duration_seconds, _level, connection_text, console_namespace,
    LAYER_INFO_MACRO, bed_free_namespace, equipment_namespace, exclude_namespace, layer_pause_namespace, limits_namespace, pause_way_back,
    position_texts, preset_codes, presets_namespace, print_progress, remaining_seconds,
    mesh_namespace, results_namespace, screw_count, screws_namespace, system_text, wlan_text, z_motors)
from . import load_heat, print_check, print_files, roles
from .terminal import ConsoleMirror

logger = logging.getLogger(__name__)

#: Always subscribed. The objects of the roles (chamber, light, fans, runout sensor) come on top,
#: as `roles.resolve` finds them (`_subscribe`).
OBJECTS = {
    "extruder": None, "heater_bed": None, "fan": None, "toolhead": None, "gcode_move": None,
    "print_stats": None, "virtual_sdcard": None, "display_status": None, "webhooks": None,
    "motion_report": None, "manual_probe": None,
    # Calibration assistant (menues/calibration.py): screw values of LEVEL_BED, and whether
    # Klipper is still working on a long command (SHAPER_CALIBRATE, PID_CALIBRATE).
    "screws_tilt_adjust": None, "idle_timeout": None,
    # Results of SHAPER_CALIBRATE and PID_CALIBRATE for `kal_laeuft`: only this one field - the
    # whole `configfile` object would carry the full config on every update. Read only.
    "configfile": ["save_config_pending_items"],
    # The measured points for `kal_netz` (P-054), not the interpolated mesh.
    "bed_mesh": ["probed_matrix"],
    # The layer a pause is set for (P-219). Without FreeDi's macro Klipper answers with nothing.
    LAYER_INFO_MACRO: ["pause_layer"],
    # The parts of the print (P-208); nothing without `[exclude_object]`.
    "exclude_object": None,
}


# JSON-RPC ids of our requests on the websocket.
SUBSCRIBE_ID, OBJECTS_LIST_ID, CONFIG_ID = 5001, 5002, 5003
RECONNECT_S = 2.0
#: While Klipper is not ``ready``: ask ``/printer/info`` this often (in polls of 0.5 s), see
#: `Moonraker._klippy_state`.
KLIPPY_POLL_EVERY = 4
DB_NAMESPACE = "freedi"         # Moonraker database, as FreeDi uses it

#: Wait before reading the wifi list again after a refused forced rescan (`_read_network`).
RESCAN_RETRY_S = 3.0
#: Wait after `notify_filelist_changed` before reading the folder, as v2 (`printer.py`, debounce
#: 1.5 s): mounting a USB stick first creates `gcodes/usb<n>` (one event) and mounts a moment
#: later - read at once, the folder would still be empty. Several events in a row read once.
FILELIST_DELAY_S = 1.5
#: How long an answer of ``toolhead_unset`` (reads printer.cfg) is kept.
TOOLHEAD_ASK_S = 5.0
FILES_EVERY_S = 10.0
#: While another folder is open: how often the top level is read, for its free space.
FREE_EVERY_S = 60.0
#: Moonraker's file list does not change without an event; the 10 s reading stays as a fallback
#: for events that never come (a stick mounted while the socket was down).
VERSION_FILE = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "VERSION")
#: Metadata fields of the running print for progress and remaining time (`Moonraker._progress`).
JOB_META = ("gcode_start_byte", "gcode_end_byte", "estimated_time")
FREEDI_INTERNAL = {"SHUTDOWN", "REBOOT", "NET_REFRESH", "WLAN_SCAN", "WLAN_CONNECT",
                 "WLAN_DISCONNECT"}
#: Commands that would cut off a running flash of the mainboard or toolhead (`Moonraker.refuses`).
CUTS_A_FLASH = {"SHUTDOWN", "REBOOT", "RESTART", "FIRMWARE_RESTART"}
FLASH_RUNS = "Not while firmware is written"


def _meta_line(name: str, m: dict) -> tuple:
    """Metadata of a file as a tuple like `printer.FILES`: name, duration, weight, length,
    layers, material."""
    at_time = m.get("estimated_time") or 0
    weight = m.get("filament_weight_total")
    length = m.get("filament_total")
    height, layer = m.get("object_height"), m.get("layer_height")
    layers = m.get("layer_count") or (round(height / layer) if height and layer else 0)
    return (name, _duration(at_time) if at_time else "-", f"{weight:.0f} g" if weight else "-",
            f"{length / 1000:.1f} m" if length else "-", int(layers or 0),
            _first_material(m.get("filament_type")))


def _first_material(value: object) -> str:
    """First material of a file's `filament_type`, "-" if there is none.

    Moonraker v0.10 writes several materials as the *text* of a JSON array (`'["PLA", "PETG"]'`,
    `metadata.py::parse_filament_type`), older versions and plain files as `PLA;PETG` or `PLA`.
    The list shows one material, the first, so a multi-colour file reads `PLA`, not the brackets.
    """
    if isinstance(value, str) and value.lstrip().startswith("["):
        try:
            value = json.loads(value)
        except ValueError:
            pass
    if isinstance(value, (list, tuple)):
        value = value[0] if value else ""
    return (str(value or "").split(";")[0].strip()) or "-"



def read_version(path: str = VERSION_FILE) -> str:
    """FreeDi's version from the release's `VERSION` file (the one place it is set, as
    `start.py::version`), "dev" in the lab where there is none."""
    try:
        with open(path, encoding="utf-8") as f:
            return f.read().strip() or "dev"
    except OSError:
        return "dev"


def _is_loopback(host: str) -> bool:
    """Is `host` this machine itself (the runtime runs on the printer)?"""
    return host in ("localhost", "::1") or host.startswith("127.")

class Moonraker(ConsoleMirror):
    """Real printer via Moonraker (websocket and HTTP, without login, like FreeDi on the LAN).

    :param mmu_read_only: MMU commands and database writes are only logged, not sent - for the
        read-only live test on the device (`live.py --mmu-lesen`).
    :param start: start the threads; tests feed the messages by hand.
    :param api_key: Moonraker's API key (``[authorization]``); empty = none.

    Threads: `moonraker-ws` (socket), `moonraker` (HTTP polling), `gcode` (queue). The MMU
    controller only gets calls that hand over (`on_status`, `on_gcode_response` ...).
    """

    def __init__(self, host: str, port: int = 7125, real: bool = False,
                 mmu_read_only: bool = False, start: bool = True, api_key: str = ""):
        self.real = real         # Beta on the printer: really execute FreeDi functions
        # Running on the printer itself: the release starts the runtime with 127.0.0.1 (start.py),
        # the beta with `real`. Then the network page has to show the printer's own addresses -
        # the Moonraker host would be the loopback address (Phil saw 127.0.0.1 on the display,
        # 2026-12-05). Reading the network is harmless; executing SHUTDOWN/WLAN stays at `real`.
        self.local = real or _is_loopback(host)
        self.mmu_read_only = mmu_read_only
        self.mmu_sink: Any = None
        self.port = port
        self._ws: Any = None
        self._objects: list[str] | None = None      # printer.objects.list after connecting
        self._subscribed: dict | None = None       # what the last subscribe asked for
        self._equipment: dict[str, list[str] | None] | None = None   # role objects of the last subscribe
        self.section: dict[str, str] = {}           # [freedi] of freedi.cfg, from live.py (roles)
        self.settings: dict[str, dict] = {}         # `max_temp` per section of configfile.settings
        self.screw_count = screw_count(None)        # screws of [screws_tilt_adjust]
        self.z_motors: tuple[str, ...] = ()         # `printer.z_motors`
        self.way_back: bool | None = None           # `printer.pause_way_back`, None before the config was read
        self.hotend_timer = self.resume_heats = False       # `load_heat.py`, from Klipper's config as well
        self.wlan: list[tuple[str, int, bool]] = []      # (SSID, signal 0-100, encrypted)
        self.network = NS(wlan="-", lan="-", ip=host, wlan_ip="-", eth_ip="-")
        self.url = f"http://{host}:{port}"
        self.host = host
        self.s = Session()
        # With `[authorization]` in moonraker.conf every call needs the key (`api_key` of
        # freedi.cfg, empty = none). `live.py` sets it before the threads start. Moonraker checks
        # the same X-Api-Key header on the websocket upgrade; the emergency stop uses its own
        # request and adds the header itself (`_key_headers`).
        self.api_key = api_key
        if api_key:
            self.s.headers["X-Api-Key"] = api_key
        self.status: dict = {}
        # Set by the first status Moonraker delivers; `live.py` waits for it instead of a fixed
        # pause before the first page build (plan step O12).
        self.first_status = threading.Event()
        self.connected = False
        # Called (from the websocket thread, must be quick and never raise) when a push changed
        # something the display shows; `live.py` wakes the runtime with it (plan step O5).
        self.on_change: Callable[[], None] | None = None
        self.klippy: str | None = None    # "shutdown"/"disconnected" from notify_klippy_*
        # `host.printer_config.toolhead_unset`, only on the printer (`live.py`), else None (P-020).
        self.toolhead_unset: Callable[[], bool] | None = None
        self._toolhead_until, self._toolhead_unset = 0.0, False
        self.console = ""
        self.system = ("", 0.0)   # ("aus" | "neu", start) after SHUTDOWN / REBOOT, for the countdown
        self.log: list[str] = []
        # FreeDi's version from the release (`release/assemble.py` writes `VERSION` beside the
        # package), the display firmware's from the handshake (`live.py` sets `tft`).
        self.info = NS(version=read_version(), klipper="-", tft="-")
        self.notices = Notices()
        # Klipper's command help (`/printer/gcode/help`) for the preset names; None until read.
        self.macros: dict[str, str] | None = None
        self.preset_names: dict[int, str] = {}     # `presetN_name` of [freedi], from live.py
        self.preset_own: dict[str, str] = {}       # `presetN_own_*`, from live.py and `material_live.py`
        self.preset_codes: dict[int, str] | None = None     # the preset macros' text; None until read
        self.wifi_busy = False                     # WLAN_CONNECT running (`network.busy`)
        self._files_due: float | None = None       # read the folder again at this time
        self.folder_cache: dict[str, tuple[float, list]] = {}
        self.folder_names: dict[str, set[str]] = {}     # every file, also those the list leaves out
        self.free: dict[str, int] = {}          # free bytes where the folder lies (USB: the stick)
        self._reprint = ""                      # file whose existence `file_missing` was asked for
        self.meta: dict[str, tuple] = {}
        # Per file: `gcode_start_byte`, `gcode_end_byte`, `estimated_time` of the metadata, for
        # progress and remaining time of the running print (`print_progress`, Q-VS5).
        self.job_meta: dict[str, dict] = {}
        # Per file: what `print_check.py` reads; {} when Moonraker has no metadata of it.
        self.details: dict[str, dict] = {}
        self._details_first = ""      # the file someone waits for
        self._last_progress = 0.0     # kept for the end page: a cancel sets file_position to 0
        self.with_image: set[str] = set()       # files with an embedded preview image
        self.desired: set[str] = set()
        self.folder = ""
        self.z_start: float | None = None      # Z offset at print start, for `z_delta`
        self._lock = threading.Lock()
        self._gcode: queue.Queue[tuple[str, Callable | None]] = queue.Queue()
        if start:
            threading.Thread(target=self._socket, name="moonraker-ws", daemon=True).start()
            threading.Thread(target=self._query, name="moonraker", daemon=True).start()
            threading.Thread(target=self._send, name="gcode", daemon=True).start()

    def _key_headers(self) -> dict[str, str]:
        """The API-key header for calls outside the shared session; empty without a key."""
        return {"X-Api-Key": self.api_key} if self.api_key else {}

    # ------------------------------------------------------------------ background
    def _get(self, endpoint: str, /, **params):
        # Positional-only: Moonraker's own query parameter is called `path`
        # (`/server/files/directory?path=gcodes`); a parameter of that name here made every
        # file listing raise TypeError and ended the polling thread.
        r = self.s.get(self.url + endpoint, params=params, timeout=3)
        r.raise_for_status()
        return r.json()["result"]

    def _query(self) -> None:
        counter = 0
        while True:
            try:
                if counter % 20 == 0:
                    self._rare()
                self._files()
            except (HttpError, KeyError, ValueError):
                pass
            if counter % KLIPPY_POLL_EVERY == 0:
                self._klippy_state()
            self.check_subscription()
            counter += 1
            time.sleep(0.5)

    def _klippy_state(self) -> None:
        """While Klipper is not ``ready``: read its state from ``/printer/info`` (HTTP thread).

        Why polling: Moonraker drops every client's subscriptions when it loses Klippy
        (``klippy_connection.py::_on_connection_closed``, v0.11.0-11) and only notifies
        ``notify_klippy_ready``/``_shutdown``/``_disconnected``. A Klippy that comes back in
        ``error`` (MCU protocol error after a Klipper update) or hangs in ``startup`` was never
        heard of: the display stayed on "Klipper not connected" and the MCU check
        (``mcu_watch_live.py``, watching ``webhooks.state``) never ran again. Found 2026-12-07.

        Goes through ``_get`` (the session carries the API key). Once Klippy answers after a
        disconnect, the websocket subscribes anew so ``webhooks`` is pushed again.
        """
        if self._ws is None or self.connected:
            return
        try:
            info = self._get("/printer/info")
        except (HttpError, KeyError, ValueError):
            return        # Klippy still away (Moonraker answers 503), or Moonraker itself
        state = info.get("state")
        if not isinstance(state, str):
            return
        with self._lock:
            again = self.klippy == "disconnected" or "webhooks" not in self.status
            self.status.setdefault("webhooks", {}).update(
                {"state": state, "state_message": str(info.get("state_message", ""))})
            self.klippy = None
            # After a break the values are still the old ones: the new subscription connects.
            self.connected = state == "ready" and not again
        if again and self._ws is not None:
            self.on_open(self._ws)

    # ------------------------------------------------------------------ websocket (push)
    def _socket(self) -> None:
        """Connect, and after every loss connect again; each connect subscribes anew."""
        url = f"ws://{self.host}:{self.port}/websocket"
        while True:
            app = WebSocketClient(
                url, headers=[f"{k}: {v}" for k, v in self._key_headers().items()],
                on_open=self.on_open, on_message=self.on_message, on_close=self.on_close,
                ping_interval=20, ping_timeout=10)
            try:
                app.run_forever()
            except Exception:  # a broken socket must not end the thread
                logger.exception("Moonraker websocket failed")
            time.sleep(RECONNECT_S)

    def _rpc(self, method: str, params: dict | None = None, rpc_id: int | None = None) -> None:
        if self._ws is None:
            return
        request: dict[str, Any] = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            request["params"] = params
        if rpc_id is not None:
            request["id"] = rpc_id
        try:
            self._ws(json.dumps(request))
        except Exception as e:  # the socket reconnects on its own
            logger.warning(f"Moonraker: {method} not sent: {e}")

    def on_open(self, send: Callable[[str], Any]) -> None:
        """(Re)connected: subscribe the base objects and ask for the object list."""
        self._ws = send
        self._objects = None
        self._subscribed = None
        self._subscribe({})
        self._rpc("printer.objects.list", rpc_id=OBJECTS_LIST_ID)

    def on_close(self) -> None:
        self._ws = None
        with self._lock:
            self.connected = False
            # Klipper may be gone as well, and no notification says so then (P-203): what waits
            # for SAVE_CONFIG is unknown until the new subscription answers. Klipper's state too: the
            # old "ready" made any later message count as connected. And what `notify_klippy_*`
            # said is as old: the new subscription tells whether Klippy is there.
            self.status.pop("configfile", None)
            self.status.pop("webhooks", None)
            self.klippy = None
        if self.on_change is not None:
            self.on_change()

    def _wanted_equipment(self) -> dict[str, list[str] | None]:
        """The role objects, and of ``RESUME`` only the temperature (its state changes with every pause)."""
        equipment: dict[str, list[str] | None] = dict.fromkeys(self.roles().subscriptions())
        if load_heat.RESUME_OBJECT in (self._objects or ()):
            equipment[load_heat.RESUME_OBJECT] = ["etemp"]
        return equipment

    def _subscribe(self, extra: dict) -> None:
        """Moonraker replaces a subscription with every request, so the base objects always
        come along."""
        self._subscribed = dict(extra)
        self._equipment = self._wanted_equipment()
        self._rpc("printer.objects.subscribe", {"objects": {**OBJECTS, **self._equipment, **extra}},
                  SUBSCRIBE_ID)

    def check_subscription(self) -> None:
        """Subscribe again when the MMU controller wants other objects, or the object list
        changed the role objects (`roles.py`).

        The controller learns the object list and the box objects (from ``configfile``) in the
        runtime thread, so its wish changes a moment after the list arrived; the polling thread
        looks every 0.5 s.
        """
        sink = self.mmu_sink
        if self._ws is None or self._objects is None:
            return
        wanted = dict(sink.wanted()) if sink is not None else {}
        equipment = self._wanted_equipment()
        if wanted != self._subscribed or equipment != self._equipment:
            self._subscribe(wanted)

    def on_message(self, text: str) -> None:
        try:
            data = json.loads(text)
        except ValueError:
            return
        method, rpc_id = data.get("method"), data.get("id")
        if method == "notify_status_update":
            self._merge((data.get("params") or [{}])[0])
        elif method == "notify_gcode_response":
            for message in data.get("params") or []:
                self._console(str(message))
        elif method == "notify_filelist_changed":
            self._filelist_changed(data.get("params") or [])
        elif method == "notify_klippy_ready":
            self.klippy = None
            # Klipper restarted: objects (and the MMU) may differ - start over.
            if self._ws is not None:
                self.on_open(self._ws)
        elif method in ("notify_klippy_shutdown", "notify_klippy_disconnected"):
            with self._lock:
                self.connected = False
                # webhooks is not updated on a disconnect; remember it for the connection page.
                self.klippy = "shutdown" if method == "notify_klippy_shutdown" else "disconnected"
                # Emergency stop (M112) or shutdown: the motors are off and Klipper pushes no
                # `homed_axes` update any more - the cached reference would show a stale position.
                self.status.setdefault("toolhead", {})["homed_axes"] = ""
                if method == "notify_klippy_disconnected":
                    # The process is gone, and with it every value not saved yet. `_klippy_state`
                    # may report "ready" before the new subscription answers.
                    self.status.pop("configfile", None)
        elif rpc_id == SUBSCRIBE_ID and "result" not in data:
            # Moonraker answers, Klippy does not (503 "Klippy Host not connected"): right after a
            # restart of Moonraker, or Klipper went away with it. Nothing is subscribed then;
            # `_klippy_state` asks until Klippy answers and subscribes again.
            with self._lock:
                self.connected = False
                self.klippy = "disconnected"
            self.first_status.set()
        elif rpc_id == SUBSCRIBE_ID:
            status = data["result"].get("status", {})
            if "webhooks" in status:
                self.klippy = None      # as `state` in it says, whatever was told before
            self._merge(status)
        elif rpc_id == OBJECTS_LIST_ID:
            self._object_list(data.get("result", {}).get("objects"))
        elif rpc_id == CONFIG_ID:
            config = data.get("result", {}).get("status", {}).get("configfile")
            settings = (config or {}).get("settings")
            if isinstance(settings, dict):
                # Keep only what the pages read (U12), not the whole config.
                with self._lock:
                    self.settings = {k: {"max_temp": v["max_temp"]} for k, v in settings.items()
                                     if isinstance(v, dict) and "max_temp" in v}
                    self.preset_codes = preset_codes(settings)
                    self.way_back = pause_way_back(settings)
                    self.hotend_timer = load_heat.timer_known(settings)
                    self.resume_heats = load_heat.resume_heats(settings)
                    self.screw_count = screw_count(settings)
                    self.z_motors = z_motors(settings)
            # No list: `on_open` ran again (Klipper got ready) while this answer was on its way. The new list asks again.
            if config is not None and self.mmu_sink is not None and "mmu" in (self._objects or ()):
                self.mmu_sink.on_status("configfile", config)
        if self.on_change is not None and (method is not None or rpc_id == SUBSCRIBE_ID):
            self.on_change()

    def _merge(self, update: dict) -> None:
        sink = self.mmu_sink
        with self._lock:
            for obj, fields in update.items():
                if isinstance(fields, dict):
                    self.status.setdefault(obj, {}).update(fields)
            self.connected = self.status.get("webhooks", {}).get("state") == "ready"
        self.first_status.set()
        if sink is not None:
            for obj, fields in update.items():
                if obj in sink.wanted() and isinstance(fields, dict):
                    sink.on_status(obj, fields)

    def _object_list(self, objects: Any) -> None:
        if not isinstance(objects, list):
            return
        self._objects = known = [str(o) for o in objects]
        sink = self.mmu_sink
        if sink is not None:
            sink.on_object_list(known)      # `on_open` in the polling thread may forget the list meanwhile
        # Read once per object list, not subscribed: it is large and only changes with a Klipper
        # restart. The heater limits (`limit`, U12) need it on every printer, the MMU its boxes.
        self._rpc("printer.objects.query", {"objects": {"configfile": ["settings"]}}, CONFIG_ID)

    def _console(self, message: str) -> None:
        line = message.splitlines()[0] if message else ""
        with self._lock:
            self.log_message(message, line[:60])
            state = self.status.get("print_stats", {}).get("state")
            ready = self.connected
        # During a print the print page shows the console line; outside it nothing did (M4).
        # Not while Klipper is down: the connection page tells that.
        if ready and state not in ("printing", "paused"):
            self.notices.post_error(message)
        if self.mmu_sink is not None:
            self.mmu_sink.on_gcode_response(message)

    # ------------------------------------------------------------------ MMU controller
    def mmu_attach(self, sink: Any) -> None:
        """Connect the MMU controller; with an open socket it gets the object list at once."""
        self.mmu_sink = sink
        if self._objects is not None:
            self._object_list(self._objects)

    def mmu_submit(self, script: str, callback: Callable) -> None:
        """Queue one MMU script; `callback(CommandResult)` once Moonraker answered - Happy Hare
        answers only when it has finished, a tool change takes over a minute."""
        self.log = [*self.log, script][-30:]
        if self.mmu_read_only:
            self.console = f"Nur lesen: {script}"[:60]
            callback(CommandResult(ok=True))
            return
        self._gcode.put((script, callback))

    def printing(self) -> bool:
        """A print is actively running. A paused print does not count: in the pause the MMU may
        load, unload and recover (Phil, 2026-12-05) - that is how a user fixes a jam mid-print."""
        with self._lock:
            state = self.status.get("print_stats", {}).get("state")
        return state == "printing"

    def print_paused(self) -> bool:
        """Klipper has a paused print: it still needs its temperatures."""
        with self._lock:
            return self.status.get("print_stats", {}).get("state") == "paused"

    @property
    def resume_temp(self) -> float:
        """What FreeDi's ``RESUME`` heats to after this pause; 0 with a macro that does not say."""
        with self._lock:
            return float(self.status.get(load_heat.RESUME_OBJECT, {}).get("etemp") or 0.0)

    def nozzle(self) -> Nozzle | None:
        """Target of the hotend; ``None`` until Klipper reported it together with the print's state
        (one subscription), so nobody cools a print that is only not known yet."""
        with self._lock:
            target = self.status.get("extruder", {}).get("target")
            if target is None or "state" not in self.status.get("print_stats", {}):
                return None
            busy = self.status.get("idle_timeout", {}).get("state") == "Printing"
        return Nozzle(float(target), busy)

    def gcode_since(self, at: float) -> list[str] | None:
        """Every client's G-code since ``at`` (epoch), from Moonraker's store: it starts empty with
        Moonraker. ``None`` if it cannot be read. Runtime thread, hence the short timeout."""
        try:
            r = self.s.get(f"{self.url}/server/gcode_store", params={"count": 1000}, timeout=2)
            if r.status_code != 200:
                return None
            return [str(e["message"]) for e in r.json()["result"]["gcode_store"]
                    if e["type"] == "command" and e["time"] >= at]
        except (HttpError, KeyError, TypeError, ValueError):
            return None

    def pending_known(self) -> bool:
        """Klipper told since the last connect what waits for SAVE_CONFIG (`results`)."""
        with self._lock:
            return "save_config_pending_items" in self.status.get("configfile", {})

    def db_get(self, key: str) -> Any:
        """Item of the Moonraker database, namespace `freedi`; `None` if missing. Called in the
        runtime thread, hence the short timeout."""
        try:
            r = self.s.get(f"{self.url}/server/database/item",
                           params={"namespace": DB_NAMESPACE, "key": key}, timeout=2)
            if r.status_code != 200:
                return None
            return r.json()["result"]["value"]
        except (HttpError, KeyError, ValueError):
            return None

    def db_lookup(self, key: str) -> tuple[bool, Any]:
        """``(answered, value)`` of a database item: ``(True, None)`` when there is none (404),
        ``(False, None)`` when Moonraker gave no usable answer - whoever would start anew without
        an entry (`maintenance_live.py`) must not take the one for the other. Not for the runtime
        thread."""
        try:
            r = self.s.get(f"{self.url}/server/database/item",
                           params={"namespace": DB_NAMESPACE, "key": key}, timeout=5)
            if r.status_code == 404:
                return True, None
            if r.status_code != 200:
                return False, None
            return True, r.json()["result"]["value"]
        except (HttpError, KeyError, TypeError, ValueError):
            return False, None

    def print_seconds(self) -> float | None:
        """Print time of all jobs in Moonraker's history, ``None`` without an answer (also with
        ``[history]`` switched off). Not for the runtime thread."""
        try:
            return float(self._get("/server/history/totals")["job_totals"]["total_print_time"])
        except (HttpError, KeyError, TypeError, ValueError):
            return None

    def db_set(self, key: str, value: Any, done: Callable[[bool], None] | None = None) -> None:
        """Write an item in the background; read-only: only logged.

        :param done: gets whether Moonraker saved it, in that background thread."""
        if self.mmu_read_only:
            self.log = [*self.log, f"DB {key} (nur protokolliert)"][-30:]
            if done is not None:
                done(True)
            return

        def post() -> None:
            saved = False
            try:
                r = self.s.post(f"{self.url}/server/database/item",
                                json={"namespace": DB_NAMESPACE, "key": key, "value": value},
                                timeout=5)
                saved = r.status_code == 200
                if not saved:
                    logger.warning(f"Moonraker database {key}: HTTP {r.status_code}")
            except HttpError as e:
                logger.warning(f"Moonraker database {key}: {e}")
            finally:
                if done is not None:
                    done(saved)

        threading.Thread(target=post, name="moonraker-db", daemon=True).start()

    def _rare(self) -> None:
        """What hardly changes: versions, macro descriptions, IP. Every ~10 s."""
        try:
            k = self._get("/printer/info")
            self.info.klipper = k.get("software_version", "-").split("-g")[0]
        except (HttpError, KeyError, ValueError):
            pass
        try:
            # command -> description; a `gcode_macro` with `description:` names its preset button.
            macros = self._get("/printer/gcode/help")
            if isinstance(macros, dict):
                self.macros = {str(k).upper(): str(v) for k, v in macros.items()}
        except (HttpError, KeyError, ValueError):
            pass
        if self.local:
            self._read_network()

    # ------------------------------------------------------------------ beta: system and WLAN
    @staticmethod
    def _nmcli(*args: str, timeout: int = 30) -> str:
        """nmcli like FreeDi; without rights once more with `sudo -n` (no password dialog)."""
        for foremost in ([], ["sudo", "-n"]):
            try:
                r = subprocess.run([*foremost, "nmcli", *args], capture_output=True, text=True,
                                   timeout=timeout)
            except (OSError, subprocess.TimeoutExpired):
                continue
            if r.returncode == 0:
                return r.stdout
        return ""

    def _device_ip(self, device: str) -> str:
        """IPv4 address of one network device without the prefix length, "-" without one.

        As FreeDi v2 (`helper.py`, `nmcli -f IP4.ADDRESS device show`): per device, so WLAN and
        LAN each show their own address. `hostname -I` gave only the first address of all.
        """
        for line in self._nmcli("-t", "-f", "IP4.ADDRESS", "device", "show", device).splitlines():
            key, _, value = line.partition(":")
            if key.startswith("IP4.ADDRESS") and value:
                return value.split("/", 1)[0]
        return "-"

    def _read_network(self, scan: bool = False) -> None:
        """Connection state and addresses from nmcli. Runs in the `moonraker` thread."""
        wlan, lan, wlan_ip, eth_ip = "-", "not connected", "-", "-"
        for line in self._nmcli("-t", "-f", "DEVICE,TYPE,STATE,CONNECTION", "dev").splitlines():
            device, kind, state, connection = (line.split(":", 3) + ["", "", ""])[:4]
            if state != "connected":
                continue
            if kind == "wifi":
                wlan, wlan_ip = connection, self._device_ip(device)
            elif kind == "ethernet":
                lan, eth_ip = "connected", self._device_ip(device)
        # The first address that is not loopback; the host only if nothing is connected.
        ip = next((a for a in (wlan_ip, eth_ip) if a != "-"), self.host)
        self.network = NS(wlan=wlan, lan=lan, ip=ip, wlan_ip=wlan_ip, eth_ip=eth_ip)
        if scan or not self.wlan:
            item_list, already = [], set()
            out_items = self._nmcli("-t", "-f", "SSID,SIGNAL,SECURITY", "dev", "wifi", "list",
                              "--rescan", "yes" if scan else "auto")
            if scan and not out_items.strip():
                # A forced rescan fails without a list when NetworkManager refuses it (right after
                # another scan) or the adapter is not ready yet - e.g. a wifi stick plugged in
                # while the page is open (Phil 2026-12-05: it only showed after Back and Next).
                # Without this, Refresh emptied the list. Wait briefly, then take what NM has.
                time.sleep(RESCAN_RETRY_S)
                out_items = self._nmcli("-t", "-f", "SSID,SIGNAL,SECURITY", "dev", "wifi",
                                        "list", "--rescan", "auto")
            for line in out_items.splitlines():
                parts = line.replace("\\:", "\0").split(":")
                if len(parts) < 3:
                    continue
                ssid = parts[0].replace("\0", ":")
                if ssid and ssid not in already:
                    already.add(ssid)
                    item_list.append((ssid, int(parts[1] or 0), parts[2] not in ("", "--")))
            self.wlan = sorted(item_list, key=lambda t: -t[1])

    def _freedi(self, text: str) -> None:
        """SHUTDOWN, REBOOT, NET_REFRESH, WLAN_* - in the background, the operation does not wait."""
        word = text.split(None, 1)[0].upper()
        if word in ("SHUTDOWN", "REBOOT"):
            if self.refuses(text):          # a flash began since the tap
                self.system, self.console = ("", 0.0), FLASH_RUNS
                return
            try:
                r = self.s.post(f"{self.url}/machine/{'shutdown' if word == 'SHUTDOWN' else 'reboot'}",
                                timeout=10)
                r.raise_for_status()
            except HttpError as e:
                # The connection page offers these buttons exactly when Moonraker is gone
                # (UI gap M5): then the system itself. FreeDi.service runs as root; `sudo -n`
                # covers a beta started as `mks` (no password dialog).
                self.console = f"!! {e}"[:60]
                self._systemctl("poweroff" if word == "SHUTDOWN" else "reboot")
        elif word in ("NET_REFRESH", "WLAN_SCAN"):
            self._read_network(scan=True)
        elif word == "WLAN_CONNECT":
            ssid = re.search(r'SSID="(.*?)"(?=\s+PASSWORD=|\s*$)', text)
            pw = re.search(r'PASSWORD="(.*)"\s*$', text)
            if ssid:
                self.wifi_busy = True
                try:
                    if pw and pw[1]:
                        # Never as an argument of nmcli, it would show in the process list.
                        # FreeDi.service runs as root, which may write the profile.
                        from host.wifi import Network

                        network = Network()
                        ok = network.connect(ssid[1], pw[1], network.security(ssid[1]), timeout=60)
                    else:
                        # Open network, or the password saved in an existing profile.
                        ok = bool(self._nmcli("dev", "wifi", "connect", ssid[1], timeout=60))
                finally:
                    self.wifi_busy = False
                # Result on the question popup, in the chosen language (UI gap M3); the console
                # line was German and only visible on the print page.
                self.console = f"Wi-Fi {ssid[1]}: {'connected' if ok else 'not connected'}"[:60]
                self.notices.post(WIFI, TITLE_WIFI_OK if ok else TITLE_WIFI_FAILED, ssid[1])
                self._read_network()
        elif word == "WLAN_DISCONNECT":
            self._nmcli("dev", "disconnect", "wlan0")
            self._read_network()

    @staticmethod
    def _systemctl(action: str) -> None:
        """``systemctl poweroff``/``reboot``; once more with ``sudo -n`` without rights."""
        for foremost in ([], ["sudo", "-n"]):
            try:
                if subprocess.run([*foremost, "systemctl", action], capture_output=True,
                                  timeout=30).returncode == 0:
                    return
            except (OSError, subprocess.TimeoutExpired):
                continue

    def _filelist_changed(self, params: list) -> None:
        """`notify_filelist_changed`: read the folders again after :data:`FILELIST_DELAY_S`, and
        forget the metadata of a changed or moved file (a new upload under the same name)."""
        for change in params:
            if not isinstance(change, dict):
                continue
            for key in ("item", "source_item"):
                item = change.get(key) or {}
                if item.get("root", "gcodes") == "gcodes" and item.get("path"):
                    self.meta.pop(item["path"], None)
                    self.job_meta.pop(item["path"], None)
                    self.details.pop(item["path"], None)
                    self.with_image.discard(item["path"])
        self._files_due = time.monotonic() + FILELIST_DELAY_S

    def _read_folder(self, folder: str, every: float) -> None:
        """Read one folder if its list is older than ``every`` seconds."""
        old = self.folder_cache.get(folder)
        if old and time.monotonic() - old[0] <= every:
            return
        try:
            answer = self.s.get(self.url + "/server/files/directory",
                                params={"path": print_files.folder_param(folder)}, timeout=3)
            if folder and answer.status_code in (400, 404):
                # The stick is out or the folder deleted: its files are gone, not just not read.
                self.folder_cache[folder] = (time.monotonic(), ([], []))
                self.folder_names[folder] = set()
                self.free.pop(folder, None)
                return
            answer.raise_for_status()
            r = answer.json()["result"]
            files = sorted(r.get("files", []), key=lambda f: -f.get("modified", 0))
            dirs = [d["dirname"] for d in r.get("dirs", []) if not d["dirname"].startswith(".")]
            entries = [d for d in files if d["filename"].endswith(".gcode")]
            free = (r.get("disk_usage") or {}).get("free")
            if isinstance(free, (int, float)):
                self.free[folder] = int(free)
            self.folder_names[folder] = {d["filename"].lower() for d in files}
            self.folder_cache[folder] = (time.monotonic(), (dirs, entries))
        except (HttpError, KeyError, TypeError, ValueError):
            pass

    def file_missing(self, path: str) -> bool:
        """Whether ``path`` is known to be gone ("Reprint"); the polling thread looks. False also
        while nobody knows."""
        self._reprint = path
        folder, name = print_files.split_path(path)
        # Klipper prints "X.GCODE" and others too, but whether Moonraker lists those is not sure.
        if not name.endswith(".gcode") or folder not in self.folder_names:
            return False
        return name.lower() not in self.folder_names[folder]

    def file_details(self, path: str) -> dict | None:
        """The metadata `print_check.py` reads, None while they are not read yet - then they are
        fetched before those of the list."""
        self._details_first = path
        self.desired.add(path)
        return self.details.get(path)

    def delete_file(self, file: NS, done: print_files.Done) -> None:
        """Delete ``file`` in the background; ``done(answer, text)`` in that thread, see
        `print_files.delete`."""
        if self.mmu_read_only:
            done("refused", "Nur lesen")
            return

        def run() -> None:
            answer = "unknown", ""
            try:
                answer = print_files.delete(self.s, self.url, file)
            finally:
                folder, name = print_files.split_path(file.path)
                if answer[0] == "ok":
                    old = self.folder_cache.get(folder)
                    if old:
                        self.folder_cache[folder] = (old[0], (old[1][0], [
                            f for f in old[1][1] if f["filename"] != name]))
                    self.folder_names.get(folder, set()).discard(name.lower())
                    self.desired.discard(file.path)
                    self.meta.pop(file.path, None)
                    self.job_meta.pop(file.path, None)
                    self.details.pop(file.path, None)
                    self.with_image.discard(file.path)
                self._files_due = time.monotonic()
                done(*answer)
                if self.on_change is not None:
                    self.on_change()

        threading.Thread(target=run, name="file-delete", daemon=True).start()

    def _files(self) -> None:
        folder = self.folder
        if self._files_due is not None and time.monotonic() >= self._files_due:
            self._files_due = None
            # Stale, not empty: the open page keeps its files until the new list is there.
            for name, (_, content) in list(self.folder_cache.items()):
                self.folder_cache[name] = (float("-inf"), content)
        self._read_folder(folder, FILES_EVERY_S)
        self._read_folder("", FILES_EVERY_S if not folder else FREE_EVERY_S)
        if self._reprint:
            self._read_folder(print_files.split_path(self._reprint)[0], FILES_EVERY_S)
        missing = sorted(self.desired - set(self.meta), key=lambda name: name != self._details_first)
        for name in missing[:4]:
            try:
                m = self._get("/server/files/metadata", filename=name)
                self.meta[name] = _meta_line(name.rsplit("/", 1)[-1], m)
                self.job_meta[name] = {k: m.get(k) for k in JOB_META}
                self.details[name] = {k: m[k] for k in print_check.FIELDS if m.get(k)}
                if m.get("thumbnails"):
                    self.with_image.add(name)
            except (HttpError, KeyError, ValueError):
                self.meta[name] = _meta_line(name.rsplit("/", 1)[-1], {})
                self.details[name] = {}
            if name == self._details_first and self.on_change is not None:
                self.on_change()

    def _send(self) -> None:
        while True:
            script, callback = self._gcode.get()
            result = CommandResult(ok=True)
            if self.refuses(script):        # it waited in the queue while a flash began
                self.console = FLASH_RUNS
                if callback is not None:
                    callback(CommandResult(ok=False, status_code=None, error=FLASH_RUNS))
                continue
            try:
                r = self.s.post(f"{self.url}/printer/gcode/script", params={"script": script},
                                timeout=600)
                if r.status_code != 200:
                    try:
                        error = r.json().get("error", {}).get("message", r.text)
                    except ValueError:
                        error = r.text
                    result = CommandResult(ok=False, status_code=r.status_code, error=error)
                    self.console = f"!! {error}"[:60]
                    self.log.append(f"!! {error[:60]}")
            except HttpError as e:
                result = CommandResult(ok=False, status_code=None, error=str(e))
                self.console = f"!! {e}"[:60]
            if callback is not None:
                callback(result)

    # ------------------------------------------------------------------ for the runtime
    @staticmethod
    def refuses(text: str) -> bool:
        """Whether ``text`` would cut off the flash of the mainboard or toolhead that runs now
        (`host.mcu_flash.writing`); the runtime then says "Please wait". The flash stops and starts
        Klipper itself and does not come through here. The emergency stop is never refused: while
        Klipper runs it stops the printer as always, while Klipper is stopped for the flash it
        reaches nobody and nothing moves."""
        if not any(line.split(None, 1)[0].upper() in CUTS_A_FLASH
                   for line in text.splitlines() if line.strip()):
            return False
        from host import mcu_flash

        return mcu_flash.writing()

    def gcode(self, text: str) -> None:
        if self.refuses(text):
            self.console = FLASH_RUNS
            return
        # In the menu some FreeDi functions appear as pseudo G-code. Klipper does not know them, and
        # in the live test the printer should neither shut down nor change the WLAN - in the beta on
        # the printer (`real`) it should. Before the log, because WLAN_CONNECT carries the password.
        word = text.split(None, 1)[0].upper() if text.strip() else ""
        if word in FREEDI_INTERNAL:
            self.log = (self.log + [word])[-30:]
            if word in ("SHUTDOWN", "REBOOT"):
                # The page `shutting_down` with its countdown shows in both cases; without `real`
                # nothing happens to the printer and `_system` ends it again (see there).
                self.system = ("aus" if word == "SHUTDOWN" else "neu", time.monotonic())
            if self.real:
                threading.Thread(target=self._freedi, args=(text,), daemon=True).start()
            else:
                self.console = f"Live-Test: {word} macht sonst FreeDi"
            return
        if text.strip().upper() == "M112":
            self.emergency_stop()
            return
        if word in ("RESTART", "FIRMWARE_RESTART") and self.klippy == "disconnected":
            # Without Klippy `printer/gcode/script` has nobody to hand the restart to, and the
            # button on `verbindung` did nothing (spec FEHLERZUSTAENDE.md, `fz-matrix`, D ×
            # disconnected, 2026-12-07): the Klipper service itself is restarted then.
            self.log = (self.log + [f"{word} (service)"])[-30:]
            threading.Thread(target=self._restart_klipper_service, name="klipper-restart",
                             daemon=True).start()
            return
        for line in text.splitlines():
            self.log.append(line)
        self.log = self.log[-30:]
        self._gcode.put((text, None))

    def gcode_answer(self, text: str, callback: Callable) -> None:
        """Like :meth:`gcode` for plain G-code; ``callback(CommandResult)`` once Klipper has run it
        (status 200), refused it (400) or nobody knows (None). Called in the G-code thread."""
        self.log = [*self.log, text][-30:]
        self._gcode.put((text, callback))

    def _restart_klipper_service(self) -> None:
        """``/machine/services/restart?service=klipper`` - Moonraker restarts the unit, which
        works without Klippy (`klipper` is in Moonraker's default service list). Own thread."""
        if self.refuses("RESTART"):
            self.console = FLASH_RUNS
            return
        try:
            r = self.s.post(f"{self.url}/machine/services/restart", params={"service": "klipper"},
                            timeout=30)
            r.raise_for_status()
        except HttpError as e:
            self.console = f"!! {e}"[:60]

    def emergency_stop(self) -> None:
        """Emergency stop past the G-code queue, as FreeDi v2 (`printer.py::emergencyStop`).

        The menus send `M112` (`menues/base.py::ESTOP`); sent like any G-code it would wait in
        `_gcode` behind a running `G28`, `M109` or load macro - seconds to minutes. Klipper itself
        would also hold it: `/printer/gcode/script` waits for the G-code mutex
        (`gcode.py::GCodeDispatch.run_script`), only the serial console takes M112 out of order.
        Moonraker's `/printer/emergency_stop` goes straight to Klipper's `emergency_stop`
        endpoint, without that mutex. Its own short-lived thread, so neither the runtime nor the
        queue thread waits for it. Commands still waiting in the queue are dropped: after the stop
        Klipper is shut down and would only answer each of them with an error.

        Called from the runtime's thread (via `gcode`).
        """
        self.log = (self.log + ["M112"])[-30:]
        while True:
            try:
                _script, callback = self._gcode.get_nowait()
            except queue.Empty:
                break
            if callback is not None:
                callback(CommandResult(ok=False, status_code=None, error="emergency stop"))
        threading.Thread(target=self._post_emergency_stop, name="estop", daemon=True).start()

    def _post_emergency_stop(self) -> None:
        try:
            # Its own connection like every call (`httpclient.py`), so the 600 s G-code request
            # in `_send` does not hold it back.
            r = self.s.post(f"{self.url}/printer/emergency_stop", timeout=10)
            if r.status_code != 200:
                self.console = f"!! emergency stop: HTTP {r.status_code}"[:60]
        except HttpError as e:
            self.console = f"!! {e}"[:60]

    def tick(self) -> None:
        """Exists only for the simulated printer; here everything runs in the background."""

    def roles(self) -> roles.Resolved:
        """The role objects for the current object list (`roles.py`); after a Klipper restart
        the list is read again, so a rebuild shows without restarting FreeDi."""
        return roles.resolve(self._objects, self.section)

    def _connection(self, s: dict) -> NS:
        """Connection page: our translatable text for the state, Klipper's message as detail."""
        if self._ws is None or not (s or self.klippy):
            return connection_text("unreachable")
        hooks = s.get("webhooks", {})
        state = (self.klippy if self.klippy and hooks.get("state", "ready") == "ready"
                 else hooks.get("state"))
        return connection_text(state, hooks.get("state_message", ""),
                               state == "error" and self._toolhead_missing())

    def _toolhead_missing(self) -> bool:
        """:attr:`toolhead_unset`, read again after :data:`TOOLHEAD_ASK_S`: the namespace is built
        many times a second, and the wizard may fill the line in meanwhile."""
        if self.toolhead_unset is None:
            return False
        now = time.monotonic()
        if now >= self._toolhead_until:
            self._toolhead_until, self._toolhead_unset = now + TOOLHEAD_ASK_S, self.toolhead_unset()
        return self._toolhead_unset

    def _system(self) -> NS:
        """Countdown of `shutting_down`. Without `real` the printer keeps running: the live test
        then leaves the page 5 s after the countdown (on the device the display would stay dark
        or the printer be gone), otherwise there would be no way back without a restart."""
        kind, since = self.system
        if kind and not self.real and time.monotonic() - since > SHUTDOWN_S + 5:
            self.system = kind, since = "", 0.0
        return system_text(kind, since)

    def image(self, path: str) -> str:
        """Source for `Preview`: the path if the file has a preview image, otherwise "" -
        then the placeholder stays. The runtime reports the source as `// vorschau`."""
        return path if path in self.with_image else ""

    def _progress(self, state: str, file: str, elapsed: float, position: float,
                  whole_file: float) -> tuple[float, float]:
        """Progress 0…1 and remaining seconds of the print, as FreeDi v2 (Q-VS5): over the G-code
        body (`printer.print_progress`) and with the slicer's estimate (`remaining_seconds`).

        A finished print shows 100 %. A cancel or an error sets Klipper's `file_position` to 0;
        the end page then keeps the last progress of the print instead of 0 %.
        """
        meta = self.job_meta.get(file) or {}
        if state == "complete":
            progress = 1.0
        elif state in ("cancelled", "error") and not position:
            progress = self._last_progress
        else:
            progress = print_progress(position, meta.get("gcode_start_byte"),
                                      meta.get("gcode_end_byte"), whole_file)
        if state in ("printing", "paused"):
            self._last_progress = progress
        elif state == "standby":
            self._last_progress = 0.0
        if state not in ("printing", "paused"):
            return progress, 0.0
        return progress, remaining_seconds(elapsed, progress, meta.get("estimated_time"))

    def namespace(self, file_page: int, selection: int, wlan_page: int = 0,
                   wlan_choice: int = 0, folder: str = "", alpha: bool = False,
                   per_page: int = 8, chosen: str = "") -> dict:
        # `chosen`: path of the file on `start_druck`. Its place in the list changes with every
        # upload, then `selection` alone would show and start another file.
        with self._lock:
            s = self.status
            connected = self.connected
        self.folder = folder

        def o(name, field, preset=0):
            v = s.get(name, {}).get(field)
            return preset if v is None else v

        r = self.roles()
        heat = {}
        for k in ("extruder", "heater_bed"):
            heat[k] = NS(temperature=o(k, "temperature"), target=o(k, "target"), available=True)
        heat["extruder"].can_extrude = bool(o("extruder", "can_extrude", False))

        def read(role: str, field: str) -> object:
            obj = (r.runout if role == "sensor" else r.tangle if role == "tangle"
                   else r.object(role))
            # Missing values count as "on" and "filament present": no false runout hint.
            return o(obj, field, True if field in ("enabled", "filament_detected") else 0)
        pos = o("toolhead", "position", [0, 0, 0, 0])
        homed = o("toolhead", "homed_axes", "")
        maxi = o("toolhead", "axis_maximum", [390, 390, 0, 0])
        z_off = (o("gcode_move", "homing_origin", [0, 0, 0, 0]) or [0, 0, 0])[2]
        ps = s.get("print_stats", {})
        state = ps.get("state", "standby")
        if state == "printing" and self.z_start is None:
            self.z_start = z_off
        elif state == "standby":
            self.z_start = None
        duration = ps.get("print_duration", 0) or 0
        # Shown is Klipper's `total_duration` (since the start, with heating and pauses), as
        # Mainsail shows it; `print_duration` (only the printing) stays the base of the remaining
        # time (`remaining_seconds`, as v2). D1 b, Phil 2026-12-21.
        shown_duration = ps.get("total_duration") or duration
        file = ps.get("filename", "") or ""
        if file:
            self.desired.add(file)
        progress, remaining = self._progress(state, file, duration,
                                             o("virtual_sdcard", "file_position", 0),
                                             o("virtual_sdcard", "progress", 0.0))
        meta = self.meta.get(file, (file, "-", "-", "-", 0, "-"))
        info = ps.get("info") or {}
        ns = {
            **heat,
            "fan": NS(speed=o("fan", "speed"), percent=o("fan", "speed") * 100, available=True),
            **equipment_namespace(r, self._objects, read, self.way_back),
            # z_max: Klipper's Z travel (`axis_maximum`); 0 = not known yet, `menues/move.py`
            # locks "bed down" then (Q-VS7).
            "toolhead": NS(x=pos[0], y=pos[1], z=pos[2], homed_axes=homed,
                           z_max=float(maxi[2]) if len(maxi) > 2 else 0.0,
                           **position_texts(pos, homed)),
            "center": NS(x=maxi[0] / 2, y=maxi[1] / 2),
            "limit": limits_namespace(self.settings, r.object("chamber")),
            "z_offset": round(z_off, 4),
            "z_delta": round(z_off - self.z_start, 4) if self.z_start is not None else 0.0,
            "probe": NS(active=bool(o("manual_probe", "is_active", False)),
                        z=o("manual_probe", "z_position", 0.0) or 0.0),
            # "Printing" while any G-code runs, also outside a print (Klipper's idle_timeout).
            "busy": o("idle_timeout", "state", "Idle") == "Printing",
            "screws": screws_namespace(o("screws_tilt_adjust", "results", None), self.screw_count),
            "bed_free": bed_free_namespace(self.z_motors),
            "results": results_namespace(o("configfile", "save_config_pending_items", None)),
            "mesh": mesh_namespace(o("bed_mesh", "probed_matrix", None)),
            "motion_report": NS(live_extruder_velocity=o("motion_report", "live_extruder_velocity", 0.0)),
            "connected": connected,
            "print_job": NS(state=state,
                        # False from the start until the first extrusion (homing, heating, mesh):
                        # Klipper counts `print_duration` only from there.
                        laying=duration > 0, file=file.rsplit("/", 1)[-1].removesuffix(".gcode"),
                        seconds=shown_duration,
                        preview=self.image(file), path=file, percent=progress * 100, progress=progress,
                        duration=_duration_seconds(shown_duration),
                        remaining=_duration_seconds(remaining),
                        # Without seconds, for the 4.3-inch portrait fields (101 px, too narrow).
                        duration_short=_duration(shown_duration), remaining_short=_duration(remaining),
                        layer=info.get("current_layer") or 0,
                        layers=info.get("total_layer") or meta[4],
                        filament_m=(ps.get("filament_used", 0) or 0) / 1000, material=meta[5],
                        speed=o("gcode_move", "speed_factor", 1) * 100,
                        flow=o("gcode_move", "extrude_factor", 1) * 100),
            "exclude_object": exclude_namespace(s.get("exclude_object"), min(maxi[:2])),
            "layer_pause": layer_pause_namespace(self._objects, s.get(LAYER_INFO_MACRO), info, state),
            "console": console_namespace(self.console, o("display_status", "message", "")),
            "network": NS(wlan="-", lan="-", ip=self.host, host=self.host, eth_ip="-", eth_on=False,
                       wlan_ip=self.host, wlan_on=connected, wlan_module=False, wlan_text=self.host,
                       busy=False) if not self.local else
                    NS(wlan=self.network.wlan, lan=self.network.lan, ip=self.network.ip,
                       host=socket.gethostname(), eth_ip=self.network.eth_ip,
                       eth_on=self.network.lan == "connected",
                       wlan_ip=self.network.wlan_ip if self.network.wlan != "-" else "-",
                       wlan_on=self.network.wlan != "-", wlan_module=True, busy=self.wifi_busy,
                       wlan_text=wlan_text(self.network.wlan, self.network.wlan_ip,
                                           self.network.wlan != "-")),
            "info": self.info,
            # Moonraker answers: without it the Klipper buttons of `verbindung` cannot work.
            "moonraker": NS(reachable=self._ws is not None),
            "connection": self._connection(s),
            "system": self._system(),
        }
        ns.update(presets_namespace(self.macros, self.preset_names, self.preset_own, self.preset_codes,
                                    ns["limit"], ns["chamber"]))
        dirs, files = self.folder_cache.get(folder, (0, ([], [])))[1]
        head = [NS(name="..", kind="hoch")] if folder else [NS(name=d, kind="ordner") for d in dirs]
        for e in head:
            e.preview, e.data, e.symbol = "", None, SYMBOL[e.kind]
        if alpha:
            files = sorted(files, key=lambda f: f["filename"].lower())
        item_list = head + []
        for f in files:
            path = f"{folder}/{f['filename']}" if folder else f["filename"]
            item_list.append(NS(name=f["filename"].removesuffix(".gcode"), kind="datei",
                            preview=self.image(path),
                            data=self.meta.get(path) or (f["filename"], "-", "-", "-", 0, "-"),
                            symbol=0, path=path, size=f.get("size"), modified=f.get("modified")))
        ns["files"] = NS(count=max(0, min(per_page, len(item_list) - file_page * per_page)),
                           more=len(item_list) > (file_page + 1) * per_page, folder=folder)
        vacant = NS(name="", kind="leer", preview="", data=None, symbol=0)
        for i in range(8):
            j = file_page * per_page + i
            ns[f"file{i}"] = item_list[j] if j < len(item_list) else vacant
            if j < len(item_list) and item_list[j].kind == "datei":
                self.desired.add(item_list[j].path)
        wl = self.wlan
        ns["ssids"] = NS(count=max(0, min(4, len(wl) - wlan_page * 4)),
                         more=len(wl) > (wlan_page + 1) * 4)
        for i in range(4):
            j = wlan_page * 4 + i
            n, sig, locked = wl[j] if j < len(wl) else ("", 0, False)
            ns[f"ssid{i}"] = NS(name=n, level=4 if sig >= 75 else 3 if sig >= 50 else 2 if sig >= 25 else 1,
                                locked=locked, active=bool(n) and n == self.network.wlan)
        j = wlan_page * 4 + wlan_choice
        ns["ssid_choice"] = NS(name=wl[j][0] if j < len(wl) else "")
        files_only = [e for e in item_list if e.kind == "datei"]
        gone = False
        if chosen:
            e = next((f for f in files_only if f.path == chosen), None)
            if e is None:
                gone = folder in self.folder_cache
                name = print_files.split_path(chosen)[1]
                e = NS(name=name.removesuffix(".gcode"), path=chosen, size=None, modified=None,
                       data=(name, "-", "-", "-", 0, "-"))
        elif item_list and 0 <= selection < len(item_list) and item_list[selection].kind == "datei":
            e = item_list[selection]
        else:
            e = files_only[0] if files_only else None
        if e is not None:
            a = self.meta.get(e.path) or e.data
            ns["selection"] = NS(name=e.name, path=e.path, preview=self.image(e.path), duration=a[1], weight=a[2],
                               length=a[3], layers=a[4], material=a[5], size=e.size, modified=e.modified,
                               gone=gone, free=self.free.get(folder))
        else:
            ns["selection"] = NS(name="", path="", preview="", duration="-", weight="-", length="-",
                               layers=0, material="-", size=None, modified=None, gone=False,
                               free=self.free.get(folder))
        ns["storage"] = NS(bytes=self.free.get(""), free=print_files.size_text(self.free.get("")))
        return ns
