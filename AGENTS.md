# AGENTS.md - project context & handoff

Linux control stack for the XMG Oasis external liquid cooler. This file is the handoff:
what the thing is, how it works, and what's left. `CLAUDE.md` points here.

## Hardware & protocol

The cooler is a **Uniwill LCT2100x** BLE module (Oasis 1 = `LCT21001`, Oasis 2 =
`LCT22002`; same family as TUXEDO Aquaris). It advertises as `CoolingSystem LCT2200x`.
On the dev machine its address is `CA:73:7A:B4:27:D2` (a static random BLE address, stable
across reboots) - the daemon connects by that address, so it never scans.

It speaks **Bluetooth LE Nordic UART**. Write characteristic
`6e400002-b5a3-f393-e0a9-e50e24dcca9e`. Every command is 8 bytes:
`[0xFE, cmd, on/off, p1, p2, p3, p4, 0xEF]`.

- `0x1A` **System Enable** - `FE 1A 01 00 00 00 00 EF`. **Critical**: the fans stay dead
  until this is sent after connect. The pump works without it, so a missing enable looks
  like "fan broken." The daemon sends it on every connect (`Cooler.ensure_connected`).
- `0x1B` **Fan** - `FE 1B 01 <duty 0-100> 00 00 00 EF`.
- `0x1C` **Pump** - `FE 1C 01 <duty=60> <volt-code> 00 00 EF`. Voltage is 4 discrete
  levels; codes: `11V=0, 12V=1, 7V=2, 8V=3` (`VOLTAGE_CODE`).
- `0x1E` **Head LED** - `FE 1E 01 R G B <mode> EF`. modes: static 0, breathe 1, rainbow 2,
  breathe-rainbow 3. No brightness byte - brightness = scaling RGB.
- Use **acked writes** (`response=True`); back-to-back write-without-response drops packets.

Protocol source: Chocapikk's reverse-engineering gist (linked in README). "Pairing" is a
misnomer - there is no bonding, just an LE scan for the name then a GATT connect.

## Architecture

Three standalone programs, no shared imports. Config + telemetry live under
`~/.config/watercooler/` (override with `WATERCOOLER_CONF_DIR`).

- **`wc-daemon.py`** - the controller. systemd user service, single BLE owner.
  - `TierController` - EMA-smoothed temp (`smoothing`) + asymmetric hysteresis
    (`hysteresis` C: ramp up immediately, cool down only past the margin) selects the
    active curve **point** (index).
  - `compute_state(curve, point)` -> `(fan, voltage, duty, rgb, led_mode, on)` from that
    point. Modes: auto = point; `max` = fan 100 / 12V / duty 100 and LED pinned to the
    hottest point; `manual` = top-level `fan`/`voltage`/`duty`; `off` = 0/0/0. LED
    color/brightness come from the point when `led.source == "temp"`, else fixed manual.
  - On a state change: if `glide` (default on) and both old/new are static+on,
    `Cooler.glide` ramps fan, pump duty and RGB over ~0.4s and snaps voltage; otherwise it
    sets directly. So on a tier crossing all five params move to the new point together.
    Pump has 4 discrete voltage taps (7/8/11/12V, gap 8->11) plus a 0-100 duty (the smooth
    lever). On slider release the daemon snaps the EMA to the real temp (no crawl up).
  - Tracks `x86_pkg_temp` (CPU package = `sensors` "Package id 0").
  - Telemetry CSV `telemetry.csv` each poll (auto only): `ts,temp,temp_ema,load1,cpu,
    mode,fan,voltage,led`. `cpu` = aggregate `/proc/stat` busy% over the interval.
    Capped at 20k rows; archives to `.bak` on header/schema change.
  - **Sim override**: reads `~/.config/watercooler/override` (a temperature) written by
    the GUI while its slider is dragged; drives hardware from it (smoothing/hysteresis
    bypassed, 1s poll) and auto-expires after `OVERRIDE_STALE_S` = 10s.
  - Cost: ~0.1% CPU average, ~28 MB RSS. Each poll is one sysfs read + one /proc/stat
    read; BLE writes only on change.
- **`watercooler-gui.py`** - PySide6/QtCharts editor. Draggable fan curve + brightness
  curve overlaid (dots colored by LED color via `QXYSeries.setPointConfiguration`), a
  table (temp/fan/pump-V/color/bright%), the LED panel (on/source/effect/manual color/
  manual brightness + the **Glide** toggle), hysteresis/smoothing fields, a live-temp
  marker, and the **simulate slider** (follows live temp when idle - paused on hover/
  focus; dragging writes the override to drive the cooler; reverts on release). Writes
  `curve.json` + `override` only, never BLE. Icon `icon.svg`.
- **`wc-telemetry.py`** - stdlib CSV analyzer. `./wc-telemetry.py [csv] [--curve curve.json]`.
- **`tests/test_daemon.py`** - pytest over the pure logic (frame encoding, tier/hysteresis,
  compute_state, glide/fade math, telemetry). `./.venv/bin/python -m pytest tests/`.

## curve.json schema

```json
{
  "address": "CA:73:7A:B4:27:D2", "interval": 5,
  "mode": "auto",                       // auto | max | off | manual
  "hysteresis": 4, "smoothing": 0.4, "glide": true,
  "points": [ {"temp":50,"fan":25,"voltage":7,"color":"#1e78ff","brightness":10}, ... ],
  "led": { "on": true, "source": "temp", "mode": "static", "hex": "#00ffff", "brightness": 100 }
}
```

`led.source`: `temp` = color+brightness from the active point; `manual` = fixed hex+brightness.
Default palette is a thermal ramp (no green): icy blue -> red -> orange -> yellow.

## Gotchas

- **One BLE connection only.** Don't run this alongside TCC's cooler tab or the anvme CLI -
  they fight for the connection. TCC's discovery loop also wedges the Intel controller into
  a stuck classic INQUIRY (`hci0 0x0402 -16`); connecting by address is immune, but keep
  TCC's cooler tab closed. If scans stop returning anything: `sudo hciconfig hci0 reset`.
- After a firmware flash the BLE address can change; update `curve.json`.
- The GUI needs PySide6, which has `cp310-abi3` wheels (runs on Python 3.14, which has no
  tkinter).

## State / findings (2026-07-31)

- Works end to end: daemon + unit + GUI + telemetry + tests (43 passing).
- The dev machine runs cold: two CPU-load runs both peaked ~77-79C only, spent >75% of the
  time under 50C, and never touched the 80/90C tiers. **TODO**: recenter the default points
  into ~45-78C; the 80C/90C points are dead weight here.
- Flapping is at the **low** boundaries (50C, 65C) under bursty load (~100 crossings each).
  Widen `hysteresis` or lower `smoothing` to calm it.
- Repo just split out of the old anvme clone at `~/Projects/watercooler-xmg-neo-linux`
  (can be deleted). Fresh git history. Not yet pushed to a remote.

## Conventions

- Tests before calling daemon changes done.
- `install.sh` is persistent bash: keep `shellcheck` + `shfmt` clean.
- Worktrees under `~/Projects/watercooler/<tree>`.
