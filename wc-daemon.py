#!/usr/bin/env python3
"""Curve-based auto controller for the XMG Oasis (LCT21001/LCT22002) watercooler.

Standalone: owns its own BLE client (Nordic UART), connects by fixed address so
it never scans - immune to the classic-INQUIRY wedge that TCC's discovery causes.
Reads ~/.config/watercooler/curve.json and re-applies on file change (mtime).

Single BLE owner: do not run alongside another client holding the cooler
connection (TCC's cooler tab, the watercooler.py CLI, or the GUI's own connect).
The GUI only edits curve.json; this daemon applies it.
"""
import os
import time
import json
import signal
import asyncio
import logging

from bleak import BleakClient

log = logging.getLogger("wc-daemon")

CONF_DIR = os.environ.get("WATERCOOLER_CONF_DIR", os.path.expanduser("~/.config/watercooler"))
CURVE_PATH = os.path.join(CONF_DIR, "curve.json")
TELEMETRY_PATH = os.path.join(CONF_DIR, "telemetry.csv")
TELEMETRY_MAX_ROWS = 20000
OVERRIDE_PATH = os.path.join(CONF_DIR, "override")
OVERRIDE_STALE_S = 10  # ignore a sim override older than this: 10s after the last slider
# touch (or GUI close) the daemon reverts to the real CPU temp, even if the window is left open

CHAR_TX = "6e400002-b5a3-f393-e0a9-e50e24dcca9e"

# command opcodes (verified against the reverse-engineered LCT2100x BLE protocol)
CMD_SYSTEM_MODE = 0x19
CMD_ENABLE = 0x1A  # System Enable - the fans stay dead until this is sent
CMD_FAN = 0x1B
CMD_PUMP = 0x1C
CMD_LED_HEAD = 0x1E  # head LED: FE 1E on R G B mode EF (brightness = scale RGB, no byte for it)

# pump voltage label -> device code (PumpVoltage enum: V11=0x00 V12=0x01 V7=0x02 V8=0x03)
VOLTAGE_CODE = {7: 0x02, 8: 0x03, 11: 0x00, 12: 0x01}

LED_MODES = {"static": 0, "breathe": 1, "rainbow": 2, "breathe-rainbow": 3}
GLIDE_STEPS = 14
GLIDE_DELAY = 0.03  # ~0.4s to move all four params along the curve on a point change

DEFAULT_CURVE = {
    "address": "CA:73:7A:B4:27:D2",
    "interval": 5,
    "mode": "auto",
    "points": [  # thermal ramp, no green: icy blue -> red -> orange -> yellow (-> white at 100C)
        {"temp": 50, "fan": 25, "voltage": 7, "duty": 60, "color": "#1e78ff", "brightness": 20},
        {"temp": 65, "fan": 50, "voltage": 8, "duty": 75, "color": "#ff2000", "brightness": 45},
        {"temp": 80, "fan": 75, "voltage": 11, "duty": 90, "color": "#ff8800", "brightness": 70},
        {"temp": 90, "fan": 100, "voltage": 12, "duty": 100, "color": "#ffe000", "brightness": 100},
    ],
    # led.source "temp": color + brightness are the active tier point's (glided on point
    # change); "manual": fixed hex + brightness.
    "led": {"on": True, "source": "temp", "mode": "static", "hex": "#00ffff", "brightness": 100},
    "hysteresis": 4,   # C below a boundary before stepping down a tier (ramp up is immediate)
    "smoothing": 0.4,  # EMA weight on the newest temp sample (lower = smoother)
    "glide": True,     # on a tier change, move all four params along the curve to the new point
}


def frame(cmd, payload):
    return bytearray([0xFE, cmd] + list(payload) + [0xEF])


def read_curve():
    """Load curve.json, falling back to defaults for any missing field."""
    try:
        with open(CURVE_PATH) as f:
            data = json.load(f)
    except (IOError, json.JSONDecodeError):
        return DEFAULT_CURVE
    out = dict(DEFAULT_CURVE)
    out.update(data)
    if not out.get("points"):
        out["points"] = DEFAULT_CURVE["points"]
    return out


def curve_mtime():
    try:
        return os.path.getmtime(CURVE_PATH)
    except OSError:
        return 0.0


