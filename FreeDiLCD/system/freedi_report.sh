#!/usr/bin/env bash
# freedi_report.sh - collect what a FreeDi developer needs to look at a problem, into one file.
#
#   freedi-report            (on the image; the same as  ~/FreeDi/FreeDiLCD/system/freedi_report.sh)
#   freedi-report --out DIR  write the archive into DIR (default: the home folder)
#
# The result is one file, ~/freedi-report-<host>-<date>.tar.gz. Send that file to the person who
# asked for it. It is made to be safe to send:
#   * WLAN passwords are never read (NetworkManager's connection files are only used to find the
#     passwords so that they can be removed from every other text);
#   * the Moonraker API key and anything else that looks like a password, key or token is replaced
#     by <removed>; every secret value that was found is also replaced wherever it appears;
#   * no G-code files, no photos. Klipper's log can contain the whole printer.cfg.
# Nothing is changed on the printer; the script only reads. It needs no network.
#
# Why it never fails half way: a report is wanted exactly when something is broken, so each step
# is allowed to fail on its own (missing tool, stopped service, no Klipper) and says so in the
# report instead of ending the script.
#
# For tests the places it reads can be redirected (all optional):
#   REPORT_HOME  the user's home folder           REPORT_NM_DIR  NetworkManager connection files
#   REPORT_ETC   /etc                             REPORT_NO_ROOT=1  do not try sudo

set -u

OUT_DIR=""
while [ $# -gt 0 ]; do
    case "$1" in
        --out) OUT_DIR="${2:-}"; shift 2 ;;
        -h|--help) sed -n '2,16p' "$0"; exit 0 ;;
        *) echo "Unknown option: $1 (try --help)" >&2; exit 2 ;;
    esac
done

HOME_DIR="${REPORT_HOME:-${SUDO_USER:+$(getent passwd "$SUDO_USER" | cut -d: -f6)}}"
HOME_DIR="${HOME_DIR:-$HOME}"
[ -n "$OUT_DIR" ] || OUT_DIR="$HOME_DIR"
NM_DIR="${REPORT_NM_DIR:-/etc/NetworkManager/system-connections}"
ETC="${REPORT_ETC:-/etc}"
STAMP="$(date +%Y%m%d-%H%M%S)"
HOST="$(hostname 2>/dev/null || echo unknown)"
NAME="freedi-report-${HOST}-${STAMP}"
WORK="$(mktemp -d)"
trap 'rm -rf "$WORK"' EXIT
R="$WORK/$NAME"
mkdir -p "$R" "$OUT_DIR" || { echo "Cannot create ${OUT_DIR}" >&2; exit 1; }

# Files in the printer's data folder (the same place on the image and on an own Armbian).
DATA="$HOME_DIR/printer_data"
FREEDI="$HOME_DIR/FreeDi"

# Reading some things needs root (NetworkManager's files, the journal of other users).
SUDO=""
if [ "$(id -u)" != 0 ] && [ "${REPORT_NO_ROOT:-}" != 1 ] && command -v sudo >/dev/null 2>&1; then
    # -n: never ask for a password here; without it the report is just a little shorter.
    sudo -n true 2>/dev/null && SUDO="sudo -n"
fi

# run <file> <command...>: output of the command into the file, failures noted in it.
run() {
    local f="$R/$1"; shift
    {
        echo "\$ $*"
        timeout 30 "$@" 2>&1
        echo "[exit $?]"
    } >> "$f" 2>&1
}
# runsh <file> <shell text>: the same for a pipeline.
runsh() {
    local f="$R/$1"; shift
    {
        echo "\$ $*"
        timeout 30 bash -c "$*" 2>&1
        echo "[exit $?]"
    } >> "$f" 2>&1
}
# tail_of <file> <lines> <target>: the end of a log, if it exists.
tail_of() {
    if [ -r "$1" ]; then
        tail -n "$2" "$1" > "$R/$3" 2>&1
    else
        echo "(not found: $1)" > "$R/$3"
    fi
}

echo "FreeDi report, $(date '+%Y-%m-%d %H:%M:%S %z')"
echo "Collecting ... (about half a minute)"

