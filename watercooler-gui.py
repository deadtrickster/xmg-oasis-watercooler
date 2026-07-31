#!/usr/bin/env python3
"""Curve editor GUI for the XMG Oasis watercooler.

Edits ~/.config/watercooler/curve.json. It does NOT touch Bluetooth - the
wc-daemon.py user service owns the single BLE connection and re-applies within
one poll interval whenever this file changes. GUI and daemon never fight.

Fan curve: drag points or edit the table. Each point has a color used by the
head LED when LED source = "temp" (color follows temperature, cool -> hot). The
LED panel also has a "manual" fixed-color mode. Hysteresis + smoothing stop the
fan flapping around a single point. The dashed line is live CPU temp.
"""
import os
import sys
import json

from PySide6.QtCore import Qt, QTimer, QPointF, Signal
from PySide6.QtGui import QPainter, QColor, QPen, QIcon
from PySide6.QtWidgets import (
    QApplication, QMainWindow, QWidget, QVBoxLayout, QHBoxLayout, QGridLayout,
    QPushButton, QLabel, QComboBox, QCheckBox, QSlider, QSpinBox, QDoubleSpinBox,
    QGroupBox, QTableWidget, QTableWidgetItem, QHeaderView, QColorDialog, QMessageBox,
)
from PySide6.QtCharts import QChart, QChartView, QLineSeries, QScatterSeries, QXYSeries, QValueAxis

CONF_DIR = os.environ.get("WATERCOOLER_CONF_DIR", os.path.expanduser("~/.config/watercooler"))
CURVE_PATH = os.path.join(CONF_DIR, "curve.json")
OVERRIDE_PATH = os.path.join(CONF_DIR, "override")
ICON_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "icon.svg")

VOLTAGES = [7, 8, 11, 12]
EFFECTS = ["static", "breathe", "rainbow", "breathe-rainbow"]
TEMP_MIN, TEMP_MAX = 30, 100
FAN_MIN, FAN_MAX = 0, 100

DEFAULT = {
    "address": "CA:73:7A:B4:27:D2",
    "interval": 5,
    "mode": "auto",
    "hysteresis": 4,
    "smoothing": 0.4,
    "points": [  # thermal ramp, no green: icy blue -> red -> orange -> yellow (-> white at 100C)
        {"temp": 50, "fan": 25, "voltage": 7, "color": "#1e78ff", "brightness": 20},
        {"temp": 65, "fan": 50, "voltage": 8, "color": "#ff2000", "brightness": 45},
        {"temp": 80, "fan": 75, "voltage": 11, "color": "#ff8800", "brightness": 70},
        {"temp": 90, "fan": 90, "voltage": 12, "color": "#ffe000", "brightness": 100},
    ],
    "led": {"on": True, "source": "temp", "mode": "static", "hex": "#00ffff", "brightness": 100},
    "glide": True,
}


def read_cpu_temp():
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


def tier_point(temp, points):
    ordered = sorted(points, key=lambda p: p["temp"])
    for p in ordered:
        if temp < p["temp"]:
            return p
    return ordered[-1]


def _lerp_hex(c1, c2, f):
    a, b = c1.lstrip("#"), c2.lstrip("#")
    ch = [(int(a[i:i + 2], 16), int(b[i:i + 2], 16)) for i in (0, 2, 4)]
    return "#" + "".join("%02x" % round(x + (y - x) * f) for x, y in ch)


def _bracket(pts, temp):
    if temp <= pts[0]["temp"]:
        return pts[0], pts[0], 0.0
    if temp >= pts[-1]["temp"]:
        return pts[-1], pts[-1], 0.0
    for a, b in zip(pts, pts[1:]):
        if a["temp"] <= temp <= b["temp"]:
            span = b["temp"] - a["temp"]
            return a, b, ((temp - a["temp"]) / span if span else 0.0)
    return pts[-1], pts[-1], 0.0


