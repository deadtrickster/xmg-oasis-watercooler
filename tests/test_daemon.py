"""Unit tests for the pure control logic in wc-daemon.py.

The module filename has a hyphen, so it's loaded by path. No BLE/hardware is
touched - only the tier math, hysteresis, LED resolution, and telemetry I/O.
"""
import importlib.util
import pathlib

import pytest

ROOT = pathlib.Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location("wc_daemon", ROOT / "wc-daemon.py")
wc = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(wc)

POINTS = [
    {"temp": 50, "fan": 25, "voltage": 7, "duty": 60, "color": "#00b0ff", "brightness": 20},
    {"temp": 65, "fan": 50, "voltage": 8, "duty": 75, "color": "#00e000", "brightness": 45},
    {"temp": 80, "fan": 75, "voltage": 11, "duty": 90, "color": "#ff8000", "brightness": 70},
    {"temp": 90, "fan": 90, "voltage": 12, "duty": 100, "color": "#ff0000", "brightness": 100},
]


# ---- frame / encoding ----

def test_frame_header_footer_and_length():
    f = wc.frame(wc.CMD_FAN, [0x01, 90, 0, 0, 0])
    assert f[0] == 0xFE and f[-1] == 0xEF
    assert len(f) == 8
    assert list(f) == [0xFE, 0x1B, 0x01, 90, 0, 0, 0, 0xEF]


def test_voltage_codes_match_protocol():
    # PumpVoltage enum: 11V=0, 12V=1, 7V=2, 8V=3
    assert wc.VOLTAGE_CODE == {7: 0x02, 8: 0x03, 11: 0x00, 12: 0x01}


@pytest.mark.parametrize("hexv,br,expected", [
    ("#ffffff", 100, (255, 255, 255)),
    ("#ffffff", 50, (127, 127, 127)),
    ("#ffffff", 0, (0, 0, 0)),
    ("00ff00", 100, (0, 255, 0)),
    ("#ff0000", 200, (255, 0, 0)),   # brightness clamps to 100
])
def test_scale_hex(hexv, br, expected):
    assert wc._scale_hex(hexv, br) == expected


# ---- tier selection ----

@pytest.mark.parametrize("temp,idx", [
    (30, 0), (49.9, 0), (50, 1), (64, 1), (65, 2), (79, 2), (80, 3), (95, 3),
])
def test_tier_point_boundaries(temp, idx):
    assert wc.tier_point(temp, POINTS) is POINTS[idx]


def test_tier_for_temp_returns_fan_voltage():
    assert wc.tier_for_temp(70, POINTS) == (75, 11)
    assert wc.tier_for_temp(10, POINTS) == (25, 7)
    assert wc.tier_for_temp(200, POINTS) == (90, 12)


def test_tier_point_unsorted_input():
    shuffled = [POINTS[2], POINTS[0], POINTS[3], POINTS[1]]
    assert wc.tier_point(70, shuffled) is POINTS[2]


# ---- target_for (curve modes) ----

def test_target_for_modes():
    assert wc.target_for({"mode": "off", "points": POINTS}, 70) is None
    assert wc.target_for({"mode": "max", "points": POINTS}, 70) == (90, 12)
    assert wc.target_for({"mode": "manual", "fan": 40, "voltage": 11, "points": POINTS}, 70) == (40, 11)
    assert wc.target_for({"mode": "auto", "points": POINTS}, 70) == (75, 11)


# ---- LED resolution ----

def test_resolve_led_off():
    payload, hexv, br = wc.resolve_led({"led": {"on": False}, "points": POINTS}, POINTS[0])
    assert payload == (0x00, 0, 0, 0, 0)
    assert hexv is None


def test_resolve_led_temp_source_uses_point_color():
    curve = {"led": {"on": True, "source": "temp", "mode": "static", "brightness": 100}, "points": POINTS}
    payload, hexv, br = wc.resolve_led(curve, POINTS[3])   # hot -> red
    assert hexv == "#ff0000"
    assert payload == (0x01, 255, 0, 0, 0)


def test_resolve_led_manual_source_uses_fixed_hex():
    curve = {"led": {"on": True, "source": "manual", "hex": "#0000ff", "mode": "breathe", "brightness": 50}, "points": POINTS}
    payload, hexv, br = wc.resolve_led(curve, POINTS[3])
    assert hexv == "#0000ff"
    assert payload == (0x01, 0, 0, 127, 1)   # blue at 50%, breathe mode = 1


def test_temp_brightness_interpolates_between_points():
    curve = {"points": POINTS}   # brightness 20/45/70/100 at 50/65/80/90
    assert wc.temp_brightness(curve, 50) == 20      # at first point
    assert wc.temp_brightness(curve, 65) == 45      # at a middle point
    assert wc.temp_brightness(curve, 90) == 100     # at last point
    assert wc.temp_brightness(curve, 60) == 37      # 20 + (45-20)*(10/15) = 36.7 -> 37