def read_cpu_temp():
    """Highest relevant CPU temp in C from /sys/class/thermal, or None."""
    base = "/sys/class/thermal"
    if not os.path.isdir(base):
        return None
    temps = []
    for entry in os.listdir(base):
        if not entry.startswith("thermal_zone"):
            continue
        try:
            with open(os.path.join(base, entry, "type")) as f:
                zone = f.read().strip().lower()
            with open(os.path.join(base, entry, "temp")) as f:
                t = int(f.read().strip()) / 1000.0
            if t > 0:
                temps.append((zone, t))
        except (IOError, ValueError):
            continue
    if not temps:
        return None
    for keyword in ("pkg", "cpu", "core", "soc"):
        for zone, t in temps:
            if keyword in zone:
                return t
    return max(t for _, t in temps)


def read_override():
    """Sim temperature written by the GUI while its slider is being dragged, or None.
    Auto-expires after OVERRIDE_STALE_S so a forgotten-open or crashed GUI reverts to auto."""
    try:
        if time.time() - os.path.getmtime(OVERRIDE_PATH) > OVERRIDE_STALE_S:
            return None
        with open(OVERRIDE_PATH) as f:
            return float(f.read().strip())
    except (IOError, OSError, ValueError):
        return None


def _read_cpu_stat():
    """(total_jiffies, idle_jiffies) from the aggregate cpu line of /proc/stat."""
    with open("/proc/stat") as f:
        vals = list(map(int, f.readline().split()[1:]))
    idle = vals[3] + (vals[4] if len(vals) > 4 else 0)  # idle + iowait
    return sum(vals), idle


class CpuMeter:
    """Aggregate CPU busy% over the interval between successive reads (all cores)."""

    def __init__(self):
        self.prev = None

    def usage(self):
        try:
            total, idle = _read_cpu_stat()
        except (IOError, ValueError, IndexError):
            return 0.0
        prev = self.prev
        self.prev = (total, idle)
        if prev is None:
            return 0.0
        dt, di = total - prev[0], idle - prev[1]
        return 100.0 * (dt - di) / dt if dt > 0 else 0.0


def tier_point(temp, points):
    """The active curve point for temp: first point whose temp exceeds the
    reading; above all points -> the last (hottest) point."""
    ordered = sorted(points, key=lambda p: p["temp"])
    for p in ordered:
        if temp < p["temp"]:
            return p
    return ordered[-1]


def tier_for_temp(temp, points):
    p = tier_point(temp, points)
    return int(p["fan"]), int(p["voltage"])


def target_for(curve, temp):
    """Resolve the target (fan, voltage) for the mode + temp. auto uses the
    hysteresis tier; the loop then glides the fan smoothly toward this target."""
    mode = curve.get("mode", "auto")
    if mode == "off":
        return None
    if mode == "max":
        return 90, 12
    if mode == "manual":
        return int(curve.get("fan", 50)), int(curve.get("voltage", 8))
    return tier_for_temp(temp, curve["points"])


def _scale_hex(hexv, brightness):
    h = str(hexv).lstrip("#")
    r, g, b = int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16)
    br = max(0, min(100, int(brightness)))
    return r * br // 100, g * br // 100, b * br // 100


def _lerp_hex(c1, c2, f):
    a, b = c1.lstrip("#"), c2.lstrip("#")
    ch = [(int(a[i:i + 2], 16), int(b[i:i + 2], 16)) for i in (0, 2, 4)]
    return "#" + "".join("%02x" % round(x + (y - x) * f) for x, y in ch)


def fade_steps(old_rgb, new_rgb, steps):
    """RGB tuples stepping linearly from old (exclusive) to new (inclusive)."""
    return [tuple(round(old_rgb[k] + (new_rgb[k] - old_rgb[k]) * i / steps) for k in range(3))
            for i in range(1, steps + 1)]


def _bracket(pts, temp):
    """The two curve points bracketing temp, plus the 0..1 fraction between them.
    Below the coldest / above the hottest clamps to that single point (frac 0)."""
    if temp <= pts[0]["temp"]:
        return pts[0], pts[0], 0.0
    if temp >= pts[-1]["temp"]:
        return pts[-1], pts[-1], 0.0
    for a, b in zip(pts, pts[1:]):
        if a["temp"] <= temp <= b["temp"]:
            span = b["temp"] - a["temp"]
            return a, b, ((temp - a["temp"]) / span if span else 0.0)
    return pts[-1], pts[-1], 0.0


LED_LOW_TEMP = 0
LED_HIGH_TEMP = 100
LED_HIGH_COLOR = "#ffffff"


