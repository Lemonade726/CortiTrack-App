import csv
import sqlite3
import struct
import threading
import tempfile
import unittest
from contextlib import closing
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from CortiTrack_app import (
    CortiTrackWindow,
    DEVICE_CSV_COLUMNS,
    MeasurementStore,
    decode_ble_readings,
    decode_ble_payload,
    parse_value,
    read_csv_measurements,
)
from sensor_adapters import DemoSensorAdapter


class CortiTrackTests(unittest.TestCase):
    def test_parse_value_accepts_zero_and_rejects_invalid_values(self):
        self.assertEqual(parse_value("0"), 0)
        for raw in ("nan", "inf", "-1", "not a number"):
            with self.subTest(raw=raw):
                with self.assertRaises(ValueError):
                    parse_value(raw)

    def test_decode_ble_payload_supports_configured_formats(self):
        self.assertEqual(decode_ble_payload(b"12.5", "UTF-8 number"), 12.5)
        little = struct.pack("<f", 4.25)
        big = struct.pack(">f", 4.25)
        self.assertAlmostEqual(
            decode_ble_payload(little, "Float32 little-endian"), 4.25
        )
        self.assertAlmostEqual(decode_ble_payload(big, "Float32 big-endian"), 4.25)
        with self.assertRaises(ValueError):
            decode_ble_payload(b"\x00", "Float32 little-endian")

    def test_decode_ble_readings_supports_combined_cortisol_and_heart_rate(self):
        expected = [("cortisol", 12.5), ("heart_rate", 72.0)]
        self.assertEqual(
            decode_ble_readings(
                b'{"cortisol":12.5,"heart_rate":72}',
                "JSON object (cortisol, heart_rate)",
            ),
            expected,
        )
        self.assertEqual(
            decode_ble_readings(
                b"12.5,72", "CSV pair (cortisol,heart_rate)"
            ),
            expected,
        )
        self.assertEqual(
            decode_ble_readings(
                struct.pack("<ff", 12.5, 72.0),
                "Float32 pair little-endian",
            ),
            expected,
        )
        self.assertEqual(
            decode_ble_readings(
                struct.pack(">ff", 12.5, 72.0),
                "Float32 pair big-endian",
            ),
            expected,
        )
        with self.assertRaisesRegex(ValueError, "must include cortisol"):
            decode_ble_readings(
                b'{"cortisol":12.5}',
                "JSON object (cortisol, heart_rate)",
            )

    def test_demo_data_contains_hourly_day_graph_points(self):
        store = SimpleNamespace(readings=[])
        store.delete_test_data = lambda: 0
        store.add_many = lambda readings: setattr(store, "readings", readings)
        window = SimpleNamespace(store=store, refresh=lambda: None)

        with patch("CortiTrack_app.QMessageBox.information"):
            CortiTrackWindow.simulate_test_data(window)

        for metric in (
            "cortisol", "heart_rate", "skin_conductance", "temperature"
        ):
            with self.subTest(metric=metric):
                points = [
                    reading for reading in store.readings
                    if reading["metric"] == metric
                    and "hourly" in reading["notes"]
                ]
                hours = {
                    datetime.fromisoformat(point["timestamp"]).replace(
                        minute=0, second=0, microsecond=0
                    )
                    for point in points
                }
                self.assertEqual(len(points), 24)
                self.assertEqual(len(hours), 24)
                day_points = CortiTrackWindow.points_for(
                    SimpleNamespace(chart_measurements=store.readings),
                    metric,
                    "Day",
                )
                self.assertEqual(len(day_points), 24)

    def test_demo_adapter_marks_generated_readings_as_simulated(self):
        stop_event = threading.Event()
        readings = []
        statuses = []
        errors = []
        timer = threading.Timer(0.02, stop_event.set)
        timer.start()
        try:
            adapter = DemoSensorAdapter("nmol/L", interval=0.001)
            adapter.run(stop_event, lambda *reading: readings.append(reading), statuses.append, errors.append)
        finally:
            timer.cancel()
        self.assertTrue(readings)
        self.assertEqual(readings[0][2], "SIMULATED (demo)")
        self.assertIn("not a device measurement", readings[0][3])
        self.assertIn("simulated", statuses[0])
        self.assertEqual(errors, [])

    def test_csv_import_and_store_round_trip(self):
        with tempfile.TemporaryDirectory() as directory:
            csv_path = Path(directory) / "readings.csv"
            with csv_path.open("w", encoding="utf-8", newline="") as csv_file:
                writer = csv.writer(csv_file)
                writer.writerow(("timestamp", "cortisol", "unit", "notes"))
                writer.writerow(
                    ("2026-11-05T08:30:00-05:00", "12.4", "nmol/L", "morning")
                )
            measurements = read_csv_measurements(csv_path)
            self.assertEqual(len(measurements), 1)
            store = MeasurementStore(Path(directory) / "test.sqlite3")
            store.add_many(measurements)
            self.assertEqual(store.recent()[0]["notes"], "morning")
            self.assertEqual(store.all()[0]["value"], 12.4)

    def test_csv_import_rejects_bad_rows(self):
        with tempfile.TemporaryDirectory() as directory:
            csv_path = Path(directory) / "bad.csv"
            csv_path.write_text(
                "timestamp,cortisol,unit,notes\n"
                "not-a-date,12.4,nmol/L,bad timestamp\n",
                encoding="utf-8",
            )
            with self.assertRaisesRegex(ValueError, "line 2"):
                read_csv_measurements(csv_path)

    def test_multi_sensor_csv_imports_each_present_measurement(self):
        with tempfile.TemporaryDirectory() as directory:
            csv_path = Path(directory) / "device.csv"
            with csv_path.open("w", encoding="utf-8", newline="") as csv_file:
                writer = csv.writer(csv_file)
                writer.writerow(DEVICE_CSV_COLUMNS)
                writer.writerow((
                    "2026-11-05T08:30:00-05:00",
                    "12.4", "nmol/L", "72", "bpm",
                    "3.2", "uS", "33.1", "C", "morning",
                ))
                writer.writerow((
                    "2026-11-05T09:30:00-05:00",
                    "", "", "70", "bpm", "", "", "", "", "",
                ))
            readings = read_csv_measurements(csv_path)
            self.assertEqual(
                [reading["metric"] for reading in readings],
                ["cortisol", "heart_rate", "skin_conductance", "temperature",
                 "heart_rate"],
            )
            self.assertEqual(readings[-1]["unit"], "bpm")

    def test_store_migrates_existing_cortisol_rows_and_clears_test_data(self):
        with tempfile.TemporaryDirectory() as directory:
            database = Path(directory) / "old.sqlite3"
            with closing(sqlite3.connect(database)) as connection, connection:
                connection.execute("""
                    CREATE TABLE measurements (
                        id INTEGER PRIMARY KEY,
                        timestamp TEXT NOT NULL,
                        value REAL NOT NULL,
                        unit TEXT NOT NULL,
                        source TEXT NOT NULL,
                        notes TEXT NOT NULL DEFAULT ''
                    )
                """)
                connection.execute(
                    "INSERT INTO measurements "
                    "(timestamp, value, unit, source) VALUES (?, ?, ?, ?)",
                    ("2026-11-05T08:30:00-05:00", 12.4, "nmol/L", "Manual"),
                )
            store = MeasurementStore(database)
            self.assertEqual(store.recent()[0]["metric"], "cortisol")
            store.add({
                "timestamp": "2026-11-05T09:30:00-05:00",
                "value": 72,
                "unit": "bpm",
                "metric": "heart_rate",
                "source": "SIMULATED (test)",
            })
            self.assertEqual(store.delete_test_data(), 1)
            self.assertEqual(len(store.all()), 1)


if __name__ == "__main__":
    unittest.main()
