#!/usr/bin/env bash
#
# FreeDi Installation Script
# Installs FreeDi modules, configures services, and sets up hardware dependencies
#
# Usage: ./install.sh [--image-build] [--vm-image] [--uninstall]
# Note: Do NOT run with sudo or as root - execute as a regular user
#
# --image-build  manual image building on the printer: everything as usual, the machine halts
#                at the end (unchanged since it was added).
# --vm-image     automatic image building in an emulated machine (no screen, no printer, no
#                user at the keyboard). It assumes the stock mainboard and the FreeDi image and
#                asks nothing:
#                - the FreeDi image is known from this switch, not from
#                  /proc/device-tree/model: the emulated machine reports another model, and
#                  the stock branch would then write overlays=mkspi-uart1 into armbianEnv.txt
#                  and run wifi.sh - both wrong for the image, which needs no overlay and
#                  already carries the WiFi drivers
#                - no ttyS2 rule and no masked getty: only two models use ttyS2 for the
#                  toolhead, and the model is known only in the wizard, which switches it on
#                - moonraker-timelapse installed but off (the dialog's "Yes"; on only with a
#                  [timelapse] section in moonraker.conf and an include of timelapse.cfg)
#                - Klipper, Moonraker, Mainsail and Crowsnest must already be there; no KIAUH
#                - no halt and no reboot: the caller powers the machine off
#                - the macro updater installed without asking (see install_macro_updater)
# --uninstall    removes the display service and FreeDi's entries in systemd, udev and Moonraker;
#                keeps what Klipper needs (uninstall_freedi says what and why).
#
# Own Armbian (not the FreeDi image): the same script, without --vm-image. FreeDi v3 needs
# Python 3.13 (Armbian trixie); on an older system the script stops with a message before it
# changes anything (use the FreeDi image or Armbian with Python 3.13 or newer). It can run again
# at any time: freedi.cfg is kept, replaced configuration files are saved first.
#

################################################################################
# COLOR DEFINITIONS
################################################################################
YLW='\033[1;33m'   # bold yellow
RED='\033[1;31m'   # bold red
GRN='\033[1;32m'   # bold green
RST='\033[0m'      # reset

################################################################################
# HELPERS
################################################################################
# Defined before anything runs, so tests/pipeline/test_install_sh.py can source this file with
# FREEDI_INSTALL_FUNCTIONS_ONLY=1 and call them on temporary files. They write through $AS_ROOT
# (sudo here, empty in the tests): FreeDi itself runs as root and may own files in the config
# folder (freedi.cfg after the wizard).
AS_ROOT="${AS_ROOT-sudo}"

# python_at_least VERSION MAJOR MINOR - true if VERSION ("3.13" or "3.13.5") is MAJOR.MINOR or newer.
python_at_least() {
    local major minor
    major="${1%%.*}"
    minor="${1#*.}"
    minor="${minor%%.*}"
    [ -n "$major" ] && [ -n "$minor" ] || return 1
    [ "$major" -gt "$2" ] || { [ "$major" -eq "$2" ] && [ "$minor" -ge "$3" ]; }
}

# free_mb PATH... - free megabytes where the PATHs lie, of the fullest one. Nothing if unknown.
free_mb() {
    local path kb least=""
    for path in "$@"; do
        kb="$(df -Pk "$path" 2>/dev/null | awk 'NR == 2 { print $4 }')"
        case "$kb" in ''|*[!0-9]*) continue ;; esac
        if [ -z "$least" ] || [ "$kb" -lt "$least" ]; then least="$kb"; fi
    done
    [ -z "$least" ] || echo $((least * 1024 / 1000000))
}

# install_config_file SRC DST HOME MODE - put one file of config_section/generic in place.
#   keep:    only if DST is missing. For freedi.cfg: a second run of install.sh must not reset
#            the user's settings (v2 overwrote them); keys a release adds reach an existing file
#            through FreeDi's update steps (host/update.py, merge_freedi_cfg).
#   replace: always; an existing DST that differs is kept as DST.before-freedi-<time> first
#            (v2 overwrote moonraker.conf and crowsnest.conf without a copy).
# "/home/mks/" in SRC becomes "HOME/": the template moonraker.conf names the Klipper socket of
# the image user mks, which breaks Moonraker for every other user name.
install_config_file() {
    local src="$1" dst="$2" home="$3" mode="$4" tmp stamp
    if [ "$mode" = keep ] && [ -e "$dst" ]; then
        echo "Keeping the existing $(basename "$dst")."
        return 0
    fi
    tmp="$(mktemp)" || return 1
    if ! sed "s|/home/mks/|${home}/|g" "$src" > "$tmp"; then
        rm -f "$tmp"
        return 1
    fi
    if [ -e "$dst" ] && ! cmp -s "$tmp" "$dst"; then
        stamp="$(date +%Y%m%d-%H%M%S)"
        if ! $AS_ROOT cp -p "$dst" "${dst}.before-freedi-${stamp}"; then
            rm -f "$tmp"
            return 1
        fi
        echo "Saved the previous $(basename "$dst") as $(basename "$dst").before-freedi-${stamp}."
    fi
    if ! $AS_ROOT cp "$tmp" "$dst"; then
        rm -f "$tmp"
        return 1
    fi
    rm -f "$tmp"
}

