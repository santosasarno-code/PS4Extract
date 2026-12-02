# PS4Extract

A Python/tkinter tool that extracts the files of **PlayStation 4 fake packages (FPKG / backports)** into a game folder
using the same layout as shadPS4 (`CUSAxxxxx\eboot.bin`, `sce_sys\...`). Native engine: decrypts straight out of the
`.pkg`, **no temp folder, no external tools**.

It is a Python port of the extraction logic of the shadPS4 PKG extractor (see Credits).

> **Fake packages only.** The RSA keys used are the public community keys for fake PKGs that shadPS4 also embeds.
> Retail / PSN packages use secret Sony keys; they are detected and refused with a clear message.
> Use this for backups you are entitled to make. This repository contains no game data.

## Requirements (new users start here)
| What | Details |
|---|---|
| Operating system | Windows 10 / 11 (main target). Linux and macOS should also work if Tk is installed (macOS untested). |
| Python | **3.9 or newer** from https://www.python.org/downloads/ . In the installer tick **"Add python.exe to PATH"** and keep **tcl/tk and IDLE** selected (that is tkinter, the GUI library). Developed and tested on Python 3.13; older versions are probably fine but untested. |
| Python library | `cryptography` (>=41). Installed automatically by `PS4Extract.bat` on first run (internet needed once), or `python -m pip install -r requirements.txt`. |
| Keys | **None to supply.** The public fake-package keys are built in (`ps4data.py`). A retail package cannot be opened with them. |
| Disk space | Free space on the output drive for the extracted game. No temp folder is used; the app shows an estimate and warns you. |
| RAM / CPU | Small: a few 4 MB chunks per thread (max 4 threads). |
| Linux only | `sudo apt install python3-tk` first, then `python3 -m pip install -r requirements.txt`. |

If double-clicking the `.bat` closes immediately or says Python is missing, install Python as above and try again.

## Run
1. Double-click `PS4Extract.bat` (or `python ps4extract_gui.py`).
2. Pick the `.pkg` file(s) and an output folder, then **Start extraction**.

## Features
- Modes: game files + `sce_sys` metadata / game files only / `sce_sys` only
- Shows size, package type, title, title ID, version and **region** after you pick a file
- Folder naming like shadPS4: base `CUSAxxxxx`, update alone `CUSAxxxxx-patch`, DLC `CUSAxxxxx\<label>`
- Optional **update package**: extracts the base, then lays the update's files over it. Base and update must have the
  **same region prefix and the same title ID** (strict on purpose; mismatches are blocked in the GUI and in the engine)
- Free-space estimate with a warning, timer, per-file + total progress bars, Reset, dark / light theme, auto threads (max 4)
- Several packages in one run (one update only together with exactly one base); the tool refuses to mix several packages
  in one folder
- Integrity: every zlib-compressed block is checksum-verified while extracting (wrong keys or corruption fail at once);
  the optional **Verify** also compares the output with the file table

### About region
Region comes from the first two letters of the content ID (`UP` USA, `EP` Europe, `JP` Japan, `HP` Asia/Hong Kong,
`KP` Korea). This mapping comes from community documentation, not from the shadPS4 source, so treat it as informational.
Other prefixes are shown as "unknown". The update check compares the prefixes exactly.

## Limits
- Retail / PSN packages: not possible with public keys
- Split packages (`_0.pkg`, `_1.pkg`) and PS5: not supported
- Blocks stored uncompressed have no checksum, so corruption inside them is not detected
- The merge assumes patch packages contain whole changed files; delta patches get a warning
- **Status:** tested only on fake packages generated from the format description (base, update merge, modes, retail refusal,
  corruption cases). **Not yet tested on a real FPKG**, and the GUI was written without being run on a desktop here.
  Please open an issue with the log if something fails.

## Credits and license
- Extraction logic, key chain, entry-name table and key constants are derived from the shadPS4 PKG extractor
  (https://github.com/shadps4-emu/shadPS4), GPL-2.0-or-later. `ps4data.py` was generated from its `keys.h` and `pkg_type.cpp`.
- Because of that, **this project is GPL-2.0-or-later too** (see `LICENSE`).