def _led_anchors(base):
    """Extend the LED curve with implicit endpoints so color/brightness extrapolate
    instead of clamping: a low anchor at 0C (brightness 0, keeps the first point's hue,
    so it fades to off when cold) and a high anchor at 100C (brightness 100, white, so it
    washes to full white when very hot). If a real endpoint already sits at 0/100 it wins."""
    pts = list(base)
    if pts[0]["temp"] > LED_LOW_TEMP:
        pts = [{"temp": LED_LOW_TEMP, "color": pts[0].get("color", "#00ffff"), "brightness": 0}] + pts
    if pts[-1]["temp"] < LED_HIGH_TEMP:
        pts = pts + [{"temp": LED_HIGH_TEMP, "color": LED_HIGH_COLOR, "brightness": 100}]
    return pts


def temp_color(curve, temp):
    """Color along the anchor-extended LED curve (extrapolates past the endpoints)."""
    base = sorted(curve.get("points", []), key=lambda p: p["temp"])
    if not base:
        return "#00ffff"
    a, b, f = _bracket(_led_anchors(base), temp)
    return _lerp_hex(a.get("color", "#00ffff"), b.get("color", "#00ffff"), f)


def temp_brightness(curve, temp):
    """Brightness along the anchor-extended LED curve (fades to 0 cold, 100 at 100C)."""
    base = sorted(curve.get("points", []), key=lambda p: p["temp"])
    if not base:
        return 100
    a, b, f = _bracket(_led_anchors(base), temp)
    ba, bb = int(a.get("brightness", 100)), int(b.get("brightness", 100))
    return int(round(ba + (bb - ba) * f))


def resolve_led(curve, point, temp=None):
    """Head-LED payload + display hex + applied brightness for the current config.
    source 'temp': color and brightness come from the curve points - interpolated by
    temperature when led.gradient (point density sets the resolution), else the active
    (hysteresis) point stepwise. source 'manual': fixed led.hex + led.brightness.
    Returns (payload_tuple, display_hex, brightness); display_hex is None when off."""
    led = curve.get("led", {})
    if not led.get("on", True):
        return (0x00, 0, 0, 0, 0), None, 0
    mode = LED_MODES.get(led.get("mode", "static"), 0)
    if led.get("source", "manual") == "temp":
        if led.get("gradient", True) and temp is not None:
            hexv = temp_color(curve, temp)
            brightness = temp_brightness(curve, temp)
        else:
            p = point or (tier_point(temp, curve["points"]) if temp is not None else None)
            hexv = p.get("color", "#00ffff") if p else led.get("hex", "#00ffff")
            brightness = int(p.get("brightness", 100)) if p else led.get("brightness", 100)
    else:
        hexv = led.get("hex", "#00ffff")
        brightness = led.get("brightness", 100)
    r, g, b = _scale_hex(hexv, brightness)
    return (0x01, r, g, b, mode), hexv, brightness


def compute_state(curve, point, testing=False):
    """Target (fan, voltage, rgb, led_mode, led_on) + (nominal_hex, brightness) for the
    active hysteresis point. auto fan/pump come from the point; LED color/brightness come
    from the point when led.source == 'temp', else from the fixed manual LED config."""
    cmode = curve.get("mode", "auto")
    if cmode == "off":
        fan, voltage, duty = 0, 0, 0
    elif cmode == "max":
        fan, voltage, duty = 100, 12, 100
    elif cmode == "manual":
        fan, voltage, duty = int(curve.get("fan", 50)), int(curve.get("voltage", 8)), int(curve.get("duty", 60))
    else:
        fan, voltage, duty = int(point["fan"]), int(point["voltage"]), int(point.get("duty", 60))
    led = curve.get("led", {})
    on = bool(led.get("on", True))
    mode = LED_MODES.get(led.get("mode", "static"), 0)
    # max pins the LED to the hottest point too (like holding the temp at the top);
    # auto/manual/off let the LED track the real temp via the active point.
    led_point = sorted(curve["points"], key=lambda q: q["temp"])[-1] if cmode == "max" else point
    if led.get("source", "manual") == "temp":
        hexv, br = led_point.get("color", "#00ffff"), int(led_point.get("brightness", 100))
    else:
        hexv, br = led.get("hex", "#00ffff"), int(led.get("brightness", 100))
    rgb = _scale_hex(hexv, br) if on else (0, 0, 0)
    return (fan, voltage, duty, rgb, mode, on), (hexv, br)


