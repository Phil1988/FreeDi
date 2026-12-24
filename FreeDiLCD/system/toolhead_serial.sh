#!/bin/bash
# Free /dev/ttyS2 for the toolhead MCU - Q1 Pro and Plus4 only.
#
#   sudo toolhead_serial.sh enable    # Q1 Pro, Plus4: toolhead on /dev/ttyS2
#   sudo toolhead_serial.sh disable   # every other model: leave ttyS2 to Armbian
#   toolhead_serial.sh status         # prints "enabled" or "disabled", needs no root
#
# Why: on the Q1 Pro and the Plus4 the toolhead MCU talks over /dev/ttyS2 (static path in
# printer.cfg, set by the wizard). Armbian's qidi-x6 image starts a login getty on that port
# (/etc/udev/rules.d/99-armbian-serial-getty.rules); the getty and Klipper would then fight over
# the port. The other three models use USB for the toolhead and keep the getty - so this runs
# from the wizard once the model is known, not from the image build.
#
# "mask", not "disable": the getty is pulled in by a udev rule (SYSTEMD_WANTS), which ignores
# "disable" - the Armbian rule says so itself. The udev rule file name and content are the ones
# the v2 install.sh wrote, so a printer set up by v2 is already "enabled" and stays unchanged.
#
# Called by: the v3 wizard (step "toolhead serial", model q1_pro or plus4) via sudo.
# Effect is immediate (the running getty is stopped) and survives reboots.
set -eu

PORT=ttyS2
GETTY="serial-getty@${PORT}.service"
RULE=/etc/udev/rules.d/99-ttyS2.rules
RULE_TEXT='KERNEL=="ttyS2",MODE="0660"'

reload_udev() {
    # udevd is not running in a chroot or container - the rule then takes effect at next boot.
    if command -v udevadm >/dev/null 2>&1; then
        udevadm control --reload-rules 2>/dev/null || true
        udevadm trigger --subsystem-match=tty 2>/dev/null || true
    fi
}

is_masked() {
    [ "$(readlink "/etc/systemd/system/${GETTY}" 2>/dev/null)" = "/dev/null" ]
}

case "${1:-}" in
    enable)
        echo "${RULE_TEXT}" > "${RULE}"
        systemctl stop "${GETTY}" 2>/dev/null || true
        # Without a running systemd (chroot), mask still writes the link; the failing
        # daemon-reload is harmless there - checked below instead of trusting the exit code.
        systemctl mask "${GETTY}" >/dev/null 2>&1 || true
        if ! is_masked; then
            ln -sf /dev/null "/etc/systemd/system/${GETTY}"
        fi
        reload_udev
        echo "ttyS2 enabled for the toolhead (getty masked)"
        ;;
    disable)
        rm -f "${RULE}"
        systemctl unmask "${GETTY}" >/dev/null 2>&1 || true
        if is_masked; then
            rm -f "/etc/systemd/system/${GETTY}"
        fi
        reload_udev
        echo "ttyS2 left to the system (getty unmasked, active after reboot)"
        ;;
    status)
        if is_masked && [ -f "${RULE}" ]; then echo enabled; else echo disabled; fi
        ;;
    *)
        echo "usage: $0 enable|disable|status" >&2
        exit 2
        ;;
esac