# remove_cfg_section FILE HEADER [COMMENT] - drop "[HEADER]" and its lines from FILE, and the
# line COMMENT (plus blank lines) right before it, which install.sh writes above its entries.
# Comment and blank lines at the end of the section stay when another section follows: they
# belong to that one ("# Timelapse module update_manager entry").
remove_cfg_section() {
    local file="$1" header="$2" comment="${3:-}" tmp
    [ -f "$file" ] || return 0
    tmp="$(mktemp)" || return 1
    awk -v h="[$header]" -v c="$comment" '
        { t = $0; sub(/[ \t\r]+$/, "", t) }
        skip {
            if (t ~ /^\[/) { skip = 0; printf "%s", tail; tail = "" }
            else if (t == "" && tail == "") { next }
            else if (t == "" || t ~ /^#/) { tail = tail $0 "\n"; next }
            else { tail = ""; next }
        }
        t == h { held = ""; skip = 1; tail = ""; next }
        held != "" && t == "" { held = held $0 "\n"; next }
        { printf "%s", held; held = "" }
        c != "" && t == c { held = $0 "\n"; next }
        { print }
        END { printf "%s", held }
    ' "$file" > "$tmp" || { rm -f "$tmp"; return 1; }
    if ! cmp -s "$tmp" "$file"; then
        $AS_ROOT tee "$file" < "$tmp" > /dev/null || { rm -f "$tmp"; return 1; }
    fi
    rm -f "$tmp"
}

# add_announcements FILE NAME - make Moonraker's [announcements] subscribe NAME, keeping
# everything else of the user's file: a missing section is appended, a section without
# "subscriptions:" gets one, an existing list gets NAME as one more indented line.
add_announcements() {
    local file="$1" name="$2" tmp
    [ -f "$file" ] || return 0
    tmp="$(mktemp)" || return 1
    # First pass: is NAME already subscribed (on the key line or a continuation line)?
    if awk -v n="$name" '
        { t = $0; sub(/[ \t\r]+$/, "", t) }
        t ~ /^\[/ { insec = (t == "[announcements]"); next }
        insec && (t ~ /^subscriptions[ \t]*[:=]/ || t ~ /^[ \t]/) {
            sub(/^subscriptions[ \t]*[:=]/, "", t); gsub(/,/, " ", t)
            k = split(t, w, /[ \t]+/)
            for (i = 1; i <= k; i++) if (w[i] == n) hit = 1
        }
        END { exit hit ? 0 : 1 }
    ' "$file"; then
        rm -f "$tmp"
        return 0
    fi
    awk -v n="$name" '
        { t = $0; sub(/[ \t\r]+$/, "", t) }
        t ~ /^\[/ {
            if (insec && !done) { print "subscriptions:"; print "  " n; done = 1 }
            insec = (t == "[announcements]"); found = found || insec
            print; next
        }
        insec && !done && t ~ /^subscriptions[ \t]*[:=]/ { print; print "  " n; done = 1; next }
        { print }
        END {
            if (insec && !done) { print "subscriptions:"; print "  " n }
            else if (!found) { print ""; print "[announcements]"; print "subscriptions:"; print "  " n }
        }
    ' "$file" > "$tmp" || { rm -f "$tmp"; return 1; }
    if ! cmp -s "$tmp" "$file"; then
        $AS_ROOT tee "$file" < "$tmp" > /dev/null || { rm -f "$tmp"; return 1; }
    fi
    rm -f "$tmp"
}

# remove_line FILE LINE - drop every line that is exactly LINE (moonraker.asvc).
remove_line() {
    local file="$1" line="$2" tmp
    [ -f "$file" ] && grep -Fxq "$line" "$file" || return 0
    tmp="$(mktemp)" || return 1
    grep -Fxv "$line" "$file" > "$tmp"
    $AS_ROOT tee "$file" < "$tmp" > /dev/null || { rm -f "$tmp"; return 1; }
    rm -f "$tmp"
}

# tweak_crowsnest_unit UNIT - restart on failure and start 5 s late, once. v2 added the lines on
# every run of install.sh, so a second run left them twice in the unit.
tweak_crowsnest_unit() {
    local unit="$1"
    if ! grep -qx 'RestartSec=5' "$unit"; then
        $AS_ROOT sed -i '/\[Service\]/a Restart=on-failure\nRestartSec=5' "$unit" || return 1
    fi
    if ! grep -qx 'ExecStartPre=/bin/sleep 5' "$unit"; then
        $AS_ROOT sed -i '/\[Service\]/a ExecStartPre=/bin/sleep 5' "$unit" || return 1
    fi
}

# pin_aic8800_dkms DIR - DIR is /etc/apt/preferences.d. Keeps apt from upgrading the AIC8800
# WLAN driver that is on the system. The driver's own repository offers a newer package, and apt
# configures it in the same run as a new kernel, before that kernel's headers are built: its build
# fails, "apt upgrade" ends with a dpkg error and the package stays half configured. Without the
# upgrade, the headers' own DKMS hook builds the installed driver for the new kernel. Only where
# the package is installed: the pin would also keep apt from installing it. To get driver updates
# again, delete the file.
pin_aic8800_dkms() {
    [ "$(dpkg-query -W -f='${Status}' aic8800-dkms 2>/dev/null)" = "install ok installed" ] || return 0
    printf '%s\n' 'Explanation: FreeDi: a system upgrade failed while this driver was upgraded with the kernel.' \
        'Package: aic8800-dkms' 'Pin: origin linux.brostrend.com' 'Pin-Priority: -1' \
        | $AS_ROOT tee "$1/52freedi-aic8800-dkms" > /dev/null
}

# uninstall_freedi - what ./install.sh --uninstall does: FreeDi's display service and its
# entries in systemd, udev and Moonraker go. Kept on purpose, because printer.cfg needs them -
# removing them would stop Klipper: the Klipper modules (printer.cfg includes freedi.cfg with
# its [freedi] section; Q1 Pro and Plus4 use [auto_z_offset]), every file in printer_data/config,
# ~/FreeDi itself, apt packages, NetworkManager and boot settings. The closing text says so.
# The macro updater (macro updates between FreeDi releases, page /freedi-macros/ in Mainsail).
# One pin for both ways: the image build (--vm-image) installs it without asking, an own Armbian
# and --image-build ask at the start. --no-update-manager: Moonraker gets no update entry for
# it, it moves on with FreeDi releases only - change the pin here, nowhere else. Printers that update
# FreeDi move their clone to this pin on the next start (host/macro_updater.py::follow_pin, which
# reads these two lines).
MACRO_UPDATER_REPO=https://github.com/Phil1988/FreeDi-MacroUpdater.git
MACRO_UPDATER_COMMIT=3dc8811d4b104163846d2e875dadc54300504c0c

# MACRO_UPDATER_BUNDLE (image build only, install_stack.sh): a git bundle with the pin, used when
# GitHub cannot be cloned or does not have the pin yet - the repository may be private, and the
# image carries no credentials.
# origin still points at GitHub afterwards. GIT_TERMINAL_PROMPT=0: a private repository asks for a
# login, which would hang the image build (no terminal) instead of failing.
install_macro_updater() {
    local dir="$USER_HOME_DIR/FreeDi-MacroUpdater"
    echo "Installing the macro updater..."
    if [ -d "$dir/.git" ]; then
        GIT_TERMINAL_PROMPT=0 git -C "$dir" fetch -q origin \
            || git -C "$dir" cat-file -e "$MACRO_UPDATER_COMMIT^{commit}" 2>/dev/null \
            || return 1
    elif ! GIT_TERMINAL_PROMPT=0 git clone -q "$MACRO_UPDATER_REPO" "$dir"; then
        rm -rf "$dir"
        [ -f "${MACRO_UPDATER_BUNDLE:-}" ] || return 1
        git init -q "$dir" && git -C "$dir" remote add origin "$MACRO_UPDATER_REPO" || return 1
    fi
    if ! git -C "$dir" cat-file -e "$MACRO_UPDATER_COMMIT^{commit}" 2>/dev/null \
            && [ -f "${MACRO_UPDATER_BUNDLE:-}" ]; then
        echo "The macro updater's version is not available from GitHub - using the copy from the image build."
        git -C "$dir" fetch -q "$MACRO_UPDATER_BUNDLE" "+refs/*:refs/bundle/*" || return 1
    fi
    git -C "$dir" checkout -q "$MACRO_UPDATER_COMMIT" || return 1
    # Its installer needs root and takes the user from SUDO_USER, which sudo sets.
    sudo bash "$dir/install.sh" --no-update-manager
}

uninstall_freedi() {
    local answer
    printf "%b\n" "${YLW}This removes FreeDi's display service, its USB stick mounter and its Moonraker update entry.${RST}"
    echo "Klipper keeps working; your configuration files stay as they are."
    read -r -p "Continue? [y/N] " answer
    case "${answer%$'\r'}" in
        y|Y|yes|Yes) ;;
        *) printf "%b\n" "${RED}Nothing removed.${RST}"; return 1 ;;
    esac
    echo "Stopping and removing FreeDi.service..."
    sudo systemctl disable --now FreeDi.service 2>/dev/null
    sudo rm -f /etc/systemd/system/FreeDi.service
    echo "Removing the USB stick mounter..."
    sudo rm -f /etc/udev/rules.d/99-usb-thumb.rules /etc/systemd/system/usb-mount@.service
    echo "Removing [update_manager FreeDi] from ${MOONRAKER_CONF}..."
    remove_cfg_section "$MOONRAKER_CONF" "update_manager FreeDi" "# FreeDi update_manager entry" \
        || printf "%b\n" "${RED}Could not edit ${MOONRAKER_CONF} - remove [update_manager FreeDi] by hand.${RST}"
    remove_line "$MOONRAKER_ASVC" "FreeDi" \
        || printf "%b\n" "${RED}Could not edit ${MOONRAKER_ASVC} - remove the line FreeDi by hand.${RST}"
    sudo systemctl daemon-reload
    sudo udevadm control --reload-rules
    echo "Restarting Moonraker..."
    sudo systemctl restart moonraker
    printf "%b\n" "${GRN}FreeDi's display service is removed.${RST}"
    echo "Still there, because Klipper uses them:"
    echo "  - ${KLIPPER_EXTRAS_DIR}/freedi.py and auto_z_offset.py (links into ${FREEDI_DIR})"
    echo "  - [include freedi.cfg] in printer.cfg and the files in ${PRINTER_CONFIG_DIR}"
    echo "Delete ${FREEDI_DIR} only after removing [include freedi.cfg] (and [auto_z_offset])"
    echo "from printer.cfg and the two links - otherwise Klipper does not start."
    echo "To install FreeDi again: ${FREEDI_DIR}/install.sh"
    if [ -d "$USER_HOME_DIR/FreeDi-MacroUpdater" ]; then
        echo "The macro updater stays; remove it with: sudo $USER_HOME_DIR/FreeDi-MacroUpdater/uninstall.sh"
    fi
}

if [ -n "${FREEDI_INSTALL_FUNCTIONS_ONLY:-}" ]; then
    return 0 2>/dev/null || exit 0
fi

################################################################################
# CONFIGURATION & VARIABLES
################################################################################

USER_NAME=$(id -un)
USER_GROUP=$(id -gn)
USER_HOME_DIR=$(eval echo "~$USER_NAME")
FREEDI_DIR="$( cd -- "$( dirname "${BASH_SOURCE[0]}" )" >/dev/null 2>&1 && pwd -P )"

# Command-line options
IMAGE_BUILD=false
VM_IMAGE=false
UNINSTALL=false
KIAUH_RAN=false
for arg in "$@"; do
    case "$arg" in
        --image-build)
            IMAGE_BUILD=true
            ;;
        --vm-image)
            VM_IMAGE=true
            ;;
        --uninstall)
            UNINSTALL=true
            ;;
        *)
            printf "%b\n" "${RED}Error: Unknown argument '$arg'.${RST}"
            echo "Usage: ./install.sh [--image-build] [--vm-image] [--uninstall]"
            exit 1
            ;;
    esac
