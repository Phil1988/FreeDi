# Sources of the GPL binaries in this repository

The mainboard and toolhead firmware is Klipper and Katapult, both under the GNU GPL v3, built
from upstream sources. They are unmodified except for the v3 mainboard firmware of Q1 Pro and
Plus4: its changes are listed below and lie as patches beside the binaries. This file names the
exact source and the build settings, as GPLv3 section 6 asks for. There are two folders:

- `mainboard_and_toolhead_firmwares_v3/` - the firmware FreeDi v3 flashes, built for the Klipper
  version of the FreeDi image (first part below);
- `mainboard_and_toolhead_firmwares/` - v2.10's firmware, unchanged, for systems that still run
  FreeDi v2.10 (`legacy_v2/` reads only this folder; second part below).

## FreeDi v3: `mainboard_and_toolhead_firmwares_v3/`

### Source code

| Program | Version | Source |
|---|---|---|
| Klipper | `v0.14.0-8-gf7e0207c` | <https://github.com/Klipper3d/klipper/tree/f7e0207c4e82c1961476874aad070b1dfc76667e> |
| Katapult | `v0.0.1-96-gbc1ecea` | <https://github.com/Arksine/katapult/tree/bc1ecea7f7fb336d067d0eb166a48be920dc7035> |

The sources were changed for the binaries named here, all others are built from the
unmodified source. The patches change `src/stm32/Kconfig`: QIDI's boot loader stays in
place, Katapult starts behind it at 0x08008000 and Klipper at 0x08010000. Apply a patch in
the source tree with `patch -p1` before `make`.

| Patch | Binaries |
|---|---|
| `mainboard_and_toolhead_firmwares_v3/v0.14.0-8/katapult_mainboard_weg2.patch` | `Mainboard_Plus4_Q1_katapult.bin`, `Mainboard_Plus4_Q1_SD.bin` |
| `mainboard_and_toolhead_firmwares_v3/v0.14.0-8/mainboard_weg2_500000.patch` | `Mainboard_Plus4_Q1_klipper_500000.bin`, `Mainboard_Plus4_Q1_SD.bin` |
| `mainboard_and_toolhead_firmwares_v3/v0.14.0-8/mainboard_weg2_250000.patch` | `Mainboard_Plus4_Q1_klipper_250000.bin` |

Compiler: `arm-none-eabi-gcc (15:12.2.rel1-1) 12.2.1 20221205`.

### Build settings

Folder `mainboard_and_toolhead_firmwares_v3/v0.14.0-8/`. Every binary was built with `make olddefconfig` and `make` from the settings file beside it (`<file>.config`, the complete `.config` of that build). `BUILD_INFO.json` there lists the commits, the compiler and every file's sha256.