class Cooler:
    def __init__(self, address):
        self.address = address
        self.client = None

    async def ensure_connected(self):
        if self.client and self.client.is_connected:
            return True
        self.client = BleakClient(self.address)
        await self.client.connect(timeout=8.0)
        if self.client.is_connected:
            # fans stay dead without this; harmless to re-send each connect
            await self.send(CMD_ENABLE, [0x01, 0x00, 0x00, 0x00, 0x00])
        return self.client.is_connected

    async def send(self, cmd, payload):
        # acked writes (Write Request): back-to-back write-without-response drops packets
        await self.client.write_gatt_char(CHAR_TX, frame(cmd, payload), response=True)

    async def _fan(self, f):
        await self.send(CMD_FAN, [0x01, max(0, min(100, int(f))), 0x00, 0x00, 0x00])

    async def _pump(self, voltage, duty):
        if voltage <= 0:
            await self.send(CMD_PUMP, [0x00, 0x00, 0x00, 0x00, 0x00])
        else:
            d = max(0, min(100, int(duty)))
            await self.send(CMD_PUMP, [0x01, d, VOLTAGE_CODE.get(voltage, VOLTAGE_CODE[8]), 0x00, 0x00])

    async def _led(self, rgb, mode, on):
        if on:
            await self.send(CMD_LED_HEAD, [0x01, rgb[0], rgb[1], rgb[2], mode])
        else:
            await self.send(CMD_LED_HEAD, [0x00, 0x00, 0x00, 0x00, 0x00])

    async def apply_state(self, st):
        """Set fan / pump / LED to the target state at once (no glide)."""
        fan, voltage, duty, rgb, mode, on = st
        await self._fan(fan)
        await self._pump(voltage, duty)
        await self._led(rgb, mode, on)

    async def glide(self, old, new, steps, delay):
        """Move the params from the old point's values to the new point's along the curve:
        fan, pump duty and RGB ramp each step; voltage (4 discrete levels) is set once."""
        of, od, orgb = old[0], old[2], old[3]
        nf, nv, nd, nrgb, nmode, non = new
        for i in range(1, steps + 1):
            t = i / steps
            f = round(of + (nf - of) * t)
            d = round(od + (nd - od) * t)
            rgb = tuple(round(orgb[k] + (nrgb[k] - orgb[k]) * t) for k in range(3))
            await self._fan(f)
            await self._pump(nv, d)
            await self._led(rgb, nmode, non)
            if i < steps:
                await asyncio.sleep(delay)

    async def close(self):
        if self.client and self.client.is_connected:
            await self.client.disconnect()
        self.client = None


class TierController:
    """Sticky tier selection with EMA smoothing + asymmetric hysteresis: step up
    the instant temp crosses a point boundary, step down only after it falls
    `margin` C below that boundary. Stops the fan flapping around a single point."""

    def __init__(self):
        self.margin = 4.0
        self.alpha = 0.4
        self.ema = None
        self.idx = None

    def update(self, temp, points, margin, alpha):
        self.margin, self.alpha = margin, alpha
        ordered = sorted(points, key=lambda p: p["temp"])
        self.ema = temp if self.ema is None else self.alpha * temp + (1 - self.alpha) * self.ema
        t = self.ema
        n = len(ordered)
        raw = n - 1
        for i, p in enumerate(ordered):
            if t < p["temp"]:
                raw = i
                break
        if self.idx is None or self.idx >= n:
            self.idx = raw
        elif raw > self.idx:
            self.idx = raw  # ramp up immediately
        elif raw < self.idx:
            lower = ordered[self.idx - 1]["temp"] if self.idx > 0 else -1e9
            if t < lower - self.margin:
                self.idx = raw  # cool down only past the margin
        return ordered[self.idx], self.ema


TELEMETRY_HEADER = "ts,temp,temp_ema,load1,cpu,mode,fan,voltage,led\n"


class Telemetry:
    """Rolling CSV of temp / smoothed temp / load / cpu% / applied tier, capped in size."""

    def __init__(self, path, max_rows=TELEMETRY_MAX_ROWS):
        self.path = path
        self.max_rows = max_rows
        self._n = 0
        self._ensure_header()

    def _ensure_header(self):
        try:
            if os.path.exists(self.path):
                with open(self.path) as f:
                    if f.readline() == TELEMETRY_HEADER:
                        return
                # schema changed - archive rather than mix column layouts
                bak = f"{self.path}.{int(os.path.getmtime(self.path))}.bak"
                os.replace(self.path, bak)
                log.info("telemetry schema changed; archived old file to %s", bak)
            with open(self.path, "w") as f:
                f.write(TELEMETRY_HEADER)
        except IOError:
            pass

    def write(self, temp, ema, load1, cpu, mode, fan, voltage, led):
        row = (f"{time.strftime('%Y-%m-%dT%H:%M:%S')},{temp:.1f},{ema:.1f},"
               f"{load1:.2f},{cpu:.1f},{mode},{fan},{voltage},{led}\n")
        try:
            with open(self.path, "a") as f:
                f.write(row)
        except IOError:
            return
        self._n += 1
        if self._n % 500 == 0:
            self._trim()

    def _trim(self):
        try:
            with open(self.path) as f:
                lines = f.readlines()
        except IOError:
            return
        if len(lines) > self.max_rows + 1:
            keep = [lines[0]] + lines[-self.max_rows:]
            try:
                with open(self.path, "w") as f:
                    f.writelines(keep)
            except IOError:
                pass


