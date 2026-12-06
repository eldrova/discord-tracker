# Third-party notices

The release zips include two helper programs for the optional DPI bypass, plus a strategy list. They are
separate programs, started as child processes. They are renamed with a `dt-` prefix so that other tools that kill
`ciadpi` / `sing-box` by name leave Discord Tracker's copies alone.

## ciadpi (ByeDPI): `dpi/dt-ciadpi(.exe)`
- Project: https://github.com/hufrea/byedpi
- License: MIT. Copyright (c) hufrea and contributors.
- The binaries come from the DPIscord bundles (Windows x64, macOS arm64), which build ByeDPI from source.

## sing-box 1.12.25: `dpi/dt-sing-box(.exe)`
- Project: https://github.com/SagerNet/sing-box
- License: GNU General Public License v3.0 or later. Copyright (C) 2022 by nekohasekai.
  Full text: https://github.com/SagerNet/sing-box/blob/v1.12.25/LICENSE
- Corresponding source: https://github.com/SagerNet/sing-box/tree/v1.12.25
- The binary is unmodified. Discord Tracker is not affiliated with or endorsed by the sing-box project.

## DPIscord: `dpi/strategies.txt`, and how the two programs are wired together
- Project: https://github.com/alimali54/DPIscord
- The strategy list and the macOS ciadpi build come from DPIscord, with thanks. DPIscord does not state a license.
  If you are its author and want them removed or credited differently, please open an issue.