| File | Program | Board | Models | Settings | sha256 |
|---|---|---|---|---|---|
| `X_4.bin` | Klipper | mainboard | X-Plus3, X-Max3, X-Smart3, Q1 Pro, Plus4 | `X_4.bin.config` | `b20e8299c73ebd3c…` |
| `qd_mcu.bin` | Klipper | mainboard | X-Plus3, X-Max3, X-Smart3, Q1 Pro, Plus4 | `qd_mcu.bin.config` | `b20e8299c73ebd3c…` |
| `Mainboard_MCU_klipper_500000.bin` | Klipper | mainboard | X-Plus3, X-Max3, X-Smart3, Q1 Pro, Plus4 | `Mainboard_MCU_klipper_500000.bin.config` | `b20e8299c73ebd3c…` |
| `Mainboard_MCU_klipper_250000.bin` | Klipper | mainboard | X-Plus3, X-Max3, X-Smart3, Q1 Pro, Plus4 | `Mainboard_MCU_klipper_250000.bin.config` | `949195fd198c1c59…` |
| `Toolhead_X3.uf2` | Klipper | toolhead | X-Plus3, X-Max3, X-Smart3 | `Toolhead_X3.uf2.config` | `3656c35fc507086e…` |
| `Toolhead_X3_katapult.bin` | Klipper | toolhead | X-Plus3, X-Max3, X-Smart3 | `Toolhead_X3_katapult.bin.config` | `80d0a729583793f0…` |
| `Toolhead_Q1_klipper.bin` | Klipper | toolhead | Q1 Pro | `Toolhead_Q1_klipper.bin.config` | `adbe166ff76dbc10…` |
| `Toolhead_Q1_klipper_500000.bin` | Klipper | toolhead | Q1 Pro | `Toolhead_Q1_klipper_500000.bin.config` | `adbe166ff76dbc10…` |
| `Toolhead_Q1_klipper_250000.bin` | Klipper | toolhead | Q1 Pro | `Toolhead_Q1_klipper_250000.bin.config` | `b28dba67f142fe67…` |
| `Toolhead_Plus4_klipper.bin` | Klipper | toolhead | Plus4 | `Toolhead_Plus4_klipper.bin.config` | `77066fd2b92ea6fc…` |
| `Toolhead_Plus4_klipper_500000.bin` | Klipper | toolhead | Plus4 | `Toolhead_Plus4_klipper_500000.bin.config` | `77066fd2b92ea6fc…` |
| `Toolhead_Plus4_klipper_250000.bin` | Klipper | toolhead | Plus4 | `Toolhead_Plus4_klipper_250000.bin.config` | `2491ad6b2bc8af52…` |
| `Toolhead_Q1_katapult.uf2` | Katapult | toolhead | Q1 Pro | `Toolhead_Q1_katapult.uf2.config` | `dbc400323114fddf…` |
| `Toolhead_Q1_katapult_250000.uf2` | Katapult | toolhead | Q1 Pro | `Toolhead_Q1_katapult_250000.uf2.config` | `dbc400323114fddf…` |
| `Toolhead_Q1_katapult_500000.uf2` | Katapult | toolhead | Q1 Pro | `Toolhead_Q1_katapult_500000.uf2.config` | `be874098b6ee65f8…` |
| `Toolhead_Plus4_katapult.bin` | Katapult | toolhead | Plus4 | `Toolhead_Plus4_katapult.bin.config` | `7377ecbd9fd3a2db…` |
| `Toolhead_Plus4_katapult_250000.bin` | Katapult | toolhead | Plus4 | `Toolhead_Plus4_katapult_250000.bin.config` | `7377ecbd9fd3a2db…` |
| `Toolhead_Plus4_katapult_500000.bin` | Katapult | toolhead | Plus4 | `Toolhead_Plus4_katapult_500000.bin.config` | `9cd359ff5bbfef44…` |
| `Mainboard_Plus4_Q1_katapult.bin` | Katapult | mainboard | Q1 Pro, Plus4 | `Mainboard_Plus4_Q1_katapult.bin.config` | `86e311e2d4e17cc7…` |
| `Mainboard_Plus4_Q1_klipper_500000.bin` | Klipper | mainboard | Q1 Pro, Plus4 | `Mainboard_Plus4_Q1_klipper_500000.bin.config` | `225fdd73f4e21ff4…` |
| `Mainboard_Plus4_Q1_klipper_250000.bin` | Klipper | mainboard | Q1 Pro, Plus4 | `Mainboard_Plus4_Q1_klipper_250000.bin.config` | `d22e2b187c72a698…` |
| `Mainboard_Plus4_Q1_SD.bin` | Combined | mainboard | Q1 Pro, Plus4 | `Mainboard_Plus4_Q1_SD.bin.config` | `c99900b5ddfb106d…` |

### Klipper module `auto_z_offset` (Q1 Pro, Plus4)

`klipper_module/qidi_auto_z_offset/auto_z_offset.py` holds two ports of QIDI's auto Z offset and picks one when Klipper loads it, because Klipper's probe interface changed in v0.13.0-679: the port for newer Klipper is taken unchanged from <https://github.com/frap129/qidi_auto_z_offset/tree/8453f4fedc80895155a3af6ce0ad58ea572dad4a> (GNU GPL v3, licence beside it); the port for older Klipper is the module of FreeDi v2.10 (public repository, commit `8dac7c2`), changed in one line so that it also loads on Klipper before v0.13.0-389.

