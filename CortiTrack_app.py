import asyncio
import csv
import json
import math
import queue
import sqlite3
import struct
import threading
import time
import uuid
from contextlib import closing
from datetime import datetime, timedelta
from pathlib import Path

from PyQt5.QtCore import Qt, QTimer, QPointF, QRectF
from PyQt5.QtGui import (
    QBrush, QColor, QFont, QPainter, QPainterPath, QPen, QLinearGradient,
    QPixmap, QIcon
)
from PyQt5.QtWidgets import (
    QApplication, QMainWindow, QWidget, QFrame, QLabel, QPushButton, QLineEdit,
    QComboBox, QVBoxLayout, QHBoxLayout, QGridLayout, QStackedWidget,
    QTableWidget, QTableWidgetItem, QFileDialog, QMessageBox, QHeaderView,
    QFormLayout, QSizePolicy, QDoubleSpinBox, QAbstractItemView, QScrollArea
)

try:
    from bleak import BleakClient
    BLEAK_AVAILABLE = True
except ImportError:
    BleakClient = None
    BLEAK_AVAILABLE = False


APP_NAME = "CortiTrack"
DATABASE_PATH = Path.home() / ".cortitrack" / "measurements.sqlite3"
ASSETS_PATH = Path(__file__).parent / "Assets"
LOGO_PATH = ASSETS_PATH / "cortitrack_logo_112.png"

UNITS = ("nmol/L", "mcg/dL")
BLE_FORMATS = (
    "UTF-8 number",
    "Float32 little-endian",
    "Float32 big-endian",
    "JSON object (cortisol, heart_rate)",
    "CSV pair (cortisol,heart_rate)",
    "Float32 pair little-endian",
    "Float32 pair big-endian",
)
SENSOR_SOURCES = ("Demo (simulated)", "Bluetooth LE")
CSV_COLUMNS = ("timestamp", "cortisol", "unit", "notes")
DEVICE_CSV_COLUMNS = (
    "timestamp", "cortisol", "cortisol_unit", "heart_rate", "heart_rate_unit",
    "skin_conductance", "skin_conductance_unit", "temperature",
    "temperature_unit", "notes",
)
METRICS = {
    "cortisol": ("Cortisol", "nmol/L", "#1ba68d"),
    "heart_rate": ("Heart rate", "bpm", "#fc003b"),
    "skin_conductance": ("Skin conductance", "uS", "#6f56ae"),
    "temperature": ("Skin temperature", "C", "#ffb300"),
}

COLORS = {
    "outer": "#33f4d7",
    "cyan": "#0bc8ef",
    "blue": "#179aec",
    "deep_blue": "#2270c6",
    "panel": "#ebfffe",
    "pink": "#e087bc",
    "purple": "#6f56ae",
    "dark_purple": "#0a0648",
    "teal": "#33f4d7",
    "teal_dark": "#1ba68d",
    "dark_blue": "#100c4e",
    "mid_blue": "#011b9e",
    "light_blue": "#0075df",
    "black": "#050505",
    "red": "#fc003b",
    "orange": "#ffb300",
    "white": "#FFFFFF",
    "ink": "#10205E",
}
def parse_value(raw_value):
    """Convert a reading to a finite, non-negative float."""
    value = float(raw_value)
    if not math.isfinite(value) or value < 0:
        raise ValueError("Cortisol must be a finite, non-negative number.")
    return value


def parse_timestamp(raw_timestamp):
    """Validate a timestamp and return it in ISO-8601 format."""
    timestamp = datetime.fromisoformat(raw_timestamp.strip().replace("Z", "+00:00"))
    if timestamp.tzinfo is None:
        timestamp = timestamp.astimezone()
    return timestamp.isoformat(timespec="seconds")


def read_csv_measurements(file_path):
    """Read legacy cortisol CSVs or multi-sensor CortiTrack CSVs."""
    measurements = []
    with open(file_path, "r", encoding="utf-8-sig", newline="") as csv_file:
        reader = csv.DictReader(csv_file)
        if reader.fieldnames is None:
            raise ValueError("The CSV file is empty.")

        reader.fieldnames = [name.strip().lower() for name in reader.fieldnames]
        fields = set(reader.fieldnames)
        multi_sensor = "timestamp" in fields and bool(fields & set(METRICS))
        legacy_cortisol = {"timestamp", "cortisol"}.issubset(fields)
        if not multi_sensor and not legacy_cortisol:
            raise ValueError(
                "CSV must include timestamp and at least one supported metric "
                "column: " + ", ".join(METRICS)
            )

        for line_number, row in enumerate(reader, start=2):
            try:
                timestamp = parse_timestamp(row["timestamp"])
                notes = (row.get("notes") or "").strip()
                found_metric = False
                for metric, (_, default_unit, _) in METRICS.items():
                    raw_value = (row.get(metric) or "").strip()
                    if not raw_value:
                        continue

                    found_metric = True
                    value = float(raw_value)
                    if not math.isfinite(value):
                        raise ValueError(f"{metric} must be a finite number.")
                    if value < 0 and metric != "temperature":
                        raise ValueError(f"{metric} cannot be negative.")

                    unit_field = f"{metric}_unit"
                    raw_unit = row.get(unit_field)
                    if metric == "cortisol":
                        raw_unit = raw_unit or row.get("unit")
                    unit = (raw_unit or default_unit).strip()
                    if not unit:
                        unit = default_unit
                    if metric == "cortisol" and unit not in UNITS:
                        raise ValueError(
                            "cortisol unit must be one of: " + ", ".join(UNITS)
                        )

                    measurements.append({
                        "timestamp": timestamp,
                        "value": value,
                        "unit": unit,
                        "metric": metric,
                        "source": "CortiTrack CSV",
                        "notes": notes,
                    })
                if not found_metric:
                    raise ValueError("row must contain at least one sensor value.")
            except (AttributeError, TypeError, ValueError) as error:
                raise ValueError(
                    f"Invalid data on CSV line {line_number}: {error}"
                ) from error

    return measurements


# Local database
class MeasurementStore:
    """SQLite storage layer; kept independent from the user interface."""

    def __init__(self, path=DATABASE_PATH):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(self.path)) as connection, connection:
            connection.execute("""
                CREATE TABLE IF NOT EXISTS measurements (
                    id INTEGER PRIMARY KEY,
                    timestamp TEXT NOT NULL,
                    value REAL NOT NULL,
                    unit TEXT NOT NULL,
                    metric TEXT NOT NULL DEFAULT 'cortisol',
                    source TEXT NOT NULL,
                    notes TEXT NOT NULL DEFAULT ''
                )
            """)
            columns = {
                row[1] for row in connection.execute(
                    "PRAGMA table_info(measurements)"
                ).fetchall()
            }
            if "metric" not in columns:
                connection.execute(
                    "ALTER TABLE measurements ADD COLUMN "
                    "metric TEXT NOT NULL DEFAULT 'cortisol'"
                )

    def add(self, measurement):
        with closing(sqlite3.connect(self.path, timeout=10)) as connection, connection:
            connection.execute(
                """INSERT INTO measurements
                   (timestamp, value, unit, metric, source, notes)
                   VALUES (?, ?, ?, ?, ?, ?)""",
                (
                    measurement["timestamp"],
                    measurement["value"],
                    measurement["unit"],
                    measurement.get("metric", "cortisol"),
                    measurement["source"],
                    measurement.get("notes", ""),
                ),
            )

    def add_many(self, measurements):
        with closing(sqlite3.connect(self.path, timeout=10)) as connection, connection:
            connection.executemany(
                """INSERT INTO measurements
                   (timestamp, value, unit, metric, source, notes)
                   VALUES (?, ?, ?, ?, ?, ?)""",
                [
                    (
                        item["timestamp"],
                        item["value"],
                        item["unit"],
                        item.get("metric", "cortisol"),
                        item["source"],
                        item.get("notes", ""),
                    )
                    for item in measurements
                ],
            )

    def recent(self, limit=500):
        with closing(sqlite3.connect(self.path, timeout=10)) as connection, connection:
            rows = connection.execute(
                """SELECT id, timestamp, value, unit, metric, source, notes
                   FROM measurements
                   ORDER BY timestamp DESC, id DESC
                   LIMIT ?""",
                (limit,),
            ).fetchall()

        return [
            {
                "id": row[0],
                "timestamp": row[1],
                "value": row[2],
                "unit": row[3],
                "metric": row[4],
                "source": row[5],
                "notes": row[6],
            }
            for row in rows
        ]

    def all(self):
        with closing(sqlite3.connect(self.path, timeout=10)) as connection, connection:
            rows = connection.execute(
                """SELECT timestamp, value, unit, metric, source, notes
                   FROM measurements
                   ORDER BY timestamp, id"""
            ).fetchall()

        return [
            {
                "timestamp": row[0],
                "value": row[1],
                "unit": row[2],
                "metric": row[3],
                "source": row[4],
                "notes": row[5],
            }
            for row in rows
        ]

    def delete_test_data(self):
        with closing(sqlite3.connect(self.path, timeout=10)) as connection, connection:
            cursor = connection.execute(
                "DELETE FROM measurements WHERE source = ?",
                ("SIMULATED (test)",),
            )
            return cursor.rowcount



