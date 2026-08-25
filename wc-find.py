#!/usr/bin/env python3
"""Find the Oasis by probing nearby BLE devices and write its MAC to curve.json.

The daemon connects by a fixed address and never scans. This script scans, then
tries GATT on each advertisement (name matches first) looking for the cooler's
Nordic UART. A hit is the TX characteristic plus either a CoolingSystem firmware
string (the "sw" query) or an advertised name like CoolingSystem / LCT2100x.

    # cooler ON, TCC cooler tab closed:
    systemctl --user stop watercooler
    ./.venv/bin/python wc-find.py
    systemctl --user start watercooler     # done for you unless --no-service

Do not pair the device in system Bluetooth settings. This does not send fan/pump
commands to random devices — it only inspects GATT and, on Nordic UART, asks for
the firmware string.
"""
import argparse
import asyncio
import json
import os
import signal
import subprocess
import sys
import time

from bleak import BleakClient, BleakScanner

CONF_DIR = os.environ.get("WATERCOOLER_CONF_DIR", os.path.expanduser("~/.config/watercooler"))
CURVE_PATH = os.path.join(CONF_DIR, "curve.json")

NUS_UUID = "6e400001-b5a3-f393-e0a9-e50e24dcca9e"
CHAR_TX = "6e400002-b5a3-f393-e0a9-e50e24dcca9e"
CHAR_RX = "6e400003-b5a3-f393-e0a9-e50e24dcca9e"
HINT_NAMES = ("coolingsystem", "lct21", "lct22", "oasis", "aquaris", "uniwill")
FW_HINTS = ("coolingsystem", "lct2100", "lct2200", "lct21001", "lct22002")

DEFAULT_CURVE = {
    "address": "CA:73:7A:B4:27:D2",
    "interval": 5,
    "mode": "auto",
    "hysteresis": 4,
    "smoothing": 0.4,
    "glide": True,
    "points": [
        {"temp": 50, "fan": 25, "voltage": 7, "duty": 60, "color": "#1e78ff", "brightness": 20},
        {"temp": 65, "fan": 50, "voltage": 8, "duty": 75, "color": "#ff2000", "brightness": 45},
        {"temp": 80, "fan": 75, "voltage": 11, "duty": 90, "color": "#ff8800", "brightness": 70},
        {"temp": 90, "fan": 100, "voltage": 12, "duty": 100, "color": "#ffe000", "brightness": 100},
    ],
    "led": {"on": True, "source": "temp", "mode": "static", "hex": "#00ffff", "brightness": 100},
}


def _norm_uuids(uuids):
    return sorted({str(u).lower() for u in (uuids or [])})


def record_from_adv(device, adv):
    name = device.name or adv.local_name or ""
    return {
        "address": device.address.upper(),
        "name": name,
        "rssi": adv.rssi,
        "uuids": _norm_uuids(adv.service_uuids),
    }


def name_looks_like_cooler(name):
    n = (name or "").lower()
    return any(h in n for h in HINT_NAMES)


def is_cooler_firmware(text):
    t = (text or "").lower()
    return any(h in t for h in FW_HINTS)


def probe_score(rec):
    """Higher = try first. Name/NUS beats a stronger RSSI on an unrelated device."""
    score = 0
    if name_looks_like_cooler(rec.get("name")):
        score += 1000
    if NUS_UUID in (rec.get("uuids") or []):
        score += 500
    rssi = rec.get("rssi")
    if isinstance(rssi, int):
        score += rssi + 100
    return score


def fmt(rec):
    rssi = rec.get("rssi")
    rssi_s = f"{rssi:>4d}" if isinstance(rssi, int) else "   ?"
    name = rec.get("name") or "(no name)"
    return f"{rec['address']}  rssi={rssi_s}  {name}"


def load_curve(path, default=None):
    default = DEFAULT_CURVE if default is None else default
    try:
        with open(path) as f:
            data = json.load(f)
    except (IOError, json.JSONDecodeError, TypeError):
        return json.loads(json.dumps(default))
    if not isinstance(data, dict):
        return json.loads(json.dumps(default))
    out = json.loads(json.dumps(default))
    out.update(data)
    return out