done

# Source configuration from separate config file
source "${FREEDI_DIR}/install/freedi_install.conf"

# Abort if the script is executed with sudo/root
if [ "$EUID" -eq 0 ] || [ -n "$SUDO_USER" ]; then
    printf "%b\n" "${RED}Error: Do NOT run this script with sudo or as root. Execute it as a regular user.${RST}"; exit 1
fi

# FreeDi must live in ~/FreeDi: FreeDi.service, start.py (finds printer_data two levels above
# itself), the Moonraker update entry and the USB mounter all use that path.
if [ "$FREEDI_DIR" != "$(cd -- "${USER_HOME_DIR}/FreeDi" 2>/dev/null && pwd -P)" ]; then
    printf "%b\n" "${RED}Error: FreeDi must be in ${USER_HOME_DIR}/FreeDi, not in ${FREEDI_DIR}.${RST}"
    echo "  git clone https://github.com/Phil1988/FreeDi ~/FreeDi && ~/FreeDi/install.sh"
    exit 1
fi

if [ "$UNINSTALL" = true ]; then
    uninstall_freedi
    exit $?
fi

# Not with a storage that is nearly full (the same limit as an update at the display,
# host/updates.py::NEEDED_FREE): packages that fit only in part leave a broken system behind. The
# image build is left out, its image grows only to what the build needs.
FREE_MB="$(free_mb "$FREEDI_DIR" "$USER_HOME_DIR" /usr /var/cache/apt)"
if [ -n "$FREE_MB" ] && [ "$FREE_MB" -lt 500 ] && [ "$VM_IMAGE" != true ] && [ "$IMAGE_BUILD" != true ]; then
    printf "%b\n" "${RED}Error: only ${FREE_MB} MB of storage are free. FreeDi needs 500 MB.${RST}"
    printf "%s\n" "Nothing was changed. Delete files, for example old print files in Mainsail, then run this script again."
    exit 1
fi

# dialog asks the questions below and git is needed for the repository checks, KIAUH and the
# timelapse module. A minimal Armbian has neither; without dialog every question used to end as
# "Installation cancelled by user".
MISSING_TOOLS=()
for tool in dialog git; do
    command -v "$tool" >/dev/null 2>&1 || MISSING_TOOLS+=("$tool")
done
if [ ${#MISSING_TOOLS[@]} -gt 0 ]; then
    echo "Installing ${MISSING_TOOLS[*]}..."
    if ! { sudo apt-get update && sudo apt-get install -y "${MISSING_TOOLS[@]}"; }; then
        printf "%b\n" "${RED}Error: could not install ${MISSING_TOOLS[*]}.${RST}"; exit 1
    fi
fi

# Find OS Release codename
if [ -f /etc/os-release ]; then
    . /etc/os-release
    OS_CODENAME="$VERSION_CODENAME"
else
    printf "%b\n" "${RED}Cannot determine OS codename. Exiting.${RST}"
    echo "Make sure you are running an Armbian-based distribution and that the /etc/os-release file exists."
    exit 1
fi

# ensure python3 exists and check exact supported versions
PY_VER=$(python3 -c 'import sys; printf = "%d.%d"; print(printf % (sys.version_info.major, sys.version_info.minor))' 2>/dev/null)
if [ $? -ne 0 ] || [ -z "$PY_VER" ]; then
    printf "%b\n" "${RED}Error: python3 is not installed or not working. FreeDi requires Python ${SUPPORTED_VERSIONS_JOINED}.${RST}"; exit 1
fi
printf "%b\n" "${GRN}Detected Python version: $PY_VER${RST}"
# Check if detected version is supported
HAS_PYTHON_313=false
SUPPORTED=false
for version in "${SUPPORTED_PYTHON_VERSIONS[@]}"; do
    if [ "$PY_VER" = "$version" ]; then
        SUPPORTED=true
        if [ "$version" = "3.13" ]; then
            HAS_PYTHON_313=true
        fi
        echo "Using supported Python $version"
        break
    fi
done

if [ "$SUPPORTED" = false ]; then
    printf "%b\n" "${RED}Error: Unsupported Python version $PY_VER. FreeDi only supports ${SUPPORTED_VERSIONS_JOINED}.${RST}"; exit 1
fi

# FreeDi v3's compiled core needs Python 3.13 (Armbian trixie). On an older system (Armbian
# bookworm: 3.11) stop before anything is changed (decision Q-IN2 b, Phil 2026-12-11). The
# release would only start the bundled v2.10 there (FreeDiLCD/start.py, for v2 images that
# update in place), and a user who ran this script wants v3 - better a clear message than a
# display that quietly stays on v2.10. Plain text, no dialog: it may not be installed yet.
if ! python_at_least "$PY_VER" 3 13 && [ "$VM_IMAGE" != true ] && [ "$IMAGE_BUILD" != true ]; then
    printf "%b\n" "${RED}Error: this system has Python ${PY_VER}. FreeDi v3 needs Python 3.13 or newer.${RST}"
    printf "%s\n" "Nothing was changed. Use one of these:"
    printf "%s\n" "  - the FreeDi image for your printer (it comes with everything), or"
    printf "%s\n" "  - Armbian with Python 3.13 or newer (Armbian trixie), then run this script again."
    exit 1
fi

# check for proc to determine if we are running on a Qidi X-6 Armbian image
# The test comes first: a missing file made the shell itself print "No such file" (the 2>/dev/null
# of tr does not cover a failed < redirect), which looked like an error on every non-Armbian system.
DEVICE_MODEL="$([ -r /proc/device-tree/model ] && tr -d '\000' </proc/device-tree/model)"
if [ "$VM_IMAGE" = true ] || [[ "$DEVICE_MODEL" == *"Qidi X-6"* ]]; then
    IS_FREEDI_IMAGE=true
else
    IS_FREEDI_IMAGE=false
fi

# -------------------------------------------------------------------------
# Git index flags – quick reference
#
# --assume-unchanged <file>
#   • File no longer appears as “modified” → working tree stays clean.
#   • Git MAY overwrite the file when the upstream branch changes it.
#   • Good for:
#     local files that you have made temporary tweaks
#     **or**
#     files that do not exist in the remote repository (e.g. a new local symlink).
#
# --skip-worktree <file>
#   • File no longer appears as “modified” → working tree stays clean.
#   • Git will NOT touch the file on pull/merge; local version is kept.
#   • Good for:
#     permanently replacing a tracked file with your own copy/symlink and ensuring upstream updates never overwrite it.
#
# .git/info/exclude   (local ignore file)
#   • Works like .gitignore but is **never** pushed; applies only to this local repo.
#   • Suppresses UNTRACKED files from “git status” and “git add .”.
#   • Has NO effect on already tracked files (for those use the flags above).
#   • Project example: we create a new symlink
#       klippy/extras/freedi.py
#     which by the time did NOT exist in the upstream Klipper repo.  By adding the line
#       klippy/extras/freedi.py
#     to .git/info/exclude we keep the working tree clean while still allowing
#     the file to live only on the local printer.
# -------------------------------------------------------------------------

################################################################################
# GIT WHITELIST DEFINITIONS
################################################################################
# PULLABLE_FILES: Accept upstream updates (assume-unchanged)
# BLOCKED_FILES: Keep local version (skip-worktree)

# FreeDi repository files
PULLABLE_FILES_FREEDI=(
    "klippy/extras/freedi.py"
    "klippy/extras/auto_z_offset.py"
    "FreeDiLCD/freedi_update.sh"
)

BLOCKED_FILES_FREEDI=()

# Klipper repository files (not present in upstream)
PULLABLE_FILES_KLIPPER=(
    "klippy/extras/freedi.py"
    "klippy/extras/auto_z_offset.py"
)

BLOCKED_FILES_KLIPPER=()

# Ask for mainboard type
if [ "$VM_IMAGE" = true ]; then
    dialog_exit=0
else
    dialog --stdout --title "Mainboard type" --backtitle "FreeDi installation" --yesno "Do you use the stock mainboard?" 7 60
    dialog_exit=$?
fi

if [ $dialog_exit -eq 0 ]; then
    # User selected "Yes"
    STOCK_MAINBOARD=true
    clear
    sleep 1
    echo "Starting the installation for stock mainboard..."
    PREREQ_DEB="${FREEDI_DIR}/helpers/freedi-prerequisites-1.0-all.deb"

    if [ ! -f "$PREREQ_DEB" ]; then
        printf "%b\n" "${RED}Error: Required package file not found at $PREREQ_DEB.${RST}"; exit 1
    fi

    PREREQ_PKG="$(dpkg-deb -f "$PREREQ_DEB" Package 2>/dev/null)"
    if [ -z "$PREREQ_PKG" ]; then
        printf "%b\n" "${RED}Error: Could not determine package name from $PREREQ_DEB.${RST}"; exit 1
    fi

    if dpkg-query -W -f='${Status}' "$PREREQ_PKG" 2>/dev/null | grep -q "install ok installed"; then
        echo "Package $PREREQ_PKG is already installed. Skipping installation."
    else
        sudo dpkg -i "$PREREQ_DEB"
        if [ $? -ne 0 ]; then
            printf "%b\n" "${RED}Error: Failed to install package $PREREQ_PKG.${RST}"; exit 1
        fi
    fi
elif [ $dialog_exit -eq 1 ]; then
    # User selected "No"
    STOCK_MAINBOARD=false
    # Show dialog with Continue/Abort options for non-stock mainboard warning
    dialog --title "NON-stock Mainboard Warning" \
           --backtitle "FreeDi installation" \
           --yes-label "Continue" \
           --no-label "Abort" \
           --yesno "Notice: You are using a NON-stock mainboard.\n\nThe script will try to complete the installation, but because of the large variety of hardware a flawless run cannot be guaranteed.\n\nIf problems occur, please open a ticket:\nhttps://github.com/Phil1988/FreeDi" 12 70
    if [ $? -ne 0 ]; then
        # User selected Abort
        clear
        printf "%b\n" "${RED}Installation cancelled by user.${RST}"; exit 1
    fi
else
    # User cancelled or closed the dialog (typically CTRL+C or ESC)
    printf "%b\n" "${RED}Installation cancelled by user.${RST}"; exit 1
fi

# Ask for the macro updater now, not at the end: the rest of the run needs no answers.
if [ "$VM_IMAGE" = true ]; then
    MACRO_UPDATER=true
else
    dialog --stdout --title "Macro updater" --backtitle "FreeDi installation" \
           --yes-label "Yes" --no-label "No" \
           --yesno "Install the macro updater as well?\n\nIt keeps FreeDi's Klipper macros up to date between FreeDi releases and keeps your own changes. Mainsail shows it as a page of its own." 11 70
    case $? in
        0) MACRO_UPDATER=true ;;
        1) MACRO_UPDATER=false ;;
        *) printf "%b\n" "${RED}Installation cancelled by user.${RST}"; exit 1 ;;
    esac