# Sensor adapters — included in this file so no sensor_adapters.py is needed

def decode_ble_payload(data, payload_format):
    """Decode a BLE notification payload into a numeric cortisol value."""
    if payload_format == "UTF-8 number":
        raw = bytes(data).decode("utf-8").strip()
        return parse_value(raw)

    if payload_format == "Float32 little-endian":
        if len(data) < 4:
            raise ValueError("BLE payload needs at least 4 bytes for Float32.")
        value = struct.unpack("<f", bytes(data[:4]))[0]
        return parse_value(value)

    if payload_format == "Float32 big-endian":
        if len(data) < 4:
            raise ValueError("BLE payload needs at least 4 bytes for Float32.")
        value = struct.unpack(">f", bytes(data[:4]))[0]
        return parse_value(value)

    raise ValueError(f"Unsupported BLE payload format: {payload_format}")


def decode_ble_readings(data, payload_format):
    """Decode one BLE notification into one or both sensor measurements."""
    if payload_format == "JSON object (cortisol, heart_rate)":
        try:
            payload = json.loads(bytes(data).decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as error:
            raise ValueError("BLE JSON payload must be valid UTF-8 JSON.") from error
        if not isinstance(payload, dict) or not {
            "cortisol", "heart_rate"
        }.issubset(payload):
            raise ValueError(
                "BLE JSON payload must include cortisol and heart_rate."
            )
        raw_values = (payload["cortisol"], payload["heart_rate"])
    elif payload_format == "CSV pair (cortisol,heart_rate)":
        fields = bytes(data).decode("utf-8").strip().split(",")
        if len(fields) != 2:
            raise ValueError(
                "BLE CSV payload must contain cortisol,heart_rate."
            )
        raw_values = fields
    elif payload_format in (
        "Float32 pair little-endian", "Float32 pair big-endian"
    ):
        if len(data) != 8:
            raise ValueError("BLE Float32 pair payload must be exactly 8 bytes.")
        byte_order = "<" if payload_format.endswith("little-endian") else ">"
        raw_values = struct.unpack(f"{byte_order}ff", bytes(data))
    else:
        return [("cortisol", decode_ble_payload(data, payload_format))]

    try:
        cortisol, heart_rate = (parse_value(value) for value in raw_values)
    except (TypeError, ValueError) as error:
        raise ValueError(
            "BLE cortisol and heart_rate values must be finite, non-negative numbers."
        ) from error
    return [("cortisol", cortisol), ("heart_rate", heart_rate)]


class DemoSensorAdapter:
    """Creates clearly labeled simulated readings for interface testing."""

    def __init__(self, unit):
        self.unit = unit

    def run(self, stop_event, on_reading, on_status, on_error):
        on_status("Demo mode running — these are simulated test values.")
        cortisol = 8.0
        heart_rate = 72.0
        step = 0
        while not stop_event.wait(3.0):
            cortisol += (0.35 if step % 2 == 0 else -0.18)
            cortisol = max(0.1, cortisol)
            heart_rate += (2.0 if step % 2 == 0 else -1.0)
            heart_rate = max(45.0, heart_rate)
            step += 1
            on_reading(
                cortisol, self.unit, "Demo (simulated)",
                "Simulated test data", "cortisol"
            )
            on_reading(
                heart_rate, "bpm", "Demo (simulated)",
                "Simulated test data", "heart_rate"
            )


class BleSensorAdapter:
    """Reads numeric BLE notifications using the selected payload format."""

    def __init__(self, address, characteristic, payload_format, unit):
        self.address = address
        self.characteristic = characteristic
        self.payload_format = payload_format
        self.unit = unit

    def run(self, stop_event, on_reading, on_status, on_error):
        if not BLEAK_AVAILABLE:
            raise RuntimeError(
                "Bluetooth support requires Bleak. Install it with: pip install bleak"
            )
        asyncio.run(self._run_async(stop_event, on_reading, on_status, on_error))

    async def _run_async(self, stop_event, on_reading, on_status, on_error):
        def notification_handler(_sender, data):
            try:
                readings = decode_ble_readings(data, self.payload_format)
                for metric, value in readings:
                    unit = self.unit if metric == "cortisol" else METRICS[metric][1]
                    on_reading(
                        value, unit, "Bluetooth LE", "BLE notification", metric
                    )
            except (ValueError, UnicodeDecodeError, struct.error) as error:
                on_error(f"Could not decode BLE notification: {error}")

        try:
            on_status(f"Connecting to {self.address}…")
            async with BleakClient(self.address) as client:
                if not client.is_connected:
                    raise RuntimeError("Could not connect to the Bluetooth device.")
                await client.start_notify(self.characteristic, notification_handler)
                on_status("Bluetooth connected — waiting for notifications.")
                while not stop_event.is_set() and client.is_connected:
                    await asyncio.sleep(0.2)
                try:
                    await client.stop_notify(self.characteristic)
                except Exception:
                    pass
        except Exception as error:
            on_error(str(error))

# Custom-painted graph and heart-rate waveform
class BarChart(QWidget):
    """Draw timestamped sensor readings as bars or a line chart."""

    def __init__(self, metric, parent=None):
        super().__init__(parent)
        self.metric = metric
        self.points = []
        self.line_mode = False
        self.setMinimumHeight(155)
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)

    def set_points(self, points, line_mode=False):
        self.points = list(points)
        self.line_mode = line_mode
        self.update()

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        if self.metric == "heart_rate":
            background = QLinearGradient(0, 0, 0, self.height())
            background.setColorAt(0, QColor(COLORS["dark_purple"]))
            background.setColorAt(1, QColor(COLORS["black"]))
            painter.fillRect(self.rect(), background)
            axis_color = QColor("#E8DFF5")
            label_color = QColor("#F4ECFF")
        else:
            painter.fillRect(self.rect(), QColor(COLORS["panel"]))
            axis_color = QColor(COLORS["dark_blue"])
            label_color = QColor(COLORS["teal_dark"])

        width, height = self.width(), self.height()
        left, right, top, bottom = 46, width - 14, 18, height - 34
        if right <= left or bottom <= top:
            return

        painter.setPen(QPen(axis_color, 2))
        painter.drawLine(left, top, left, bottom)
        painter.drawLine(left, bottom, right, bottom)
        if not self.points:
            painter.setPen(label_color)
            painter.setFont(QFont("Arial Rounded MT Bold", 11))
            painter.drawText(
                self.rect(), Qt.AlignCenter,
                f"No {METRICS[self.metric][0].lower()} data yet"
            )
            return

        # Keep charts readable while showing the span of an imported recording.
        # Evenly sample large CSV datasets instead of showing only their final seconds.
        if len(self.points) > 48:
            indexes = sorted({round(i * (len(self.points) - 1) / 47) for i in range(48)})
            visible_points = [self.points[i] for i in indexes]
        else:
            visible_points = self.points
        values = [point["value"] for point in visible_points]
        maximum = max(max(values), 1.0) * 1.12
        if self.line_mode:
            line_color = QColor(METRICS[self.metric][2])
            if self.metric == "heart_rate":
                line_gradient = QLinearGradient(0, bottom, 0, top)
                line_gradient.setColorAt(0, QColor("#FC003B"))
                line_gradient.setColorAt(1, QColor("#FFB000"))
                line_brush = QBrush(line_gradient)
            else:
                line_brush = QBrush(line_color)

            line_points = []
            for index, value in enumerate(values):
                x = (
                    (left + right) / 2
                    if len(values) == 1
                    else left + index * (right - left) / (len(values) - 1)
                )
                y = bottom - (bottom - top) * value / maximum
                line_points.append(QPointF(x, y))

            painter.setPen(QPen(line_brush, 3, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
            for start, end in zip(line_points, line_points[1:]):
                painter.drawLine(start, end)
            painter.setPen(Qt.NoPen)
            painter.setBrush(line_brush)
            for point in line_points:
                painter.drawEllipse(point, 4, 4)
        else:
            slot_width = (right - left) / len(values)
            bar_width = min(46.0, max(7.0, slot_width * 0.82))
            painter.setPen(Qt.NoPen)
            for index, value in enumerate(values):
                bar_height = max(3.0, (bottom - top) * value / maximum)
                x = left + index * slot_width + (slot_width - bar_width) / 2
                if self.metric == "heart_rate":
                    bar_gradient = QLinearGradient(0, bottom, 0, bottom - bar_height)
                    bar_gradient.setColorAt(0, QColor("#FC003B"))
                    bar_gradient.setColorAt(1, QColor("#FFB000"))
                    painter.setBrush(QBrush(bar_gradient))
                else:
                    painter.setBrush(QColor(METRICS[self.metric][2]))
                painter.drawRoundedRect(
                    QRectF(x, bottom - bar_height, bar_width, bar_height), 3, 3
                )

        painter.setPen(label_color)
        painter.setFont(QFont("Arial Rounded MT Bold", 9))
        painter.drawText(4, top + 5, f"{maximum:.3g}")
        painter.drawText(24, bottom, "0")
        label_format = "%I %p" if self.line_mode else "%b %d"
        first = datetime.fromisoformat(
            visible_points[0]["timestamp"]
        ).astimezone().strftime(label_format)
        last = datetime.fromisoformat(
            visible_points[-1]["timestamp"]
        ).astimezone().strftime(label_format)
        painter.drawText(left, height - 10, first)
        painter.drawText(max(left, right - 55), height - 10, last)


class OverviewLineChart(QWidget):
    """Draw all daily metrics as normalized, connected line series."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.series = {metric: [] for metric in METRICS}
        self.setMinimumHeight(300)
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)

    def set_series(self, series):
        self.series = {
            metric: list(series.get(metric, []))
            for metric in METRICS
        }
        self.update()

    def _series_brush(self, metric, top, bottom):
        if metric == "heart_rate":
            gradient = QLinearGradient(0, bottom, 0, top)
            gradient.setColorAt(0, QColor("#FC003B"))
            gradient.setColorAt(1, QColor("#FFB000"))
            return QBrush(gradient)
        return QBrush(QColor(METRICS[metric][2]))

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        painter.fillRect(self.rect(), QColor(COLORS["panel"]))

        width, height = self.width(), self.height()
        left, right, top, bottom = 54, width - 18, 58, height - 38
        if right <= left or bottom <= top:
            return

        axis_color = QColor(COLORS["dark_blue"])
        label_color = QColor(COLORS["teal_dark"])
        painter.setFont(QFont("Arial Rounded MT Bold", 9))
        cell_width = (right - left) / len(METRICS)
        for index, (metric, (name, unit, _)) in enumerate(METRICS.items()):
            legend_brush = self._series_brush(metric, top, bottom)
            x = left + index * cell_width
            painter.setPen(QPen(legend_brush, 3, Qt.SolidLine, Qt.RoundCap))
            painter.drawLine(QPointF(x + 2, 27), QPointF(x + 23, 27))
            painter.setPen(label_color)
            painter.drawText(
                QRectF(x + 30, 16, cell_width - 32, 24),
                Qt.AlignVCenter | Qt.AlignLeft,
                f"{name} ({unit})",
            )

        painter.setFont(QFont("Arial Rounded MT Bold", 9))
        for level in (0, 25, 50, 75, 100):
            y = bottom - (bottom - top) * level / 100
            painter.setPen(QPen(QColor("#B9DCD9"), 1))
            painter.drawLine(QPointF(left, y), QPointF(right, y))
            painter.setPen(label_color)
            painter.drawText(8, int(y + 4), str(level))
        painter.setPen(QPen(axis_color, 2))
        painter.drawLine(left, top, left, bottom)
        painter.drawLine(left, bottom, right, bottom)

        all_times = [
            datetime.fromisoformat(point["timestamp"]).astimezone().timestamp()
            for points in self.series.values()
            for point in points
        ]
        if not all_times:
            painter.setPen(label_color)
            painter.drawText(
                QRectF(left, top, right - left, bottom - top),
                Qt.AlignCenter,
                "No daily sensor data yet",
            )
            return

        first_time, last_time = min(all_times), max(all_times)
        time_span = last_time - first_time
        for metric, points in self.series.items():
            if not points:
                continue
            ordered_points = sorted(
                points,
                key=lambda point: datetime.fromisoformat(
                    point["timestamp"]
                ).astimezone().timestamp(),
            )
            values = [point["value"] for point in ordered_points]
            minimum, maximum = min(values), max(values)
            line_points = []
            for point, value in zip(ordered_points, values):
                timestamp = datetime.fromisoformat(
                    point["timestamp"]
                ).astimezone().timestamp()
                x = (
                    (left + right) / 2
                    if time_span == 0
                    else left + (timestamp - first_time) / time_span * (right - left)
                )
                normalized = (
                    50 if maximum == minimum
                    else (value - minimum) / (maximum - minimum) * 100
                )
                y = bottom - (bottom - top) * normalized / 100
                line_points.append(QPointF(x, y))

            series_brush = self._series_brush(metric, top, bottom)
            painter.setPen(QPen(
                series_brush, 3, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin
            ))
            for start, end in zip(line_points, line_points[1:]):
                painter.drawLine(start, end)
            painter.setPen(Qt.NoPen)
            painter.setBrush(series_brush)
            for point in line_points:
                painter.drawEllipse(point, 4, 4)

        painter.setPen(label_color)
        first_label = datetime.fromtimestamp(first_time).astimezone().strftime("%I %p")
        last_label = datetime.fromtimestamp(last_time).astimezone().strftime("%I %p")
        painter.drawText(left, height - 10, first_label)
        painter.drawText(max(left, right - 55), height - 10, last_label)


class HeartWave(QWidget):
    """Draws a decorative ECG-style line; this is not measured ECG data."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setMinimumHeight(85)

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        w, h = self.width(), self.height()
        points = [
            QPointF(w * x, h * y)
            for x, y in [
                (0.02, .56), (.12, .56), (.18, .35), (.28, .70),
                (.38, .48), (.48, .48), (.56, .16), (.65, .78),
                (.73, .48), (.98, .48)
            ]
        ]
        path = QPainterPath(points[0])
        for point in points[1:]:
            path.lineTo(point)

        gradient = QLinearGradient(0, 0, w, 0)
        gradient.setColorAt(0, QColor(COLORS["red"]))
        gradient.setColorAt(1, QColor("#FFB000"))
        painter.setPen(QPen(
            gradient, 5, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin
        ))
        painter.drawPath(path)



class GradientBorderFrame(QFrame):
    """Custom angular panel with a pink-to-purple border."""

    def __init__(
        self,
        background_color,
        border_width=5,
        radius=18,
        parent=None,
        background_gradient=None
    ):
        super().__init__(parent)

        self.background_color = QColor(background_color)
        self.background_gradient = background_gradient
        self.border_width = border_width
        self.radius = radius

        self.setFrameShape(QFrame.NoFrame)
        self.setAttribute(Qt.WA_TranslucentBackground)

    def panel_path(self):
        # Use the panel's current size.
        w = self.width()
        h = self.height()

        # Distance used to cut the corners.
        cut = min(35, w / 8, h / 8)

        # Define the angular panel shape.
        path = QPainterPath()
        path.moveTo(cut, 0)
        path.lineTo(w - cut, 0)
        path.lineTo(w, cut)
        path.lineTo(w, h - cut)
        path.lineTo(w - cut, h)
        path.lineTo(cut, h)
        path.lineTo(0, h - cut)
        path.lineTo(0, cut)
        path.closeSubpath()

        return path

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)

        # Draw the outer angular shape.
        outer = self.panel_path()

        # Create a slightly smaller shape for the interior.
        inset = self.border_width
        w = self.width()
        h = self.height()
        cut = min(35, w / 8, h / 8)

        inner = QPainterPath()
        inner.moveTo(cut + inset, inset)
        inner.lineTo(w - cut - inset, inset)
        inner.lineTo(w - inset, cut + inset)
        inner.lineTo(w - inset, h - cut - inset)
        inner.lineTo(w - cut - inset, h - inset)
        inner.lineTo(cut + inset, h - inset)
        inner.lineTo(inset, h - cut - inset)
        inner.lineTo(inset, cut + inset)
        inner.closeSubpath()

        # Draw the pink-to-purple border.
        border_gradient = QLinearGradient(0, 0, 0, h)
        border_gradient.setColorAt(0, QColor(COLORS["pink"]))
        border_gradient.setColorAt(1, QColor(COLORS["purple"]))

        painter.setPen(Qt.NoPen)
        painter.setBrush(QBrush(border_gradient))
        painter.drawPath(outer)

        # Draw the panel interior.
        if self.background_gradient:
            fill_gradient = QLinearGradient(0, inset, 0, h - inset)
            fill_gradient.setColorAt(
                0, QColor(self.background_gradient[0])
            )
            fill_gradient.setColorAt(
                1, QColor(self.background_gradient[1])
            )
            painter.setBrush(QBrush(fill_gradient))
        else:
            painter.setBrush(QBrush(self.background_color))

        painter.drawPath(inner)



class HeartRatePanel(GradientBorderFrame):
    """Heart-rate card. Displays unavailable until actual HR data is provided."""

    def __init__(self):
        super().__init__(
            COLORS["black"],
            border_width=5,
            radius=20,
            background_gradient=(
                COLORS["dark_purple"],
                COLORS["black"],
            ),
        )
        self.setObjectName("heartPanel")
        layout = QVBoxLayout(self)
        layout.setContentsMargins(30, 20, 24, 20)
        layout.setSpacing(8)

        self.number = QLabel("—")
        self.number.setObjectName("heartNumber")
        self.number.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        layout.addWidget(self.number)

        self.wave = HeartWave()
        layout.addWidget(self.wave, 1)

        self.caption = QLabel("HEART RATE · BPM")
        self.caption.setObjectName("heartCaption")
        self.caption.setAlignment(Qt.AlignCenter)
        layout.addWidget(self.caption)

# Custom tabs

class AngularTabButton(QPushButton):
    """A cohesive rounded segment in the shared navigation ribbon."""

    def __init__(self, text, parent=None):
        super().__init__(text, parent)
        self.setCheckable(True)
        self.setCursor(Qt.PointingHandCursor)
        self.setMinimumSize(130, 58)
        self.setMouseTracking(True)
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)
        self.setStyleSheet("background: transparent; border: none; padding: 0;")

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        rect = self.rect().adjusted(4, 5, -4, -5)

        if self.isChecked():
            fill = QColor(COLORS["outer"])
            text_color = QColor(COLORS["black"])
            accent = QColor(COLORS["pink"])
        elif self.underMouse():
            fill = QColor("#252044")
            text_color = QColor(COLORS["outer"])
            accent = QColor(COLORS["purple"])
        else:
            fill = QColor("#100D25")
            text_color = QColor(COLORS["white"])
            accent = QColor("#38304F")

        painter.setPen(QPen(accent, 1.5))
        painter.setBrush(QBrush(fill))
        painter.drawRoundedRect(rect, 12, 12)

        if self.isChecked():
            painter.setPen(QPen(QColor(COLORS["pink"]), 3, Qt.SolidLine, Qt.RoundCap))
            painter.drawLine(
                int(rect.left() + 16), int(rect.bottom() - 3),
                int(rect.right() - 16), int(rect.bottom() - 3)
            )

        painter.setPen(text_color)
        font = QFont("Arial Rounded MT Bold", 12)
        font.setBold(True)
        painter.setFont(font)
        painter.drawText(rect.adjusted(5, 0, -5, 0), Qt.AlignCenter, self.text())


