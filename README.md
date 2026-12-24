# FreeDi
**Open Mainline Klipper for QIDI Printers**

Transform your QIDI printer with FreeDi - built on open Armbian OS, official Klipper, custom display firmware, and cutting-edge features. Stay current, stay secure, unlock your printer's full potential.

<p align="center">
  <img src="https://github.com/user-attachments/assets/745a7b53-ab59-433f-a441-291efb53926c" alt="unlock">
</p>

---

## 📖 Documentation

> **The FreeDi Wiki has moved!**
> 
> 🌐 **[freedi-wiki.github.io](https://freedi-wiki.github.io/)** — Installation guides, configuration, troubleshooting and more.

---

## 💡 What Is FreeDi?

FreeDi is a complete firmware ecosystem for QIDI printers that replaces the outdated stock system with modern, open-source components:

- **Open Foundation**: Armbian OS + official mainline Klipper (unmodified)
- **Custom Display**: Lightning-fast LCD firmware built for production use
- **Seamless Integration**: Optimized communication layer between Klipper and display
- **Latest Software**: Klipper 0.13.0+, Moonraker 0.9.3+, Mainsail 2.14+, KIAUH support
- **OTA Updates**: Update everything in ~4 minutes - no USB drives, no hassle

### Why Users Switch to FreeDi

- **Full Klipper Ecosystem Access**: Use modern plugins like Cartographer, Beacon, Shake&Tune, Spoolman without compatibility issues
- **More Storage**: ~2.6GB free space vs. stock's ~500MB - never run out of room for gcode files
- **Security Compliant**: Passes security tests that stock firmware fails - critical for professional environments
- **Actually Updated**: Stock systems run OS and Klipper versions up to 4 years old with no update path
- **No More Stock Bugs**: Eliminate nozzle crashes, bed slamming, missing thumbnails, and "SYSTEM STARTS ABNORMALLY" errors

<p align="center">
  <img src="https://github.com/user-attachments/assets/a98c5b18-c3e9-48b0-a21b-7799c58e283e" alt="animated_menu" width="45%">
  <img src="https://github.com/Phil1988/FreeDi/blob/master/animation.gif" alt="animated_menu" width="45%">
</p>

<p align="center">
  <img src="https://github.com/user-attachments/assets/ede5aa17-d846-4368-9d28-f3c54d67b8fa" alt="thumbnails" width="45%">
  <img src="https://github.com/user-attachments/assets/e8a632de-2093-47ba-9bf1-003bb99845d6" alt="thumbnails" width="45%">
</p>

---

## 🖨️ Supported Printers

- QIDI X-Max 3
- QIDI X-Plus 3
- QIDI X-Smart 3
- QIDI Q1 Pro
- QIDI Plus 4

---

## ❤️ Support This Project

If FreeDi has improved your printing experience, consider supporting development:

[![ko-fi](https://ko-fi.com/img/githubbutton_sm.svg)](https://ko-fi.com/B0B4V3TJ6)

You can also help by giving this repo a ⭐, sharing it with other QIDI users, providing feedback, or contributing improvements!

---

## 🛠️ Contributing

FreeDi thrives on community input. Have ideas, feature requests, or improvements? Open an issue or submit a pull request. Help spread the word so every QIDI user can make an informed choice about their firmware.

---

## ⚠️ Important Information

**This is a hobby project - use at your own risk.** I've tested extensively (1,000+ LCD flashes), but I can't cover every scenario. Please report issues on GitHub, not to QIDI support - modifications may void your warranty. You can always revert to stock using QIDI's recovery image and official .tft firmware.

## 📜 License

FreeDi is not open source in the OSI sense. From v3.00 on it has two parts:

- **Open parts** - the printer side (Moonraker client, serial bridge, Happy Hare commands,
  start and update scripts): [PolyForm Shield 1.0.0](LICENSE.md). You may read, change and fix
  them and send pull requests. You may not use them to build a competing product.
- **Core** - the display user interface, page data, images and display firmware:
  [FreeDi Core License 1.0](LICENSE-CORE.md). Free to use, also for paid print jobs; no changes,
  no decompiling, no reselling.

Which file belongs where: [LICENSING.md](LICENSING.md). `klipper_module/freedi.py` is GPLv3,
like Klipper; `klipper_module/qidi_auto_z_offset/` is third-party GPLv3 code by Joe Maples.
The Klipper and Katapult firmware for mainboard and toolhead is GPLv3 too; sources and build
settings in [SOURCES.md](SOURCES.md).
Third-party fonts and icons keep their own licences (SIL OFL 1.1, Apache 2.0).
The name "FreeDi" and its logo are not licensed.

QIDI, X-Max 3, Klipper, Happy Hare, Mainsail and Armbian are trademarks of their respective owners; FreeDi is not affiliated with them. Where a text names the printer, it says "FreeDi for the QIDI X-Max 3", never a product name.

Releases up to v2.10 stay under the 2024 Custom License Agreement.

## ⚠️ Mainsail: do not use "Soft Recovery" or "Hard Recovery" for FreeDi

The Update Manager in Mainsail may show FreeDi as "invalid" or "dirty". Leave it alone. **Soft
Recovery and Hard Recovery reset `~/FreeDi` to the last public state.** While v3.00 is not
published, that is an older FreeDi (v2.10). The old Klipper module comes back, Klippy stops
with `Option '...' is not valid in section 'freedi'`, and the printer shows "Printer is halted".
Updates for FreeDi come with the FreeDi releases, not from the Update Manager.
If it has happened: send us a report (`freedi-report`, see `SEND_A_REPORT.md`) before you change
anything else.

---

**Together, let's unlock the full potential of your printer!** 🎉

For complete documentation, visit the **[FreeDi Wiki](https://freedi-wiki.github.io/)**.
