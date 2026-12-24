"""GUI・実機なしで回るテスト。実行: python -m unittest discover -s tests -v"""

import csv
import json
import math
import os
import sys
import tempfile
import threading
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import cv_automation_gui as app


def mock_settings(output_base_dir, **overrides):
    raw = {
        "ip": "192.168.1.101",
        "port": "5025",
        "device_name": "HfO2/Si test:01",
        "vstart": "-3.0",
        "vend": "3.0",
        "area": "1.0",
        "area_unit": "mm2",
        "vac": "0.05",
        "eps_r": "20",
    }
    raw.update(overrides)
    return app.parse_settings(raw, mock_mode=True, output_base_dir=output_base_dir)


class ConfigTest(unittest.TestCase):
    def test_save_load_roundtrip(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "config.json")
            config = dict(app.DEFAULT_CONFIG)
            config.update(
                {"ip": "10.0.0.5", "device_name": "dev1", "area": 2.5,
                 "mock_mode": True, "output_base_dir": tmp}
            )
            app.save_config(config, path)
            loaded, note = app.load_config(path)
            self.assertIsNone(note)
            self.assertEqual(loaded["ip"], "10.0.0.5")
            self.assertEqual(loaded["device_name"], "dev1")
            self.assertEqual(loaded["area"], 2.5)
            self.assertTrue(loaded["mock_mode"])
            self.assertEqual(loaded["schema_version"], app.CONFIG_SCHEMA_VERSION)
            with open(path, encoding="utf-8") as fh:
                self.assertEqual(json.load(fh)["port"], 5025)

    def test_missing_config_gives_defaults(self):
        with tempfile.TemporaryDirectory() as tmp:
            loaded, note = app.load_config(os.path.join(tmp, "nope.json"))
            self.assertIsNone(note)
            self.assertEqual(loaded["port"], app.DEFAULT_CONFIG["port"])

    def test_corrupt_config_falls_back_and_backs_up(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "config.json")
            with open(path, "w", encoding="utf-8") as fh:
                fh.write("{not json!!")
            loaded, note = app.load_config(path)
            self.assertIsNotNone(note)
            self.assertEqual(loaded["ip"], app.DEFAULT_CONFIG["ip"])
            backups = [n for n in os.listdir(tmp) if ".corrupt-" in n]
            self.assertEqual(len(backups), 1)
            self.assertFalse(os.path.exists(path))


class SanitizeTest(unittest.TestCase):
    def test_path_separators_and_spaces(self):
        self.assertEqual(
            app.sanitize_device_name("HfO2/Si test:01"), "HfO2_Si_test_01")

    def test_empty_and_reserved(self):
        self.assertEqual(app.sanitize_device_name(""), "unknown_device")
        self.assertEqual(app.sanitize_device_name("  ///  "), "unknown_device")
        self.assertEqual(app.sanitize_device_name("CON"), "CON_")

    def test_japanese_kept(self):
        self.assertEqual(app.sanitize_device_name("試料A"), "試料A")


class ParseSettingsTest(unittest.TestCase):
    def test_invalid_port_and_range(self):
        with self.assertRaises(ValueError):
            mock_settings("", port="abc")
        with self.assertRaises(ValueError):
            mock_settings("", vstart="3.0", vend="3.0")
        with self.assertRaises(ValueError):
            mock_settings("", vac="-0.05")

    def test_area_optional(self):
        settings = mock_settings("", area="")
        self.assertIsNone(settings["area_val"])