class AngularNavBar(QWidget):

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setFixedHeight(68)
        self.setMinimumWidth(560)

        layout = QHBoxLayout(self)
        layout.setContentsMargins(8, 3, 8, 3)
        layout.setSpacing(5)

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        panel = self.rect().adjusted(0, 1, -1, -1)
        painter.setPen(QPen(QColor(COLORS["purple"]), 1.5))
        painter.setBrush(QColor("#050505"))
        painter.drawRoundedRect(panel, 17, 17)


# Main application window
class CortiTrackWindow(QMainWindow):
    def __init__(self):
        super().__init__()
        self.store = MeasurementStore()
        self.measurements = []
        self.events = queue.Queue()
        self.sensor_stop = None
        self.sensor_thread = None
        self.tracking_start_buttons = []
        self.tracking_stop_buttons = []

        self.setWindowTitle(APP_NAME)
        self.setMinimumSize(960, 680)
        self.resize(1400, 900)
        if LOGO_PATH.exists():
            self.setWindowIcon(QIcon(str(LOGO_PATH)))

        self._build_ui()
        self.refresh()

        self.event_timer = QTimer(self)
        self.event_timer.timeout.connect(self.process_events)
        self.event_timer.start(150)

    def _build_ui(self):
        central = QWidget()
        central.setObjectName("central")
        self.setCentralWidget(central)
        
        # Outer layout with margins and spacing
        outer = QVBoxLayout(central)
        outer.setContentsMargins(0,0,0,0)
        outer.setSpacing(0)

        border = QFrame()
        border.setObjectName("outerFrame")
        outer.addWidget(border, 1)

        root = QVBoxLayout(border)
        root.setContentsMargins(24, 18, 24, 20)
        root.setSpacing(8)

        # Header: logo and navigation
        
        # Header: logo and shared navigation ribbon
        header = QHBoxLayout()
        header.setContentsMargins(0, 0, 0, 0)
        header.setSpacing(12)

        logo = QLabel()
        if LOGO_PATH.exists():
            logo.setPixmap(QPixmap(str(LOGO_PATH)).scaled(
                175, 82, Qt.KeepAspectRatio, Qt.SmoothTransformation
            ))
        else:
            logo.setText("CortiTrack")
            logo.setObjectName("brandFallback")

        logo.setMinimumWidth(175)
        header.addWidget(logo)

        header.addStretch(1)

        # Create the navigation buttons
        self.nav_dashboard = AngularTabButton("CORTISOL")
        self.nav_sensor = AngularTabButton("HEART RATE")
        self.nav_readings = AngularTabButton("UPLOAD DATA")
        self.nav_serial = AngularTabButton("SERIAL")
        self.nav_about = AngularTabButton("OVERVIEW")

        self.nav_buttons = [
            self.nav_dashboard,
            self.nav_sensor,
            self.nav_readings,
            self.nav_serial,
            self.nav_about,
        ]

        # Put the buttons INSIDE the shared black ribbon
        self.nav_ribbon = AngularNavBar()
        nav_layout = self.nav_ribbon.layout()

        for button in self.nav_buttons:
            nav_layout.addWidget(button, 1)

        header.addWidget(self.nav_ribbon, 3)
        root.addLayout(header)


        self.pages = QStackedWidget()
        root.addWidget(self.pages, 1)

        self.dashboard_page = QWidget()
        self.heart_rate_page = QWidget()
        self.readings_page = QWidget()
        self.serial_page = QWidget()
        self.about_page = QWidget()
        for page in (
            self.dashboard_page, self.heart_rate_page,
            self.readings_page, self.serial_page, self.about_page
        ):
            self.pages.addWidget(page)

        self._build_dashboard()
        self._build_heart_rate_page()
        self.sensor_page = QWidget()
        self._build_readings_page()
        self._build_sensor_page()
        self._build_serial_page()
        self._build_about_page()

        self.nav_dashboard.clicked.connect(lambda: self.show_page(0))
        self.nav_sensor.clicked.connect(lambda: self.show_page(1))
        self.nav_readings.clicked.connect(lambda: self.show_page(2))
        self.nav_serial.clicked.connect(lambda: self.show_page(3))
        self.nav_about.clicked.connect(lambda: self.show_page(4))

        self.setStyleSheet(f"""
            QWidget#central {{
                background: qlineargradient(
                    x1:0, y1:0, x2:0, y2:1,
                    stop:0 {COLORS['cyan']},
                    stop:0.45 {COLORS['blue']},
                    stop:1 {COLORS['deep_blue']}
                );
            }}
            QFrame#outerFrame {{
                background: transparent;
                border: 8px solid {COLORS['outer']};
                border-radius: 24px;
            }}
            QLabel#brandFallback {{
                color: {COLORS['white']};
                font-size: 25px;
                font-weight: 900;
            }}
            QPushButton {{
                background: transparent;
                color: {COLORS['white']};
                border: none;
                border-radius: 0;
                padding: 0;
                font-size: 13px;
                font-weight: 900;
            }}

            QPushButton:hover {{
                color: {COLORS['outer']};
            }}
            QPushButton#demoButton, QPushButton#clearTestDataButton {{
                background: qlineargradient(
                    x1:0, y1:0, x2:1, y2:0,
                    stop:0 {COLORS['outer']}, stop:1 {COLORS['cyan']}
                );
                color: {COLORS['black']};
                border: 2px solid {COLORS['pink']};
                border-radius: 12px;
                padding: 8px 14px;
                font-size: 12px;
                font-weight: 900;
            }}
            QPushButton#demoButton:hover, QPushButton#clearTestDataButton:hover {{
                background: {COLORS['white']};
                color: {COLORS['dark_purple']};
                border: 2px solid {COLORS['outer']};
            }}
            QPushButton#trackingStart, QPushButton#trackingStop {{
                color: white;
                border: 2px solid {COLORS['white']};
                border-radius: 12px;
                padding: 10px 20px;
                font-size: 16px;
                font-weight: 900;
            }}
            QPushButton#trackingStart {{
                background: {COLORS['teal_dark']};
            }}
            QPushButton#trackingStart:hover {{
                background: {COLORS['teal']};
                color: {COLORS['dark_blue']};
            }}
            QPushButton#trackingStop {{
                background: {COLORS['red']};
            }}
            QPushButton#trackingStop:hover {{
                background: #FF5A78;
            }}
            QPushButton#trackingStart:disabled, QPushButton#trackingStop:disabled {{
                background: #888888;
                color: #E5E5E5;
                border-color: #AAAAAA;
            }}
            QFrame#panel {{
                background: transparent;
                border: none;
            }}
            QFrame#heartPanel {{
                background: transparent;
                border: none;
            }}
            QLabel#heartNumber {{
                color: {COLORS['red']};
                font-size: 44px;
                font-weight: 900;
            }}
            QLabel#heartCaption {{
                color: {COLORS['red']};
                font-size: 15px;
                font-weight: 900;
            }}
            QLabel#panelTitle {{
                color: {COLORS['teal_dark']};
                font-size: 18px;
                font-weight: 900;
            }}
            QLabel#infoText {{
                color: {COLORS['teal_dark']};
                font-size: 16px;
                font-weight: 800;
            }}
            QLabel#subtle {{
                color: #E6FFFF;
                font-size: 11px;
            }}
            QLabel {{
                color: #123D55;
            }}
            QLineEdit, QComboBox {{
                background: white;
                color: #14213D;
                border: 2px solid #A4DCD9;
                border-radius: 7px;
                padding: 7px;
                min-height: 22px;
            }}
            QPushButton#rangeTab {{
                background: #D9F7F4;
                color: #124F55;
                border: 1px solid #A4DCD9;
                border-radius: 8px;
                padding: 8px 15px;
                font-size: 13px;
                font-weight: 800;
            }}
            QPushButton#rangeTab:checked {{
                background: {COLORS['teal_dark']};
                color: white;
            }}
            QPushButton#heartRateRangeTab {{
                background: #20103B;
                color: #F4ECFF;
                border: 1px solid {COLORS['red']};
                border-radius: 8px;
                padding: 8px 15px;
                font-size: 13px;
                font-weight: 800;
            }}
            QPushButton#heartRateRangeTab:hover {{
                border: 1px solid #FFB000;
            }}
            QPushButton#heartRateRangeTab:checked {{
                background: qlineargradient(
                    x1:0, y1:0, x2:1, y2:0,
                    stop:0 {COLORS['red']}, stop:1 #FFB000
                );
                color: {COLORS['black']};
            }}
            QTableWidget {{
                background: {COLORS['panel']};
                alternate-background-color: #D9F7F4;
                color: #14213D;
                gridline-color: #B9DCD9;
                border: 2px solid {COLORS['pink']};
                border-radius: 8px;
                selection-background-color: #B7EEE8;
                selection-color: #14213D;
            }}
            QHeaderView::section {{
                background: #D0F7F2;
                color: #124F55;
                padding: 7px;
                font-weight: bold;
                border: 0;
            }}
        """)

        self.show_page(0)

    def _build_dashboard(self):
        layout = QVBoxLayout(self.dashboard_page)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(10)
        chart_panel = GradientBorderFrame(COLORS["panel"])
        chart_panel.setObjectName("panel")
        chart_layout = QVBoxLayout(chart_panel)
        chart_layout.setContentsMargins(38, 20, 30, 22)
        chart_layout.setSpacing(10)

        title_row = QHBoxLayout()
        chart_title = QLabel("CORTISOL LEVELS")
        chart_title.setObjectName("panelTitle")
        title_row.addWidget(chart_title)
        title_row.addStretch(1)
        title_row.addWidget(QLabel("UNIT"))
        self.chart_unit = QComboBox()
        self.chart_unit.addItems(UNITS)
        self.chart_unit.currentTextChanged.connect(self.draw_charts)
        title_row.addWidget(self.chart_unit)
        chart_layout.addLayout(title_row)
        self._add_tracking_controls(chart_layout)

        self.cortisol_chart = BarChart("cortisol")
        self.chart = self.cortisol_chart
        self._add_period_controls(chart_layout, "cortisol")
        chart_layout.addWidget(self.chart, 1)
        layout.addWidget(chart_panel, 1)

    def _add_tracking_controls(self, layout):
        row = QHBoxLayout()
        row.setSpacing(12)
        start_button = QPushButton("START TRACKING")
        start_button.setObjectName("trackingStart")
        start_button.setMinimumSize(190, 58)
        start_button.clicked.connect(self.start_sensor)
        stop_button = QPushButton("STOP TRACKING")
        stop_button.setObjectName("trackingStop")
        stop_button.setMinimumSize(190, 58)
        stop_button.setEnabled(False)
        stop_button.clicked.connect(self.stop_sensor)
        self.tracking_start_buttons.append(start_button)
        self.tracking_stop_buttons.append(stop_button)
        row.addStretch(1)
        row.addWidget(start_button)
        row.addWidget(stop_button)
        layout.addLayout(row)

    def _build_heart_rate_page(self):
        layout = QVBoxLayout(self.heart_rate_page)
        layout.setContentsMargins(0, 0, 0, 0)
        panel = GradientBorderFrame(
            COLORS["black"],
            background_gradient=(COLORS["dark_purple"], COLORS["black"]),
        )
        panel.setObjectName("panel")
        panel_layout = QVBoxLayout(panel)
        panel_layout.setContentsMargins(38, 20, 30, 22)
        panel_layout.setSpacing(10)
        title = QLabel("HEART RATE · BPM")
        title.setObjectName("heartCaption")
        panel_layout.addWidget(title)
        self._add_tracking_controls(panel_layout)

        # Dedicated pulse window, based on the earlier HeartRatePanel concept.
        self.pulse_panel = HeartRatePanel()
        self.pulse_panel.setMinimumHeight(185)
        panel_layout.addWidget(self.pulse_panel, 0)

        self.heart_rate_chart = BarChart("heart_rate")
        self._add_period_controls(panel_layout, "heart_rate")
        panel_layout.addWidget(self.heart_rate_chart, 1)
        layout.addWidget(panel, 1)

    def _add_period_controls(self, layout, series):
        if not hasattr(self, "chart_periods"):
            self.chart_periods = {}
            self.period_buttons = {}
        self.chart_periods.setdefault(series, "All" if series == "heart_rate" else "Month")
        row = QHBoxLayout()
        row.setSpacing(9)
        row.addWidget(QLabel("RANGE"))
        self.period_buttons[series] = []
        for label in ("Day", "Week", "Month", "Year", "All"):
            button = QPushButton(label)
            button.setObjectName(
                "heartRateRangeTab" if series == "heart_rate" else "rangeTab"
            )
            button.setCheckable(True)
            button.setMinimumSize(78, 40)
            button.setSizePolicy(QSizePolicy.Fixed, QSizePolicy.Fixed)
            button.setChecked(label == self.chart_periods[series])
            button.clicked.connect(
                lambda checked=False, period=label, key=series:
                    self.set_chart_period(key, period)
            )
            row.addWidget(button)
            self.period_buttons[series].append(button)
        row.addStretch(1)
        layout.addLayout(row)

    def set_chart_period(self, series, period):
        self.chart_periods[series] = period
        for button in self.period_buttons[series]:
            button.setChecked(button.text() == period)
        self.draw_charts()

    def _build_readings_page(self):
        layout = QVBoxLayout(self.readings_page)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(8)

        title = QLabel("UPLOAD CORTITRACK DATA")
        title.setObjectName("panelTitle")
        layout.addWidget(title)

        upload_panel = GradientBorderFrame(COLORS["panel"])
        upload_panel.setObjectName("panel")
        upload_layout = QVBoxLayout(upload_panel)
        upload_layout.setContentsMargins(18, 14, 18, 14)
        upload_layout.addWidget(QLabel(
            "Import a device CSV with timestamp and any of these optional "
            "readings: cortisol, heart_rate, skin_conductance, temperature. "
            "Empty sensor cells are skipped; unreported sensors stay blank."
        ))
        upload_buttons = QHBoxLayout()
        import_button = QPushButton("IMPORT DEVICE CSV")
        import_button.clicked.connect(self.import_csv)
        template_button = QPushButton("SAVE CSV TEMPLATE")
        template_button.clicked.connect(self.save_csv_template)
        self.simulate_button = QPushButton("Demo")
        self.simulate_button.setObjectName("demoButton")
        self.simulate_button.setMinimumSize(150, 44)
        self.simulate_button.setToolTip(
            "Add clearly labeled simulated readings to preview all charts."
        )
        self.simulate_button.clicked.connect(self.simulate_test_data)
        self.clear_simulation_button = QPushButton("CLEAR TEST DATA")
        self.clear_simulation_button.setObjectName("clearTestDataButton")
        self.clear_simulation_button.setMinimumSize(150, 44)
        self.clear_simulation_button.setToolTip(
            "Remove the synthetic readings loaded by Demo."
        )
        self.clear_simulation_button.clicked.connect(self.clear_test_data)
        upload_buttons.addWidget(import_button)
        upload_buttons.addWidget(template_button)
        upload_buttons.addWidget(self.simulate_button)
        upload_buttons.addWidget(self.clear_simulation_button)
        upload_buttons.addStretch(1)
        upload_layout.addLayout(upload_buttons)
        layout.addWidget(upload_panel)

        form_frame = GradientBorderFrame(COLORS["panel"])
        form_frame.setObjectName("panel")
        form = QGridLayout(form_frame)
        form.setContentsMargins(16, 16, 16, 16)
        form.setHorizontalSpacing(12)
        form.setVerticalSpacing(8)

        form.addWidget(QLabel("Cortisol value"), 0, 0)
        self.value_input = QLineEdit()
        self.value_input.setPlaceholderText("Enter a non-negative number")
        form.addWidget(self.value_input, 1, 0)

        form.addWidget(QLabel("Unit"), 0, 1)
        self.unit_input = QComboBox()
        self.unit_input.addItems(UNITS)
        form.addWidget(self.unit_input, 1, 1)

        form.addWidget(QLabel("Notes (optional)"), 0, 2)
        self.notes_input = QLineEdit()
        self.notes_input.setPlaceholderText("Context, activity, or notes")
        form.addWidget(self.notes_input, 1, 2)

        save = QPushButton("SAVE READING")
        save.clicked.connect(self.save_manual)
        form.addWidget(save, 1, 3)

        for column in range(4):
            form.setColumnStretch(column, 1)
        layout.addWidget(form_frame)

        toolbar = QHBoxLayout()
        export_button = QPushButton("EXPORT CSV")
        export_button.clicked.connect(self.export_csv)
        toolbar.addWidget(export_button)
        toolbar.addStretch(1)
        layout.addLayout(toolbar)

        self.table = QTableWidget(0, 6)
        self.table.setHorizontalHeaderLabels(
            ["Date & time", "Metric", "Value", "Unit", "Source", "Notes"]
        )
        self.table.setAlternatingRowColors(True)
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.table.horizontalHeader().setSectionResizeMode(
            5, QHeaderView.Stretch
        )
        self.table.horizontalHeader().setSectionResizeMode(
            0, QHeaderView.ResizeToContents
        )
        layout.addWidget(self.table, 1)

    def _build_sensor_page(self):
        layout = QVBoxLayout(self.sensor_page)
        title = QLabel("LIVE SENSOR CONNECTION")
        title.setObjectName("panelTitle")
        layout.addWidget(title)

        panel = GradientBorderFrame(COLORS["panel"])
        panel.setObjectName("panel")
        form = QFormLayout(panel)
        form.setContentsMargins(20, 20, 20, 20)
        form.setSpacing(12)

        self.sensor_source = QComboBox()
        self.sensor_source.addItems(SENSOR_SOURCES)
        self.sensor_source.currentTextChanged.connect(self.update_sensor_fields)

        self.device_input = QLineEdit()
        self.device_input.setPlaceholderText("Bluetooth device address / ID")
        self.characteristic_input = QLineEdit()
        self.characteristic_input.setPlaceholderText(
            "Notification characteristic UUID"
        )
        self.payload_format = QComboBox()
        self.payload_format.addItems(BLE_FORMATS)

        form.addRow("Sensor source", self.sensor_source)
        form.addRow("Device address / ID", self.device_input)
        form.addRow("Notify characteristic UUID", self.characteristic_input)
        form.addRow("Payload format", self.payload_format)

        self.sensor_status = QLabel(
            "Demo mode creates simulated test readings. Select Bluetooth LE "
            "only when you know your device's address, characteristic UUID, "
            "and notification payload format."
        )
        self.sensor_status.setWordWrap(True)
        form.addRow("Status", self.sensor_status)

        self.sensor_button = QPushButton("START TRACKING")
        self.sensor_button.clicked.connect(self.toggle_sensor)
        form.addRow(self.sensor_button)

        if not BLEAK_AVAILABLE:
            self.sensor_status.setText(
                "Demo mode is available. To use Bluetooth LE, install Bleak "
                "with: pip install bleak"
            )

        layout.addWidget(panel)
        layout.addStretch(1)
        self.update_sensor_fields()

    def _build_serial_page(self):
        layout = QVBoxLayout(self.serial_page)
        layout.setContentsMargins(0, 0, 0, 0)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.NoFrame)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        scroll.setStyleSheet("QScrollArea { background: transparent; border: none; }")
        content = QWidget()
        content_layout = QVBoxLayout(content)
        content_layout.setContentsMargins(0, 0, 0, 0)
        content_layout.setSpacing(10)

        content_layout.addWidget(self.sensor_page)

        bluetooth_title = QLabel("BLUETOOTH (BT VIRTUAL)")
        bluetooth_title.setObjectName("panelTitle")
        content_layout.addWidget(bluetooth_title)
        panel = GradientBorderFrame(COLORS["panel"])
        panel.setObjectName("panel")
        panel_layout = QVBoxLayout(panel)
        panel_layout.setContentsMargins(20, 20, 20, 20)
        panel_layout.setSpacing(12)
        panel_layout.addWidget(QLabel(
            "Bluetooth (BT Virtual) serial input is reserved here for future "
            "use. This is a dummy placeholder; no device is connected and "
            "there is no serial data configured yet."
        ))
        self.serial_status = QLabel(
            "Status: BT Virtual dummy — waiting for device setup."
        )
        self.serial_status.setObjectName("infoText")
        self.serial_status.setWordWrap(True)
        panel_layout.addWidget(self.serial_status)
        self.serial_connect_button = QPushButton("CONNECT")
        self.serial_connect_button.setEnabled(False)
        panel_layout.addWidget(self.serial_connect_button)
        content_layout.addWidget(panel)

        serial_in_panel = GradientBorderFrame(COLORS["panel"])
        serial_in_panel.setObjectName("panel")
        serial_in_form = QFormLayout(serial_in_panel)
        serial_in_form.setContentsMargins(20, 20, 20, 20)
        serial_in_form.setSpacing(12)
        serial_in_title = QLabel("SERIAL IN · DIRECT CONNECTION")
        serial_in_title.setObjectName("panelTitle")
        serial_in_form.addRow(serial_in_title)

        self.serial_port_input = QLineEdit()
        self.serial_port_input.setPlaceholderText("COM port, e.g. COM3")
        serial_in_form.addRow("Port", self.serial_port_input)
        self.serial_baud_rate = QComboBox()
        self.serial_baud_rate.addItems(
            ("9600", "19200", "38400", "57600", "115200")
        )
        serial_in_form.addRow("Baud rate", self.serial_baud_rate)

        self.serial_in_status = QLabel(
            "Direct Serial IN is a placeholder and is not connected yet."
        )
        self.serial_in_status.setWordWrap(True)
        serial_in_form.addRow("Status", self.serial_in_status)
        self.serial_in_connect_button = QPushButton("CONNECT DIRECT SERIAL")
        self.serial_in_connect_button.setEnabled(False)
        serial_in_form.addRow(self.serial_in_connect_button)
        content_layout.addWidget(serial_in_panel)
        content_layout.addStretch(1)

        scroll.setWidget(content)
        layout.addWidget(scroll)

    def _build_about_page(self):
        page_layout = QVBoxLayout(self.about_page)
        page_layout.setContentsMargins(0, 0, 0, 0)
        page_layout.setSpacing(10)

        title = QLabel("DAILY OVERVIEW · NORMALIZED HOURLY TRENDS (0–100)")
        title.setObjectName("panelTitle")
        page_layout.addWidget(title)
        self._add_tracking_controls(page_layout)

        panel = GradientBorderFrame(COLORS["panel"], border_width=4)
        panel.setObjectName("panel")
        panel_layout = QVBoxLayout(panel)
        panel_layout.setContentsMargins(18, 14, 18, 14)
        self.overview_chart = OverviewLineChart()
        panel_layout.addWidget(self.overview_chart, 1)
        page_layout.addWidget(panel, 1)


    # Navigation and input handling
    def show_page(self, index):
        self.pages.setCurrentIndex(index)
        for button_index, button in enumerate(self.nav_buttons):
            button.setChecked(button_index == index)
            button.update()

    def update_sensor_fields(self, *_):
        is_bluetooth = self.sensor_source.currentText() == "Bluetooth LE"
        self.device_input.setEnabled(is_bluetooth)
        self.characteristic_input.setEnabled(is_bluetooth)
        self.payload_format.setEnabled(is_bluetooth)

    def save_manual(self):
        try:
            value = parse_value(self.value_input.text())
            measurement = {
                "timestamp": datetime.now().astimezone().isoformat(timespec="seconds"),
                "value": value,
                "unit": self.unit_input.currentText(),
                "source": "Manual",
                "notes": self.notes_input.text().strip(),
            }
            self.store.add(measurement)
        except (ValueError, sqlite3.Error, OSError) as error:
            QMessageBox.critical(self, "Could not save reading", str(error))
            return

        self.value_input.clear()
        self.notes_input.clear()
        self.refresh()
        self.show_page(0)
        QMessageBox.information(self, "Saved", "Your reading was saved locally.")

    def import_csv(self):
        path, _ = QFileDialog.getOpenFileName(
            self, "Import CortiTrack device data", "",
            "CSV files (*.csv);;All files (*)"
        )
        if not path:
            return

        try:
            measurements = read_csv_measurements(path)
            self.store.add_many(measurements)
        except (OSError, ValueError, sqlite3.Error) as error:
            QMessageBox.critical(self, "Could not import CSV", str(error))
            return

        self.refresh()
        QMessageBox.information(
            self, "Import complete",
            f"Imported {len(measurements)} sensor reading(s)."
        )

    def save_csv_template(self):
        path, _ = QFileDialog.getSaveFileName(
            self, "Save CortiTrack CSV template", "cortitrack_device_template.csv",
            "CSV files (*.csv)"
        )
        if not path:
            return
        try:
            with open(path, "w", encoding="utf-8", newline="") as csv_file:
                csv.writer(csv_file).writerow(DEVICE_CSV_COLUMNS)
        except OSError as error:
            QMessageBox.critical(self, "Could not save CSV template", str(error))
            return
        QMessageBox.information(
            self, "Template saved",
            "Fill in timestamp and any available sensor columns. Leave other "
            "sensor values blank."
        )

    def simulate_test_data(self):
        now = datetime.now().astimezone()
        demo_readings = []
        values = {
            "cortisol": lambda day: 7.5 + (day % 6) * 1.15,
            "heart_rate": lambda day: 64 + (day % 8) * 3,
            "skin_conductance": lambda day: 2.1 + (day % 5) * 0.4,
            "temperature": lambda day: 32.8 + (day % 4) * 0.25,
        }
        for days_ago in range(13, -1, -1):
            timestamp = (now - timedelta(days=days_ago)).isoformat(
                timespec="seconds"
            )
            for metric, value_for_day in values.items():
                if days_ago == 0:
                    continue
                demo_readings.append({
                    "timestamp": timestamp,
                    "value": value_for_day(days_ago),
                    "unit": METRICS[metric][1],
                    "metric": metric,
                    "source": "SIMULATED (test)",
                    "notes": "Synthetic UI test data; not a device measurement.",
                })
        for hours_ago in range(23, -1, -1):
            timestamp = (now - timedelta(hours=hours_ago)).isoformat(
                timespec="seconds"
            )
            hour_index = 23 - hours_ago
            phase = 2 * math.pi * hour_index / 24
            hourly_values = {
                "cortisol": 8.0 + 2.0 * math.sin(phase),
                "heart_rate": 70.0 + 8.0 * math.cos(phase),
                "skin_conductance": 2.5 + 0.7 * math.sin(phase + math.pi / 4),
                "temperature": 33.0 + 0.4 * math.cos(phase - math.pi / 3),
            }
            for metric, value in hourly_values.items():
                demo_readings.append({
                    "timestamp": timestamp,
                    "value": value,
                    "unit": METRICS[metric][1],
                    "metric": metric,
                    "source": "SIMULATED (test)",
                    "notes": "Synthetic hourly test data; not a device measurement.",
                })
        try:
            # Replace the previous demo batch so repeated clicks do not stack duplicates.
            self.store.delete_test_data()
            self.store.add_many(demo_readings)
        except (sqlite3.Error, OSError) as error:
            QMessageBox.critical(self, "Could not simulate data", str(error))
            return
        self.refresh()
        QMessageBox.information(
            self, "Simulation complete",
            "Synthetic readings for all four sensors were added, including "
            "hourly samples for all four Day graphs. They "
            "are labeled SIMULATED (test); use CLEAR TEST DATA to remove them."
        )

    def clear_test_data(self):
        try:
            removed = self.store.delete_test_data()
        except (sqlite3.Error, OSError) as error:
            QMessageBox.critical(self, "Could not clear test data", str(error))
            return
        self.refresh()
        QMessageBox.information(
            self, "Test data cleared", f"Removed {removed} simulated reading(s)."
        )

    def export_csv(self):
        path, _ = QFileDialog.getSaveFileName(
            self, "Export measurements", "cortitrack_measurements.csv",
            "CSV files (*.csv)"
        )
        if not path:
            return

        try:
            measurements = self.store.all()
            with open(path, "w", encoding="utf-8", newline="") as csv_file:
                writer = csv.DictWriter(
                    csv_file, fieldnames=DEVICE_CSV_COLUMNS
                )
                writer.writeheader()
                for measurement in measurements:
                    metric = measurement.get("metric", "cortisol")
                    row = {column: "" for column in DEVICE_CSV_COLUMNS}
                    row["timestamp"] = measurement["timestamp"]
                    row[metric] = measurement["value"]
                    row[f"{metric}_unit"] = measurement["unit"]
                    row["notes"] = measurement["notes"]
                    writer.writerow(row)
        except (OSError, sqlite3.Error) as error:
            QMessageBox.critical(self, "Could not export CSV", str(error))
            return

        QMessageBox.information(
            self, "Export complete",
            f"Exported {len(measurements)} sensor reading(s)."
        )

    # Sensor lifecycle. Sensor callbacks run off the UI thread and send
    # events through a queue; process_events updates Qt widgets safely.
    def toggle_sensor(self):
        if self.sensor_thread and self.sensor_thread.is_alive():
            self.stop_sensor()
            return

        self.start_sensor()

    def start_sensor(self):
        if self.sensor_thread and self.sensor_thread.is_alive():
            return

        unit = self.unit_input.currentText()
        if self.sensor_source.currentText() == SENSOR_SOURCES[0]:
            adapter = DemoSensorAdapter(unit)
        else:
            if not BLEAK_AVAILABLE:
                QMessageBox.warning(
                    self, "Bluetooth support missing",
                    "Install Bluetooth support with: pip install bleak"
                )
                return

            address = self.device_input.text().strip()
            characteristic = self.characteristic_input.text().strip()
            if not address:
                QMessageBox.critical(
                    self, "Bluetooth setup", "Enter the device address or ID."
                )
                return
            try:
                characteristic = str(uuid.UUID(characteristic))
            except ValueError:
                QMessageBox.critical(
                    self, "Bluetooth setup",
                    "Enter a valid notification characteristic UUID."
                )
                return

            adapter = BleSensorAdapter(
                address, characteristic, self.payload_format.currentText(), unit
            )

        self.sensor_stop = threading.Event()
        self._set_tracking_state(True)
        self.sensor_status.setText("Starting sensor…")
        self.sensor_thread = threading.Thread(
            target=self.run_sensor,
            args=(adapter, self.sensor_stop),
            daemon=True,
        )
        self.sensor_thread.start()

    def stop_sensor(self):
        if self.sensor_thread and self.sensor_thread.is_alive():
            if self.sensor_stop:
                self.sensor_stop.set()
            self.sensor_status.setText("Stopping sensor…")

    def _set_tracking_state(self, running):
        for button in self.tracking_start_buttons:
            button.setEnabled(not running)
        for button in self.tracking_stop_buttons:
            button.setEnabled(running)
        self.sensor_button.setText(
            "STOP TRACKING" if running else "START TRACKING"
        )

    def run_sensor(self, adapter, stop_event):
        try:
            adapter.run(
                stop_event,
                self.on_sensor_reading,
                lambda detail: self.events.put(("status", detail)),
                lambda detail: self.events.put(("sensor_error", detail)),
            )
        except Exception as error:
            self.events.put(("error", str(error)))
        finally:
            self.events.put(("disconnected", "Sensor disconnected."))

    def on_sensor_reading(self, value, unit, source, notes, metric="cortisol"):
        try:
            measurement = {
                "timestamp": datetime.now().astimezone().isoformat(timespec="seconds"),
                "value": parse_value(value),
                "unit": unit,
                "metric": metric,
                "source": source,
                "notes": notes,
            }
            self.store.add(measurement)
            self.events.put((
                "reading",
                f"Saved {source} reading: {measurement['value']:g} {unit}"
            ))
        except (ValueError, sqlite3.Error, OSError) as error:
            self.events.put(("sensor_error", f"Could not save sensor reading: {error}"))

    def process_events(self):
        try:
            while True:
                event, detail = self.events.get_nowait()
                if event in ("status", "reading"):
                    self.sensor_status.setText(detail)
                    if event == "reading":
                        self.refresh()
                elif event in ("error", "sensor_error"):
                    self.sensor_status.setText(detail)
                    QMessageBox.critical(self, "Sensor error", detail)
                elif event == "disconnected":
                    self.sensor_status.setText(detail)
                    self._set_tracking_state(False)
                    self.refresh()
        except queue.Empty:
            pass

    
    # Refresh graph, table, and latest-reading panel
    def refresh(self):
        self.measurements = self.store.recent()
        self.chart_measurements = self.store.all()

        if hasattr(self, "table"):
            self.table.setRowCount(len(self.measurements))
            for row, measurement in enumerate(self.measurements):
                timestamp = datetime.fromisoformat(
                    measurement["timestamp"]
                ).astimezone().strftime("%Y-%m-%d %H:%M:%S")
                values = [
                    timestamp,
                    METRICS.get(
                        measurement.get("metric", "cortisol"),
                        ("Unknown metric", "", ""),
                    )[0],
                    f"{measurement['value']:g}",
                    measurement["unit"],
                    measurement["source"],
                    measurement["notes"],
                ]
                for column, value in enumerate(values):
                    self.table.setItem(row, column, QTableWidgetItem(value))

        if hasattr(self, "pulse_panel"):
            heart_readings = [
                item for item in self.chart_measurements
                if item.get("metric", "cortisol") == "heart_rate"
            ]
            if heart_readings:
                latest_heart_reading = max(
                    heart_readings,
                    key=lambda item: (item["timestamp"], item.get("id", 0))
                )
                self.pulse_panel.number.setText(f"{latest_heart_reading['value']:.0f}")
                self.pulse_panel.caption.setText(
                    f"PULSE WINDOW · {latest_heart_reading['value']:.1f} BPM"
                )
            else:
                self.pulse_panel.number.setText("—")
                self.pulse_panel.caption.setText("PULSE WINDOW · WAITING FOR HEART-RATE DATA")

        self.draw_charts()

    def points_for(self, metric, period="All", unit=None):
        days = {"Day": 1, "Week": 7, "Month": 30, "Year": 365}.get(period)
        cutoff = (
            datetime.now().astimezone() - timedelta(days=days)
            if days is not None else None
        )
        points = []
        for measurement in self.chart_measurements:
            if measurement.get("metric", "cortisol") != metric:
                continue
            if unit and measurement["unit"] != unit:
                continue
            timestamp = datetime.fromisoformat(
                measurement["timestamp"]
            ).astimezone()
            if cutoff is not None and timestamp < cutoff:
                continue
            points.append((timestamp, measurement))
        points.sort(key=lambda point: point[0])

        if period == "Day" and len(points) > 1 and (points[-1][0] - points[0][0]) > timedelta(hours=6):
            hourly = {}
            for timestamp, measurement in points:
                hour = timestamp.replace(minute=0, second=0, microsecond=0)
                bucket = hourly.setdefault(hour, [])
                bucket.append(measurement["value"])

            return [
                {
                    "timestamp": hour.isoformat(timespec="seconds"),
                    "value": sum(values) / len(values),
                }
                for hour, values in sorted(hourly.items())
            ]

        points = [measurement for _, measurement in points]
        return points

    def draw_charts(self, *_):
        if not hasattr(self, "cortisol_chart"):
            return
        cortisol_unit = self.chart_unit.currentText()
        cortisol_period = self.chart_periods["cortisol"]
        self.cortisol_chart.set_points(
            self.points_for("cortisol", cortisol_period, cortisol_unit),
            line_mode=cortisol_period == "Day",
        )
        heart_rate_period = self.chart_periods["heart_rate"]
        self.heart_rate_chart.set_points(
            self.points_for("heart_rate", heart_rate_period),
            line_mode=heart_rate_period == "Day",
        )
        self.overview_chart.set_series({
            metric: self.points_for(metric, "Day")
            for metric in METRICS
        })

    def closeEvent(self, event):
        if self.sensor_stop:
            self.sensor_stop.set()
        event.accept()


def main():
    app = QApplication([])
    app.setApplicationName(APP_NAME)
    window = CortiTrackWindow()
    window.showMaximized()
    app.exec_()


if __name__ == "__main__":
    main()


