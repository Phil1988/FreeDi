Required Notice: Copyright (c) 2024-2026 Phil1988 (C0co), https://github.com/Phil1988

# Licensing of FreeDi

FreeDi has two parts with two licenses:

- **Open parts**: [PolyForm Shield License 1.0.0](LICENSE.md). You may read, change and fix
  them, and send your changes back as a pull request. You may not use them to build a product
  that competes with FreeDi.
- **Core**: [FreeDi Core License 1.0](LICENSE-CORE.md). You may use it unmodified, but you may
  not change, decompile, reuse or sell it.

**Every file that is not listed below as open or under another licence belongs to the core.**
These three files replace the Custom License Agreement of September 2024 from v3.00 on.

**Never published as source:** `host/colpic/colpic_helper.c` and `host/colpic/build.sh` (the
thumbnail conversion) are core and ship only compiled, as `colpic_helper.so`. This holds even if
other files of `host/` become open later.

## Open parts (PolyForm Shield 1.0.0)

These files talk to the printer side, which changes with Klipper, Moonraker and the operating
system. They are open so that anyone can fix them after such an update. Paths are relative to
the folder `FreeDiLCD/` of a release.

| Path | What it does |
|---|---|
| `seitenbau/moonraker.py` | Moonraker client, printer state and actions, system commands (`nmcli`, shutdown, reboot) |
| `bruecke.py` (in the release package; in the repository under `messung/`) | Serial transport between the printer and the display |
| `mmu/commands.py` | G-code sent to Happy Hare (MMU) |
| `mmu/console.py` | Sorting of Klipper console messages from Happy Hare |
| `mmu/model.py` | Happy Hare status, configuration and box objects as FreeDi reads them |
| `install.sh`, `uninstall.sh` (in the release package; in the repository under `werkzeuge/beta/`) | Installation and removal |
| `start.py` (in the release package; in the repository under `release/files/FreeDiLCD/`) | Entry point of the service: starts v3, or the bundled v2.10 on an old operating system |
| `requirements-v3.txt` (at the root of a release, beside `FreeDiLCD/`; in the repository under `release/files/`) | Python packages v3 needs on the printer |
| `VERSION` (in the release package, written by the release build; in the repository under `release/files/FreeDiLCD/`) | Version of the release; the update steps run once per version |
| `system/toolhead_serial.sh` (in the release package; in the repository under `release/files/`) | Frees `/dev/ttyS2` for the toolhead on the Q1 Pro and the Plus4 (masks Armbian's login getty) |
| `system/freedi_setup_command.sh` (in the release package; in the repository under `release/files/`) | Creates the command `freedi-setup` |
| `system/freedi_report.sh` (in the release package; in the repository under `release/files/`) | `freedi-report`: collects the files a developer needs to look at a problem, with passwords and keys removed |

## Third-party material

| Path | Licence |
|---|---|
| `schriften/LiberationSans-Regular.ttf` | SIL Open Font License 1.1, see `schriften/LICENSE_LiberationSans` |
| `schriften/FreeDiSans-Regular.ttf` (Liberation Sans renamed, the source of the display firmware fonts - "Liberation" is a Reserved Font Name) | SIL Open Font License 1.1, see `schriften/LICENSE_LiberationSans` |
| Icons in the images and in `fonts/FreeDiIcons_*.zi` | Material Design Icons by Pictogrammers, see `LICENSE_mdi` |
| `schriften/LiberationSans-Bold.ttf`, the baked text in the images (all skins) | SIL Open Font License 1.1, see `schriften/LICENSE_LiberationSans` |
| `host/colpic/stb_*.h` (repository): stb_image and stb_image_write (Sean Barrett), stb_image_resize2 (Jeff Roberts, Jorge L Rodriguez). In a release they are compiled into colpic_helper.so, the thumbnail conversion of the core | Public domain (Unlicense) or MIT, at your choice; the licence texts are at the end of each header |

**Programs FreeDi runs, not part of FreeDi.** To flash the mainboard and the toolhead, FreeDi
starts tools that come with Klipper on the printer, unchanged and as separate processes: the
console `klippy/console.py` (sends the MCU reset), `lib/rp2040_flash` and `make`, plus
`helpers/hid-flash`. FreeDi contains no Klipper code and imports none; these tools keep their
own licences.

## Outside `FreeDiLCD/`

Paths relative to the root of a release.

| Path | Licence |
|---|---|
| `klipper_module/freedi.py` | GNU GPL v3, like Klipper: the module that registers the `[freedi]` section runs inside the Klippy process. Only this file; nothing else of FreeDi is under the GPL |
| `legacy_v2/` | FreeDi Core License 1.0 (FreeDi v2.10, started on an old operating system) |
| `klipper_module/freedi_hall_filament_width_sensor.py` | Third-party material: GNU GPL v3, Mustafa YILDIZ, modified by Phil1988: the filament sensor module of FreeDi v2.01 to v2.08, shipped unchanged for printers whose `printer.cfg` still loads it |
| `klipper_module/qidi_auto_z_offset/` | Third-party material: GNU GPL v3, Joe Maples (frap129), see `klipper_module/qidi_auto_z_offset/LICENSE`. Not part of FreeDi |

## Name and logo

The name "FreeDi" and its logos are not licensed under either license. A modified version must
not be published under the FreeDi name without written permission.

## Contributions

Pull requests to the open parts are welcome. By submitting a contribution you confirm that you
wrote it yourself, and you grant Phil1988 (C0co) a perpetual, worldwide, irrevocable,
royalty-free licence to use, change and distribute it under any terms, including the FreeDi
Core License. This lets a fix move into the core when that is where it belongs.

## Bug reports

Bug reports are handled for official FreeDi releases only. Please state which release you
installed.
