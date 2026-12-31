"""Entry point of FreeDi v3 - decides between v3 and the bundled v2.10 before anything else runs.

``FreeDi.service`` starts ``~/klippy-env/bin/python3 ~/FreeDi/FreeDiLCD/start.py``; that path is
fixed in the service of every installed FreeDi, so this file must stay here and keep its name.

Why this file exists: Moonraker's update manager pulls a new FreeDi release on every printer and
then restarts the service - it does not look at the operating system. FreeDi v3 needs Armbian
trixie (Python 3.13); its compiled core (``*.abi3.so``) does not even load on an older Python.
A printer still on an old FreeDi image would end up with a dead display. So this file:

- on an **old system** (Python older than 3.13) starts the unchanged v2.10 from
  ``~/FreeDi/legacy_v2/``,
  which the release carries along, and tells the user once per start, in the Mainsail console
  and in the log, that FreeDi v3 needs the new image. Nothing is flashed, nothing is installed.
- on a **new system** starts v3.

Rules for changing it:

- It runs before the check, so it must run on the oldest Python of old FreeDi images (3.11 on
  Bookworm; tested back to 3.9): standard library only, no syntax newer than 3.8.
- It is open source (``LICENSING.md``): no core code, no secret.
- Python is the criterion, not the Armbian version string: Python 3.13 is what the compiled
  core actually needs, and it comes only with the new image.
- v2.10 looks for display firmware in ``~/FreeDi/screen_firmwares/`` and flashes a file there if
  its display is older than 2.10. v3 therefore keeps its own firmware in another folder; that
  folder must never be ``screen_firmwares/``.
"""

import os
import pathlib
import re
import signal
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
# Beside FreeDiLCD/, not inside it: v2.10's helper finds the home folder as two levels above its
# own file (``helper.py``: ``abspath(dirname(__file__) + '/../../')``) and builds every path from
# there - printer_data, gcodes for the thumbnails, config_section, katapult. From
# ``FreeDiLCD/legacy_v2/`` that would be ``~/FreeDi``. main and lcd take the home folder from
# the working directory instead (first two path parts), which fits either way.
LEGACY_DIR = os.path.join(os.path.dirname(HERE), "legacy_v2")
MIN_PYTHON = (3, 13)
WIKI = "https://freedi-wiki.github.io/pages/v3/"
MESSAGE = (
    "FreeDi v3 needs the new FreeDi image (Armbian trixie). "
    "This printer keeps running FreeDi v2.10. How to update: " + WIKI
)
# The printer user's home: start.py lies in <home>/FreeDi/FreeDiLCD/. Not ``~``: FreeDi.service
# has no ``User=`` (v2.10's unit), so FreeDi runs as root and ``~`` is /root - start.py then
# read /root/printer_data/config/freedi.cfg, logged "printer_model None" on every start and
# guessed the model from the display (x-plus3 on an X-Max3; test image 6bf3f36, 2026-12-05).
HOME = os.path.dirname(os.path.dirname(HERE))
FREEDI_CFG = os.path.join(HOME, "printer_data", "config", "freedi.cfg")
# v3's display firmware, beside FreeDiLCD/ - never screen_firmwares/, which v2.10 flashes from.
TFT_DIR = os.path.join(os.path.dirname(HERE), "screen_firmwares_v3")
BRIDGE = os.path.join(HERE, "bruecke.py")
BRIDGE_WAIT_S = (
    15  # the bridge confirms opening and releasing the port well within this
)


def log(text):
    """Print to the service log (journald)."""
    print("FreeDi start: " + text, file=sys.stderr, flush=True)


def is_new_system(version_info=None):
    """``True`` if this Python can load the v3 core (3.13 or later)."""
    return tuple((version_info or sys.version_info)[:2]) >= MIN_PYTHON


def cfg_value(name, cfg_path=FREEDI_CFG):
    """Value of ``name: value`` in ``freedi.cfg`` (comment after ``#`` cut off), else None."""
    try:
        with open(cfg_path, encoding="utf-8") as f:
            for line in f:
                key, sep, value = line.partition(":")
                if sep and key.strip() == name:
                    return value.split("#", 1)[0].strip()
    except OSError:
        pass
    return None


def moonraker_port(cfg_path=FREEDI_CFG):
    """``moonraker_port`` from ``freedi.cfg``, else 7125 - same rule as ``FreeDi.service``."""
    value = cfg_value("moonraker_port", cfg_path)
    return int(value) if value and value.isdigit() else 7125


def console_url(port, message=MESSAGE):
    """Moonraker request that shows ``message`` as an error line in the Mainsail console."""
    script = 'RESPOND TYPE=error MSG="{}"'.format(message.replace('"', "'"))
    return "http://127.0.0.1:{}/printer/gcode/script?{}".format(
        port, urllib.parse.urlencode({"script": script})
    )


def notify_old_system(tries=None, wait=None):
    """Send the message to the Mainsail console; retry while Klipper is still starting.

    Runs in its own process (``--notify-old-system``), so that v2.10 can start at once.
    """
    tries = int(os.environ.get("FREEDI_NOTIFY_TRIES", tries or 30))
    wait = float(os.environ.get("FREEDI_NOTIFY_WAIT", wait if wait is not None else 10))
    url = console_url(moonraker_port())
    for _ in range(tries):
        try:
            req = urllib.request.Request(url, data=b"", method="POST")
            with urllib.request.urlopen(req, timeout=5) as resp:
                if resp.status == 200:
                    return True
        except (OSError, ValueError):
            pass
        time.sleep(wait)
    log("could not reach Moonraker to show the update notice")
    return False


#: ``api_key: XXXXXX`` is v2.10's placeholder. Moonraker 0.11 and newer answers a wrong key with
#: 401 even on 127.0.0.1, an empty one is accepted (measured on the X-Max3 2026-12-07): with the
#: placeholder the old interface shows values and no button works (issues 584, 540, 582, 587).
PLACEHOLDER_KEY = re.compile(r"^(api_key[ \t]*:[ \t]*)XXXXXX([ \t]*(?:#[^\r\n]*)?)(?=\r?$)", re.MULTILINE)


