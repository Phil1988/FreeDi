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

from .notices import TITLE_WIFI_FAILED, TITLE_WIFI_OK, WIFI, Notices
from .printer import (  # noqa: F401  (_level for a later WLAN list)
    SHUTDOWN_S, SYMBOL, _duration, _duration_seconds, _level, connection_text, console_namespace,
    equipment_namespace, limits_namespace, position_texts, presets_namespace, print_progress, remaining_seconds,
    results_namespace, screws_namespace, system_text, wlan_text)
from . import roles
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
FILES_EVERY_S = 10.0
#: Moonraker's file list does not change without an event; the 10 s reading stays as a fallback
#: for events that never come (a stick mounted while the socket was down).
VERSION_FILE = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "VERSION")
#: Metadata fields of the running print for progress and remaining time (`Moonraker._progress`).
JOB_META = ("gcode_start_byte", "gcode_end_byte", "estimated_time")
FREEDI_INTERNAL = {"SHUTDOWN", "REBOOT", "NET_REFRESH", "WLAN_SCAN", "WLAN_CONNECT",
                 "WLAN_DISCONNECT"}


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
        self._equipment: list[str] | None = None    # role objects of the last subscribe
        self.section: dict[str, str] = {}           # [freedi] of freedi.cfg, from live.py (roles)
        self.settings: dict[str, dict] = {}         # `max_temp` per section of configfile.settings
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
        self.wifi_busy = False                     # WLAN_CONNECT running (`network.busy`)
        self._files_due: float | None = None       # read the folder again at this time
        self.folder_cache: dict[str, tuple[float, list]] = {}
        self.meta: dict[str, tuple] = {}
        # Per file: `gcode_start_byte`, `gcode_end_byte`, `estimated_time` of the metadata, for
        # progress and remaining time of the running print (`print_progress`, Q-VS5).
        self.job_meta: dict[str, dict] = {}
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
            again = self.klippy == "disconnected"
            self.status.setdefault("webhooks", {}).update(
                {"state": state, "state_message": str(info.get("state_message", ""))})
            self.klippy = None
            self.connected = state == "ready"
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
        if self.on_change is not None:
            self.on_change()

    def _subscribe(self, extra: dict) -> None:
        """Moonraker replaces a subscription with every request, so the base objects always
        come along."""
        self._subscribed = dict(extra)
        self._equipment = self.roles().subscriptions()
        equipment = {obj: None for obj in self._equipment}
        self._rpc("printer.objects.subscribe", {"objects": {**OBJECTS, **equipment, **extra}},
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
        equipment = self.roles().subscriptions()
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
        elif rpc_id == SUBSCRIBE_ID:
            self._merge(data.get("result", {}).get("status", {}))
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
            if config is not None and self.mmu_sink is not None and "mmu" in self._objects:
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
        self._objects = [str(o) for o in objects]
        sink = self.mmu_sink
        if sink is not None:
            sink.on_object_list(self._objects)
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

    def db_set(self, key: str, value: Any) -> None:
        """Write an item in the background; read-only: only logged."""
        if self.mmu_read_only:
            self.log = [*self.log, f"DB {key} (nur protokolliert)"][-30:]
            return

        def post() -> None:
            try:
                self.s.post(f"{self.url}/server/database/item",
                            json={"namespace": DB_NAMESPACE, "key": key, "value": value},
                            timeout=5)
            except HttpError as e:
                logger.warning(f"Moonraker database {key}: {e}")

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
                args = ["dev", "wifi", "connect", ssid[1]] + (["password", pw[1]] if pw and pw[1] else [])
                self.wifi_busy = True
                try:
                    ok = bool(self._nmcli(*args, timeout=60))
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
                    self.with_image.discard(item["path"])
        self._files_due = time.monotonic() + FILELIST_DELAY_S

    def _files(self) -> None:
        folder = self.folder
        if self._files_due is not None and time.monotonic() >= self._files_due:
            self._files_due = None
            self.folder_cache.clear()
        old = self.folder_cache.get(folder)
        if not old or time.monotonic() - old[0] > FILES_EVERY_S:
            path = "gcodes" + (f"/{folder}" if folder else "")
            try:
                r = self._get("/server/files/directory", path=path)
                files = sorted(r.get("files", []), key=lambda f: -f.get("modified", 0))
                dirs = [d["dirname"] for d in r.get("dirs", []) if not d["dirname"].startswith(".")]
                entries = [d for d in files if d["filename"].endswith(".gcode")]
                self.folder_cache[folder] = (time.monotonic(), (dirs, entries))
            except (HttpError, KeyError, ValueError):
                pass
        for name in list(self.desired - set(self.meta))[:4]:
            try:
                m = self._get("/server/files/metadata", filename=name)
                self.meta[name] = _meta_line(name.rsplit("/", 1)[-1], m)
                self.job_meta[name] = {k: m.get(k) for k in JOB_META}
                if m.get("thumbnails"):
                    self.with_image.add(name)
            except (HttpError, KeyError, ValueError):
                self.meta[name] = _meta_line(name.rsplit("/", 1)[-1], {})

    def _send(self) -> None:
        while True:
            script, callback = self._gcode.get()
            result = CommandResult(ok=True)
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
    def gcode(self, text: str) -> None:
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

    def _restart_klipper_service(self) -> None:
        """``/machine/services/restart?service=klipper`` - Moonraker restarts the unit, which
        works without Klippy (`klipper` is in Moonraker's default service list). Own thread."""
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
        if not s or self._ws is None:
            return connection_text("unreachable")
        hooks = s.get("webhooks", {})
        state = self.klippy if self.klippy and hooks.get("state") == "ready" else hooks.get("state")
        return connection_text(state, hooks.get("state_message", ""))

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
                   per_page: int = 8) -> dict:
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
            **equipment_namespace(r, self._objects, read),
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
            "screws": screws_namespace(o("screws_tilt_adjust", "results", None)),
            "results": results_namespace(o("configfile", "save_config_pending_items", None)),
            "motion_report": NS(live_extruder_velocity=o("motion_report", "live_extruder_velocity", 0.0)),
            "connected": connected,
            **presets_namespace(self.macros, self.preset_names),
            "print_job": NS(state=state, file=file.rsplit("/", 1)[-1].removesuffix(".gcode"),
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
            "console": console_namespace(self.console, o("display_status", "message", "")),
            "network": NS(wlan="-", lan="-", ip=self.host, host=self.host, eth_ip="-", eth_on=False,
                       wlan_ip=self.host, wlan_on=connected, wlan_module=False, wlan_text=self.host,
                       busy=False) if not self.local else
                    NS(wlan=self.network.wlan, lan=self.network.lan, ip=self.network.ip,
                       host=socket.gethostname(), eth_ip=self.network.eth_ip,
                       eth_on=self.network.lan == "connected",
                       wlan_ip=self.network.wlan_ip if self.network.wlan != "-" else "—",
                       wlan_on=self.network.wlan != "-", wlan_module=True, busy=self.wifi_busy,
                       wlan_text=wlan_text(self.network.wlan, self.network.wlan_ip,
                                           self.network.wlan != "-")),
            "info": self.info,
            # Moonraker answers: without it the Klipper buttons of `verbindung` cannot work.
            "moonraker": NS(reachable=self._ws is not None),
            "connection": self._connection(s),
            "system": self._system(),
        }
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
                            symbol=0, path=path))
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
        if item_list and 0 <= selection < len(item_list) and item_list[selection].kind == "datei":
            e = item_list[selection]
        else:
            e = files_only[0] if files_only else None
        if e is not None:
            a = self.meta.get(e.path) or e.data
            ns["selection"] = NS(name=e.name, path=e.path, preview=self.image(e.path), duration=a[1], weight=a[2],
                               length=a[3], layers=a[4], material=a[5])
        else:
            ns["selection"] = NS(name="", path="", preview="", duration="-", weight="-", length="-",
                               layers=0, material="-")
        return ns