fi


################################################################################
# PRE-FLIGHT CHECKS
################################################################################

# Klipper installation check
# Check for klipper, moonraker and mainsail directories to determine if Klipper is installed correctly
if [ ! -d "$KLIPPER_DIR" ] || [ ! -d "$MOONRAKER_DIR" ] || [ ! -d "$MAINSAIL_DIR" ] || [ ! -d "$CROWSNEST_DIR" ]; then
    if [ "$VM_IMAGE" = true ]; then
        printf "%b\n" "${RED}Error: Klipper, Moonraker, Mainsail or Crowsnest missing - the image build installs them first.${RST}"; exit 1
    fi
    dialog --stdout --title "Klipper installation missing" --backtitle "FreeDi installation" --yes-label "Yes" --no-label "No" --yesno "One or more required modules are missing (Klipper, Moonraker, Mainsail).\n\nShould Klipper installation via KIAUH be started?\n\nPlease install Klipper, Moonraker, Mainsail and Crowsnest." 10 70
    klipper_dialog_exit=$?

    if [ $klipper_dialog_exit -eq 0 ]; then
        clear
        echo "Starting Klipper installation via KIAUH..."
        KIAUH_RAN=true
        # Clone KIAUH installer
        KIAUH_DIR="$USER_HOME_DIR/kiauh"
        if [ -d "$KIAUH_DIR" ]; then
            echo "KIAUH directory already exists at $KIAUH_DIR. Skipping clone."
        else
            git clone https://github.com/dw-0/kiauh.git "$KIAUH_DIR"
            if [ $? -ne 0 ]; then
                printf "%b\n" "${RED}Error: Failed to clone KIAUH repository.${RST}"; exit 1
            fi
        fi
    else
        clear
        printf "%b\n" "${RED}Error: Klipper directory not found at $KLIPPER_DIR. Please install Klipper first.${RST}"; exit 1
    fi
    clear
    # Run KIAUH installer
    bash "$KIAUH_DIR/kiauh.sh"
fi

# Create a symbolic links for needed modules to the Klipper extras directory
FREEDI_MODULES=(
    "freedi.py"
    "qidi_auto_z_offset/auto_z_offset.py"
    #"reverse_homing.py"
    #"hall_filament_width_sensor.py"
)

for MODULE_PATH in "${FREEDI_MODULES[@]}"; do
    MODULE_NAME=$(basename "${MODULE_PATH}")

    echo "Creating a symbolic link for ${MODULE_NAME} from ${REPO_MODULE_DIR}/${MODULE_PATH} to ${KLIPPER_EXTRAS_DIR} …"
    if ln -sf "${REPO_MODULE_DIR}/${MODULE_PATH}" "${KLIPPER_EXTRAS_DIR}/${MODULE_NAME}"; then
        # Ensure the symlink belongs to the regular user, not root
        chown -h "${USER_NAME}:${USER_GROUP}" "${KLIPPER_EXTRAS_DIR}/${MODULE_NAME}"
        echo "Successfully installed ${MODULE_NAME} to ${KLIPPER_EXTRAS_DIR}."
    else
        echo "Error: failed to create a symbolic link for ${MODULE_NAME}." >&2
        exit 1
    fi
done

################################################################################
# INSTALL APT PACKAGES (externalized to install/packages.sh)
################################################################################

echo "Installing apt packages from ${FREEDI_DIR}/install/packages.sh..."
if [ -f "${FREEDI_DIR}/install/packages.sh" ]; then
    # shellcheck source=/dev/null
    . "${FREEDI_DIR}/install/packages.sh"
else
    printf "%b\n" "${RED}Error: Package installation script not found at ${FREEDI_DIR}/install/packages.sh${RST}"; exit 1
fi

################################################################################
# GIT REPOSITORY VALIDATION & CONFIGURATION
################################################################################

# Check if the script is run inside a Git repository
if [ ! -d "${FREEDI_DIR}/.git" ]; then
    echo "Error: Not a git repository. Please initialize the repository first."
    exit 1
fi

# Ensure the Klipper extras directory exists
if [ ! -d "$KLIPPER_EXTRAS_DIR" ]; then
    echo "Error: Klipper extras directory not found at $KLIPPER_EXTRAS_DIR."
    echo "Make sure Klipper is installed correctly."
    exit 1
fi

# Wrapper to execute commands as the target user when running as root
# Especially useful for Git operations
run_as_user() {
    if [ "$(id -u)" -eq 0 ]; then
        sudo -u "$USER_NAME" -- "$@"
    else
        "$@"
    fi
}

