---
name: Bug report
about: Create a report to help me improve
title: "[Bug]"
labels: ''
assignees: Phil1988

---

<!-- Please attach a FreeDi report. It is the fastest way to find the problem. -->

**How to make the FreeDi report**

1. Right after the problem, before you restart if possible, log in with SSH: `ssh mks@<printer address>`
2. Run `freedi-report` (command not found? Run `bash ~/FreeDi/FreeDiLCD/system/freedi_report.sh`)
3. After about half a minute it names one file, `freedi-report-….tar.gz`, in the home folder of `mks`. Copy it to your PC (WinSCP or `scp`) and attach it here.

More help: [Report a problem](https://freedi-wiki.github.io/pages/v3/report-a-problem/)

The script removes Wi-Fi passwords, the API key and values that look like a password or token. It adds no G-code files and no photos. It does contain logs, network names and IP addresses, and logs can quote file names and your printer configuration. **Issues are public:** you can unpack the file and look into it before you attach it.

**Your printer (please fill in)**

- Printer model (X-Smart 3, X-Plus 3, X-Max 3, Q1 Pro, Plus4):
- FreeDi version (Info page on the display):
- QIDI Box (yes / no):
- Installed from (FreeDi image / own system):

**What happened**

- What I did (which page, which button, in which order):
- What I expected:
- What happened:
- Date and time, so we find it in the log:

**Photo of the screen or video**
If applicable, add a photo of the display (a phone photo is fine). A short video helps when something is slow or flickers.