def write_address(path, address, default=None):
    curve = load_curve(path, default)
    curve["address"] = address.upper()
    parent = os.path.dirname(path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    with open(path, "w") as f:
        json.dump(curve, f, indent=2)
        f.write("\n")
    return curve


def _user_systemctl(*args):
    return subprocess.run(["systemctl", "--user", *args], check=False,
                          stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


async def scan(timeout):
    found = await BleakScanner.discover(timeout=timeout, return_adv=True)
    recs = [record_from_adv(dev, adv) for dev, adv in found.values()]
    recs.sort(key=probe_score, reverse=True)
    return recs


async def query_firmware(client):
    chunks = []
    got = asyncio.Event()

    def on_rx(_handle, data):
        chunks.append(bytes(data))
        got.set()

    try:
        await client.start_notify(CHAR_RX, on_rx)
    except Exception:
        return None
    try:
        await client.write_gatt_char(CHAR_TX, b"sw", response=False)
        await asyncio.wait_for(got.wait(), timeout=2.0)
        return b"".join(chunks).decode("utf-8", "replace").strip()
    except Exception:
        return None
    finally:
        try:
            await client.stop_notify(CHAR_RX)
        except Exception:
            pass


def _char_uuids(client):
    uuids = set()
    services = client.services
    if services is None:
        return uuids
    for svc in services:
        for char in svc.characteristics:
            uuids.add(str(char.uuid).lower())
    return uuids


async def probe_device(address, connect_timeout):
    """Return (is_cooler, detail, firmware). Disconnects before returning."""
    client = BleakClient(address)
    try:
        await client.connect(timeout=connect_timeout)
        if not client.is_connected:
            return False, "connect returned but not connected", None
        uuids = _char_uuids(client)
        if CHAR_TX not in uuids:
            return False, "no Nordic UART TX", None
        fw = await query_firmware(client)
        if is_cooler_firmware(fw):
            return True, f"firmware {fw!r}", fw
        return False, f"Nordic UART, firmware {fw!r}", fw
    except Exception as e:
        msg = str(e).strip() or type(e).__name__
        return False, msg, None
    finally:
        try:
            if client.is_connected:
                await client.disconnect()
        except Exception:
            pass


async def find_cooler(recs, connect_timeout, name_and_nus_ok):
    n = len(recs)
    for i, rec in enumerate(recs, 1):
        addr = rec["address"]
        print(f"[{i}/{n}] {fmt(rec)} ...", flush=True, end=" ")
        ok, detail, fw = await probe_device(addr, connect_timeout)
        if ok:
            print(f"YES  {detail}")
            return rec, fw
        if name_and_nus_ok and name_looks_like_cooler(rec.get("name")) and "Nordic UART" in detail:
            print(f"YES  advertised name + Nordic UART ({detail})")
            return rec, fw
        print(f"no  ({detail})")
        await asyncio.sleep(0.2)
    return None, None


def main():
    ap = argparse.ArgumentParser(description="Probe BLE devices for the Oasis and write curve.json")
    ap.add_argument("--timeout", type=float, default=15.0, help="scan seconds (default 15)")
    ap.add_argument("--connect-timeout", type=float, default=8.0, help="per-device connect timeout")
    ap.add_argument("--curve", default=CURVE_PATH, help=f"curve.json path (default {CURVE_PATH})")
    ap.add_argument("--dry-run", action="store_true", help="probe only; do not write curve.json")
    ap.add_argument("--no-service", action="store_true", help="do not stop/restart watercooler.service")
    ap.add_argument("--accept-name", action="store_true",
                    help="accept a CoolingSystem/LCT name + Nordic UART even if firmware query is silent")
    args = ap.parse_args()

    async def run():
        print(f"scanning {args.timeout:.0f}s (cooler should be ON) ...")
        recs = await scan(args.timeout)
        print(f"found {len(recs)} advertisements; probing Nordic UART / firmware\n")
        if not recs:
            print("nothing seen. power the Oasis on and close TCC's cooler tab.")
            return 1

        rec, _fw = await find_cooler(recs, args.connect_timeout, args.accept_name)
        if rec is None:
            print("\nno cooler found. turn it on so fans/LEDs run, then retry.")
            return 1

        addr = rec["address"]
        print(f"\ncooler is {addr}  ({rec.get('name') or 'no name'})")
        if args.dry_run:
            print("dry-run: not writing curve.json")
            return 0

        write_address(os.path.expanduser(args.curve), addr)
        print(f"wrote address to {args.curve}")
        return 0

    stopped = False
    if not args.no_service:
        print("stopping watercooler.service so it does not hold the BLE link")
        _user_systemctl("stop", "watercooler")
        stopped = True
        time.sleep(0.5)

    try:
        rc = asyncio.run(run())
    except KeyboardInterrupt:
        print("\nstopped")
        rc = 130
    finally:
        if stopped:
            print("starting watercooler.service")
            _user_systemctl("start", "watercooler")
    sys.exit(rc)


if __name__ == "__main__":
    signal.signal(signal.SIGINT, signal.default_int_handler)
    main()
