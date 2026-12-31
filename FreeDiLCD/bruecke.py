#!/usr/bin/env python3
"""Bridge network <-> display for the live comparison of the image pages.

    ~/klippy-env/bin/python ~/zs_labor/messung/bruecke.py --von 192.168.1.20

Runs on the printer with `FreeDi.service` **stopped** (both want the same serial
interface). It passes bytes through unchanged: what the PC sends over TCP goes to the
display, what the display reports (touch coordinates `0x67`) goes to the PC. The actual
logic - building pages, evaluating touch, Moonraker - runs on the PC in `seitenbau/live.py`,
because it needs the whole page building with PIL.

Why no logic here: the printer should not have to install anything; `klippy-env` already
brings pyserial.

In addition it answers requests for preview images on port 8792: line
`<gcode path> TAB <width> TAB <height> TAB <background RGB565>`, line end; answer 4 bytes length (big endian)
and the ColPic data as FreeDi sends them to the display. Converted with FreeDi's
`colpic_helper.so`, which exists only for the printer; the thumbnail comes from Moonraker
(`host/thumbnail.py`: exact size, otherwise the largest). Read-only.
Length 0 means: no preview image.

Security: whoever connects can send arbitrary commands to the display - not to the
printer. With `--von` the bridge accepts only one peer. It ends when the
connection ends; then start `FreeDi.service` again.

In a FreeDi v3 release `FreeDiLCD/start.py` runs the bridge as a child process and can borrow
the display port from it for the display flash: SIGUSR1 releases the port, SIGUSR2 takes it
back, each confirmed in `--state-file` (`PortOwner`). The TCP connection stays up meanwhile.
"""
from __future__ import annotations

import argparse
import os
import signal
import socket
import struct
import sys
import threading
import time

import serial
from display_port import ensure_baud, read_freedi_cfg

