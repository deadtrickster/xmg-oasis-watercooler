#!/usr/bin/env python3
"""Analyze the watercooler telemetry CSV to tune curve points + hysteresis.

Reads the rolling telemetry written by wc-daemon.py and prints the temperature
distribution, how long each fan tier ran, flapping around curve boundaries, and
a few tuning hints. Stdlib only - runs with the system python, no venv needed.

    ./wc-telemetry.py                        # default paths under ~/.config/watercooler
    ./wc-telemetry.py path/to/telemetry.csv
    ./wc-telemetry.py --curve path/to/curve.json
"""
import os
import csv
import json
import argparse
import collections

CONF_DIR = os.environ.get("WATERCOOLER_CONF_DIR", os.path.expanduser("~/.config/watercooler"))
DEFAULT_CSV = os.path.join(CONF_DIR, "telemetry.csv")
DEFAULT_CURVE = os.path.join(CONF_DIR, "curve.json")


def pct(sorted_xs, p):
    if not sorted_xs:
        return 0.0
    i = min(len(sorted_xs) - 1, int(len(sorted_xs) * p))
    return sorted_xs[i]


def stats(xs):
    s = sorted(xs)
    return (f"min {s[0]:.0f}  p50 {pct(s, 0.50):.0f}  p95 {pct(s, 0.95):.0f}  "
            f"max {s[-1]:.0f}  mean {sum(xs) / len(xs):.1f}")


def bar(frac, width=40):
    return "#" * int(frac * width)


def load_points(curve_path):
    try:
        with open(curve_path) as f:
            pts = json.load(f).get("points", [])
        return sorted(pts, key=lambda p: p["temp"])
    except (IOError, json.JSONDecodeError, KeyError):
        return []


def main():
    ap = argparse.ArgumentParser(description="Analyze watercooler telemetry for curve tuning")
    ap.add_argument("csv", nargs="?", default=DEFAULT_CSV, help=f"telemetry CSV (default {DEFAULT_CSV})")
    ap.add_argument("--curve", default=DEFAULT_CURVE, help="curve.json, for boundary/flap analysis")
    ap.add_argument("--buckets", type=int, default=5, help="temp histogram bucket size in C (default 5)")
    args = ap.parse_args()

    try:
        with open(args.csv) as f:
            rows = list(csv.DictReader(f))
    except IOError as e:
        raise SystemExit(f"cannot read {args.csv}: {e}")
    if not rows:
        raise SystemExit(f"no samples in {args.csv}")

    temps = [float(r["temp"]) for r in rows]
    emas = [float(r["temp_ema"]) for r in rows]
    loads = [float(r["load1"]) for r in rows]
    has_cpu = "cpu" in rows[0]
    cpus = [float(r["cpu"]) for r in rows] if has_cpu else None
    tot = len(rows)

    print(f"samples: {tot}   span: {rows[0]['ts']} -> {rows[-1]['ts']}")
    print(f"raw temp : {stats(temps)}")
    print(f"ema temp : {stats(emas)}")
    print(f"load1    : {stats(loads)}")
    if has_cpu:
        print(f"cpu %    : {stats(cpus)}")

    b = args.buckets
    hist = collections.Counter(int(t // b * b) for t in temps)
    print(f"\ntemp histogram ({b}C buckets, raw):")
    for lo in range(min(hist), max(hist) + 1, b):
        n = hist.get(lo, 0)
        print(f"  {lo:3d}-{lo + b - 1}C  {n * 100 // tot:3d}%  {bar(n / tot)}")

    occ = collections.Counter(r["fan"] for r in rows)
    print("\nfan-tier occupancy:")
    for fan in sorted(occ, key=int):
        volt = next(r["voltage"] for r in rows if r["fan"] == fan)
        print(f"  fan {fan:>3}% / {volt:>2}V  {occ[fan] * 100 // tot:3d}%  ({occ[fan]} samples)")

    points = load_points(args.curve)
    if points:
        used = set(str(int(p["fan"])) for p in points) & set(occ)
        unused = [p for p in points if str(int(p["fan"])) not in occ]
        if unused:
            print("\nunused curve tiers (never reached this run):")
            for p in unused:
                print(f"  temp>={p['temp']}C -> fan {p['fan']}% : 0 samples  (dead weight for this load)")

        print("\nboundary flapping (raw crossings of each curve point temp):")
        for p in points:
            t = p["temp"]
            cross = sum(1 for a, c in zip(temps, temps[1:]) if (a < t) != (c < t))
            print(f"  {t:>3}C boundary: {cross} raw crossings")

    switches = sum(1 for a, c in zip(rows, rows[1:]) if a["fan"] != c["fan"])
    print(f"\ntier switches: {switches} over {tot} samples "
          f"(~1 per {tot // max(switches, 1)} samples)")

    mx = max(range(tot), key=lambda i: temps[i])
    cpu_at_peak = f", cpu {cpus[mx]:.0f}%" if has_cpu else ""
    print(f"peak raw {temps[mx]:.0f}C @ {rows[mx]['ts']}  "
          f"(ema {emas[mx]:.0f}, load {loads[mx]:.1f}{cpu_at_peak}, fan {rows[mx]['fan']}%/{rows[mx]['voltage']}V)")
    print(f"peak ema {max(emas):.0f}C   highest fan tier reached: {max(int(r['fan']) for r in rows)}%")


if __name__ == "__main__":
    main()