def led_anchors(base):
    """Implicit LED endpoints (mirrors wc-daemon): 0C -> brightness 0 (first hue),
    100C -> brightness 100 white. Lets color/brightness extrapolate past the points."""
    pts = list(base)
    if pts[0]["temp"] > 0:
        pts = [{"temp": 0, "color": pts[0].get("color", "#00ffff"), "brightness": 0}] + pts
    if pts[-1]["temp"] < 100:
        pts = pts + [{"temp": 100, "color": "#ffffff", "brightness": 100}]
    return pts


def sim_color(points, temp):
    """Steady-state LED color at temp = the active tier point's color (mirrors the daemon)."""
    return tier_point(temp, sorted(points, key=lambda p: p["temp"])).get("color", "#00ffff")


def sim_brightness(points, temp):
    return int(tier_point(temp, sorted(points, key=lambda p: p["temp"])).get("brightness", 100))


def scale_hex(hexv, brightness):
    h = hexv.lstrip("#")
    r, g, b = int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16)
    br = max(0, min(100, int(brightness)))
    return "#%02x%02x%02x" % (r * br // 100, g * br // 100, b * br // 100)


def load_curve():
    try:
        with open(CURVE_PATH) as f:
            data = json.load(f)
    except (IOError, json.JSONDecodeError):
        return json.loads(json.dumps(DEFAULT))
    out = json.loads(json.dumps(DEFAULT))
    out.update(data)
    out["led"] = {**DEFAULT["led"], **data.get("led", {})}
    if not out.get("points"):
        out["points"] = list(DEFAULT["points"])
    for p in out["points"]:
        p.setdefault("color", "#00ffff")
        p.setdefault("brightness", 100)
    return out


def save_curve(curve):
    os.makedirs(CONF_DIR, exist_ok=True)
    curve = dict(curve)
    curve["points"] = sorted(curve["points"], key=lambda p: p["temp"])
    with open(CURVE_PATH, "w") as f:
        json.dump(curve, f, indent=2)
        f.write("\n")


class CurveChart(QChartView):
    """Fan-vs-temp line with per-point colored, draggable markers."""

    pointsChanged = Signal()

    def __init__(self, points):
        self.chart = QChart()
        super().__init__(self.chart)
        self.points = points
        self._drag = None
        self.setRenderHint(QPainter.Antialiasing)
        self.chart.setTitle("Fan curve  -  temperature (C) vs fan (%)")
        self.chart.legend().hide()

        self.ax = QValueAxis()
        self.ax.setRange(TEMP_MIN, TEMP_MAX)
        self.ax.setTitleText("CPU temp (C)")
        self.ax.setTickCount(8)
        self.ay = QValueAxis()
        self.ay.setRange(FAN_MIN, FAN_MAX)
        self.ay.setTitleText("Fan / Brightness (%)")
        self.ay.setTickCount(11)
        self.chart.addAxis(self.ax, Qt.AlignBottom)
        self.chart.addAxis(self.ay, Qt.AlignLeft)
        self.chart.setTitle("fan (solid) + brightness (dashed) vs temp   -   dot color = LED color")

        self.line = QLineSeries()
        fanpen = QPen(QColor("#3d6fb4"))
        fanpen.setWidth(2)
        self.line.setPen(fanpen)
        self.dots = QScatterSeries()
        self.dots.setMarkerSize(15.0)
        self.dots.setBorderColor(QColor("#222"))

        self.bright_line = QLineSeries()
        bpen = QPen(QColor("#9b59b6"))
        bpen.setWidth(2)
        bpen.setStyle(Qt.DashLine)
        self.bright_line.setPen(bpen)
        self.bright_dots = QScatterSeries()
        self.bright_dots.setMarkerShape(QScatterSeries.MarkerShapeRectangle)
        self.bright_dots.setMarkerSize(11.0)
        self.bright_dots.setBorderColor(QColor("#222"))

        self.templine = QLineSeries()
        pen = QPen(QColor("#e15554"))
        pen.setWidth(2)
        pen.setStyle(Qt.DashLine)
        self.templine.setPen(pen)

        self.simline = QLineSeries()
        spen = QPen(QColor("#2ecc71"))
        spen.setWidth(2)
        spen.setStyle(Qt.DotLine)
        self.simline.setPen(spen)

        for s in (self.line, self.bright_line, self.templine, self.simline, self.dots, self.bright_dots):
            self.chart.addSeries(s)
            s.attachAxis(self.ax)
            s.attachAxis(self.ay)
        self.chart.legend().hide()
        self.refresh()

    def refresh(self):
        pts = sorted(self.points, key=lambda p: p["temp"])
        for s in (self.line, self.dots, self.bright_line, self.bright_dots):
            s.clear()
        for p in pts:
            self.line.append(p["temp"], p["fan"])
            self.dots.append(p["temp"], p["fan"])
            self.bright_line.append(p["temp"], p.get("brightness", 100))
            self.bright_dots.append(p["temp"], p.get("brightness", 100))
        # per-point LED color on both dot sets (Qt 6.2+ point configuration)
        for i, p in enumerate(pts):
            col = QColor(p.get("color", "#00ffff"))
            self.dots.setPointConfiguration(i, {QXYSeries.PointConfiguration.Color: col})
            self.bright_dots.setPointConfiguration(i, {QXYSeries.PointConfiguration.Color: col})

    def set_temp_marker(self, temp):
        self.templine.clear()
        if temp is not None:
            self.templine.append(temp, FAN_MIN)
            self.templine.append(temp, FAN_MAX)

    def set_sim_marker(self, temp):
        self.simline.clear()
        if temp is not None:
            self.simline.append(temp, FAN_MIN)
            self.simline.append(temp, FAN_MAX)

    def _value_at(self, pos):
        return self.chart.mapToValue(self.mapToScene(pos.toPoint()), self.line)

    def _nearest(self, pos):
        best, best_d = None, 1e9
        for i, p in enumerate(self.points):
            px = self.chart.mapToPosition(QPointF(p["temp"], p["fan"]), self.line)
            spx = self.mapFromScene(px)
            d = (spx.x() - pos.x()) ** 2 + (spx.y() - pos.y()) ** 2
            if d < best_d:
                best, best_d = i, d
        return best if best_d <= 20 ** 2 else None

    def mousePressEvent(self, e):
        if e.button() == Qt.LeftButton:
            self._drag = self._nearest(e.position())
        super().mousePressEvent(e)

    def mouseMoveEvent(self, e):
        if self._drag is not None:
            v = self._value_at(e.position())
            order = sorted(range(len(self.points)), key=lambda i: self.points[i]["temp"])
            rank = order.index(self._drag)
            lo = TEMP_MIN if rank == 0 else self.points[order[rank - 1]]["temp"] + 1
            hi = TEMP_MAX if rank == len(order) - 1 else self.points[order[rank + 1]]["temp"] - 1
            self.points[self._drag]["temp"] = int(max(lo, min(hi, round(v.x()))))
            self.points[self._drag]["fan"] = int(max(FAN_MIN, min(FAN_MAX, round(v.y()))))
            self.refresh()
            self.pointsChanged.emit()
        super().mouseMoveEvent(e)

    def mouseReleaseEvent(self, e):
        was = self._drag is not None
        self._drag = None
        super().mouseReleaseEvent(e)
        if was:
            self.pointsChanged.emit()


def color_button(hexv, on_pick):
    b = QPushButton()
    b.setFixedWidth(48)
    _set_btn_color(b, hexv)
    b.clicked.connect(lambda: _pick(b, on_pick))
    return b


def _set_btn_color(b, hexv):
    b.setStyleSheet(f"background-color: {hexv}; border: 1px solid #555;")
    b.setText(hexv)


def _pick(b, on_pick):
    c = QColorDialog.getColor(QColor(b.text()))
    if c.isValid():
        hexv = c.name()
        _set_btn_color(b, hexv)
        on_pick(hexv)


class MainWindow(QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle("XMG Oasis - Fan/Pump Curve")
        self.setWindowIcon(QIcon(ICON_PATH))
        self.resize(980, 900)
        self.curve = load_curve()
        self.points = [dict(p) for p in self.curve["points"]]
        self.led = dict(self.curve["led"])
        self._syncing = False

        central = QWidget()
        self.setCentralWidget(central)
        root = QVBoxLayout(central)

        # top: mode + tuning + live readout
        top = QHBoxLayout()
        top.addWidget(QLabel("Fan mode:"))
        self.mode = QComboBox()
        self.mode.addItems(["auto", "max", "off"])
        self.mode.setCurrentText(self.curve.get("mode", "auto"))
        self.mode.currentTextChanged.connect(self.on_mode)
        top.addWidget(self.mode)
        top.addSpacing(16)
        top.addWidget(QLabel("Hysteresis C:"))
        self.hyst = QSpinBox()
        self.hyst.setRange(0, 20)
        self.hyst.setValue(int(self.curve.get("hysteresis", 4)))
        top.addWidget(self.hyst)
        top.addWidget(QLabel("Smoothing:"))
        self.smooth = QDoubleSpinBox()
        self.smooth.setRange(0.05, 1.0)
        self.smooth.setSingleStep(0.05)
        self.smooth.setValue(float(self.curve.get("smoothing", 0.4)))
        top.addWidget(self.smooth)
        top.addStretch(1)
        self.readout = QLabel("CPU --  |  daemon: --")
        top.addWidget(self.readout)
        root.addLayout(top)

        self.chart = CurveChart(self.points)
        self.chart.pointsChanged.connect(self.rebuild_table)
        root.addWidget(self.chart, 1)

        self.table = QTableWidget(0, 5)
        self.table.setHorizontalHeaderLabels(["Temp (C)", "Fan (%)", "Pump (V)", "Color", "Bright %"])
        self.table.horizontalHeader().setSectionResizeMode(QHeaderView.Stretch)
        self.table.setMaximumHeight(190)
        self.table.cellChanged.connect(self.on_table_edit)
        root.addWidget(self.table)

        root.addWidget(self._led_panel())

        legend = QLabel("<span style='color:#3d6fb4'>&#9644; fan</span>   "
                        "<span style='color:#9b59b6'>&#9644; brightness</span>   "
                        "<span style='color:#e15554'>&#9644; live temp</span>   "
                        "<span style='color:#2ecc71'>&#9644; sim</span>")
        root.addWidget(legend)

        sim_row = QHBoxLayout()
        sim_row.addWidget(QLabel("Simulate temp:"))
        self.sim = QSlider(Qt.Horizontal)
        self.sim.setRange(TEMP_MIN, TEMP_MAX)
        self.sim.setValue(60)
        self.sim.setMinimumWidth(220)
        self.sim.setToolTip("Preview color / brightness / fan / pump at this temp.\n"
                            "Drag to drive the real cooler; reverts to auto on release (or ~10s if left).")
        self._sim_held = False
        self._sim_timer = QTimer(self)          # coalesce rapid moves -> smooth drag
        self._sim_timer.setSingleShot(True)
        self._sim_timer.timeout.connect(self._apply_sim)
        self.sim.valueChanged.connect(lambda _v: self._sim_timer.start(50))
        self.sim.sliderPressed.connect(lambda: setattr(self, "_sim_held", True))
        self.sim.sliderReleased.connect(self._sim_released)
        sim_row.addWidget(self.sim, 3)
        self.sim_swatch = QLabel()
        self.sim_swatch.setFixedSize(46, 22)
        self.sim_swatch.setStyleSheet("border:1px solid #555;")
        sim_row.addWidget(self.sim_swatch)
        self.sim_lbl = QLabel("--")
        self.sim_lbl.setMinimumWidth(300)
        sim_row.addWidget(self.sim_lbl)
        root.addLayout(sim_row)

        btns = QHBoxLayout()
        for label, fn in (("Add point", self.add_point), ("Remove selected", self.remove_point),
                          ("Reset default", self.reset_default), ("Reload file", self.reload_file)):
            b = QPushButton(label)
            b.clicked.connect(fn)
            btns.addWidget(b)
        btns.addStretch(1)
        self.save = QPushButton("Save + apply")
        self.save.clicked.connect(self.do_save)
        btns.addWidget(self.save)
        root.addLayout(btns)

        self.rebuild_table()
        self.set_mode_enabled()
        self.sync_led_enabled()

        self.timer = QTimer(self)
        self.timer.timeout.connect(self.tick)
        self.timer.start(2000)
        self.tick()

    def _led_panel(self):
        box = QGroupBox("Head LED")
        g = QGridLayout(box)
        self.led_on = QCheckBox("On")
        self.led_on.setChecked(bool(self.led.get("on", True)))
        self.led_on.stateChanged.connect(self.sync_led_enabled)
        g.addWidget(self.led_on, 0, 0)

        g.addWidget(QLabel("Source:"), 0, 1, Qt.AlignRight)
        self.led_source = QComboBox()
        self.led_source.addItems(["temp", "manual"])
        self.led_source.setCurrentText(self.led.get("source", "temp"))
        self.led_source.currentTextChanged.connect(self.sync_led_enabled)
        g.addWidget(self.led_source, 0, 2)

        g.addWidget(QLabel("Effect:"), 0, 3, Qt.AlignRight)
        self.led_effect = QComboBox()
        self.led_effect.addItems(EFFECTS)
        self.led_effect.setCurrentText(self.led.get("mode", "static"))
        g.addWidget(self.led_effect, 0, 4)

        self.led_gradient = QCheckBox("Glide")
        self.led_gradient.setToolTip("On a tier change, move fan/pump/color/brightness smoothly "
                                     "to the new point instead of jumping")
        self.led_gradient.setChecked(self.curve.get("glide", True))
        self.led_gradient.stateChanged.connect(self.sync_led_enabled)
        g.addWidget(self.led_gradient, 0, 5)

        g.addWidget(QLabel("Manual color:"), 1, 1, Qt.AlignRight)
        self.led_color_btn = color_button(self.led.get("hex", "#00ffff"), self._set_manual_hex)
        g.addWidget(self.led_color_btn, 1, 2)

        g.addWidget(QLabel("Manual bright:"), 1, 3, Qt.AlignRight)
        self.led_bright = QSlider(Qt.Horizontal)
        self.led_bright.setRange(0, 100)
        self.led_bright.setValue(int(self.led.get("brightness", 100)))
        self.bright_lbl = QLabel(f"{self.led_bright.value()}%")
        self.led_bright.valueChanged.connect(lambda v: self.bright_lbl.setText(f"{v}%"))
        self.led_bright.valueChanged.connect(self.update_sim)
        g.addWidget(self.led_bright, 1, 4)
        g.addWidget(self.bright_lbl, 1, 5)

        note = QLabel("temp source: color + brightness are the active tier point's (per-point columns). "
                      "glide: on a tier change move all four params smoothly to the new point. "
                      "manual: fixed color + brightness slider.")
        note.setStyleSheet("color: gray;")
        note.setWordWrap(True)
        g.addWidget(note, 2, 0, 1, 6)
        return box

    def _set_manual_hex(self, hexv):
        self.led["hex"] = hexv

    def sync_led_enabled(self, *_):
        on = self.led_on.isChecked()
        manual = self.led_source.currentText() == "manual"
        self.led_source.setEnabled(on)
        self.led_effect.setEnabled(on)
        self.led_gradient.setEnabled(True)   # glide applies to fan/pump too, not just LED
        self.led_bright.setEnabled(on and manual)
        self.led_color_btn.setEnabled(on and manual)
        self.update_sim()

    # ---- table <-> points ----
    def rebuild_table(self):
        self._syncing = True
        pts = sorted(self.points, key=lambda p: p["temp"])
        self.points[:] = pts
        self.table.setRowCount(len(pts))
        for r, p in enumerate(pts):
            self.table.setItem(r, 0, QTableWidgetItem(str(p["temp"])))
            self.table.setItem(r, 1, QTableWidgetItem(str(p["fan"])))
            combo = QComboBox()
            combo.addItems([str(v) for v in VOLTAGES])
            combo.setCurrentText(str(p["voltage"]))
            combo.currentTextChanged.connect(lambda val, row=r: self.on_voltage(row, val))
            self.table.setCellWidget(r, 2, combo)
            self.table.setCellWidget(r, 3, color_button(p.get("color", "#00ffff"),
                                                        lambda hexv, row=r: self.on_color(row, hexv)))
            bright = QSpinBox()
            bright.setRange(0, 100)
            bright.setValue(int(p.get("brightness", 100)))
            bright.valueChanged.connect(lambda val, row=r: self.on_brightness(row, val))
            self.table.setCellWidget(r, 4, bright)
        self._syncing = False
        self.update_sim()

    def on_table_edit(self, row, col):
        if self._syncing:
            return
        try:
            val = int(self.table.item(row, col).text())
        except (ValueError, AttributeError):
            return
        key = "temp" if col == 0 else "fan"
        lo, hi = (TEMP_MIN, TEMP_MAX) if col == 0 else (FAN_MIN, FAN_MAX)
        self.points[row][key] = max(lo, min(hi, val))
        self.rebuild_table()
        self.chart.refresh()

    def on_voltage(self, row, val):
        if not self._syncing:
            self.points[row]["voltage"] = int(val)
            self.update_sim()

    def on_color(self, row, hexv):
        self.points[row]["color"] = hexv
        self.chart.refresh()
        self.update_sim()

    def on_brightness(self, row, val):
        if not self._syncing:
            self.points[row]["brightness"] = int(val)
            self.chart.refresh()
            self.update_sim()

    def update_sim(self, *_):
        if not hasattr(self, "sim"):   # widgets not built yet during init
            return
        t = self.sim.value()
        self.chart.set_sim_marker(t)
        p = tier_point(t, self.points)
        if self.led_source.currentText() == "manual":
            shown = scale_hex(self.led.get("hex", "#00ffff"), self.led_bright.value())
            led_desc = f"manual {shown}"
        else:
            color = sim_color(self.points, t)
            bright = sim_brightness(self.points, t)
            shown = scale_hex(color, bright)
            led_desc = f"{color} @ {bright}%  ->  {shown}"
        self.sim_swatch.setStyleSheet(f"background:{shown}; border:1px solid #555;")
        self.sim_lbl.setText(f"{t}C  ->  fan {int(p['fan'])}% / pump {int(p['voltage'])}V   |   LED {led_desc}")

    def _apply_sim(self):
        self.update_sim()                       # throttled: refresh preview/marker
        if self._sim_held:
            self._write_override()              # ...and drive hardware only while held

    def _sim_released(self):
        self._sim_held = False
        self._clear_override()                  # let go -> straight back to auto

    def _write_override(self):
        try:
            with open(OVERRIDE_PATH, "w") as f:
                f.write(str(self.sim.value()))
        except IOError:
            pass

    def _clear_override(self):
        try:
            os.remove(OVERRIDE_PATH)
        except OSError:
            pass

    def closeEvent(self, e):
        self._clear_override()   # never leave the daemon stuck on a sim temp
        super().closeEvent(e)

    # ---- buttons ----
    def add_point(self):
        pts = sorted(self.points, key=lambda p: p["temp"])
        if len(pts) >= 2:
            a, b = pts[-2], pts[-1]
            p = {"temp": int((a["temp"] + b["temp"]) / 2), "fan": int((a["fan"] + b["fan"]) / 2),
                 "voltage": b["voltage"], "color": b.get("color", "#00ffff"),
                 "brightness": int((a.get("brightness", 100) + b.get("brightness", 100)) / 2)}
        else:
            p = {"temp": 60, "fan": 40, "voltage": 8, "color": "#00ff00", "brightness": 60}
        self.points.append(p)
        self.rebuild_table()
        self.chart.refresh()

    def remove_point(self):
        if len(self.points) <= 2:
            QMessageBox.information(self, "Keep at least 2", "A curve needs at least two points.")
            return
        row = self.table.currentRow()
        del self.points[row if row >= 0 else len(self.points) - 1]
        self.rebuild_table()
        self.chart.refresh()

    def reset_default(self):
        self.points[:] = [dict(p) for p in DEFAULT["points"]]
        self.led = dict(DEFAULT["led"])
        self.curve["glide"] = DEFAULT.get("glide", True)
        self.mode.setCurrentText("auto")
        self.hyst.setValue(DEFAULT["hysteresis"])
        self.smooth.setValue(DEFAULT["smoothing"])
        self.sim.setValue(60)
        self._reload_led_widgets()
        self.rebuild_table()
        self.chart.refresh()

    def reload_file(self):
        self.curve = load_curve()
        self.points[:] = [dict(p) for p in self.curve["points"]]
        self.led = dict(self.curve["led"])
        self.mode.setCurrentText(self.curve.get("mode", "auto"))
        self.hyst.setValue(int(self.curve.get("hysteresis", 4)))
        self.smooth.setValue(float(self.curve.get("smoothing", 0.4)))
        self._reload_led_widgets()
        self.rebuild_table()
        self.chart.refresh()

    def _reload_led_widgets(self):
        self.led_on.setChecked(bool(self.led.get("on", True)))
        self.led_source.setCurrentText(self.led.get("source", "temp"))
        self.led_gradient.setChecked(bool(self.curve.get("glide", True)))
        self.led_effect.setCurrentText(self.led.get("mode", "static"))
        self.led_bright.setValue(int(self.led.get("brightness", 100)))
        _set_btn_color(self.led_color_btn, self.led.get("hex", "#00ffff"))
        self.sync_led_enabled()

    def on_mode(self, _):
        self.set_mode_enabled()

    def set_mode_enabled(self):
        auto = self.mode.currentText() == "auto"
        self.chart.setEnabled(auto)
        self.table.setEnabled(auto)

    def do_save(self):
        self.curve["mode"] = self.mode.currentText()
        self.curve["hysteresis"] = self.hyst.value()
        self.curve["smoothing"] = round(self.smooth.value(), 3)
        self.curve["points"] = [dict(p) for p in self.points]
        self.curve["glide"] = self.led_gradient.isChecked()
        self.curve["led"] = {
            "on": self.led_on.isChecked(),
            "source": self.led_source.currentText(),
            "mode": self.led_effect.currentText(),
            "hex": self.led.get("hex", "#00ffff"),
            "brightness": self.led_bright.value(),
        }
        save_curve(self.curve)
        base = self.readout.text().split("  |  ")[0]
        self.readout.setText(base + "  |  saved, daemon applies in <=5s")

    # ---- live ----
    def tick(self):
        temp = read_cpu_temp()
        self.chart.set_temp_marker(temp)
        active = os.popen("systemctl --user is-active watercooler 2>/dev/null").read().strip() or "unknown"
        if self._sim_held:
            self._write_override()               # keep driving the cooler while the handle is held
        elif temp is not None and not self.sim.underMouse() and not self.sim.hasFocus():
            self.sim.setValue(int(round(temp)))  # idle: slider tracks live temp (paused on hover/focus)
        if temp is None:
            self.readout.setText(f"CPU --  |  daemon: {active}")
            return
        mode = self.mode.currentText()
        if mode == "max":
            fan, v = 90, 12
        elif mode == "off":
            fan, v = 0, 0
        else:
            p = tier_point(temp, self.points)
            fan, v = int(p["fan"]), int(p["voltage"])
        self.readout.setText(f"CPU {temp:.1f}C -> fan {fan}% pump {v}V  |  daemon: {active}")


def main():
    app = QApplication(sys.argv)
    app.setWindowIcon(QIcon(ICON_PATH))
    w = MainWindow()
    w.show()
    sys.exit(app.exec())


if __name__ == "__main__":
    main()
