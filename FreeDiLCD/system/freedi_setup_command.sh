#!/bin/sh
# freedi_setup_command.sh <home of the printer user> <FreeDi folder> - create the command
# freedi-setup: the first-time setup in a terminal for people who cannot see the display
# (host/terminal_setup.py). Run as root by install.sh and by the update steps
# (host/update.py), so an updated printer gets it too. Safe to run again.
# The command needs root like FreeDi.service; sudo asks for the password if it has to.
set -eu

TARGET="${FREEDI_SETUP_TARGET:-/usr/local/bin/freedi-setup}"
printf '#!/bin/sh\nexec sudo "%s/klippy-env/bin/python3" "%s/FreeDiLCD/start.py" --setup\n' \
    "$1" "$2" > "$TARGET"
chmod 755 "$TARGET"