def clear_placeholder_api_key(cfg_path=FREEDI_CFG):
    """Empty v2.10's placeholder ``api_key: XXXXXX`` in ``freedi.cfg``; a real key stays.

    Called only before ``legacy_v2/`` starts. The file is rewritten in place (owner and mode
    stay: FreeDi runs as root, the file belongs to the user). :return: True if it changed.
    """
    try:
        with open(cfg_path, encoding="utf-8", newline="") as f:
            text = f.read()
        new = PLACEHOLDER_KEY.sub(r"\1\2", text)
        if new == text:
            return False
        with open(cfg_path, "w", encoding="utf-8", newline="") as f:
            f.write(new)
    except OSError as e:
        log("could not empty the placeholder api_key: {}".format(e))
        return False
    log("freedi.cfg: placeholder api_key emptied (Moonraker 0.11 refuses it)")
    return True


def start_legacy():
    """Replace this process with v2.10 from ``~/FreeDi/legacy_v2/`` (never returns on success)."""
    log(MESSAGE)
    clear_placeholder_api_key()
    subprocess.Popen(
        [sys.executable, os.path.abspath(__file__), "--notify-old-system"],
        start_new_session=True,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    legacy_start = os.path.join(LEGACY_DIR, "start.py")
    if not os.path.isfile(legacy_start):
        # A broken release: better a quiet service than a restart loop every 5 seconds.
        log("legacy_v2/start.py is missing - nothing to start")
        while True:
            time.sleep(3600)
    os.chdir(LEGACY_DIR)
    os.execv(sys.executable, [sys.executable, legacy_start] + sys.argv[1:])


def version(path=None):
    """Version of this release from ``VERSION`` beside this file, else ``"dev"``.

    ``release/assemble.py`` writes the file; it is the one place the version is set. The update
    steps run once per version (marker in ``~/.local/state/freedi/``), so a lab tree without the
    file runs them once as ``dev``.
    """
    try:
        with open(path or os.path.join(HERE, "VERSION"), encoding="utf-8") as f:
            return f.read().strip() or "dev"
    except OSError:
        return "dev"


def build_id(path=None):
    """Build id from ``BUILD`` beside this file (``release/assemble.py``), else ``""``.

    It tells two builds apart that carry the same version name: the beta and the stable release
    were both ``v3.00``. A lab tree or an older package has no file.
    """
    try:
        with open(path or os.path.join(HERE, "BUILD"), encoding="utf-8") as f:
            return f.read().strip()
    except OSError:
        return ""


def update_stamp(version_path=None, build_path=None):
    """What ``host/update.py`` stores as its marker: ``v3.00+<build id>``, or the bare version.

    Why: after "Recover" in Mainsail a beta printer has the stable files but the marker of the
    beta (``v3.00``). With the version alone the update steps (``freedi.cfg`` merge, pip,
    Klipper restart to load the new ``klipper_module``) would not run again.
    """
    build = build_id(build_path)
    return version(version_path) + ("+" + build if build else "")


def run_update_steps():
    """Update steps of a new version, then the Klipper symlink check (``host/update.py``).

    Never stops the start: a failed step is logged and the display comes up anyway - a dead
    display after an update is worse than a step that has to be repeated by hand.
    """
    try:
        from host import paths, run, update

        if not update.check_on_start(paths.resolve(), update_stamp(), log, run.run):
            log("update steps failed (see above) - starting anyway")
    except Exception as e:  # noqa: BLE001 - see docstring
        log(f"update steps crashed: {e!r} - starting anyway")


def follow_macro_updater():
    """The macro updater to the release's pin (``host/macro_updater.py::follow_pin``), in the
    background: without internet it must not delay the display."""
    try:
        from host import macro_updater, paths, run

        threading.Thread(
            target=macro_updater.follow_pin, args=(paths.resolve(), log, run.run), daemon=True
        ).start()
    except Exception as e:  # noqa: BLE001 - must never stop the start
        log(f"macro updater not checked: {e!r}")


#: Display panel of each model: the 5-inch panel of three models, the 4.3-inch panel of two.
PANELS = {
    "x-plus3": "tjc50",
    "x-max3": "tjc50",
    "plus4": "tjc50",
    "x-smart3": "tjc43",
    "q1_pro": "tjc43",
}
#: How a panel can be mounted. The 5-inch panel only has the landscape layout (800x480); a
#: portrait 5-inch layout is not planned (``spec/NUTZER_UMBAUTEN.md``, 3.4).
PANEL_LAYOUTS = {"tjc50": ("landscape",), "tjc43": ("landscape", "portrait")}
#: Mounting of a model's display as shipped. X-Smart3 and Q1 Pro share the panel
#: ``TJC4827X243_011R`` - the Q1 Pro is built upright, the X-Smart3 lying.
DEFAULT_LAYOUT = {"q1_pro": "portrait"}
#: Name of the shipped display firmware per layout id (``<panel>_<layout>``) in order of
#: preference: the layout name (``tjc43_portrait_v3.00.tft``), then the model name v3 used so
#: far (``q1_pro_v3.00.tft``), which an editor build of an older state may still carry.
FIRMWARE_NAMES = {
    "tjc50_landscape": ("tjc50_landscape", "x-plus3_x-max3_plus4"),
    "tjc43_landscape": ("tjc43_landscape", "x-smart3"),
    "tjc43_portrait": ("tjc43_portrait", "q1_pro"),
}


def display_layout(model, cfg_path=FREEDI_CFG):
    """``(panel, layout)`` of the display of ``model``, else None for an unknown model.

    ``layout`` is ``display_layout`` from ``freedi.cfg`` (``landscape`` or ``portrait``) when
    the model's panel can be mounted that way, else the model's default. Turning the 4.3-inch
    display means the other layout of the same panel, not another model: model and layout are
    separate so the configuration, the toolhead flash and the calibration macros stay with the
    model (``spec/NUTZER_UMBAUTEN.md``, 3.3).
    """
    key = (model or "").lower()
    panel = PANELS.get(key)
    if panel is None:
        return None
    wanted = (cfg_value("display_layout", cfg_path) or "").lower()
    if wanted in PANEL_LAYOUTS[panel]:
        return panel, wanted
    return panel, DEFAULT_LAYOUT.get(key, "landscape")


def layout_id(model, cfg_path=FREEDI_CFG):
    """``"<panel>_<layout>"`` (``tjc43_portrait``), the key of image IDs and page data."""
    found = display_layout(model, cfg_path)
    return "_".join(found) if found else "tjc50_landscape"


def pick_tft(panel, layout, version, folder=TFT_DIR, extra_names=()):
    """The display firmware for ``panel`` and ``layout`` (see :func:`display_layout`), else None.

    One file per layout, not per model: ``tjc50_landscape_v3.01.tft`` (the 5-inch display of
    three models), ``tjc43_landscape_v3.01.tft``, ``tjc43_portrait_v3.01.tft``. Chosen like v2
    does: the name must occur in the file name, and so must ``version``, the display version the
    gate expects (``EXPECTED_VERSION``, not FreeDi's own) - the
    gate compares it with ``boot.rt_fw``, and the handshake secret belongs to that firmware
    state. A substring, not the name split at ``_``: that would break ``q1_pro`` apart.
    ``extra_names`` are tried last (a test file named after the model, see
    :func:`pick_display_firmware`).
    """
    names_wanted = FIRMWARE_NAMES.get(f"{panel}_{layout}")
    if not names_wanted:
        return None
    names_wanted = names_wanted + tuple(n.lower() for n in extra_names)
    try:
        names = sorted(os.listdir(folder))
    except OSError:
        return None
    for wanted in names_wanted:
        for name in names:
            low = name.lower()
            if low.endswith(".tft") and wanted in low and version.lower() in low:
                return os.path.join(folder, name)
    return None


def tft_names(folder, limit=20):
    """The ``.tft`` files in ``folder`` for a log line: ``a.tft, b.tft``, or why there are none.

    Only for diagnosis (``journalctl -u FreeDi``): a tester sees at once whether the package
    carries a file under another name (beta image ``111edcf``: ``FreeDi_labor_v3.00_beta.tft``).
    """
    try:
        names = sorted(n for n in os.listdir(folder) if n.lower().endswith(".tft"))
    except OSError:
        return "the folder is missing"
    if not names:
        return "no .tft file"
    shown = ", ".join(names[:limit])
    return shown + (f" and {len(names) - limit} more" if len(names) > limit else "")


def explain_missing_firmware(model, version, cfg_path=FREEDI_CFG, folder=TFT_DIR):
    """Log line for :func:`pick_display_firmware` returning None: what was wanted, what is there."""
    found = display_layout(model, cfg_path)
    if found is None:
        return (
            f"no display firmware: printer_model {model!r} is not known, so FreeDi cannot tell "
            "which layout the display needs and does not flash it. Set printer_model in "
            "freedi.cfg (or check the display cable, see the detection line above)"
        )
    lid = "_".join(found)
    names = FIRMWARE_NAMES.get(lid, ())
    wanted = " or ".join(f"'{n}'" for n in names)
    return (
        f"no display firmware {version} for model {model!r} (layout {lid}) in {folder}: the "
        f"file name must contain {wanted} and '{version}' and end in .tft. "
        f"The folder holds: {tft_names(folder)}"
    )


#: A test display firmware from Phil for one user: ``<config>/freedi_display/`` beside
#: ``freedi.cfg`` - uploaded through Mainsail's config files, no SSH (decision
#: ``display-flash-erzwingen``, Q-FF2 a, Phil 2026-12-10). Same naming rule as the shipped file
#: (model and expected display version in the name), so a test file is ignored by itself once a
#: FreeDi comes with a newer display firmware.
#: The sha256 marker flashes it on the next start; deleting it flashes the shipped file back.
OVERRIDE_DIR_NAME = "freedi_display"
CLASSIC = "freediclassic"


def override_dir(cfg_path=FREEDI_CFG):
    """``freedi_display/`` beside ``freedi.cfg``: where a user puts a test display firmware."""
    return os.path.join(os.path.dirname(cfg_path), OVERRIDE_DIR_NAME)


def pick_display_firmware(
    model, version, cfg_path=FREEDI_CFG, folder=TFT_DIR, log=None, skin=CLASSIC
):
    """The ``.tft`` the gate flashes: a test file in ``freedi_display/`` first, else the shipped
    one of ``skin`` (:func:`resolve_skin`).

    The test file must be a normal build of ``version`` with that version's handshake secret -
    the gate checks version and answer after the flash like for the shipped one; a wrong one
    ends in the notice "does not match after flashing" (remedy: delete the file, restart).
    """
    found = display_layout(model, cfg_path)
    if found is None:
        return None
    # A test file may still be named after the model, as before layouts existed - but only for
    # the layout that model ships with: a turned X-Smart3 must not take ``x-smart3_*.tft``.
    own = found[1] == DEFAULT_LAYOUT.get(model.lower(), "landscape")
    test_dir = override_dir(cfg_path)
    test = pick_tft(*found, version, test_dir, extra_names=(model,) if own else ())
    if test is not None:
        if log is not None:
            log(f"display firmware: test file {test} instead of the shipped one")
        return test
    if log is not None and os.path.isdir(test_dir):
        # A test file that does not fit the naming rule must not vanish without a word: the
        # tester believes it is flashed while the shipped file is (or nothing is).
        names = tft_names(test_dir)
        if names not in ("no .tft file", "the folder is missing"):
            wanted = " or ".join(
                f"'{n}'"
                for n in FIRMWARE_NAMES.get("_".join(found), ()) + ((model,) if own else ())
            )
            log(
                f"display firmware: ignoring {names} in {test_dir} - a test file for layout "
                f"{'_'.join(found)} must contain {wanted} and '{version}' in its name"
            )
    if skin != CLASSIC:
        return pick_skin_tft(*found, version, skin, folder)
    return pick_tft(*found, version, folder)


# The skins (P-193): each is a display firmware of its own, made from the FreeDiClassic one, in a
# folder of its own so that pick_tft can never take one for FreeDiClassic.
SKIN_DIR_NAME = "skins"
SKIN_TRIES = 3
SKIN_TRIES_NAME = "display_skin_tries.json"


def pick_skin_tft(panel, layout, version, skin, folder=TFT_DIR):
    """The shipped display firmware of ``skin`` (``..._<skin>.tft``), else None."""
    folder = os.path.join(folder, SKIN_DIR_NAME)
    try:
        names = sorted(os.listdir(folder))
    except OSError:
        return None
    for name in names:
        low = name.lower()
        if low.endswith(f"_{skin}.tft") and f"{panel}_{layout}_{version}".lower() in low:
            return os.path.join(folder, name)
    return None


def _has_page_data(skin, lid):
    """Whether the core has the pages of ``skin``: without them it would try to draw them itself."""
    import importlib.util

    from seitenbau import live

    return importlib.util.find_spec("seitenbau." + live.page_data_module(skin, lid)) is not None


def skins_there(model, version, folder=TFT_DIR, cfg_path=FREEDI_CFG):
    """The skins besides FreeDiClassic this printer can switch to, for the page ``design``. None
    while a test file in ``freedi_display/`` decides: a choice would restart and change nothing."""
    from seitenbau.style import SKINS

    found = display_layout(model, cfg_path)
    test = pick_display_firmware(model, version, cfg_path, folder)
    if found is None or (test is not None and os.path.dirname(test) == override_dir(cfg_path)):
        return []
    return [
        s for s in SKINS
        if s != CLASSIC and pick_skin_tft(*found, version, s, folder) and _has_page_data(s, "_".join(found))
    ]


def _skin_tries(state_dir, sha):
    """How many flashes of the file ``sha`` have begun."""
    import json

    try:
        known = json.loads((pathlib.Path(state_dir) / SKIN_TRIES_NAME).read_text(encoding="utf-8"))
        return int(known["tries"]) if known["sha256"] == sha else 0
    except (OSError, ValueError, KeyError, TypeError):
        return 0


def _keep_skin_tries(stamp, sha, tries):
    """Write the count; False if that does not work - the marker lies in the same folder, so it
    could not be kept either, and every start would flash the skin again."""
    import json

    path = stamp.state_dir / SKIN_TRIES_NAME
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_text(json.dumps({"sha256": sha, "tries": tries}) + "\n", encoding="utf-8")
        stamp.own(tmp)
        os.replace(tmp, path)
    except OSError as e:
        log(f"{path}: cannot write ({e!r})")
        return False
    return True


def resolve_skin(model, version, cfg_path=FREEDI_CFG, folder=TFT_DIR, log=log):
    """The skin for this start. Decided once: the pages the core draws (``--skin``) and the file the
    gate flashes must be of the same skin, or every image on the display is a wrong one.

    - A test file in ``freedi_display/`` decides itself, by its name: ``..._obsidian.tft`` is Obsidian.
    - ``skin`` in ``freedi.cfg``, if the package has its file and pages for this display. If not,
      FreeDiClassic; the key stays, so the skin comes back with a version that has it.
    - A file that is not listed in ``DISPLAY_FIRMWARE.json`` or differs from it is not flashed:
      FreeDiClassic instead. If that one is damaged too, the skin on the display stays.
    - Where neither marker nor count can be written, nothing is flashed: the skin on the display stays.
    - A file larger than the display: ``make_startup`` puts the key back and starts FreeDi again.
    - After ``SKIN_TRIES`` flashes that never ended with the right answer: FreeDiClassic, and the
      key goes back too. An interrupted flash (power, restart) is simply tried again before that.
    """
    found = display_layout(model, cfg_path)
    if found is None:
        return CLASSIC
    from seitenbau import display_stamp
    from seitenbau.style import SKINS

    # A flash that ended well clears the count, else the third change to the same skin was refused.
    marker = display_stamp.for_printer(pathlib.Path(folder), log)
    done = marker.recorded()
    if done and _skin_tries(marker.state_dir, done):
        _keep_skin_tries(marker, done, 0)
    lid = "_".join(found)
    wanted = (cfg_value("skin", cfg_path) or CLASSIC).lower()
    test = pick_display_firmware(model, version, cfg_path, folder)
    if test is not None and os.path.dirname(test) == override_dir(cfg_path):
        for skin in SKINS:
            if skin != CLASSIC and test.lower().endswith(f"_{skin}.tft") and _has_page_data(skin, lid):
                return skin
        return CLASSIC
    classic = pick_tft(*found, version, folder)

    def instead():
        """FreeDiClassic - unless its file is damaged and the display carries a skin we know."""
        if classic is None or not display_stamp.damaged(pathlib.Path(classic)):
            return CLASSIC
        log(f"display firmware: {classic} is damaged (sha256)")
        return on_display or CLASSIC

    on_display = _skin_on_display(done, found, version, folder)
    if wanted == CLASSIC:
        if on_display and not _keep_skin_tries(marker, done, 0):
            log(f"display design {wanted!r}: not flashing, {on_display!r} stays")
            return on_display
        shown = classic is not None and done == display_stamp.file_sha256(pathlib.Path(classic))
        return CLASSIC if shown else instead()
    tft = pick_skin_tft(*found, version, wanted, folder) if wanted in SKINS else None
    if tft is None or not _has_page_data(wanted, lid):
        log(f"display design {wanted!r}: no display firmware {version} for {lid} - using {CLASSIC}")
        return CLASSIC
    sha = display_stamp.listed_sha256(pathlib.Path(tft))
    if sha is None or (done != sha and display_stamp.damaged(pathlib.Path(tft))):
        log(f"display design {wanted!r}: {tft} does not match {display_stamp.INFO_NAME} (sha256) - not using it")
        return instead()
    tries = _skin_tries(marker.state_dir, sha)
    if done != sha and not _keep_skin_tries(marker, sha, tries):
        log(f"display design {wanted!r}: not flashing, {on_display or CLASSIC!r} stays")
        return on_display or CLASSIC
    if done != sha and tries >= SKIN_TRIES:
        log(f"display design {wanted!r}: {SKIN_TRIES} flashes did not succeed - back to {CLASSIC}")
        set_cfg_value("skin", CLASSIC, cfg_path, log)
        (marker.state_dir / SKIN_TRIES_NAME).unlink()     # chosen again, it gets its tries again
        return CLASSIC
    return wanted


def _skin_on_display(done, found, version, folder):
    """The skin whose file the marker names (``done``), None for FreeDiClassic or an unknown one."""
    from seitenbau import display_stamp
    from seitenbau.style import SKINS

    for skin in SKINS:
        tft = None if skin == CLASSIC else pick_skin_tft(*found, version, skin, folder)
        if tft and done and done == display_stamp.listed_sha256(pathlib.Path(tft)) and _has_page_data(skin, "_".join(found)):
            return skin
    return None


def flash_display_requested(cfg_path=FREEDI_CFG):
    """``flash_display: True`` in ``freedi.cfg``: flash the display firmware once (v2's
    ``-force_flash``; decision ``display-flash-erzwingen``, Q-FF1 a)."""
    value = cfg_value("flash_display", cfg_path)
    return (value or "").lower() in ("true", "1", "yes", "on")


def clear_flash_display(cfg_path=FREEDI_CFG, log=log):
    """Set ``flash_display: False`` again - called when the requested flash begins.

    Cleared on the attempt, not on success: a flash that fails would otherwise start again on
    every start (minutes each, display dark). A failure shows the gate's notice; the user sets
    the key again to retry. Written like the menus write ``freedi.cfg`` (atomic, owner kept -
    FreeDi.service runs as root).
    """
    set_cfg_value("flash_display", "False", cfg_path, log, " (the requested display flash started)")


def set_cfg_value(key, value, cfg_path=FREEDI_CFG, log=log, why=""):
    """Write one key of ``freedi.cfg`` like the menus do."""
    from host import printer_config

    path = pathlib.Path(cfg_path)
    try:
        text = path.read_text(encoding="utf-8")
        new = printer_config.set_freedi_option(text, key, value)
        if new is None:
            log(f"{cfg_path}: no [freedi] section - {key} not written")
            return
        if new != text:
            printer_config._write_text(path, new)
            log(f"freedi.cfg: {key}={value}{why}")
    except OSError as e:
        log(f"{cfg_path}: cannot write {key} ({e!r})")


# Display model detection, as v2.10 does it (``FreeDiLCD/lcd.py``: ``detect_and_set_baudrate``,
# ``get_display_model``, ``get_printer_model``). Why v3 needs it too: a fresh image has
# ``printer_model: unknown`` until the wizard runs, but the wizard only runs on v3's display
# firmware. Without a model ``pick_tft`` finds nothing, and a display still on v2.09 or Qidi's
# firmware would never be flashed - the user would have no menu at all, and only SSH could set
# the model. The display itself says which panel it is, and the panel decides the firmware file.
#: Rates v2 tries, in its order: 9600 first (the display's power-up rate), then 921600.
DISPLAY_RATES = (9600, 921600, 576000, 460800, 230400, 115200, 57600, 38400, 19200)
#: RP2040 toolhead in Klipper mode and in boot mode - X-Smart3 has one, Q1 Pro does not.
#: ``1d50:614e`` alone is no RP2040: it is Klipper's USB id for *every* Klipper device, so only
#: devices that :func:`rp2040_usb_ids` let through reach this list.
RP2040_USB_IDS = ("1d50:614e", "1d50:6177", "2e8a:0003")  # Klipper, Katapult, boot ROM
#: The RP2040's boot ROM (``RP2 Boot``); its product string does not say "rp2040".
RP2040_BOOT_ROM = "2e8a:0003"
END = b"\xff\xff\xff"
#: Field 3 ends at a comma, whitespace or the frame end (0xFF, if the answer is decoded as latin-1).
COMOK = re.compile(r"comok\s+\d+,[^,]+,([^,\s\xff]+)")


def display_type_from_comok(response):
    """The panel type from a ``connect`` answer, else None.

    ``comok 1,1281-0,TJC8048X250_011R,165,10201,47B2340144BFF330,33554432-0`` - the third field
    (touch, reserved, model, firmware, MCU code, serial number, flash size).
    """
    match = COMOK.search(response)
    return match.group(1) if match else None


def model_from_display_type(display_type, usb_ids):
    """``printer_model`` for a panel type, as v2.10 decides it, else None.

    - ``TJC8048X250_011R`` (5 inch): X-Plus3 or X-Max3 - one firmware file serves both, so
      ``x-plus3`` (v2's default) picks the right one.
    - ``TJC8048X250_011C``: Plus4.
    - ``TJC4827X243_011R`` (4.3 inch): X-Smart3 if an RP2040 toolhead is on USB, else Q1 Pro
      (also an X-Smart3 with the toolhead unplugged - v2 accepts that).
    """
    if display_type == "TJC8048X250_011R":
        return "x-plus3"
    if display_type == "TJC8048X250_011C":
        return "plus4"
    if display_type == "TJC4827X243_011R":
        return "x-smart3" if any(i in usb_ids for i in RP2040_USB_IDS) else "q1_pro"
    return None


def usb_ids(root="/sys/bus/usb/devices"):
    """``vendor:product`` of every USB device, read from sysfs (no ``lsusb`` needed)."""
    found = set()
    try:
        entries = os.listdir(root)
    except OSError:
        return found
    for entry in entries:
        try:
            with open(os.path.join(root, entry, "idVendor"), encoding="ascii") as f:
                vendor = f.read().strip()
            with open(os.path.join(root, entry, "idProduct"), encoding="ascii") as f:
                product = f.read().strip()
        except OSError:
            continue
        found.add(vendor + ":" + product)
    return found


def rp2040_usb_ids(root="/sys/bus/usb/devices"):
    """``vendor:product`` of the USB devices that are an RP2040: Klipper or Katapult on one
    (sysfs ``product`` "rp2040") or one in its boot ROM (``2e8a:0003``).

    Why not every ``1d50:614e`` as v2.10 did: that id is Klipper's for every Klipper USB device.
    A Q1 Pro with a Cartographer probe (``1d50:614e``, product ``stm32f042x6``) counted as X-Smart3
    and got the landscape display firmware - the display stood 90 degrees off (alpha1, Ben, F35;
    decision ``modell-lage-vor-flash``). Beacon, a second MCU or an expansion board the same.
    """
    found = set()
    try:
        entries = os.listdir(root)
    except OSError:
        return found
    for entry in entries:
        values = []
        for name in ("idVendor", "idProduct", "product"):
            try:
                with open(os.path.join(root, entry, name), encoding="utf-8", errors="replace") as f:
                    values.append(f.read().strip())
            except OSError:
                values.append(None)
        vendor, product_id, product = values
        if vendor is None or product_id is None:
            continue
        ids = vendor + ":" + product_id
        if ids == RP2040_BOOT_ROM or "rp2040" in (product or "").lower():
            found.add(ids)
    return found


def query_display_type(open_port, rates=DISPLAY_RATES, target_baud=None, log=None):
    """Ask the display at each rate for ``connect`` until it answers ``comok``; the panel type.

    ``open_port(rate)`` returns an open pyserial-like port (``write``, ``read``, ``close``,
    ``timeout``). Each rate is asked twice: right after a try at another rate the display often
    misses the first command (the bridge's ``ensure_baud`` found the same). If the display
    answered at another rate than ``target_baud``, it is switched there (``baud=``), as v2 does -
    the bridge then finds it at the configured rate. Runs before the bridge, which owns the port
    afterwards; a port that cannot be opened counts as no answer.
    """
    for rate in rates:
        try:
            port = open_port(rate)
        except Exception as e:  # noqa: BLE001 - busy or missing port: no answer at this rate
            if log:
                log(f"display detection: port at {rate}: {e}")
            continue
        try:
            port.timeout = (
                1000.0 / rate + 0.03
            )  # v2's timing: a short answer at this rate
            for _ in range(2):
                port.write(END + b"connect" + END)
                answer = port.read(129).decode("ascii", "ignore")
                display_type = display_type_from_comok(answer)
                if display_type:
                    if target_baud and rate != target_baud:
                        port.write(f"baud={target_baud}".encode("ascii") + END)
                        time.sleep(0.3)
                    return display_type
        finally:
            port.close()
    return None


#: Rounds over all rates while the display stays silent, and the pause between them. A fresh
#: image may start FreeDi while the display is still powering up; one round (about 2 s) can miss
#: it, and then nothing is flashed in this start. Bounded: three rounds and two pauses cost at
#: most about 10 s, and only on a printer whose model is still unknown and whose display is
#: silent - there is nothing to show meanwhile anyway.
DETECT_ROUNDS = 3
DETECT_PAUSE_S = 2.0


def display_port(cfg_path=FREEDI_CFG):
    """``(open_port, baud)`` of the display as ``freedi.cfg`` says; ``open_port(rate)`` opens it."""
    import serial  # pyserial from klippy-env; never on an old system (start_v3 only)

    name = cfg_value("serial_port", cfg_path) or "/dev/ttyS1"
    baud = cfg_value("baudrate", cfg_path)

    def open_port(rate):
        return serial.Serial(name, rate, timeout=0.2, write_timeout=2, exclusive=True)

    return open_port, int(baud) if baud and baud.isdigit() else 921600


def detect_model(
    cfg_path=FREEDI_CFG,
    open_port=None,
    usb=rp2040_usb_ids,
    log=log,
    rounds=DETECT_ROUNDS,
    pause=DETECT_PAUSE_S,
    sleep=time.sleep,
):
    """``printer_model`` from ``freedi.cfg``, or - while it is unknown - from the display.

    The detected model is only used to choose the display firmware and is not written to
    ``freedi.cfg``: the wizard sets the model the user confirms, as in v2.

    A silent display is asked again, ``rounds`` times in all with ``pause`` between them. A
    display that answers with a panel FreeDi does not know is not asked again (the answer will
    not change) and gets no model: guessing one could put a layout on the wrong panel - the
    display would stand 90 degrees off or show half a page. In both cases the log says why the
    display is not flashed.
    """
    model = cfg_value("printer_model", cfg_path)
    if model and model.lower() != "unknown":
        return model
    baud = cfg_value("baudrate", cfg_path)
    target = int(baud) if baud and baud.isdigit() else 921600
    if open_port is None:
        open_port, target = display_port(cfg_path)

    display_type = None
    for attempt in range(1, max(1, rounds) + 1):
        display_type = query_display_type(open_port, target_baud=target, log=log)
        if display_type or attempt >= rounds:
            break
        log(
            f"display detection: no answer at any rate (round {attempt} of {rounds}) - "
            f"asking again in {pause:g} s"
        )
        sleep(pause)
    found = model_from_display_type(display_type, usb())
    answer = display_type or "did not answer"
    log(f"printer_model {model!r}: display {answer} -> {found or 'no model'}")
    if found is None:
        if display_type is None:
            why = (
                f"the display did not answer in {rounds} rounds at any rate (cable, or the "
                "display is still starting)"
            )
        else:
            why = f"the display type {display_type} is not one FreeDi knows"
        log(
            f"display detection: {why}. Without a model the display firmware cannot be chosen "
            "and the display is not flashed in this start. Set printer_model in freedi.cfg "
            "or restart FreeDi"
        )
    return found or model


#: The layout the user confirmed before the first flash (:func:`ask_mounting`), in FreeDi's state
#: folder. The wizard then leaves out its own question. ``display_layout`` alone does not say that:
#: the wizard page and the settings write it too.
CONFIRMED_NAME = "display_layout_confirmed"


def ask_mounting(model, cfg_path=FREEDI_CFG, folder=TFT_DIR, open_port=None, log=log):
    """Before the first flash of a 4.3-inch display: let the user confirm its position there
    (``host/mounting_question.py``; decision ``modell-lage-vor-flash``, issue 391).

    Only while ``printer_model`` is unknown, ``display_layout`` is empty and the display is about to
    be flashed - so never on a printer that is set up. The answer goes to ``display_layout`` also
    when it is the guessed model's own position: the wizard may set the other model afterwards, and
    an empty key would then turn the display. No answer changes nothing.
    """
    if (cfg_value("printer_model", cfg_path) or "unknown").lower() != "unknown":
        return
    if cfg_value("display_layout", cfg_path) or PANELS.get((model or "").lower()) != "tjc43":
        return
    from host import mounting_question, paths, printer_config
    from seitenbau import display_stamp
    from seitenbau.handshake_live import EXPECTED_VERSION

    if not all(pick_tft("tjc43", way, EXPECTED_VERSION, folder) for way in PANEL_LAYOUTS["tjc43"]):
        return
    tft = pick_display_firmware(model, EXPECTED_VERSION, cfg_path, folder)
    stamp = display_stamp.for_printer(pathlib.Path(tft), log, force=flash_display_requested(cfg_path))
    if stamp.current():
        return
    baud = 921600
    if open_port is None:
        open_port, baud = display_port(cfg_path)
    answer = mounting_question.ask(open_port, baud, display_layout(model, cfg_path)[1], log)
    if answer is None:
        return
    set_cfg_value("display_layout", answer, cfg_path, log, " (confirmed on the display)")
    if cfg_value("display_layout", cfg_path) != answer:
        return
    try:
        printer_config._mkdir_owned(stamp.state_dir, paths.resolve())
        marker = stamp.state_dir / CONFIRMED_NAME
        marker.write_text(answer + "\n", encoding="utf-8")
        stamp.own(marker)
    except OSError as e:
        log(f"display position: cannot remember the answer ({e!r}), the wizard asks again")


def mounting_confirmed(cfg_path=FREEDI_CFG, state_dir=None):
    """Whether the wizard may leave out ``wz_lage``: confirmed before the flash, still the same, and
    the first setup is not finished. After that the marker goes, so a later wizard asks again."""
    from host import paths
    from seitenbau import cfgwerte

    marker = pathlib.Path(state_dir or paths.resolve().state) / CONFIRMED_NAME
    try:
        layout = marker.read_text(encoding="utf-8").strip()
        if not cfgwerte.wizard_pending({k: cfg_value(k, cfg_path) or "" for k in ("wizard", "printer_model")}):
            marker.unlink()
            return False
    except OSError:
        return False
    return layout == (cfg_value("display_layout", cfg_path) or "").lower()


class BridgeProcess:
    """``bruecke.py`` as a child process that owns the display port, lent out for the flash.

    The runtime (``seitenbau/live.py``) talks to the display through the bridge over TCP on
    127.0.0.1. For the display flash the port must be free: SIGUSR1 asks the bridge to release
    it, SIGUSR2 to take it back. The signal arrives asynchronously, so both calls wait until the
    bridge confirms in its state file (``open``/``released``/``failed ...``), at most
    ``BRIDGE_WAIT_S``, and say in the log what went wrong. ``release`` returning False means:
    do not flash (``seitenbau/startup.py``).

    ``retrying ...`` is not final: the bridge could not open the port yet (the exclusive lock
    of a flasher that has not closed) and keeps trying by itself. ``reclaim`` waits on; at the
    timeout it returns False and logs the reason - the bridge still takes the port back later.
    """

    def __init__(
        self, log, popen=subprocess.Popen, clock=time.monotonic, sleep=time.sleep
    ):
        self.log, self.popen, self.clock, self.sleep = log, popen, clock, sleep
        fd, self.state_file = tempfile.mkstemp(prefix="freedi-bridge-", suffix=".state")
        os.close(fd)
        self.proc = None

    def state(self):
        try:
            with open(self.state_file, encoding="utf-8") as f:
                return f.read().strip()
        except OSError:
            return ""

    def wait_for(self, want):
        end = self.clock() + BRIDGE_WAIT_S
        while True:
            state = self.state()
            if state == want:
                return True
            if state.startswith("failed"):
                self.log(f"bridge: {state}")
                return False
            if self.proc is not None and self.proc.poll() is not None:
                self.log(
                    f"bridge ended (exit {self.proc.returncode}) while waiting for '{want}'"
                )
                return False
            if self.clock() >= end:
                why = f" (still {state})" if state.startswith("retrying") else ""
                self.log(
                    f"bridge did not confirm '{want}' within {BRIDGE_WAIT_S} s{why}"
                )
                return False
            self.sleep(0.05)

    def start(self):
        """Start the bridge, only for this host; True once it holds the port."""
        os.remove(self.state_file)
        self.proc = self.popen(
            [
                sys.executable,
                BRIDGE,
                "--von",
                "127.0.0.1",
                "--state-file",
                self.state_file,
            ],
            cwd=HERE,
        )
        return self.wait_for("open")

    def _ask(self, sig, want):
        if self.proc is None or self.proc.poll() is not None:
            self.log("bridge is not running")
            return False
        with open(self.state_file, "w", encoding="utf-8"):
            pass  # forget the last state, so only the bridge's answer to this signal counts
        self.proc.send_signal(sig)
        return self.wait_for(want)

    def release(self):
        return self._ask(signal.SIGUSR1, "released")

    def reclaim(self):
        return self._ask(signal.SIGUSR2, "open")

    def stop(self):
        if self.proc is not None and self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.proc.kill()
        try:
            os.remove(self.state_file)
        except OSError:
            pass


def make_startup(bridge, cfg_path=FREEDI_CFG, model=None, skin=CLASSIC):
    """``live.main``'s hook: the handshake gate with the real display flash, or None.

    ``model`` is what ``detect_model`` found before the bridge took the port (the display's own
    answer while ``printer_model`` is unknown); without it ``printer_model`` from ``freedi.cfg``.

    When no display firmware fits the model (an unknown panel or model, a file missing or named
    wrongly), the gate still gets a Startup, without a file: it logs what it looked for and
    what the folder holds, and searches again before every flash - "Try again" then works once
    the file is there or ``printer_model`` is set, without a restart (``startup.py``, "No file
    yet"). It returned None before; the guard then used the live test's ``refuse_flash``, whose
    "Try again" could never flash (beta image ``111edcf``).
    """

    def build(link, log):
        from seitenbau import display_stamp
        from seitenbau.handshake_live import EXPECTED_VERSION, FREEDI_VERSION
        from seitenbau.startup import FoundFirmware, Startup

        current = {"stamp": None, "shipped": True}

        def find():
            """The file for the model as it is now, with origin and sha256 marker, else None."""
            # "unknown" (a fresh image, nothing detected) is no answer: the model the wizard
            # writes later must win, or "Try again" never sees it (beta review R1). A model
            # the display itself reported stays: the file says "unknown" for it as well.
            model_now = model if model and model.lower() != "unknown" else None
            model_now = model_now or cfg_value("printer_model", cfg_path)
            tft = pick_display_firmware(
                model_now, EXPECTED_VERSION, cfg_path, TFT_DIR, log=log, skin=skin
            )
            if tft is None:
                log(explain_missing_firmware(model_now, EXPECTED_VERSION, cfg_path, TFT_DIR))
                return None
            stamp = display_stamp.for_printer(
                pathlib.Path(tft), log, force=flash_display_requested(cfg_path)
            )
            current["stamp"] = stamp
            test_file = os.path.dirname(tft) == override_dir(cfg_path)
            current["shipped"] = not test_file
            return FoundFirmware(pathlib.Path(tft), "test" if test_file else "shipped", stamp)

        found = find()

        def flash_started():
            """Right before a flash; False stops it."""
            stamp = current["stamp"]
            if stamp is not None and display_stamp.damaged(stamp.tft):
                log(f"display firmware: {stamp.tft} is damaged (sha256 differs from "
                    f"{display_stamp.INFO_NAME}) - not flashing. Install FreeDi again.")
                if skin != CLASSIC and stamp.recorded() == stamp.sha256:
                    # The marker is wrong: this skin is not on the display. The next start sees the
                    # damaged file and takes FreeDiClassic.
                    stamp.marker.unlink()
                return False
            shipped_skin = stamp is not None and skin != CLASSIC and current["shipped"]
            if shipped_skin and not _keep_skin_tries(
                stamp, stamp.sha256, _skin_tries(stamp.state_dir, stamp.sha256) + 1
            ):
                log(f"display design {skin!r}: not flashing")
                return False
            if stamp is not None and stamp.recorded() not in (None, stamp.sha256):
                # Another file goes on now: from here the marker is wrong. Two skins have the same
                # version and handshake, so after an interrupted change back to the old skin only
                # the marker can tell the gate that the display does not carry it any more.
                try:
                    stamp.marker.unlink()
                except OSError as e:
                    log(f"{stamp.marker}: cannot remove ({e!r})")
                    if shipped_skin:
                        return False
            if stamp is not None and stamp.force:
                # A forced flash is used up by the attempt (see clear_flash_display).
                stamp.force = False
                clear_flash_display(cfg_path, log)
            return True

        def flash_refused():
            """The file is larger than the display; nothing was written and the marker still holds."""
            stamp = current["stamp"]
            if stamp is not None and stamp.force:
                stamp.force = False
                clear_flash_display(cfg_path, log)
            wanted = (cfg_value("skin", cfg_path) or CLASSIC).lower()
            if CLASSIC in (skin, wanted) or not current["shipped"]:
                return
            set_cfg_value("skin", CLASSIC, cfg_path, log, f" ({skin} does not fit into the display)")
            if (cfg_value("skin", cfg_path) or CLASSIC).lower() == CLASSIC:
                # The core of this start draws the pages of the design, so FreeDiClassic needs a new
                # one. Only with the key written: else every start would end here again.
                from host import wizard

                wizard.restart_process(0)

        import serial  # pyserial from klippy-env

        port = cfg_value("serial_port", cfg_path) or "/dev/ttyS1"
        baud = cfg_value("baudrate", cfg_path)
        return Startup.build(
            link,
            expected_version=EXPECTED_VERSION,
            shown_version=FREEDI_VERSION,
            tft=found.tft if found else None,
            tft_origin=found.origin if found else "shipped",
            find_tft=find,
            baud=int(baud) if baud and baud.isdigit() else 921600,
            # exclusive: the bridge locks the port the same way, so neither can open it while
            # the other holds it (device test 2: without the lock Linux opens a tty twice)
            open_port=lambda rate: serial.Serial(
                port, rate, timeout=1, write_timeout=10, exclusive=True
            ),
            log=log,
            moonraker_port=moonraker_port(cfg_path),
            release_port=bridge.release,
            reclaim_port=bridge.reclaim,
            # a new .tft of the same version is flashed too (sha256 marker, plan 2 2026-12-05);
            # flash_display: True flashes even a matching one (decision display-flash-erzwingen)
            stamp=found.stamp if found else None,
            flash_started=flash_started,
            flash_refused=flash_refused,
        )

    return build


def live_argv(argv, layout="tjc50_landscape", skin=CLASSIC, skins=(), confirmed=False):
    """Command line for ``seitenbau/live.py::main`` in the release.

    ``127.0.0.1``: the bridge and Moonraker run on this printer. ``--on-printer``: without it
    ``live`` only logs SHUTDOWN, REBOOT and the WLAN commands instead of running them (that is
    for the live test from the PC) - the release display could then neither shut down, restart
    nor join a WLAN. ``--layout`` and ``--skin``: which page data to load (``layout_id``,
    ``resolve_skin``). ``--skins``: what the page ``design`` offers. ``--mounting-confirmed``:
    :func:`mounting_confirmed`. Extra arguments of the service line are passed on after these.
    """
    chosen = [] if skin == CLASSIC else ["--skin", skin]
    offered = ["--skins", " ".join(skins)] if skins else []
    if confirmed:
        offered.append("--mounting-confirmed")
    return [argv[0], "127.0.0.1", "--on-printer", "--layout", layout] + chosen + offered + list(argv[1:])


def start_v3():
    """Run the v3 runtime in this process.

    Order (release step R7): update steps; the bridge as a child process, which owns the display
    port; the runtime, whose handshake gate may borrow the port for the display flash
    (``make_startup``). The display flash therefore happens only at the start (or on the user's
    yes to the notice), never while the menus run.
    """
    sys.path.insert(0, HERE)
    os.chdir(HERE)
    run_update_steps()
    follow_macro_updater()
    from seitenbau import live

    # Before the bridge: it owns the display port from then on (exclusive).
    try:
        model = detect_model()
    except Exception as e:  # noqa: BLE001 - detection must never stop the start
        log(f"display detection failed: {e}")
        model = None
    try:
        ask_mounting(model)
    except Exception as e:  # noqa: BLE001 - nor may the question
        log(f"display position: {e!r} - not asked")
    bridge = BridgeProcess(log)
    try:
        if not bridge.start():
            log("bridge did not start - see above")
            return 1
        known = model or cfg_value("printer_model")
        skin, skins = CLASSIC, []
        try:
            from seitenbau.handshake_live import EXPECTED_VERSION

            skin, skins = resolve_skin(known, EXPECTED_VERSION), skins_there(known, EXPECTED_VERSION)
        except Exception as e:  # noqa: BLE001 - a design must never stop the start
            log(f"display design: {e!r} - using {CLASSIC}")
        try:
            confirmed = mounting_confirmed()
        except Exception as e:  # noqa: BLE001 - then the wizard asks
            log(f"display position: {e!r}")
            confirmed = False
        sys.argv = live_argv(sys.argv, layout_id(known), skin, skins, confirmed)
        return live.main(make_startup(bridge, model=model, skin=skin))
    finally:
        bridge.stop()


def no_bytecode(environ=None):
    """No ``__pycache__`` from here on, in this process and in every child.

    FreeDi.service has no ``User=`` (v2.10's unit), so FreeDi runs as root, and Python wrote
    ``__pycache__`` folders owned by root into the printer user's ``FreeDi/`` for the open
    ``.py`` modules (test image 53fbb9c, ``seitenbau/`` and ``mmu/``). Set here rather than in
    the unit: an update through Moonraker never rewrites the installed unit, and the bridge, v3
    and v2.10 (``execv``) all inherit the environment.
    """
    sys.dont_write_bytecode = True
    (os.environ if environ is None else environ)["PYTHONDONTWRITEBYTECODE"] = "1"


def terminal_setup():
    """``freedi-setup``: the first-time setup in a terminal (``host/terminal_setup.py``). Beside
    the running service - no update steps, no bridge, no legacy fallback."""
    if not is_new_system():
        print(MESSAGE)
        return 1
    sys.path.insert(0, HERE)
    os.chdir(HERE)
    from host import terminal_setup as setup

    return setup.main()


def main():
    no_bytecode()
    if "--notify-old-system" in sys.argv[1:]:
        return 0 if notify_old_system() else 1
    if "--setup" in sys.argv[1:]:
        return terminal_setup()
    if not is_new_system():
        start_legacy()
        return 1  # only reached if execv failed
    return start_v3()


if __name__ == "__main__":
    sys.exit(main())