class RobustHelpersTest(unittest.TestCase):
    def test_ylim_ignores_outlier(self):
        values = [1e-9] * 200 + [1e-6, -1e-6]
        lo, hi, clipped = app.robust_ylim(values)
        self.assertTrue(clipped)
        self.assertLess(hi, 1e-8)
        self.assertGreater(lo, -1e-8)

    def test_ylim_empty_and_constant(self):
        self.assertEqual(app.robust_ylim([]), (-1.0, 1.0, False))
        lo, hi, _ = app.robust_ylim([2e-9] * 10)
        self.assertLess(lo, 2e-9)
        self.assertGreater(hi, 2e-9)

    def test_plateau_excludes_large_d_and_negative_c(self):
        points = [(0.0, 2e-9, 0.01, 0.0)] * 100
        points += [(0.0, 1e-6, 5.0, 0.0)] * 5      # |D|>1 のスパイク
        points += [(0.0, -3e-9, 0.01, 0.0)] * 5    # 負の C
        c_est, n_used, n_excluded = app.robust_c_plateau(points)
        self.assertAlmostEqual(c_est, 2e-9)
        self.assertEqual(n_used, 100)
        self.assertEqual(n_excluded, 10)

    def test_plateau_all_excluded(self):
        c_est, n_used, _ = app.robust_c_plateau([(0.0, 1e-9, 2.0, 0.0)])
        self.assertTrue(math.isnan(c_est))
        self.assertEqual(n_used, 0)

    def test_d_warnings_collected(self):
        results = {f: {"forward": [], "reverse": []} for f in app.FREQ_LIST}
        results[1e3]["forward"] = [(0.0, 1e-11, 3.0, 0.0), (0.1, 1e-11, 0.1, 0.0)]
        warnings = app.collect_d_warnings(results)
        self.assertEqual(len(warnings), 1)
        self.assertEqual(warnings[0]["count"], 1)
        self.assertIn("unreliable", app.format_d_warning(warnings[0]))


class MockRunTest(unittest.TestCase):
    def test_mock_end_to_end(self):
        with tempfile.TemporaryDirectory() as tmp:
            logs = []
            progress = []
            result = app.run_measurement(
                mock_settings(tmp),
                log_callback=logs.append,
                progress_callback=lambda d, t, label: progress.append((d, t)),
            )
            self.assertFalse(result["aborted"])
            self.assertTrue(os.path.basename(result["out_dir"]).startswith(
                "cvgv_report_MOCK_HfO2_Si_test_01_"))
            for key in ("csv_file", "png_cv", "png_gv", "pdf_report", "log_file"):
                self.assertTrue(os.path.isfile(result[key]), key)
                self.assertGreater(os.path.getsize(result[key]), 0, key)
            with open(result["pdf_report"], "rb") as fh:
                self.assertEqual(fh.read(4), b"%PDF")
            with open(result["png_cv"], "rb") as fh:
                self.assertEqual(fh.read(8), b"\x89PNG\r\n\x1a\n")
            # 進捗は 8 スイープ x 201 点
            self.assertEqual(progress[-1], (8 * 201, 8 * 201))
            # ログに開始・完了が残る
            joined = "\n".join(logs)
            self.assertIn("開始", joined)
            self.assertIn("すべて完了しました", joined)
            with open(result["log_file"], encoding="utf-8") as fh:
                self.assertIn("モックモード", fh.read())
            # CSV: D 列があり、データ行が 201 行
            with open(result["csv_file"], encoding="utf-8") as fh:
                rows = list(csv.reader(fh))
            header = next(r for r in rows if r and r[0] == "Vg")
            self.assertIn("D_1000Hz_forward", header)
            self.assertIn("D_1000000Hz_reverse", header)
            data_rows = rows[rows.index(header) + 1:]
            self.assertEqual(len(data_rows), 201)
            self.assertTrue(all(len(r) == len(header) for r in data_rows))

    def test_abort_preset_generates_partial_report(self):
        with tempfile.TemporaryDirectory() as tmp:
            abort = threading.Event()
            abort.set()
            result = app.run_measurement(
                mock_settings(tmp), abort_event=abort)
            self.assertTrue(result["aborted"])
            self.assertTrue(os.path.isfile(result["pdf_report"]))
            total_points = sum(
                len(result["results"][f][d])
                for f in app.FREQ_LIST for d in ("forward", "reverse"))
            self.assertEqual(total_points, 0)

    def test_abort_midway(self):
        with tempfile.TemporaryDirectory() as tmp:
            abort = threading.Event()

            def progress(done, total, label):
                if done >= 50:
                    abort.set()

            result = app.run_measurement(
                mock_settings(tmp),
                progress_callback=progress,
                abort_event=abort,
            )
            self.assertTrue(result["aborted"])
            total_points = sum(
                len(result["results"][f][d])
                for f in app.FREQ_LIST for d in ("forward", "reverse"))
            self.assertGreaterEqual(total_points, 50)
            self.assertLess(total_points, 8 * 201)
            self.assertTrue(os.path.isfile(result["csv_file"]))


