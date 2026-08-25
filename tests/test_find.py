"""Pure-logic tests for wc-find.py (no BLE)."""
import importlib.util
import json
import pathlib

ROOT = pathlib.Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location("wc_find", ROOT / "wc-find.py")
wf = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(wf)


def test_is_cooler_firmware():
    assert wf.is_cooler_firmware("CoolingSystem FW V2.0.0.4")
    assert wf.is_cooler_firmware("LCT22002")
    assert not wf.is_cooler_firmware("Pixel Buds")
    assert not wf.is_cooler_firmware("")
    assert not wf.is_cooler_firmware(None)


def test_name_looks_like_cooler():
    assert wf.name_looks_like_cooler("CoolingSystem LCT22002")
    assert wf.name_looks_like_cooler("LCT21001")
    assert not wf.name_looks_like_cooler("WH-1000XM5")
    assert not wf.name_looks_like_cooler("")


def test_probe_score_orders_name_then_nus_then_rssi():
    named = {"name": "CoolingSystem LCT22002", "uuids": [], "rssi": -80}
    nus = {"name": "", "uuids": [wf.NUS_UUID], "rssi": -40}
    loud = {"name": "TV", "uuids": [], "rssi": -30}
    quiet = {"name": "TV", "uuids": [], "rssi": -90}
    assert wf.probe_score(named) > wf.probe_score(nus) > wf.probe_score(loud) > wf.probe_score(quiet)


def test_write_address_updates_existing_and_preserves_mode(tmp_path):
    path = tmp_path / "curve.json"
    path.write_text(json.dumps({"address": "AA:AA:AA:AA:AA:AA", "mode": "max"}))
    curve = wf.write_address(str(path), "4b:88:4f:71:4b:d4")
    assert curve["address"] == "4B:88:4F:71:4B:D4"
    assert curve["mode"] == "max"
    saved = json.loads(path.read_text())
    assert saved["address"] == "4B:88:4F:71:4B:D4"
    assert saved["mode"] == "max"


def test_write_address_replaces_invalid_file(tmp_path):
    path = tmp_path / "curve.json"
    path.write_text("4B:88:4F:71:4B:D4\n")
    curve = wf.write_address(str(path), "11:22:33:44:55:66")
    assert curve["address"] == "11:22:33:44:55:66"
    assert curve["mode"] == "auto"
    assert json.loads(path.read_text())["address"] == "11:22:33:44:55:66"