# 1. System --------------------------------------------------------------------------------------
{
    echo "report: $NAME"
    echo "date: $(date -Is 2>/dev/null)"
    echo "user: $(id -un 2>/dev/null) (home $HOME_DIR)"
    echo "script: freedi_report.sh"
} > "$R/00_about.txt"
run 01_system.txt uname -a
runsh 01_system.txt "cat ${ETC}/os-release 2>/dev/null | grep -E '^(PRETTY_NAME|VERSION|ID)='"
runsh 01_system.txt "cat ${ETC}/armbian-release 2>/dev/null | grep -E '^(BOARD|BOARD_NAME|VERSION|BRANCH|IMAGE_TYPE|BUILD_REPOSITORY_COMMIT)='"
runsh 01_system.txt "tr -d '\\0' < /proc/device-tree/model 2>/dev/null; echo"
run 01_system.txt uptime
run 01_system.txt free -m
run 01_system.txt df -h /
runsh 01_system.txt "cat /sys/class/thermal/thermal_zone*/temp 2>/dev/null"
runsh 01_system.txt "cat ${HOME_DIR}/.local/state/freedi/* 2>/dev/null | head -c 2000"
runsh 01_system.txt "ls -la ${HOME_DIR}/.local/state/freedi 2>/dev/null"
run 02_boot_time.txt systemd-analyze
run 02_boot_time.txt systemd-analyze blame --no-pager
run 02_boot_time.txt systemd-analyze critical-chain --no-pager
runsh 03_failed_units.txt "systemctl --failed --no-pager 2>&1"
for u in FreeDi klipper moonraker crowsnest NetworkManager nginx; do
    runsh 03_failed_units.txt "systemctl status ${u} --no-pager -n 0 2>&1 | head -12"
done
runsh 04_armbian_env.txt "cat /boot/armbianEnv.txt 2>/dev/null"

# 2. Hardware: USB, serial devices, network -----------------------------------------------------
run 10_usb.txt lsusb
runsh 10_usb.txt "lsusb -t 2>&1"
runsh 10_usb.txt "ls -l /dev/serial/by-id /dev/serial/by-path 2>&1"
runsh 10_usb.txt "ls -l /dev/ttyS* /dev/ttyUSB* /dev/ttyACM* 2>&1 | head -30"
runsh 10_usb.txt "ls ${ETC}/udev/rules.d 2>&1 | grep -iE 'freedi|aic|tty' "
runsh 11_network.txt "ip -br addr 2>&1"
runsh 11_network.txt "nmcli -t -f DEVICE,TYPE,STATE,CONNECTION dev status 2>&1"
runsh 11_network.txt "nmcli -t -f NAME,TYPE,DEVICE connection show 2>&1"
runsh 11_network.txt "lsmod | grep -iE 'aic|8188|8189|rtl|wlan|cfg80211'"
runsh 11_network.txt "iw dev 2>&1 | head -30"