async def control_loop(stop):
    curve = read_curve()
    cooler = Cooler(curve["address"])
    controller = TierController()
    cpu_meter = CpuMeter()
    telem = Telemetry(TELEMETRY_PATH)
    last_state = None
    was_connected = False
    was_testing = False
    last_mtime = curve_mtime()
    log.info("curve loaded: mode=%s points=%s addr=%s", curve.get("mode"), curve["points"], curve["address"])

    while not stop.is_set():
        try:
            connected = await cooler.ensure_connected()
        except Exception as e:
            log.error("connect error: %s (retry 10s)", e)
            was_connected = False
            await _sleep_or_stop(stop, 10)
            continue
        if not connected:
            log.warning("connect failed, retrying in 10s")
            was_connected = False
            await _sleep_or_stop(stop, 10)
            continue
        if not was_connected:
            # fresh connection (enable already sent in ensure_connected): force full re-apply
            was_connected = True
            last_state = None

        # reload curve if the file changed
        mtime = curve_mtime()
        if mtime != last_mtime:
            curve = read_curve()
            last_mtime = mtime
            last_state = None
            if cooler.address != curve["address"]:
                await cooler.close()
                cooler = Cooler(curve["address"])
                was_connected = False
                continue
            log.info("curve reloaded: mode=%s led=%s points=%s",
                     curve.get("mode"), curve.get("led"), curve["points"])

        override = read_override()
        temp = override if override is not None else read_cpu_temp()
        testing = override is not None
        if was_testing and not testing:
            controller.ema = None   # slider released: snap EMA to the real temp, don't crawl up from the sim value
        was_testing = testing
        if temp is None:
            log.warning("no CPU temp; skipping")
            await _sleep_or_stop(stop, curve.get("interval", 5))
            continue

        # under slider control, drop smoothing/hysteresis so hardware tracks the sim exactly
        point, ema = controller.update(
            temp, curve["points"],
            0.0 if testing else float(curve.get("hysteresis", 4)),
            1.0 if testing else float(curve.get("smoothing", 0.4)),
        )

        cmode = curve.get("mode", "auto")
        new_state, (nom_hex, nom_br) = compute_state(curve, point, testing)

        try:
            if new_state != last_state:
                glide_on = curve.get("glide", True) and not testing
                # glide only between static-on states; anything else sets directly
                can_glide = (glide_on and last_state is not None
                             and new_state[4] == 0 and new_state[5]
                             and last_state[4] == 0 and last_state[5])
                if can_glide:
                    await cooler.glide(last_state, new_state, GLIDE_STEPS, GLIDE_DELAY)
                else:
                    await cooler.apply_state(new_state)
                last_state = new_state
                log.info("temp=%.1fC ema=%.1f -> fan=%d%% pump=%dV@%d%%  LED %s @ %d%%",
                         temp, ema, new_state[0], new_state[1], new_state[2],
                         nom_hex if new_state[5] else "off", nom_br)
        except Exception as e:
            log.error("write failed: %s (reconnect)", e)
            await cooler.close()
            last_state = None
            was_connected = False
            await _sleep_or_stop(stop, 5)
            continue

        if not testing:   # don't pollute the tuning log with simulated temps
            try:
                load1 = os.getloadavg()[0]
            except (OSError, AttributeError):
                load1 = 0.0
            cpu = cpu_meter.usage()
            telem.write(temp, ema, load1, cpu, cmode, new_state[0], new_state[1],
                        nom_hex if new_state[5] else "off")

        await _sleep_or_stop(stop, 1 if testing else curve.get("interval", 5))

    await cooler.close()
    log.info("stopped")


async def _sleep_or_stop(stop, seconds):
    try:
        await asyncio.wait_for(stop.wait(), timeout=seconds)
    except asyncio.TimeoutError:
        pass


async def main():
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )
    os.makedirs(CONF_DIR, exist_ok=True)
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, stop.set)
    await control_loop(stop)


if __name__ == "__main__":
    asyncio.run(main())
