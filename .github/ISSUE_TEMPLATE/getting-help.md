---
name: Getting help
about: Get help with installing or using FreeDi
title: "[Help]"
labels: ''
assignees: ''

---

If you are facing issues (especially during the first installation), please share important information to let me understand your current status.

**Your printer (please fill in)**

- Printer model (X-Smart 3, X-Plus 3, X-Max 3, Q1 Pro, Plus4):
- FreeDi version (Info page on the display):
- QIDI Box (yes / no):

**Please attach a FreeDi report**

1. Log in with SSH: `ssh mks@<printer address>`
2. Run `freedi-report` (command not found? Run `bash ~/FreeDi/FreeDiLCD/system/freedi_report.sh`)
3. After about half a minute it names one file, `freedi-report-….tar.gz`, in the home folder of `mks`. Copy it to your PC (WinSCP or `scp`) and attach it here.

More help: [Report a problem](https://freedi-wiki.github.io/pages/v3/report-a-problem/)

The script removes Wi-Fi passwords, the API key and values that look like a password or token. It adds no G-code files and no photos. It does contain logs, network names and IP addresses, and logs can quote file names and your printer configuration. **Issues are public:** you can unpack the file and look into it before you attach it.

If SSH does not work, tell us what the display shows and what the LEDs do.

**Tell us**

- How did you install it? (full image, on your own, ...)
- What have you done? (step by step)
- What messages did you get? (command line, display, Mainsail)

**Anything you think is helpful for me to understand your problem and how you got there :)**