def test_temp_color_interpolates_between_points():
    curve = {"points": POINTS}
    assert wc.temp_color(curve, 50) == "#00b0ff"    # first point
    assert wc.temp_color(curve, 90) == "#ff0000"    # last point
    # halfway 50->65: #00b0ff -> #00e000, R stays 0, G 176->224=200, B 255->0=128
    assert wc.temp_color(curve, 57.5) == "#00c880"


def test_led_extrapolates_below_first_point():
    curve = {"points": POINTS}   # first point 50C, brightness 20, #00b0ff
    # brightness fades toward 0 at 0C; color holds the first hue while it dims
    assert wc.temp_brightness(curve, 25) == 10      # (0C,0) -> (50C,20) at frac 0.5
    assert wc.temp_brightness(curve, 0) == 0
    assert wc.temp_color(curve, 30) == "#00b0ff"


def test_led_extrapolates_above_last_point_toward_white():
    curve = {"points": POINTS}   # last point 90C, brightness 100, #ff0000
    assert wc.temp_color(curve, 95) == "#ff8080"    # #ff0000 -> #ffffff halfway
    assert wc.temp_color(curve, 100) == "#ffffff"   # 100C anchor is white


def test_led_high_anchor_lifts_brightness_when_last_below_100():
    pts = [dict(p) for p in POINTS[:-1]] + [{"temp": 90, "fan": 90, "voltage": 12,
                                             "color": "#ff0000", "brightness": 60}]
    curve = {"points": pts}
    # 90C -> 60, implicit 100C -> 100, so 95C halfway -> 80
    assert wc.temp_brightness(curve, 95) == 80
    assert wc.temp_brightness(curve, 100) == 100


