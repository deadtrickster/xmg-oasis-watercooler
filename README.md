# XMG Oasis Watercooler (Linux)

Linux control for the XMG Oasis external liquid cooler (Uniwill `LCT21001` / `LCT22002`,
also sold as TUXEDO Aquaris and other rebrands). Fan, pump, and head-LED driven by a
temperature curve, with a GUI to edit it.

![GUI](assets/demo.gif)

## What it is

- **`wc-daemon.py`** - a systemd user service. Owns the single BLE connection (Nordic
  UART), connects by fixed address so it never scans, and reads
  `~/.config/watercooler/curve.json`. It drives fan %, pump voltage, pump duty %, and the
  head LED off the CPU package temperature. Tier + hysteresis pick the target point (robust
  within an interval); on a tier change all five params - fan, pump voltage, pump duty, LED
  color, LED brightness - glide to the new point instead of jumping. Modes: `auto` (follow
  the curve), `max` (everything flat out), `manual` (fixed fan/V/duty), `off`. Writes a
  rolling telemetry CSV for tuning.
- **`watercooler-gui.py`** - a PySide6 editor with a parametric-EQ view: fan, pump duty,
  brightness and pump voltage as translucent draggable bands with a per-point color per
  point, plus live fan and pump gauges flanking the points table. Scrub a simulate slider
  and the whole thing previews (and can drive) the cooler at any temperature. The GUI only
  writes `curve.json`; the daemon applies it within one poll, so the two never fight over
  the connection.
- **`wc-telemetry.py`** - a stdlib-only analyzer for the telemetry CSV: temperature
  distribution, time per fan tier, and boundary flapping.
- **`wc-find.py`** - scans nearby BLE devices and probes each one for the cooler's
  Nordic UART. On a hit it writes the MAC into `~/.config/watercooler/curve.json`.
  Use this when the daemon logs `Device with address … was not found` (firmware
  flash can change the address). Do not pair the cooler in system Bluetooth settings.

## Install

    ./install.sh

Creates a venv, installs deps, copies the icon, launcher, and systemd user unit (with
paths pointing at this checkout), and enables the service.

    systemctl --user {start,stop,restart} watercooler   # control
    journalctl --user -u watercooler -f                 # logs

Launch the editor from **Watercooler Curve** in the app menu.

If the daemon cannot find the cooler, turn the Oasis on (fans/LEDs running), close
TCC's cooler tab, then:

    ./.venv/bin/python wc-find.py

That stops `watercooler.service` for the scan, writes `"address"` into
`~/.config/watercooler/curve.json`, and starts the daemon again. `--dry-run` probes
without writing; `--accept-name` accepts a `CoolingSystem` / `LCT…` name plus Nordic
UART if the firmware query stays silent.

## Requirements

Python 3.10+, BlueZ, and a working user Bluetooth stack. Runtime deps: `bleak`,
`dbus-fast`, `PySide6` (see `requirements.txt`). Built and run on Ubuntu / KDE Wayland
with Python 3.14. Only one client may hold the cooler's BLE connection at a time, so don't
run this alongside another tool that talks to the cooler.

## Tests

    ./.venv/bin/python -m pytest tests/

## Credits

- BLE protocol reverse-engineered by **Chocapikk** -
  <https://gist.github.com/Chocapikk/0baa8e68b87f8ed0873c39504184ebc6>
- Started from **anvme/watercooler-xmg-neo-linux** (the bleak scan/connect approach and
  the device model list).
- Also referenced: `tomups/watercooler-manager`, `SnHaku/LPPController`.

## License

MIT - see `LICENSE`.