class TestWrapPdfLines(unittest.TestCase):
    def test_long_lines_wrapped(self):
        lines = [
            "  - 1000Hz reverse: |D|>1 at 201/201 points (max |D|=1.76e+05); "
            "Cp at those points is unreliable (leakage-dominated)",
            "short",
        ]
        wrapped = app._wrap_pdf_lines(lines)
        self.assertTrue(all(len(line) <= 80 for line in wrapped))
        self.assertIn("short", wrapped)
        self.assertGreater(len(wrapped), 2)


class TestUpdateCheck(unittest.TestCase):
    def test_parse_version(self):
        self.assertEqual(app.parse_version("v0.2.0"), (0, 2, 0))
        self.assertEqual(app.parse_version("1.0"), (1, 0, 0))
        self.assertIsNone(app.parse_version("latest"))

    def test_is_newer(self):
        self.assertTrue(app.is_newer_version("v0.2.1", current="0.2.0"))
        self.assertTrue(app.is_newer_version("v1.0.0", current="0.9.9"))
        self.assertFalse(app.is_newer_version("v0.2.0", current="0.2.0"))
        self.assertFalse(app.is_newer_version("v0.1.2", current="0.2.0"))


class TestSelfUpdate(unittest.TestCase):
    def test_updater_script(self):
        script = app.build_updater_script(
            1234, r"C:\lab\app.exe.new", r"C:\lab\app.exe")
        self.assertIn("PID eq 1234", script)
        self.assertIn(r'move /y "C:\lab\app.exe.new" "C:\lab\app.exe"', script)
        self.assertIn(r'start "" "C:\lab\app.exe"', script)


class TestAnalyzeCv(unittest.TestCase):
    def test_hysteresis_and_midpoint(self):
        import math as _math
        results = {f: {"forward": [], "reverse": []} for f in app.FREQ_LIST}
        for i in range(201):
            v = -3.0 + 6.0 * i / 200
            c_fwd = 1e-10 + 9e-10 / (1 + _math.exp(-(v - 0.5) * 4))
            c_rev = 1e-10 + 9e-10 / (1 + _math.exp(-(v - 0.8) * 4))
            results[1e5]["forward"].append((v, c_fwd, 0.01, 0.0))
            results[1e5]["reverse"].append((v, c_rev, 0.01, 0.0))
        a = app.analyze_cv(results)[1e5]
        self.assertAlmostEqual(a["v_mid_fwd"], 0.5, delta=0.05)
        self.assertAlmostEqual(a["v_mid_rev"], 0.8, delta=0.05)
        self.assertAlmostEqual(a["hysteresis"], 0.3, delta=0.05)
        self.assertGreater(a["ratio"], 5)


class TestEllipsometryEps(unittest.TestCase):
    def test_eps_estimate(self):
        # C_acc=1.12nF, A=0.0013cm2=1.3e-7m2, t=20nm -> eps_r ~ 19.5
        analysis = {f: None for f in app.FREQ_LIST}
        analysis[1e3] = {"c_acc": 1.12e-9}
        est = app.estimate_eps_r_from_ellipsometry(analysis, 1.3e-7, 20.0)
        self.assertAlmostEqual(est[1e3], 19.5, delta=0.3)
        self.assertEqual(
            app.estimate_eps_r_from_ellipsometry(analysis, None, 20.0), {})


if __name__ == "__main__":
    unittest.main()


class IvModeTest(unittest.TestCase):
    def test_mock_iv_end_to_end(self):
        raw = {"mode": "iv", "ip": "", "port": "5025",
               "device_name": "HfO2_test", "vstart": "-3", "vend": "3",
               "area": "0.0013", "area_unit": "cm2", "vac": "0.05",
               "eps_r": "20", "iv_vstart": "-3", "iv_vend": "3",
               "iv_points": "61", "iv_compliance_ma": "1", "iv_hold_s": "0"}
        with tempfile.TemporaryDirectory() as tmp:
            settings = app.parse_settings(raw, mock_mode=True, output_base_dir=tmp)
            result = app.run_measurement(settings)
            self.assertEqual(len(result["results"]), 61)
            self.assertTrue(os.path.exists(result["csv_file"]))
            self.assertTrue(os.path.exists(result["pdf_report"]))
            self.assertIn("MOCK_", os.path.basename(result["csv_file"]))