# Helper: keep repo clean for a given list of files
# • pullable → assume-unchanged
# • blocked  → skip-worktree
# • detects & clears an already recorded change (typechange, content, …)
# • runs Git as $USER_NAME even when script is executed as root
clean_repo() {
    local repo="$1"
    local mode="$2"
    shift 2
    local files=("$@")

    # Determine the .git directory and build absolute path to info/exclude
    local git_dir
    git_dir="$(run_as_user git -C "$repo" rev-parse --git-dir)"
    local exclude_file="${repo}/${git_dir}/info/exclude"
    echo "Exclude file resolved to: $exclude_file"

    # Ensure the exclude file exists
    run_as_user mkdir -p "$(dirname "$exclude_file")"
    run_as_user touch "$exclude_file"

    for f in "${files[@]}"; do
        local full_path="${repo}/${f}"
        local st
        st="$(run_as_user git -C "$repo" status --porcelain -- "$f")"

        # Warn if file/symlink is missing in working tree
        if [ ! -e "$full_path" ]; then
            printf "%b\n" "${YLW}Notice: ${f} does not exist in working tree – index/ignore rules are still applied.${RST}"
        fi

        # ------------------------------------------------------------------
        # CASE 1 : tracked file or type-change
        # ------------------------------------------------------------------
        if run_as_user git -C "$repo" ls-files --error-unmatch "$f" >/dev/null 2>&1 \
           || [[ $st =~ ^.?T ]]; then

            # Check if this file has changes already
            local dirty_pre=false
            if [ -n "$st" ]; then
                printf "%b\n" "${YLW}Detected changes for ${f} in index / working tree (causes dirty repo).${RST}"
                dirty_pre=true
            fi

            if [[ "$mode" == "pullable" ]]; then
                if run_as_user git -C "$repo" update-index --assume-unchanged -- "$f"; then
                    echo -e "Git will now ignore local changes to ${f} (assume-unchanged)."
                else
                    printf "%b\n" "${RED}Warning: git update-index failed for ${f} – file NOT marked.${RST}"
                fi
            else
                if run_as_user git -C "$repo" update-index --skip-worktree -- "$f"; then
                    echo -e "Git will keep your local version of ${f} (skip-worktree)."
                else
                    printf "%b\n" "${RED}Warning: git update-index failed for ${f} – file NOT marked.${RST}"
                fi
            fi

            # If it was dirty, refresh index to clear existing change
            if [ "$dirty_pre" = true ]; then
                printf "%b\n" "${YLW}Cleaning index / working tree for ${f}...${RST}"
                run_as_user git -C "$repo" update-index --really-refresh -q -- "$f"
                if run_as_user git -C "$repo" status --porcelain -- "$f" | grep -q .; then
                    printf "%b\n" "${RED}Index still reports changes for ${f}!${RST}"
                else
                    printf "%b\n" "${YLW}Index cleaned for ${f}.${RST}"
                fi
            fi

        # ------------------------------------------------------------------
        # CASE 2 : untracked file → add to info/exclude
        # ------------------------------------------------------------------
        else
            if ! grep -Fxq "$f" "$exclude_file"; then
                if printf '%s\n' "$f" | run_as_user tee -a "$exclude_file" >/dev/null; then
                    echo -e "Added ${f} to $(basename "$exclude_file") (untracked→exclude)."
                else
                    printf "%b\n" "${RED}Warning: failed to write ${f} to $(basename "$exclude_file").${RST}"
                fi
            else
                echo -e "${f} already listed in $(basename "$exclude_file") – skipping."
            fi
        fi
    done
}

# Apply git whitelist configuration
echo "Configuring git repositories for clean working tree..."
clean_repo "$FREEDI_DIR" pullable "${PULLABLE_FILES_FREEDI[@]}"
clean_repo "$FREEDI_DIR" blocked  "${BLOCKED_FILES_FREEDI[@]}"
clean_repo "$KLIPPER_DIR" pullable "${PULLABLE_FILES_KLIPPER[@]}"
clean_repo "$KLIPPER_DIR" blocked  "${BLOCKED_FILES_KLIPPER[@]}"

# Restart Klipper to load the new module
echo "Restarting Klipper service..."
sudo systemctl restart klipper

if [ $? -eq 0 ]; then
    echo "Klipper service restarted successfully."
    echo "Installation complete."
else
    printf "%b\n" "${RED}Error: Failed to restart Klipper service.${RST}"; exit 1
fi

################################################################################
# STOCK MAINBOARD CONFIGURATION
################################################################################
if [ "$STOCK_MAINBOARD" = true ]; then

    ### Setup serial port for LCD communication ####
    # Console output
    echo "Setup dtbo for serial communication..."
    # Install dtbo file for serial communication
    if [ ! -f "${DTBO_DIR}/rockchip-mkspi-uart1.dtbo" ]; then
        printf "%b\n" "${RED}Error: Source file ${DTBO_DIR}/rockchip-mkspi-uart1.dtbo does not exist. Aborting.${RST}"; exit 1
    fi
    sudo mkdir -p "$DTBO_TARGET"                                        # make sure directory exists
    sudo cp "${DTBO_DIR}/rockchip-mkspi-uart1.dtbo" "${DTBO_TARGET}/"
    if [ $? -ne 0 ]; then
        printf "%b\n" "${RED}Error: Failed to copy rockchip-mkspi-uart1.dtbo. Aborting.${RST}"; exit 1
    fi
    echo "dtbo install done!"

    # Stating the modification of the armbianEnv.txt
    echo "Customize the armbianEnv.txt file for serial communication..."
    # The file to check
    ARMBIAN_ENV_FILE="/boot/armbianEnv.txt"
    # The entry to search for
    SEARCH_STRING_OVERLAYS="overlays="
    # The new line to add or replace
    NEW_LINE_OVERLAYS="overlays=mkspi-uart1"

    # The entry to search for
    SEARCH_STRING_CONSOLE="console="
    # The new line to add or replace
    NEW_LINE_CONSOLE="console=none"


    # Check if the file exists
    if [ ! -f "$ARMBIAN_ENV_FILE" ]; then
        echo "File $ARMBIAN_ENV_FILE does not exist."
        exit 1
    fi

    # Check if the file contains the search string and perform the corresponding action
    if [ "$IS_FREEDI_IMAGE" = false ]; then
        if sudo grep -q "^$SEARCH_STRING_OVERLAYS" "$ARMBIAN_ENV_FILE"; then
            echo "Overlays line found. Replacing the line."
            sudo sed -i "s/^$SEARCH_STRING_OVERLAYS.*/$NEW_LINE_OVERLAYS/" "$ARMBIAN_ENV_FILE"
        else
            echo "Overlays line not found. Adding the line."
            echo "$NEW_LINE_OVERLAYS" | sudo tee -a "$ARMBIAN_ENV_FILE" > /dev/null
        fi
    fi

    # Check if the file contains the search string and perform the corresponding action
    if sudo grep -q "^$SEARCH_STRING_CONSOLE" "$ARMBIAN_ENV_FILE"; then
        echo "Console line found. Replacing the line."
        sudo sed -i "s/^$SEARCH_STRING_CONSOLE.*/$NEW_LINE_CONSOLE/" "$ARMBIAN_ENV_FILE"
    else
        echo "Console line not found. Adding the line."
        echo "$NEW_LINE_CONSOLE" | sudo tee -a "$ARMBIAN_ENV_FILE" > /dev/null
    fi


    echo "armbianEnv.txt file modified successfully!"


    ### Setup udev rules for ttyS2 ###
    # Not in the VM image: the wizard switches ttyS2 on for the models that need it.
    if [ "$VM_IMAGE" != true ]; then

    echo "Creating udev rules for ttyS2..."
    echo 'KERNEL=="ttyS2",MODE="0660"' | sudo tee /etc/udev/rules.d/99-ttyS2.rules > /dev/null
    echo "udev rule for ttyS2 created."
    echo "Masking serial-getty service for ttyS2..."
    sudo systemctl mask serial-getty@ttyS2.service
    echo "serial-getty service for ttyS2 masked."
    echo "Reloading udev rules..."
    sudo udevadm control --reload-rules
    echo "udev rules reloaded."
    echo "Triggering udev events..."
    sudo udevadm trigger
    echo "udev events triggered."
    fi
fi   # end of stock mainboard section

################################################################################
# CONFIGURE TOOLHEAD SERIAL PORT
################################################################################

echo "Setup the toolhead serial path in printer.cfg..."