# 3. Versions -----------------------------------------------------------------------------------
{
    echo "FreeDi VERSION: $(cat "$FREEDI/FreeDiLCD/VERSION" 2>/dev/null || echo missing)"
    for d in FreeDi klipper moonraker katapult Happy-Hare mainsail crowsnest; do
        p="$HOME_DIR/$d"
        [ -d "$p/.git" ] || [ -d "$p" ] || { echo "$d: not installed"; continue; }
        echo "$d: $(git -c safe.directory='*' -C "$p" describe --tags --always --dirty 2>/dev/null) $(git -c safe.directory='*' -C "$p" rev-parse --short HEAD 2>/dev/null) ($(git -c safe.directory='*' -C "$p" rev-parse --abbrev-ref HEAD 2>/dev/null))"
    done
    echo "mainsail: $(cat "$HOME_DIR/mainsail/.version" 2>/dev/null)"
    echo "python3: $(python3 --version 2>&1)"
    echo "firmware folders:"
    ls -1 "$FREEDI"/screen_firmwares_v3 "$FREEDI"/mainboard_and_toolhead_firmwares_v3 2>&1 | head -30
    echo "display firmware record:"
    cat "$FREEDI/screen_firmwares_v3/DISPLAY_FIRMWARE.json" 2>/dev/null | head -20
    echo "firmware build record:"
    cat "$FREEDI"/mainboard_and_toolhead_firmwares_v3/*/BUILD_INFO.json 2>/dev/null | head -40
} > "$R/20_versions.txt" 2>&1

# 4. What Moonraker and Klipper say (local, read only; skipped without an answer) ----------------
MR="http://127.0.0.1:7125"
curl_get() { timeout 10 curl -s --max-time 8 "$MR$1" 2>&1; echo; }
{
    echo "--- /server/info";             curl_get /server/info
    echo "--- /printer/info";            curl_get /printer/info
    echo "--- MCU versions";             curl_get "/printer/objects/query?mcu&mcu%20Toolhead&mcu%20nozzle_mcu"
    echo "--- /machine/system_info";     curl_get /machine/system_info | head -c 6000
    echo "--- MMU";                      curl_get "/printer/objects/query?mmu" | head -c 4000
} > "$R/21_moonraker.txt" 2>&1

# 5. freedi.cfg and the update entry of Moonraker (cleaned further below) -----------------------
CFG="$DATA/config/freedi.cfg"
if [ -r "$CFG" ]; then cp "$CFG" "$R/30_freedi.cfg"; else echo "(not found: $CFG)" > "$R/30_freedi.cfg"; fi
runsh 31_moonraker_update_entries.txt "grep -nE '^\\[(update_manager|authorization|announcements)' -A6 ${DATA}/config/moonraker.conf 2>&1 | head -80"
runsh 32_printer_cfg_includes.txt "grep -nE '^\\[(include|mcu|freedi|auto_z_offset)' ${DATA}/config/printer.cfg 2>&1"
runsh 33_config_files.txt "ls -la ${DATA}/config 2>&1"

# 6. Logs: the end of each, so that the file stays small -----------------------------------------
{
    for u in FreeDi klipper moonraker crowsnest NetworkManager; do
        echo "===== journal: ${u} (last 400 lines)"
        $SUDO journalctl -u "$u" --no-pager -n 400 -o short-iso 2>&1
    done
} > "$R/40_journal_services.txt" 2>&1
runsh 41_journal_boot_warnings.txt "$SUDO journalctl -b -p warning --no-pager -n 300 -o short-iso 2>&1"
tail_of "$DATA/logs/klippy.log"    3000 42_klippy.log.txt
tail_of "$DATA/logs/moonraker.log" 1500 43_moonraker.log.txt
tail_of "$DATA/logs/crowsnest.log"  300 44_crowsnest.log.txt
runsh 45_dmesg.txt "$SUDO dmesg 2>&1 | tail -n 400"
tail_of "$HOME_DIR/.local/state/freedi/terminal_setup.log" 500 46_terminal_setup.log.txt

# 7. Remove secrets ----------------------------------------------------------------------------
# Step 1: find the values. They are only read to be removed; they never reach a file as text.
SECRETS="$WORK/secrets.txt"; : > "$SECRETS"
if [ -d "$NM_DIR" ]; then
    # shellcheck disable=SC2024
    $SUDO cat "$NM_DIR"/* 2>/dev/null | tr -d '\r' | sed -n -E 's/^(psk|password|wep-key[0-9]*|leap-password|pin|private-key-password)=(.+)$/\2/p' >> "$SECRETS"
fi
[ -r "$CFG" ] && tr -d '\r' < "$CFG" | sed -n -E 's/^[[:space:]]*(api_key|apikey|password|passwd|psk|secret|token)[[:space:]]*[:=][[:space:]]*(.+[^[:space:]])[[:space:]]*$/\2/p' >> "$SECRETS"
# Moonraker's own key file is not collected, but its value could appear in a log line.
$SUDO sed -n -E 's/.*"api_key"[[:space:]]*:[[:space:]]*"([^"]+)".*/\1/p' "$DATA/database/moonraker-sql.db" 2>/dev/null >> "$SECRETS" || true
# Values of fewer than 4 characters are not replaced everywhere: that would damage every text
# (a WLAN passphrase has 8 or more characters, an API key far more).
awk 'length($0) >= 4' "$SECRETS" > "$SECRETS.tmp" && mv "$SECRETS.tmp" "$SECRETS"

# Step 2: lines that look like "password: x", "psk=x", "api_key: x", "token: x" and JSON forms.
KEYS='api[_-]?key|x-api-key|password|passwd|passphrase|psk|wpa[_-]?psk|secret|token|authorization|private[_-]?key|ssid-password'
for f in "$R"/*; do
    [ -f "$f" ] || continue
    sed -i -E \
        -e "s/(^|[^A-Za-z0-9_])((${KEYS})[[:space:]]*[:=][[:space:]]*)[^[:space:]\"',;]+/\1\2<removed>/Ig" \
        -e "s/\"(${KEYS})\"[[:space:]]*:[[:space:]]*\"[^\"]*\"/\"\1\": \"<removed>\"/Ig" \
        -e "s/(Bearer|Basic)[[:space:]]+[A-Za-z0-9._~+\/=-]{8,}/\1 <removed>/g" \
        "$f"
done

# Step 3: the values found in step 1, wherever else they appear (fixed text, not a pattern).
if [ -s "$SECRETS" ]; then
    # sed, not Python: it works the same everywhere the script runs (also in the unit test on a
    # PC) and a value is escaped so that it counts as plain text, whatever characters it has.
    while IFS= read -r v; do
        esc="$(printf '%s' "$v" | sed -e 's/[][\\.*^$/|&]/\\&/g')"
        sed -i "s|${esc}|<removed>|g" "$R"/*
    done < "$SECRETS"
fi
echo "Secrets: $(wc -l < "$SECRETS" | tr -d ' ') value(s) found and removed from every file." > "$R/00_secrets_note.txt"
rm -f "$SECRETS"

# 8. Pack ----------------------------------------------------------------------------------------
ARCHIVE="$OUT_DIR/$NAME.tar.gz"
tar -C "$WORK" -czf "$ARCHIVE" "$NAME" || { echo "Could not write ${ARCHIVE}" >&2; exit 1; }
# Not readable by other users: the report is for the person who sends it.
chmod 600 "$ARCHIVE" 2>/dev/null
if [ -n "${SUDO_USER:-}" ]; then chown "$SUDO_USER" "$ARCHIVE" 2>/dev/null; fi
echo
echo "Done. Send this file: $ARCHIVE ($(du -h "$ARCHIVE" | cut -f1))"
echo "Passwords and API keys were removed. Look into the file first if you want to be sure."