def test_resolve_led_temp_gradient_blends_color_and_brightness():
    led = {"on": True, "source": "temp", "gradient": True, "mode": "static"}
    curve = {"led": led, "points": POINTS}
    payload, hexv, br = wc.resolve_led(curve, None, temp=57.5)
    assert hexv == "#00c880"        # interpolated color
    assert br == 32                 # 20 + (45-20)*0.5 = 32.5 -> 32
    assert payload == (0x01, 0, 200 * 32 // 100, 128 * 32 // 100, 0)


def test_resolve_led_temp_step_uses_active_point():
    led = {"on": True, "source": "temp", "gradient": False, "mode": "static"}
    curve = {"led": led, "points": POINTS}
    payload, hexv, br = wc.resolve_led(curve, None, temp=70)   # tier_point -> 80C point
    assert hexv == "#ff8000"
    assert br == 70


# ---- hysteresis controller (the anti-flapping core) ----

def _feed(ctrl, temps, margin=4.0, alpha=1.0):
    """Drive the controller with alpha=1 (no smoothing) unless overridden,
    returning the fan value chosen at each step."""
    return [ctrl.update(t, POINTS, margin, alpha)[0]["fan"] for t in temps]


def test_ramps_up_immediately_on_boundary_cross():
    ctrl = wc.TierController()
    out = _feed(ctrl, [55, 66])   # 55 -> tier1(50%), cross 65 -> tier2(75%) at once
    assert out == [50, 75]


def test_does_not_step_down_within_margin():
    ctrl = wc.TierController()
    # climb to the 75% tier, then dip just inside the margin (65 - 4 = 61)
    out = _feed(ctrl, [70, 64, 62])
    assert out == [75, 75, 75]   # stays until it drops below 61


def test_steps_down_past_margin():
    ctrl = wc.TierController()
    out = _feed(ctrl, [70, 60])   # 60 < 61 -> drop to tier1
    assert out == [75, 50]


def test_no_flapping_oscillating_around_boundary():
    ctrl = wc.TierController()
    # oscillate 63<->67 around the 65 boundary: after the first up-cross it must stick
    out = _feed(ctrl, [63, 67, 63, 67, 63, 67])
    assert out == [50, 75, 75, 75, 75, 75]


def test_ema_smoothing_damps_spikes():
    ctrl = wc.TierController()
    # a single 85C spike with heavy smoothing shouldn't jump two tiers on the raw value
    ema_vals = [ctrl.update(t, POINTS, 4.0, 0.3)[1] for t in [50, 50, 85]]
    assert ema_vals[-1] < 65   # 0.3*85 + 0.7*50 = 60.5, still in the low tier


# ---- read_curve merge / defaults ----

def test_read_curve_merges_defaults(tmp_path, monkeypatch):
    p = tmp_path / "curve.json"
    p.write_text('{"mode": "max", "points": [{"temp": 60, "fan": 30, "voltage": 8}]}')
    monkeypatch.setattr(wc, "CURVE_PATH", str(p))
    curve = wc.read_curve()
    assert curve["mode"] == "max"                      # from file
    assert curve["address"] == wc.DEFAULT_CURVE["address"]  # from defaults
    assert "led" in curve                              # default led survives


def test_read_curve_bad_json_falls_back(tmp_path, monkeypatch):
    p = tmp_path / "curve.json"
    p.write_text("{ not json")
    monkeypatch.setattr(wc, "CURVE_PATH", str(p))
    assert wc.read_curve() == wc.DEFAULT_CURVE


# ---- telemetry rolling file ----

def test_telemetry_writes_header_and_rows(tmp_path):
    path = tmp_path / "t.csv"
    t = wc.Telemetry(str(path))
    t.write(50.0, 50.0, 1.0, 30.0, "auto", 25, 7, "#00b0ff")
    lines = path.read_text().splitlines()
    assert lines[0] + "\n" == wc.TELEMETRY_HEADER
    assert "cpu" in lines[0]
    assert lines[1].split(",")[1:] == ["50.0", "50.0", "1.00", "30.0", "auto", "25", "7", "#00b0ff"]


def test_telemetry_trims_to_cap(tmp_path):
    path = tmp_path / "t.csv"
    t = wc.Telemetry(str(path), max_rows=5)
    # trim runs every 500 writes; land exactly on a boundary so it just ran
    for i in range(1000):
        t.write(50.0 + i % 3, 50.0, 0.1, 20.0, "auto", 25, 7, "#000000")
    lines = path.read_text().splitlines()
    assert lines[0].startswith("ts,temp")     # header kept
    assert len(lines) - 1 <= 5                 # data rows capped after a trim


def test_telemetry_archives_on_schema_change(tmp_path):
    path = tmp_path / "t.csv"
    path.write_text("ts,old,columns\n1,2,3\n")
    wc.Telemetry(str(path))
    assert path.read_text() == wc.TELEMETRY_HEADER     # fresh header for new schema
    baks = list(tmp_path.glob("t.csv.*.bak"))
    assert len(baks) == 1                              # old data preserved, not mixed
    assert "old,columns" in baks[0].read_text()


def test_fade_steps_interpolates_rgb():
    steps = wc.fade_steps((0, 0, 0), (100, 200, 50), 5)
    assert len(steps) == 5
    assert steps[0] == (20, 40, 10)          # first 1/5 step
    assert steps[-1] == (100, 200, 50)       # ends exactly at the target


def test_compute_state_auto_temp_source():
    # state tuple: (fan, voltage, duty, rgb, mode, on)
    curve = {"mode": "auto", "led": {"on": True, "source": "temp", "mode": "static"}, "points": POINTS}
    st, (hexv, br) = wc.compute_state(curve, POINTS[2])   # 80C: fan75 v11 duty90 #ff8000 br70
    assert st[0] == 75 and st[1] == 11 and st[2] == 90    # fan / voltage / duty from the point
    assert hexv == "#ff8000" and br == 70                 # color/brightness from the point
    assert st[4] == 0 and st[5] is True                   # static, on
    assert st[3] == wc._scale_hex("#ff8000", 70)          # rgb = color scaled by brightness


def test_compute_state_manual_source_keeps_point_fan():
    curve = {"mode": "auto", "led": {"on": True, "source": "manual", "hex": "#0000ff", "brightness": 50},
             "points": POINTS}
    st, (hexv, br) = wc.compute_state(curve, POINTS[0])
    assert hexv == "#0000ff" and br == 50                 # LED fixed, not from the point
    assert st[0] == int(POINTS[0]["fan"]) and st[2] == int(POINTS[0]["duty"])   # fan+duty track the point


def test_compute_state_max_off_and_led_off():
    led = {"on": True, "source": "temp", "mode": "static"}
    mx = wc.compute_state({"mode": "max", "led": led, "points": POINTS}, POINTS[0])[0]
    assert mx[:3] == (100, 12, 100)                       # max drives fan/voltage/duty flat out
    off = wc.compute_state({"mode": "off", "led": led, "points": POINTS}, POINTS[0])[0]
    assert off[:3] == (0, 0, 0)
    ledoff = wc.compute_state({"mode": "auto", "led": {"on": False}, "points": POINTS}, POINTS[3])[0]
    assert ledoff[5] is False and ledoff[3] == (0, 0, 0)  # on=False, rgb black


def test_cpu_meter_primes_then_computes(monkeypatch):
    seq = iter([(1000, 900), (1100, 950)])   # (total, idle) jiffies
    monkeypatch.setattr(wc, "_read_cpu_stat", lambda: next(seq))
    m = wc.CpuMeter()
    assert m.usage() == 0.0                  # first read only primes
    assert m.usage() == 50.0                 # dt=100, idle+=50 -> 50% busy