# Check if serial devices exist
if [ -d "/dev/serial/by-id" ]; then
    # The toolhead: exactly one device with "usb-Klipper_rp2040" in the name. With several,
    # nothing is guessed and printer.cfg stays as it is (P-020).
    path=$(ls /dev/serial/by-id/* | grep "usb-Klipper_rp2040")

    if [ "$(printf '%s' "$path" | grep -c .)" -gt 1 ]; then
        echo "Several RP2040 devices found, printer.cfg is left as it is."
    elif [ -n "$path" ]; then
        echo "Found serial device: $path"

        # Check if the printer.cfg file exists
        if [ -f "$PRINTER_CONFIG" ]; then
            echo "Modifying printer.cfg"

            # Use sed to update the serial line only within the [mcu Toolhead] section
            sudo sed -i "/\[mcu Toolhead\]/,/^\[/ {s|^serial:.*|serial: ${path}|}" "$PRINTER_CONFIG"
            echo "Updated serial path for the toolhead in $PRINTER_CONFIG"
        else
            printf "%b\n" "${RED}Error: $PRINTER_CONFIG not found!${RST}"
        fi
    else
        echo "No serial device found in /dev/serial/by-id."
    fi
else
    printf "%b\n" "${RED}Error: no serial devices found in /dev/serial/by-id${RST}"
fi


################################################################################
# CONFIGURE PYTHON ENVIRONMENT
################################################################################

# Activate the Klipper virtual environment and install required Python packages
echo "Activating Klipper virtual environment and installing Python packages..."

if [ ! -d "$KLIPPER_ENV" ]; then
    printf "%b\n" "${RED}reKlippy env doesn't exist so I can't continue installation...${RST}"; exit 1
fi

PYTHON_V=$($KLIPPER_VENV_PYTHON_BIN -c 'import sys; print(".".join(map(str, sys.version_info[:3])))')
printf "%b\n" "${GRN}Klipper environment python version: $PYTHON_V${RST}"
# Arrange Python requirements from requirements.txt
echo "Arranging Python requirements..."
"${KLIPPER_ENV}/bin/pip" install --upgrade pip
"${KLIPPER_ENV}/bin/pip" install -r "${FREEDI_DIR}/requirements.txt"
if [ $? -ne 0 ]; then
    printf "%b\n" "${RED}Failed to install Python requirements.${RST}"; exit 1
fi
echo "Python requirements installed from requirements.txt."
# FreeDi v3's own packages (requirements-v3.txt; see its head for why it is a file of its own).
# FreeDi's update steps install it on the first start too, but only here a failure is seen by
# the user - and the first start then needs no network. Only where v3 runs (klippy-env 3.13+).
if python_at_least "$PYTHON_V" 3 13 && [ -f "${FREEDI_DIR}/requirements-v3.txt" ]; then
    "${KLIPPER_ENV}/bin/pip" install -r "${FREEDI_DIR}/requirements-v3.txt"
    if [ $? -ne 0 ]; then
        printf "%b\n" "${RED}Failed to install Python requirements from requirements-v3.txt.${RST}"; exit 1
    fi
    echo "Python requirements installed from requirements-v3.txt."
fi

################################################################################
# CONFIGURE MOONRAKER
################################################################################

# Adding FreeDi section to moonraker update manager
echo "Adding FreeDi section to moonraker update manager..."

# Check if the file exists
if [ -f "${MOONRAKER_CONF}" ]; then
    echo "Moonraker configuration file ${MOONRAKER_CONF} found"

    # Check if the section [update_manager FreeDi] exists
    if grep -q "^\[update_manager FreeDi\]" "${MOONRAKER_CONF}"; then
        echo "The section [update_manager FreeDi] already exists in the file."
    else
        echo "The section [update_manager FreeDi] does not exist. Adding it to the end of the file."

        # Append the block to the end of the file
        cat <<EOL >> "${MOONRAKER_CONF}"
# FreeDi update_manager entry

[update_manager FreeDi]
type: git_repo
path: ~/FreeDi
channel: stable
origin: https://github.com/Phil1988/FreeDi
virtualenv: ~/klippy-env
requirements: requirements.txt
managed_services: FreeDi
info_tags:
    desc=FreeDi
    sparse_dirs:
    - FreeDiLCD
    - screen_firmwares

EOL
        echo "The section [update_manager FreeDi] has been added to the file."
    fi
else
    echo "File does not exist: ${MOONRAKER_CONF}"
    exit 1
fi

# Permit Moonraker to restart FreeDi service
echo "Permit Moonraker to restart FreeDi service..."

# Check if the file exists
if [ -f "${MOONRAKER_ASVC}" ]; then
    # Search for the string "FreeDi" in the file
    if grep -Fxq "FreeDi" "${MOONRAKER_ASVC}"; then
        echo "\"FreeDi\" is already present in the moonraker.asvc file. No changes made."
    else
        # Append "FreeDi" to the end of the file
        echo "FreeDi" >> "${MOONRAKER_ASVC}"
        echo "\"FreeDi\" has been added to the moonraker.asvc file."
    fi
else
    echo "moonraker.asvc file not found: ${MOONRAKER_ASVC}"
fi


################################################################################
# CONFIGURE NETWORK MANAGER
################################################################################

# Console output
echo "Changing permissions to enable nmcli commands without sudo (necessary for setting wifi via screen)..."

# Define variables
NETWORK_MANAGER_CONF_FILE="/etc/NetworkManager/NetworkManager.conf"

# Add the user to the netdev group
echo "Adding the user ${USER_NAME} to the 'netdev' group..."
sudo usermod -aG netdev "${USER_NAME}"

# Check if the auth-polkit line already exists in the config file
# Add the auth-polkit=false line after plugins=ifupdown,keyfile in the [main] section
if grep -q '^\[main\]' "$NETWORK_MANAGER_CONF_FILE"; then
    if ! grep -q '^auth-polkit=false' "$NETWORK_MANAGER_CONF_FILE"; then
        echo "Adding 'auth-polkit=false' to ${NETWORK_MANAGER_CONF_FILE}..."
        sudo sed -i '/^plugins=ifupdown,keyfile/a auth-polkit=false' "$NETWORK_MANAGER_CONF_FILE"
    else
        echo "'auth-polkit=false' is already present in ${NETWORK_MANAGER_CONF_FILE}."
    fi
else
    echo "The [main] section was not found in ${NETWORK_MANAGER_CONF_FILE}."
fi

# Display information
echo "User ${USER_NAME} has been successfully configured to run nmcli commands without sudo."


pin_aic8800_dkms /etc/apt/preferences.d \
    || printf "%b\n" "${YLW}Could not pin the AIC8800 driver: a system upgrade may stop with a dpkg error.${RST}"


################################################################################
# CONFIGURE WIFI (externalized to install/wifi.sh)
################################################################################

echo "Running WiFi setup from ${FREEDI_DIR}/install/wifi.sh..."
if [ "$IS_FREEDI_IMAGE" != true ]; then
    if [ -f "${FREEDI_DIR}/install/wifi.sh" ]; then
        . "${FREEDI_DIR}/install/wifi.sh"
    else
        printf "%b\n" "${RED}Error: WiFi setup script not found at ${FREEDI_DIR}/install/wifi.sh${RST}"; exit 1
    fi
else
    echo "WiFi setup skipped, OS image already supports WiFi devices."
fi


################################################################################
# CONFIGURE USB MOUNTER SERVICE
################################################################################

# Creating udev rule
echo "Creating udev rule..."
#sudo echo 'ACTION=="add|remove", SUBSYSTEM=="block", KERNEL=="sd[a-z][0-9]*", ENV{DEVTYPE}=="partition", RUN+="/usr/bin/systemctl start usb-mount@%E{ACTION}-%k"' > /etc/udev/rules.d/99-usb-thumb.rules
echo 'ACTION=="add|remove", SUBSYSTEM=="block", KERNEL=="sd[a-z][0-9]*", ENV{DEVTYPE}=="partition", RUN+="/usr/bin/systemctl start usb-mount@%E{ACTION}-%k"' | sudo tee /etc/udev/rules.d/99-usb-thumb.rules > /dev/null

echo "Udev rule created: /etc/udev/rules.d/99-usb-thumb.rules"

# Creating systemd service file
echo "Creating systemd service file..."
sudo bash -c 'cat <<EOL > /etc/systemd/system/usb-mount@.service
[Unit]
Description=USB Mount Service (%i)

[Service]
Type=simple
ExecStart='"${FREEDI_DIR}"'/helpers/usbmounter.sh '"${USER_NAME}"' %i

EOL'
echo "Systemd service file created: /etc/systemd/system/usb-mount@.service"

# Make the script executable
echo "Making the usbmounter.sh executable..."
if [ ! -f "${FREEDI_DIR}/helpers/usbmounter.sh" ]; then
    printf "%b\n" "${RED}Error: File ${FREEDI_DIR}/helpers/usbmounter.sh does not exist. Aborting.${RST}"; exit 1
fi
chmod +x "${FREEDI_DIR}/helpers/usbmounter.sh"
if [ $? -ne 0 ]; then
    printf "%b\n" "${RED}Error: Failed to set executable permission for usbmounter.sh. Aborting.${RST}"; exit 1
fi

# Reload udev and systemd
sudo udevadm control --reload-rules
sudo systemctl daemon-reload
echo "Udev and systemd have been reloaded."
echo "USB mounter service created successfully!"


################################################################################
# CONFIGURE FREEDI SERVICE
################################################################################

# Autostart the program
echo "Installing FreeDi service..."

# Stop running FreeDi service
echo "Stopping FreeDi service..."
sudo systemctl stop FreeDi.service
echo "FreeDi service stopped."

# Move FreeDi.service to systemd directory
echo "Moving FreeDi.service to /etc/systemd/system/"
if [ ! -f "${FREEDI_DIR}/helpers/FreeDi.service" ]; then
    printf "%b\n" "${RED}Error: Source file ${FREEDI_DIR}/helpers/FreeDi.service does not exist. Aborting.${RST}"; exit 1
fi
sudo cp "${FREEDI_DIR}/helpers/FreeDi.service" /etc/systemd/system/FreeDi.service
if [ $? -ne 0 ]; then
    printf "%b\n" "${RED}Error: Failed to copy FreeDi.service to /etc/systemd/system/. Aborting.${RST}"; exit 1
fi
echo "FreeDi.service moved to /etc/systemd/system/"

# Setting current user in FreeDi.service
echo "Setting user to $USER_NAME in FreeDi.service"
if [ ! -f /etc/systemd/system/FreeDi.service ]; then
    printf "%b\n" "${RED}Error: File /etc/systemd/system/FreeDi.service does not exist. Aborting.${RST}"; exit 1
fi
sudo sed -i "s/{{USER}}/${USER_NAME}/g" /etc/systemd/system/FreeDi.service
if [ $? -ne 0 ]; then
    printf "%b\n" "${RED}Error: Failed to replace user in /etc/systemd/system/FreeDi.service. Aborting.${RST}"; exit 1
fi

# Enable FreeDi.service to start at boot
echo "Enabling FreeDi.service to start at boot..."
sudo systemctl enable FreeDi.service
echo "FreeDi.service enabled to start at boot!"

################################################################################
# CONFIGURE AUTOFLASHER SERVICE
################################################################################

# Not in v3 (decision 2026-12-05): v2's klipper_auto_flasher.sh points to a firmware folder
# (v0.12.0-289) that v3 does not ship, yet the service ran on every boot - a toolhead started
# with its boot button pressed then stayed in boot mode. Its replacement comes only after it
# has been tested on the printer. A unit left from an earlier install is switched off and removed.
if [ -f /etc/systemd/system/AutoFlasher.service ]; then
    echo "Removing AutoFlasher.service (not used in v3)..."
    sudo systemctl disable --now AutoFlasher.service 2>/dev/null
    sudo rm -f /etc/systemd/system/AutoFlasher.service
    sudo systemctl daemon-reload
fi

# Make hid-flash executable
echo "Making hid-flash executable..."
if [ ! -f "${FREEDI_DIR}/helpers/hid-flash" ]; then
    printf "%b\n" "${RED}Error: File ${FREEDI_DIR}/helpers/hid-flash does not exist. Aborting.${RST}"; exit 1
fi
chmod +x "${FREEDI_DIR}/helpers/hid-flash"
if [ $? -ne 0 ]; then
    printf "%b\n" "${RED}Error: Failed to set executable permission for hid-flash. Aborting.${RST}"; exit 1
fi

################################################################################
# FINALIZE INSTALLATION
################################################################################

# copy files from config_section/generic to printer_data/config overwriting existing files
if [ -d "${FREEDI_DIR}/config_section/generic" ]; then
    echo "Copying generic config section files to printer_data/config..."
    # freedi.cfg is kept on a second run (install_config_file says why). moonraker.conf and
    # crowsnest.conf: on the FreeDi image FreeDi's templates replace them (after a copy of the
    # old file); on an own Armbian the user's files stay and only get FreeDi's entries
    # (decision 2026-12-10, Q-IN1 b: "only the display control" - the rest of the system
    # belongs to the user). Missing files are copied from the templates either way.
    for src in "${FREEDI_DIR}/config_section/generic/"*; do
        [ -f "$src" ] || continue
        mode=keep
        if [ "$IS_FREEDI_IMAGE" = true ] && [ "$(basename "$src")" != "freedi.cfg" ]; then
            mode=replace
        fi
        if ! install_config_file "$src" "$PRINTER_CONFIG_DIR/$(basename "$src")" "$USER_HOME_DIR" "$mode"; then
            printf "%b\n" "${RED}Error: Failed to install $(basename "$src"). Aborting.${RST}"; exit 1
        fi
    done
    sudo chown -R "${USER_NAME}:${USER_GROUP}" "$PRINTER_DATA_DIR/config/"
    echo "Generic config section files copied to printer_data/config."
    if [ "$IS_FREEDI_IMAGE" != true ]; then
        # The update entry was added above; FreeDi's announcements are the other entry the
        # template carries. FreeDi talks to Moonraker from 127.0.0.1: without that address in
        # trusted_clients and with logins forced, it needs api_key in freedi.cfg.
        add_announcements "$MOONRAKER_CONF" FreeDi \
            || printf "%b\n" "${YLW}Could not add FreeDi to [announcements] in ${MOONRAKER_CONF}.${RST}"
        printf "%b\n" "${YLW}Your moonraker.conf and crowsnest.conf were kept. If Moonraker requires a login" \
            "for 127.0.0.1, put an API key into api_key in ${PRINTER_CONFIG_DIR}/freedi.cfg.${RST}"
    fi
else
    printf "%b\n" "${RED}Error: Source directory ${FREEDI_DIR}/config_section/generic does not exist. Aborting.${RST}"; exit 1
fi

# Check if crowsnest directory exists and ask if timelapse should be installed
if [ -d "$CROWSNEST_DIR" ] && [ ! -d "$TIMELAPSE_DIR" ]; then
    # VM image: installed, but off - as on a printer where the user said "Yes": nothing adds a
    # [timelapse] section to moonraker.conf or includes timelapse.cfg, the user does that to use it.
    if [ "$VM_IMAGE" = true ]; then
        timelapse_answer=0
    else
        dialog --stdout --title "Crowsnest detected" --backtitle "FreeDi installation" --yes-label "Yes" --no-label "No" --yesno "Crowsnest directory detected at $CROWSNEST_DIR. Do you want to install the moonraker timelapse module?" 10 70
        timelapse_answer=$?
    fi
    if [ $timelapse_answer -eq 0 ]; then
        echo "Installing timelapse module from git..."
        # Clone the timelapse into home directory
        git clone https://github.com/mainsail-crew/moonraker-timelapse.git "$TIMELAPSE_DIR"
        if [ $? -ne 0 ]; then
            printf "%b\n" "${RED}Error: Failed to clone timelapse repository.${RST}"; exit 1
        fi
        echo "Timelapse module installed at $TIMELAPSE_DIR."
        # execute make install for timelapse module
        echo "Executing make install for timelapse module..."
        if [ -f "${TIMELAPSE_DIR}/Makefile" ]; then
            if [ "$VM_IMAGE" = true ]; then
                # Its installer asks twice with read ("proceed?", "install ffmpeg?") and fails
                # without a terminal; "Y" to both, as on a printer set up by hand.
                printf 'Y\nY\n' | make -C "${TIMELAPSE_DIR}" install
            else
                make -C "${TIMELAPSE_DIR}" install
            fi
            if [ $? -ne 0 ]; then
                printf "%b\n" "${RED}Error: Failed to execute make install for timelapse module.${RST}"; exit 1
            fi
            # add timlapse update to moonraker update manager
            echo "Adding timelapse update to moonraker update manager..."
            if [ -f "${MOONRAKER_CONF}" ]; then
                if grep -q "^\[update_manager timelapse\]" "${MOONRAKER_CONF}"; then
                    echo "The section [update_manager timelapse] already exists in the file."
                else
                    echo "The section [update_manager timelapse] does not exist. Adding it to the end of the file."

                    # Append the block to the end of the file
                    cat <<EOL >> "${MOONRAKER_CONF}"

# Timelapse module update_manager entry

[update_manager timelapse]
type: git_repo
primary_branch: main
path: ~/moonraker-timelapse
origin: https://github.com/mainsail-crew/moonraker-timelapse.git
managed_services: klipper moonraker
EOL
                    echo "The section [update_manager timelapse] has been added to the file."
                fi
            else
                echo "File does not exist: ${MOONRAKER_CONF}"
                exit 1
            fi
            echo "Timelapse module installed successfully!"
        else
            printf "%b\n" "${RED}Error: Makefile not found in timelapse directory. Cannot install timelapse module.${RST}"; exit 1
        fi
    else
        echo "Timelapse module installation skipped."
    fi
elif [ -d "$TIMELAPSE_DIR" ]; then
    echo "Timelapse directory already exists at $TIMELAPSE_DIR. Skipping timelapse module installation."
fi

#remove kiauh directory if it was created during this installation
# Only what this run created: a KIAUH (and its backups) the user had before stays.
if [ "$KIAUH_RAN" = true ] && [ -d "$KIAUH_DIR" ]; then
    echo "Removing KIAUH directory at $KIAUH_DIR..."
    rm -rf "$KIAUH_DIR"
    if [ $? -ne 0 ]; then
        printf "%b\n" "${RED}Error: Failed to remove KIAUH directory at $KIAUH_DIR. Please remove it manually.${RST}"; exit 1
    fi
fi

#remove kiauh_backups directory if it was created during this installation
KIAUH_BACKUP_DIR="$USER_HOME_DIR/kiauh_backups"
if [ "$KIAUH_RAN" = true ] && [ -d "$KIAUH_BACKUP_DIR" ]; then
    echo "Removing KIAUH backup directory at $KIAUH_BACKUP_DIR..."
    rm -rf "$KIAUH_BACKUP_DIR"
    if [ $? -ne 0 ]; then
        printf "%b\n" "${RED}Error: Failed to remove KIAUH backup directory at $KIAUH_BACKUP_DIR. Please remove it manually.${RST}"; exit 1
    fi
fi

# touch printer_data/config/macros.cfg to prevent potential permission issues
if [ ! -f "$PRINTER_DATA_DIR/config/macros.cfg" ]; then
    sudo touch "$PRINTER_DATA_DIR/config/macros.cfg"
    sudo chown "${USER_NAME}:${USER_GROUP}" "$PRINTER_DATA_DIR/config/macros.cfg"
    echo "empty macros.cfg created at $PRINTER_DATA_DIR/config/macros.cfg."
fi

#remove moonraker.conf.backup if it was created during this installation
MOONRAKER_CONF_BACKUP="${MOONRAKER_CONF}.backup"
if [ "$KIAUH_RAN" = true ] && [ -f "$MOONRAKER_CONF_BACKUP" ]; then
    echo "Removing Moonraker configuration backup file at $MOONRAKER_CONF_BACKUP..."
    rm -f "$MOONRAKER_CONF_BACKUP"
    if [ $? -ne 0 ]; then
        printf "%b\n" "${RED}Error: Failed to remove Moonraker configuration backup file at $MOONRAKER_CONF_BACKUP. Please remove it manually.${RST}"; exit 1
    fi
fi

# edit /etc/systemd/system/crowsnest service to restart on failure and delay starting by 5 seconds
if [ -f "/etc/systemd/system/crowsnest.service" ]; then
    echo "Configuring crowsnest.service to restart on failure and delay start by 5 seconds..."
    tweak_crowsnest_unit /etc/systemd/system/crowsnest.service
    if [ $? -ne 0 ]; then
        printf "%b\n" "${RED}Error: Failed to configure crowsnest.service. Aborting.${RST}"; exit 1
    fi
    echo "crowsnest.service configured successfully."
    sudo systemctl restart crowsnest.service
    if [ $? -ne 0 ]; then
        printf "%b\n" "${RED}Error: Failed to restart crowsnest.service after configuration changes. Please check the service status and logs.${RST}"
    else
        echo "crowsnest.service restarted successfully with new configuration."
    fi
else
    echo "crowsnest.service not found at /etc/systemd/system/crowsnest.service. Skipping crowsnest service configuration."
fi

if [ "$MACRO_UPDATER" = true ]; then
    if ! install_macro_updater; then
        if [ "$VM_IMAGE" = true ]; then
            printf "%b\n" "${RED}Error: macro updater installation failed.${RST}"; exit 1
        fi
        printf "%b\n" "${RED}The macro updater could not be installed. FreeDi works without it; run this script again to retry.${RST}"
    fi
fi

# The command testers run to send a report (Klipper, FreeDi and system versions, logs, freedi.cfg;
# WLAN passwords and API keys are removed - see system/freedi_report.sh). The script is copied to
# /usr/local/lib/freedi/ and the command runs the copy: Mainsail's "Soft Recovery" resets
# ~/FreeDi to an older state, and a command that pointed into it was gone exactly when the report
# was needed (alpha1, 2026-12-15). bash starts it, so git need not have kept the executable bit.
REPORT_SCRIPT="${FREEDI_DIR}/FreeDiLCD/system/freedi_report.sh"
REPORT_COPY="/usr/local/lib/freedi/freedi_report.sh"
if [ -f "$REPORT_SCRIPT" ]; then
    sudo mkdir -p "$(dirname "$REPORT_COPY")" \
        && sudo cp "$REPORT_SCRIPT" "$REPORT_COPY" \
        && sudo chmod 755 "$REPORT_COPY" \
        && printf '#!/bin/sh\nexec bash "%s" "$@"\n' "$REPORT_COPY" | sudo tee /usr/local/bin/freedi-report >/dev/null \
        && sudo chmod 755 /usr/local/bin/freedi-report \
        || printf "%b\n" "${YLW}Could not create /usr/local/bin/freedi-report (the script is ${REPORT_SCRIPT}).${RST}"
fi

# The command freedi-setup: the first-time setup in a terminal, for people who cannot see the
# display. The script is also run by FreeDi's update steps.
SETUP_COMMAND="${FREEDI_DIR}/FreeDiLCD/system/freedi_setup_command.sh"
if [ -f "$SETUP_COMMAND" ]; then
    sudo sh "$SETUP_COMMAND" "$USER_HOME_DIR" "$FREEDI_DIR" \
        || printf "%b\n" "${YLW}Could not create /usr/local/bin/freedi-setup.${RST}"
fi

echo "Reloading systemd manager configuration..."
sudo systemctl daemon-reload
echo "systemd manager configuration reloaded."
echo "Starting FreeDi service..."
sudo systemctl start FreeDi.service
echo "FreeDi service started!"
if [ "$VM_IMAGE" = true ]; then
    echo "VM image build: installation complete, the caller powers the machine off."
elif [ "$IMAGE_BUILD" = true ]; then
    echo "Image build mode enabled:"

    echo "Halting system for image build finalization..."
    sudo halt
else
    dialog --stdout --title "Reboot required" --backtitle "FreeDi installation" \
           --yes-label "Reboot now" --no-label "Reboot later" \
           --yesno "Installation complete!\n\nA reboot is required for all changes to take effect.\n\nReboot now?" 9 60
    if [ $? -eq 0 ]; then
        echo "Rebooting system..."
        sudo reboot
    else
        clear
        echo "=================================================================================="
        printf "%b\n" "${GRN}Setup complete!${RST}"
        printf "%b\n" "${YLW}Please reboot your system manually for the changes to take effect.${RST}"
        echo "=================================================================================="
    fi
fi