## FreeDi v2.10: `mainboard_and_toolhead_firmwares/v0.13.0-154/`

### Source code

| Program | Version | Source |
|---|---|---|
| Klipper | `v0.13.0-154-g9346ad19` | <https://github.com/Klipper3d/klipper/tree/9346ad1914dc50d12f1e5efe630448bf763d1469> |
| Katapult | `v0.0.1-96-gbc1ecea` | <https://github.com/Arksine/katapult/tree/bc1ecea7f7fb336d067d0eb166a48be920dc7035> |

No changes were made to either. Compiler (from the Klipper data dictionary): gcc
`(15:12.2.rel1-1) 12.2.1 20221205`, binutils `(2.40-2+18+b1) 2.40`.

### Build settings

Built with `make menuconfig` and `make`. The settings below are the ones of the build guide
(<https://freedi-wiki.github.io/pages/installation/advanced-install/os-firmware/>, screenshots
there), cross-checked against the values each Klipper binary carries in its data dictionary
(processor, clock, serial pins, baud rate). The `.config` files of these builds were not kept;
from the next build on they are stored beside the binaries.

#### Klipper

| File | Board | Settings |
|---|---|---|
| `X_4.bin` (X-Max3, X-Plus3, X-Smart3), `qd_mcu.bin` (Q1 Pro, Plus4) | Mainboard | Extra low-level options on; STMicroelectronics STM32; STM32F401; 32KiB bootloader; 8 MHz crystal; Serial on USART1 PA10/PA9; 500000 baud; no GPIO at startup |
| `Toolhead_X3.uf2` (X-Max3, X-Plus3, X-Smart3) | Toolhead | Extra low-level options on; Raspberry Pi RP2040; no bootloader (flashed via BOOTSEL; the file starts with stage 2 for a GENERIC_03H flash chip, CLKDIV 4); USB; no GPIO at startup |
| `Toolhead_Q1_klipper.bin` (Q1 Pro) | Toolhead | Extra low-level options on; Raspberry Pi RP2040/RP235x; rp2040; 16KiB bootloader; UART0 on GPIO0/GPIO1; 500000 baud; step on both edges; no GPIO at startup |
| `Toolhead_Plus4_klipper.bin` (Plus4) | Toolhead | Extra low-level options on; STMicroelectronics STM32; STM32F103; not 10KiB RAM; SWD not disabled; 8KiB bootloader; 8 MHz crystal; Serial on USART1 PB7/PB6; 500000 baud; step on both edges; no GPIO at startup |

#### Katapult

| File | Board | Settings |
|---|---|---|
| `Toolhead_Q1_katapult.uf2` (Q1 Pro) | Toolhead | Raspberry Pi RP2040/RP235x; rp2040; flash chip GENERIC_03H with CLKDIV 4; deployment application, 16KiB bootloader; UART0 on GPIO0/GPIO1; 250000 baud; bootloader entry on double click of reset; no button entry; no status LED |
| `Toolhead_Plus4_katapult.bin` (Plus4) | Toolhead | STMicroelectronics STM32; STM32F103; not 10KiB RAM; SWD not disabled; deployment application, 8KiB bootloader; 8 MHz crystal; Serial on USART1 PB7/PB6; application start offset 8KiB; 250000 baud; bootloader entry on double click of reset; no button entry; no status LED |

## Other binaries

- `mainboard_and_toolhead_firmwares_v3/v0.14.0-8/flash_nuke.uf2` (and its copy in `mainboard_and_toolhead_firmwares/v0.13.0-154/`): Raspberry Pi's flash eraser,
  <https://github.com/raspberrypi/pico-examples> (`flash/nuke`).
- `old_mainboard_and_toolhead_firmwares/`: QIDI's original firmware, unchanged, as QIDI
  shipped it; QIDI publishes its sources at <https://github.com/QIDITECH>.