# The lab root, for `host/`: the bridge runs as a script from `messung/` (beta: WorkingDirectory
# ~/freedi_labor/messung), so only this folder is on sys.path.
sys.path.insert(1, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from host.thumbnail import colpic

PORT_TCP = 8791
#: How long the bridge stays at most after a stop signal while FreeDi is still connected. It ends
#: with FreeDi's connection; this only counts if that never closes. Above ``seitenbau/live.py``'s
#: ``STOP_LIMIT_S`` and far below systemd's 90 s.
LINGER_S = 20.0
PORT_VORSCHAU = 8792


class PortOwner:
    """The serial port of the bridge, released and taken back on request.

    Why: FreeDi v3's start (`FreeDiLCD/start.py`) runs this bridge as a child process and has to
    hand the display port to the display flasher for minutes (`seitenbau/startup.py`).
    SIGUSR1 asks to release the port, SIGUSR2 to take it back.

    - **Exclusive:** both sides open the port with ``exclusive=True`` (pyserial: ``flock`` on
      Linux). Without it Linux opens a tty twice: in device test 2 (2026-12-05) a reclaim while
      the borrower still held the port was confirmed ``open``, so a late reclaim during a flash
      would have let two processes write to the display. The lock is advisory - it only stops
      openers that ask for it, which every display opener of FreeDi v3 does.

    - **The signal handlers only set a flag** (`request_release`, `request_reclaim`). Closing
      and opening is done by the thread that reads the port (`read`), so no read ever runs
      against a port another thread closed - an exception there would end the reader for good
      and the display would look hung.
    - **Writes** from the TCP side go through `write` under the same lock and are dropped while
      the port is away (the display is being flashed and would not understand them).
    - **Confirmation:** each change is written to `state_file` as `open`, `released` or
      `retrying <reason>` (replaced atomically). The signal arrives asynchronously; `start.py`
      waits for the confirmation before the flasher opens the port, and again before the
      handshake sends.
    - **A reclaim that cannot open is not given up:** with the exclusive lock a reclaim fails
      while someone else still holds the port (a flasher that has not closed yet). The bridge
      then reports `retrying <reason>` and tries again every `RETRY_S` until it gets the port or
      is asked to release it - a one-off `failed` would have left the display without a bridge
      until the next start.

    - **A port that breaks while open is reopened, not given up** (O8): a ``SerialException`` or
      ``OSError`` from the port's read or write used to leave ``display_to_pc`` and end the
      bridge; the runtime then lost its connection and the whole service restarted (or, without
      a restart, the display stayed dead). Now `lost` closes the port, reports ``retrying
      <reason>`` and asks for a reclaim, which retries every `RETRY_S` like a reclaim after a
      flash. Bytes for the display are dropped meanwhile. A release by the flasher still wins:
      `request_release` clears the reclaim.

    Thread: `read` and `handle_requests` only from the reader thread; `write` from any thread.
    """

    RETRY_S = 0.5

    def __init__(
        self, open_port, state_file: str | None = None, log=print, clock=time.monotonic
    ) -> None:
        self._open_port = open_port
        self.clock = clock
        self.next_try = 0.0
        self.retry_reason = ""
        self.state_file = state_file
        self.log = log
        self.lock = threading.Lock()
        self.ser = None
        self.want_release = threading.Event()
        self.want_reclaim = threading.Event()
        self.dropped = 0

    def open(self) -> None:
        """First opening, before the reader thread starts."""
        with self.lock:
            self.ser = self._open_port()
        self.confirm("open")

    def request_release(self, *_signal) -> None:
        """Signal handler for SIGUSR1: only a flag."""
        self.want_reclaim.clear()
        self.want_release.set()

    def request_reclaim(self, *_signal) -> None:
        """Signal handler for SIGUSR2: only a flag."""
        self.want_release.clear()
        self.want_reclaim.set()

    def confirm(self, state: str) -> None:
        if not self.state_file:
            return
        tmp = self.state_file + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(state + "\n")
        os.replace(tmp, self.state_file)

    def handle_requests(self) -> None:
        """Carry out a pending release or reclaim (reader thread only)."""
        if self.want_release.is_set():
            self.want_release.clear()
            self.next_try, self.retry_reason = 0.0, ""  # a pending retry ends here
            with self.lock:
                if self.ser is not None:
                    self.ser.close()
                    self.ser = None
            self.log("Port freigegeben")
            self.confirm("released")
        if self.want_reclaim.is_set():
            now = self.clock()
            if now < self.next_try:
                return
            try:
                with self.lock:
                    if self.ser is None:
                        self.ser = self._open_port()
            except (OSError, serial.SerialException) as e:
                # stays requested: tried again in RETRY_S (see the class docstring)
                self.next_try = now + self.RETRY_S
                if str(e) != self.retry_reason:
                    self.retry_reason = str(e)
                    self.log(f"Port nicht wieder geoeffnet, versuche weiter: {e}")
                    self.confirm(f"retrying {e}")
                return
            self.want_reclaim.clear()
            self.next_try, self.retry_reason = 0.0, ""
            if self.dropped:
                self.log(f"{self.dropped} Byte verworfen, solange der Port frei war")
                self.dropped = 0
            self.log("Port wieder belegt")
            self.confirm("open")

    def read(self) -> bytes:
        """What the display sent, b"" if nothing or while released (reader thread only)."""
        self.handle_requests()
        ser = self.ser
        if ser is None:
            time.sleep(0.05)
            return b""
        try:
            return ser.read(max(1, ser.in_waiting))
        except (OSError, serial.SerialException) as e:
            self.lost(ser, e)
            return b""

    def lost(self, ser, error: Exception) -> None:
        """The open port broke: close it and have it reopened (any thread).

        ``ser`` is the port that failed; if the flasher took it away or another thread already
        replaced it meanwhile, nothing is left to do.
        """
        with self.lock:
            if self.ser is not ser:
                return
            self.ser = None
        try:
            ser.close()
        except (OSError, serial.SerialException):
            pass  # already gone
        self.log(f"Port verloren, oeffne neu: {error}")
        self.retry_reason = str(error)
        self.next_try = self.clock() + self.RETRY_S
        self.want_reclaim.set()
        self.confirm(f"retrying {error}")

    def write(self, data: bytes) -> bool:
        """Send to the display; False (and dropped) while the port is released."""
        with self.lock:
            if self.ser is None:
                self.dropped += len(data)
                return False
            ser = self.ser
            try:
                ser.write(data)
            except (OSError, serial.SerialException) as e:
                self.dropped += len(data)
                failed = e
            else:
                return True
        self.lost(ser, failed)
        return False

    def close(self) -> None:
        with self.lock:
            if self.ser is not None:
                self.ser.close()
                self.ser = None


def preview_service(von: str | None, port: int) -> None:
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind(("0.0.0.0", port))
    srv.listen(1)
    while True:
        conn, (ip, _) = srv.accept()
        if von and ip != von:
            conn.close()
            continue
        with conn, conn.makefile("rb") as f:
            for line_ in f:
                try:
                    path_, b, h, farbe = line_.decode("utf-8").rstrip("\n").split("\t")
                    data = colpic(path_, int(b), int(h), int(farbe))
                except Exception as e:  # noqa: BLE001 - a broken file ends nothing
                    print(f"Vorschau {line_[:60]!r}: {e}", flush=True)
                    data = b""
                conn.sendall(struct.pack(">I", len(data)) + data)


def main() -> int:
    port_default, baud_default = read_freedi_cfg()
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--von", help="nur diese IP annehmen (der PC)")
    ap.add_argument("--tcp", type=int, default=PORT_TCP)
    ap.add_argument("--port", default=port_default)
    ap.add_argument("--baud", type=int, default=baud_default)
    ap.add_argument("--state-file", help="Portzustand bestaetigen (FreeDi v3, SIGUSR1/2)")
    args = ap.parse_args()

    threading.Thread(target=preview_service, args=(args.von, PORT_VORSCHAU), daemon=True).start()
    ensure_baud(args.port, args.baud)
    owner = PortOwner(
        lambda: serial.Serial(
            args.port, args.baud, timeout=0.05, write_timeout=5, exclusive=True
        ),
        args.state_file,
        lambda text: print(text, flush=True),
    )
    owner.open()
    owner.ser.reset_input_buffer()
    connected: list[bool] = []

    def stop(*_signal) -> None:
        # systemd sends the stop signal to the whole service at once (`FreeDi.service`:
        # KillSignal=SIGINT). FreeDi still has to draw the shutdown page through the bridge then
        # (P-187), so the bridge goes on until FreeDi disconnects. No lock in here; without a
        # handler the alarm ends the process even if it hangs.
        if not connected:
            os._exit(0)
        signal.setitimer(signal.ITIMER_REAL, LINGER_S)

    # Only as FreeDi's child (`start.py`). Started by hand, Ctrl+C ends the bridge at once.
    if args.state_file and hasattr(signal, "setitimer"):
        signal.signal(signal.SIGINT, stop)
        signal.signal(signal.SIGTERM, stop)
    if hasattr(signal, "SIGUSR1"):  # not on Windows, where the bridge never runs for real
        signal.signal(signal.SIGUSR1, owner.request_release)
        signal.signal(signal.SIGUSR2, owner.request_reclaim)

    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind(("0.0.0.0", args.tcp))
    srv.listen(1)
    print(f"Brücke wartet auf Port {args.tcp} ({args.port}, {args.baud} Baud)"
          + (f", nur von {args.von}" if args.von else ""), flush=True)
    while True:
        conn, (ip, _) = srv.accept()
        if args.von and ip != args.von:
            print(f"abgewiesen: {ip}", flush=True)
            conn.close()
            continue
        break
    connected.append(True)
    print(f"verbunden mit {ip}", flush=True)
    conn.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
    ende = threading.Event()

    def display_to_pc() -> None:
        while not ende.is_set():
            try:
                neu = owner.read()
                if neu:
                    conn.sendall(neu)
            except (OSError, serial.SerialException):
                break
        ende.set()

    threading.Thread(target=display_to_pc, daemon=True).start()
    sent = 0
    try:
        while not ende.is_set():
            data = conn.recv(65536)
            if not data:
                break
            if owner.write(data):
                sent += len(data)
    except OSError:
        pass
    finally:
        ende.set()
        time.sleep(0.1)
        conn.close()
        srv.close()
        owner.close()
    print(f"Verbindung beendet, {sent} Byte ans Display. FreeDi.service wieder starten.",
          flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
