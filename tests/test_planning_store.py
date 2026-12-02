import shutil
import struct
import sys
import unittest
import zipfile
from io import BytesIO
from pathlib import Path
from unittest.mock import patch

from openpyxl import Workbook, load_workbook


WEB_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(WEB_ROOT))

import planning_store


class PlanningStoreTest(unittest.TestCase):
    def setUp(self):
        self.tmp_dir = WEB_ROOT / "tests" / "tmp_planning_store"
        shutil.rmtree(self.tmp_dir, ignore_errors=True)
        self.tmp_dir.mkdir(parents=True)
        self.store = planning_store.PlanningStore(root=self.tmp_dir)

    def tearDown(self):
        shutil.rmtree(self.tmp_dir, ignore_errors=True)

    def test_validate_scheme_name_accepts_chinese_letters_numbers(self):
        self.assertEqual(planning_store.validate_scheme_name("方案A-01"), "方案A-01")

    def test_validate_scheme_name_removes_whitespace_and_invisible_chars(self):
        self.assertEqual(planning_store.validate_scheme_name(" 方 案\r\nA\u200b "), "方案A")

    def test_validate_scheme_name_rejects_path_chars(self):
        for name in ("", "../bad", "a/b", "a\\b", ".", ".."):
            with self.assertRaises(ValueError):
                planning_store.validate_scheme_name(name)

    def test_create_scheme_writes_default_workbook(self):
        payload = self.store.create_scheme("方案A")

        workbook = self.tmp_dir / "方案A" / "parameters.xlsx"
        time_series_workbook = self.tmp_dir / "方案A" / "time_series.xlsx"
        time_series_sqlite = self.tmp_dir / "方案A" / ".time_series.sqlite3"
        self.assertTrue(workbook.exists())
        self.assertTrue(time_series_workbook.exists())
        self.assertTrue(time_series_sqlite.exists())
        parameter_book = load_workbook(workbook, read_only=True)
        try:
            self.assertNotIn("8760时序数据", parameter_book.sheetnames)
        finally:
            parameter_book.close()
        curve_book = load_workbook(time_series_workbook, read_only=True)
        try:
            self.assertEqual(curve_book.sheetnames, ["8760时序数据"])
        finally:
            curve_book.close()
        self.assertEqual(payload["scheme"], "方案A")
        self.assertEqual(len(payload["time_series"]), 8760)
        self.assertIn("diesel_generators", payload)
        self.assertIn("storage_battery_packs", payload)
        self.assertIn("hydrogen_tanks", payload)
        self.assertIn("planning_parameters", payload)
        self.assertNotIn("design_life_years", payload["planning_parameters"][0])
        self.assertNotIn("planning_load_factor", payload["planning_parameters"][0])
        self.assertEqual(payload["planning_parameters"][0]["optimization_time_limit_minutes"], 60)
        self.assertEqual(payload["planning_parameters"][0]["initial_storage_soc_ratio"], 0.5)
        self.assertEqual(payload["planning_parameters"][0]["storage_balance_mode"], "daily")
        self.assertEqual(payload["planning_parameters"][0]["initial_hydrogen_storage_ratio"], 0.5)
        self.assertEqual(payload["planning_parameters"][0]["operation_mode"], "annual")
        self.assertEqual(payload["planning_parameters"][0]["winter_start_month"], 10)
        self.assertEqual(payload["planning_parameters"][0]["winter_start_day"], 1)
        self.assertEqual(payload["planning_parameters"][0]["winter_end_month"], 4)
        self.assertEqual(payload["planning_parameters"][0]["winter_end_day"], 30)
        self.assertNotIn("storage_charge_efficiency", payload["planning_parameters"][0])
        self.assertNotIn("storage_discharge_efficiency", payload["planning_parameters"][0])
        self.assertEqual(payload["planning_parameters"][0]["storage_frequency_regulation_enabled"], 0)
        self.assertEqual(payload["planning_parameters"][0]["post_disturbance_power_balance_enabled"], 1)
        self.assertEqual(payload["planning_parameters"][0]["load_up_disturbance_factor"], 0)
        self.assertEqual(payload["planning_parameters"][0]["load_down_disturbance_factor"], 0)
        self.assertEqual(payload["planning_parameters"][0]["renewable_down_disturbance_factor"], 0)
        self.assertEqual(payload["validation"][0]["level"], "ok")
        for key in planning_store.DEFAULT_DEVICE_ROWS:
            self.assertIn("quantity_lower", payload[key][0])
            self.assertIn("quantity_upper", payload[key][0])
            self.assertNotIn("design_capacity_lower", payload[key][0])
            self.assertNotIn("design_capacity_upper", payload[key][0])
            self.assertEqual(payload[key][0]["quantity_lower"], 0)
            self.assertEqual(payload[key][0]["quantity_upper"], 0)
        self.assertNotIn("generation_efficiency", payload["photovoltaics"][0])
        self.assertNotIn("cut_in_wind_speed", payload["photovoltaics"][0])
        self.assertNotIn("cut_out_wind_speed", payload["photovoltaics"][0])
        self.assertIn("is_grid_forming", payload["storage_pcs"][0])
        self.assertEqual(payload["storage_pcs"][0]["is_grid_forming"], 0)
        self.assertEqual(payload["storage_pcs"][0]["storage_charge_efficiency"], 0.95)
        self.assertEqual(payload["storage_pcs"][0]["storage_discharge_efficiency"], 0.95)
        self.assertEqual(payload["storage_battery_packs"][0]["soc_upper"], 0.9)
        self.assertEqual(payload["storage_battery_packs"][0]["soc_lower"], 0.1)

    def test_list_copy_and_rename_schemes(self):
        self.store.create_scheme("方案A")
        self.store.copy_scheme("方案A", "方案B")
        self.store.rename_scheme("方案B", "方案C")

        names = [item["name"] for item in self.store.list_schemes()]
        self.assertEqual(names, ["方案A", "方案C"])
        self.assertTrue((self.tmp_dir / "方案C" / "parameters.xlsx").exists())
        self.assertFalse((self.tmp_dir / "方案B").exists())

    def test_scheme_metadata_tracks_owner_and_filters_lists(self):
        self.store.create_scheme("方案A", owner_username="alice")
        self.store.create_scheme("方案B", owner_username="bob")
        self.store.write_scheme("历史方案", planning_store.default_payload("历史方案"))

        all_names = [item["name"] for item in self.store.list_schemes()]
        alice_names = [item["name"] for item in self.store.list_schemes(owner_username="alice")]
        bob_names = [item["name"] for item in self.store.list_schemes(owner_username="bob")]

        self.assertEqual(all_names, ["历史方案", "方案A", "方案B"])
        self.assertEqual(alice_names, ["方案A"])
        self.assertEqual(bob_names, ["方案B"])
        self.assertEqual(self.store.scheme_owner_username("方案A"), "alice")
        self.assertEqual(self.store.scheme_owner_username("历史方案"), "")

    def test_scheme_sharing_tracks_visible_users_without_changing_owner(self):
        self.store.create_scheme("方案A", owner_username="alice")
        self.store.create_scheme("方案B", owner_username="bob")

        self.store.share_scheme("方案A", "bob")
        self.store.share_scheme("方案A", "bob")

        bob_visible = [item["name"] for item in self.store.list_schemes(visible_username="bob")]
        bob_owned = [item["name"] for item in self.store.list_schemes(owner_username="bob")]
        self.assertEqual(bob_visible, ["方案A", "方案B"])
        self.assertEqual(bob_owned, ["方案B"])
        self.assertEqual(self.store.scheme_owner_username("方案A"), "alice")
        self.assertEqual(self.store.scheme_shared_usernames("方案A"), ["bob"])
        self.assertTrue(self.store.user_can_read_scheme("方案A", "bob"))

        self.store.unshare_scheme("方案A", "bob")

        self.assertEqual([item["name"] for item in self.store.list_schemes(visible_username="bob")], ["方案B"])
        self.assertFalse(self.store.user_can_read_scheme("方案A", "bob"))

    def test_copy_scheme_can_assign_new_owner(self):
        self.store.create_scheme("方案A", owner_username="alice")

        self.store.copy_scheme("方案A", "方案B", owner_username="bob")

        self.assertEqual(self.store.scheme_owner_username("方案A"), "alice")
        self.assertEqual(self.store.scheme_owner_username("方案B"), "bob")

    def test_scheme_archive_export_import_copies_files_and_resets_metadata(self):
        self.store.create_scheme("方案A", owner_username="alice")
        self.store.share_scheme("方案A", "bob")
        result_path = self.tmp_dir / "方案A" / "case_results.xlsx"
        result_path.write_bytes(b"result workbook bytes")

        archive_bytes = self.store.export_scheme_archive("方案A")

        with zipfile.ZipFile(BytesIO(archive_bytes)) as archive:
            names = set(archive.namelist())
        self.assertIn("方案A/parameters.xlsx", names)
        self.assertIn("方案A/time_series.xlsx", names)
        self.assertIn("方案A/case_results.xlsx", names)
        self.assertNotIn("方案A/scheme_meta.json", names)
        self.assertNotIn("方案A/.time_series.sqlite3", names)

        imported = self.store.import_scheme_archive(archive_bytes, "方案B", owner_username="carol")

        self.assertEqual(imported["scheme"], "方案B")
        self.assertEqual(self.store.scheme_owner_username("方案B"), "carol")
        self.assertEqual(self.store.scheme_shared_usernames("方案B"), [])
        self.assertTrue((self.tmp_dir / "方案B" / "case_results.xlsx").exists())

    def test_copy_scheme_can_overwrite_existing_target_when_requested(self):
        source = self.store.create_scheme("方案A")
        target = self.store.create_scheme("方案B")
        source["time_series"][0]["load"] = 321
        target["time_series"][0]["load"] = 123
        self.store.write_scheme("方案A", source)
        self.store.write_scheme("方案B", target)

        with self.assertRaises(FileExistsError):
            self.store.copy_scheme("方案A", "方案B")

        copied = self.store.copy_scheme("方案A", "方案B", overwrite=True)

        self.assertEqual(copied["scheme"], "方案B")
        self.assertEqual(copied["time_series"][0]["load"], 321)

    def test_delete_scheme_removes_scheme_folder(self):
        self.store.create_scheme("方案A")
        self.store.create_scheme("方案B")

        result = self.store.delete_scheme("方案A")

        self.assertEqual(result["deleted"], "方案A")
        self.assertFalse((self.tmp_dir / "方案A").exists())
        self.assertTrue((self.tmp_dir / "方案B" / "parameters.xlsx").exists())

    def test_delete_scheme_rejects_missing_scheme(self):
        with self.assertRaises(FileNotFoundError):
            self.store.delete_scheme("不存在")

    def test_write_and_read_scheme_round_trip(self):
        self.store.create_scheme("方案A")
        payload = self.store.read_scheme("方案A")
        payload["time_series"][0]["wind_speed"] = 8.5
        payload["time_series"][0]["temperature"] = -12.5
        payload["diesel_generators"][0]["quantity_lower"] = 1
        payload["diesel_generators"][0]["quantity_upper"] = 3
        payload["hydrogen_tanks"][0]["hydrogen_tank_capacity"] = 300
        payload["storage_pcs"][0]["is_grid_forming"] = 1
        payload["storage_battery_packs"][0]["soc_upper"] = 0.85
        payload["storage_battery_packs"][0]["soc_lower"] = 0.15
        payload["planning_parameters"][0]["diesel_price"] = 0.76
        payload["planning_parameters"][0]["optimization_time_limit_minutes"] = 90
        payload["planning_parameters"][0]["initial_storage_soc_ratio"] = 0.25
        payload["planning_parameters"][0]["storage_balance_mode"] = "weekly"
        payload["planning_parameters"][0]["initial_hydrogen_storage_ratio"] = 0.75
        payload["storage_pcs"][0]["storage_charge_efficiency"] = 0.9
        payload["storage_pcs"][0]["storage_discharge_efficiency"] = 0.88
        payload["planning_parameters"][0]["storage_frequency_regulation_enabled"] = 1
        payload["planning_parameters"][0]["load_up_disturbance_factor"] = 0.1
        payload["planning_parameters"][0]["load_down_disturbance_factor"] = 0.2
        payload["planning_parameters"][0]["renewable_down_disturbance_factor"] = 0.3
        payload["planning_parameters"][0]["operation_mode"] = "summer"
        payload["planning_parameters"][0]["winter_start_month"] = 9
        payload["planning_parameters"][0]["winter_start_day"] = 15
        payload["planning_parameters"][0]["winter_end_month"] = 5
        payload["planning_parameters"][0]["winter_end_day"] = 10

        self.store.write_scheme("方案A", payload)
        saved = self.store.read_scheme("方案A")
        parameter_book = load_workbook(self.tmp_dir / "方案A" / "parameters.xlsx", read_only=True)
        try:
            self.assertNotIn("8760时序数据", parameter_book.sheetnames)
        finally:
            parameter_book.close()
        curve_book = load_workbook(self.tmp_dir / "方案A" / "time_series.xlsx", read_only=True)
        try:
            self.assertIn("8760时序数据", curve_book.sheetnames)
        finally:
            curve_book.close()

        self.assertEqual(saved["time_series"][0]["wind_speed"], 8.5)
        self.assertEqual(saved["time_series"][0]["temperature"], -12.5)
        self.assertEqual(saved["diesel_generators"][0]["quantity_lower"], 1)
        self.assertEqual(saved["diesel_generators"][0]["quantity_upper"], 3)
        self.assertEqual(saved["hydrogen_tanks"][0]["hydrogen_tank_capacity"], 300)
        self.assertEqual(saved["storage_pcs"][0]["is_grid_forming"], 1)
        self.assertEqual(saved["storage_battery_packs"][0]["soc_upper"], 0.85)
        self.assertEqual(saved["storage_battery_packs"][0]["soc_lower"], 0.15)
        self.assertNotIn("generation_efficiency", saved["photovoltaics"][0])
        self.assertNotIn("design_life_years", saved["planning_parameters"][0])
        self.assertEqual(saved["planning_parameters"][0]["diesel_price"], 0.76)
        self.assertEqual(saved["planning_parameters"][0]["optimization_time_limit_minutes"], 90)
        self.assertEqual(saved["planning_parameters"][0]["initial_storage_soc_ratio"], 0.25)
        self.assertEqual(saved["planning_parameters"][0]["storage_balance_mode"], "weekly")
        self.assertEqual(saved["planning_parameters"][0]["initial_hydrogen_storage_ratio"], 0.75)
        self.assertEqual(saved["storage_pcs"][0]["storage_charge_efficiency"], 0.9)
        self.assertEqual(saved["storage_pcs"][0]["storage_discharge_efficiency"], 0.88)
        self.assertEqual(saved["planning_parameters"][0]["storage_frequency_regulation_enabled"], 1)
        self.assertEqual(saved["planning_parameters"][0]["load_up_disturbance_factor"], 0.1)
        self.assertEqual(saved["planning_parameters"][0]["load_down_disturbance_factor"], 0.2)
        self.assertEqual(saved["planning_parameters"][0]["renewable_down_disturbance_factor"], 0.3)
        self.assertEqual(saved["planning_parameters"][0]["operation_mode"], "summer")
        self.assertEqual(saved["planning_parameters"][0]["winter_start_month"], 9)
        self.assertEqual(saved["planning_parameters"][0]["winter_start_day"], 15)
        self.assertEqual(saved["planning_parameters"][0]["winter_end_month"], 5)
        self.assertEqual(saved["planning_parameters"][0]["winter_end_day"], 10)

    def test_read_scheme_overview_defers_time_series_rows(self):
        self.store.create_scheme("方案A")

        overview = self.store.read_scheme_overview("方案A")

        self.assertEqual(overview["scheme"], "方案A")
        self.assertNotIn("time_series", overview)
        self.assertFalse(overview["time_series_loaded"])
        self.assertEqual(overview["time_series_count"], 8760)
        self.assertIn("diesel_generators", overview)
        self.assertIn("planning_parameters", overview)
        self.assertNotIn("frequency_security_upper", overview["planning_parameters"][0])
        self.assertNotIn("frequency_security_lower", overview["planning_parameters"][0])
        self.assertFalse(any(item["level"] == "error" for item in overview["validation"]))

    def test_read_time_series_returns_only_time_series_rows(self):
        self.store.create_scheme("方案A")

        payload = self.store.read_time_series("方案A")

        self.assertEqual(payload["scheme"], "方案A")
        self.assertEqual(len(payload["time_series"]), 8760)
        self.assertNotIn("diesel_generators", payload)
        self.assertNotIn("planning_parameters", payload)

    def test_read_time_series_uses_sqlite_mirror_when_excel_reader_is_unavailable(self):
        payload = self.store.create_scheme("方案A")
        payload["time_series"][0]["load"] = 123.45
        self.store.write_scheme("方案A", payload)

        with patch.object(planning_store, "read_time_series_workbook_payload", side_effect=AssertionError("should use sqlite")):
            loaded = self.store.read_time_series("方案A")

        self.assertEqual(loaded["time_series"][0]["load"], 123.45)

    def test_time_series_sqlite_writer_closes_connection_before_replacing_unique_temp_file(self):
        source_path = self.tmp_dir / "time_series.xlsx"
        source_path.write_bytes(b"time series source")
        db_path = self.tmp_dir / planning_store.TIME_SERIES_SQLITE_NAME
        real_connect = planning_store.sqlite3.connect
        real_replace = planning_store.file_ops.replace_file_with_retry
        connections = []
        temp_paths = []

        def tracking_connect(*args, **kwargs):
            connection = real_connect(*args, **kwargs)
            connections.append(connection)
            return connection

        def checked_replace(source, target, label):
            with self.assertRaises(planning_store.sqlite3.ProgrammingError):
                connections[-1].execute("SELECT 1")
            temp_paths.append(Path(source))
            return real_replace(source, target, label)

        rows = [
            {
                "hour_index": 1,
                "datetime": "2026-01-01 00:00",
                "wind_speed": 1.0,
                "solar_irradiance": 2.0,
                "load": 3.0,
                "temperature": 4.0,
            }
        ]
        with patch.object(planning_store.sqlite3, "connect", side_effect=tracking_connect), patch.object(
            planning_store.file_ops,
            "replace_file_with_retry",
            side_effect=checked_replace,
        ):
            planning_store.write_time_series_sqlite(db_path, source_path, rows)
            planning_store.write_time_series_sqlite(db_path, source_path, rows)

        self.assertTrue(db_path.exists())
        self.assertEqual(len(temp_paths), 2)
        self.assertNotEqual(temp_paths[0], temp_paths[1])
        self.assertFalse(list(self.tmp_dir.glob(f"{db_path.name}.*.tmp")))

    def test_read_scheme_reuses_cached_workbook_until_file_changes(self):
        payload = self.store.create_scheme("方案A")
        planning_store.PARAMETER_WORKBOOK_CACHE.clear()
        original_load_workbook = planning_store.load_workbook
        load_count = 0

        def counting_load_workbook(*args, **kwargs):
            nonlocal load_count
            load_count += 1
            return original_load_workbook(*args, **kwargs)

        with patch.object(planning_store, "load_workbook", side_effect=counting_load_workbook):
            first = self.store.read_scheme("方案A")
            first["diesel_generators"][0]["name"] = "缓存外部修改"
            second = self.store.read_scheme("方案A")
            self.assertEqual(load_count, 1)
            self.assertNotEqual(second["diesel_generators"][0]["name"], "缓存外部修改")

            payload["diesel_generators"][0]["name"] = "缓存失效后重新读取"
            self.store.write_scheme("方案A", payload)
            third = self.store.read_scheme("方案A")

        self.assertEqual(load_count, 3)
        self.assertEqual(third["diesel_generators"][0]["name"], "缓存失效后重新读取")

    def test_write_scheme_skips_time_series_workbook_when_curve_rows_do_not_change(self):
        payload = self.store.create_scheme("方案A")
        save_labels = []
        original_save = planning_store.file_ops.save_workbook_with_retry

        def tracking_save(workbook, path, label):
            save_labels.append(label)
            return original_save(workbook, path, label)

        payload["diesel_generators"][0]["name"] = "只改设备"
        with patch.object(planning_store.file_ops, "save_workbook_with_retry", side_effect=tracking_save):
            self.store.write_scheme("方案A", payload)

        self.assertEqual(save_labels, ["参数文件"])
        self.assertEqual(self.store.read_scheme("方案A")["diesel_generators"][0]["name"], "只改设备")

    def test_write_scheme_updates_time_series_workbook_when_curve_rows_change(self):
        payload = self.store.create_scheme("方案A")
        save_labels = []
        original_save = planning_store.file_ops.save_workbook_with_retry

        def tracking_save(workbook, path, label):
            save_labels.append(label)
            return original_save(workbook, path, label)

        payload["time_series"][0]["load"] = 999
        with patch.object(planning_store.file_ops, "save_workbook_with_retry", side_effect=tracking_save):
            self.store.write_scheme("方案A", payload)

        self.assertEqual(save_labels, ["参数文件", "8760时序数据文件"])
        self.assertEqual(self.store.read_scheme("方案A")["time_series"][0]["load"], 999)

    def test_read_scheme_repairs_corrupted_time_series_sheet_and_keeps_other_parameters(self):
        self.store.create_scheme("方案A")
        payload = self.store.read_scheme("方案A")
        payload["time_series"][0]["load"] = 88.8
        payload["diesel_generators"][0]["quantity_upper"] = 3
        payload["planning_parameters"][0]["diesel_price"] = 1.23
        self.store.write_scheme("方案A", payload)
        workbook_path = self.tmp_dir / "方案A" / "parameters.xlsx"
        time_series_path = self.tmp_dir / "方案A" / "time_series.xlsx"
        corrupt_zip_member(time_series_path, "xl/worksheets/sheet1.xml")

        repaired = self.store.read_scheme("方案A")

        self.assertEqual(len(repaired["time_series"]), 8760)
        self.assertEqual(repaired["time_series"][0]["load"], 0)
        self.assertEqual(repaired["diesel_generators"][0]["quantity_upper"], 3)
        self.assertEqual(repaired["planning_parameters"][0]["diesel_price"], 1.23)
        self.assertTrue(
            any(
                item["level"] == "warn" and "8760时序数据" in item["message"] and "已重建" in item["message"]
                for item in repaired["validation"]
            )
        )
        self.assertTrue(any(workbook_path.parent.glob("time_series.corrupt-*.xlsx.bak")))
        overview = self.store.read_scheme_overview("方案A")
        self.assertEqual(overview["time_series_count"], 8760)
        reread = self.store.read_scheme("方案A")
        self.assertEqual(len(reread["time_series"]), 8760)
        self.assertFalse(any("已重建" in item["message"] for item in reread["validation"]))

    def test_default_time_series_includes_temperature(self):
        payload = planning_store.default_payload("方案A")

        self.assertIn("temperature", payload["time_series"][0])
        self.assertEqual(payload["time_series"][0]["temperature"], 0)

    def test_default_device_rows_include_design_life_years(self):
        payload = planning_store.default_payload("方案A")

        for key in planning_store.DEFAULT_DEVICE_ROWS:
            with self.subTest(key=key):
                self.assertIn("design_life_years", planning_store.SHEET_SPECS[key][1])
                self.assertEqual(payload[key][0]["design_life_years"], 20)

    def test_diesel_generator_rows_include_frequency_parameters(self):
        payload = planning_store.default_payload("方案A")
        headers = planning_store.SHEET_SPECS["diesel_generators"][1]

        expected_defaults = {
            "inertia_constant_h": 3.5,
            "primary_frequency_coefficient_k": 0.4,
            "damping_coefficient_d": 0.01,
            "governor_time_constant_t": 0.6,
        }
        for field, default in expected_defaults.items():
            with self.subTest(field=field):
                self.assertIn(field, headers)
                self.assertEqual(payload["diesel_generators"][0][field], default)
        self.assertLess(headers.index("fuel_rate"), headers.index("inertia_constant_h"))
        self.assertLess(headers.index("inertia_constant_h"), headers.index("primary_frequency_coefficient_k"))
        self.assertLess(headers.index("primary_frequency_coefficient_k"), headers.index("damping_coefficient_d"))
        self.assertLess(headers.index("damping_coefficient_d"), headers.index("governor_time_constant_t"))
        self.assertLess(headers.index("governor_time_constant_t"), headers.index("quantity_lower"))

    def test_hydrogen_electrolyzer_rows_include_power_lower(self):
        payload = planning_store.default_payload("方案A")
        headers = planning_store.SHEET_SPECS["hydrogen_electrolyzers"][1]

        self.assertIn("power_lower", headers)
        self.assertLess(headers.index("cost"), headers.index("power_capacity"))
        self.assertLess(headers.index("power_capacity"), headers.index("power_lower"))
        self.assertIn("power_lower", payload["hydrogen_electrolyzers"][0])
        self.assertEqual(payload["hydrogen_electrolyzers"][0]["power_lower"], 0)

    def test_device_cost_columns_follow_name(self):
        for key in planning_store.DEFAULT_DEVICE_ROWS:
            with self.subTest(key=key):
                headers = planning_store.SHEET_SPECS[key][1]
                self.assertEqual(headers[0], "name")
                self.assertEqual(headers[1], "cost")

    def test_storage_rows_include_grid_forming_and_soc_limits(self):
        payload = planning_store.default_payload("方案A")
        pcs_headers = planning_store.SHEET_SPECS["storage_pcs"][1]
        battery_headers = planning_store.SHEET_SPECS["storage_battery_packs"][1]
        hydrogen_headers = planning_store.SHEET_SPECS["hydrogen_tanks"][1]

        self.assertNotIn("charge_power_upper", pcs_headers)
        self.assertNotIn("discharge_power_upper", pcs_headers)
        self.assertIn("is_grid_forming", pcs_headers)
        self.assertEqual(pcs_headers.index("is_grid_forming"), 5)
        self.assertLess(pcs_headers.index("storage_discharge_efficiency"), pcs_headers.index("is_grid_forming"))
        self.assertEqual(payload["storage_pcs"][0]["is_grid_forming"], 0)
        expected_pcs_defaults = {
            "storage_equivalent_inertia_constant_h": 2.5,
            "storage_equivalent_primary_frequency_coefficient_k": 0.5,
            "storage_equivalent_damping_coefficient_d": 0.05,
        }
        for field, default in expected_pcs_defaults.items():
            with self.subTest(field=field):
                self.assertIn(field, pcs_headers)
                self.assertEqual(payload["storage_pcs"][0][field], default)
        self.assertLess(pcs_headers.index("is_grid_forming"), pcs_headers.index("storage_equivalent_inertia_constant_h"))
        self.assertLess(pcs_headers.index("storage_equivalent_inertia_constant_h"), pcs_headers.index("storage_equivalent_primary_frequency_coefficient_k"))
        self.assertLess(pcs_headers.index("storage_equivalent_primary_frequency_coefficient_k"), pcs_headers.index("storage_equivalent_damping_coefficient_d"))
        self.assertLess(pcs_headers.index("storage_equivalent_damping_coefficient_d"), pcs_headers.index("quantity_lower"))
        self.assertIn("soc_upper", battery_headers)
        self.assertIn("soc_lower", battery_headers)
        self.assertLess(battery_headers.index("battery_capacity"), battery_headers.index("soc_upper"))
        self.assertLess(battery_headers.index("soc_upper"), battery_headers.index("soc_lower"))
        self.assertLess(battery_headers.index("cost"), battery_headers.index("battery_capacity"))
        self.assertEqual(payload["storage_battery_packs"][0]["soc_upper"], 0.9)
        self.assertEqual(payload["storage_battery_packs"][0]["soc_lower"], 0.1)
        self.assertIn("soc_upper", hydrogen_headers)
        self.assertIn("soc_lower", hydrogen_headers)
        self.assertLess(hydrogen_headers.index("hydrogen_tank_capacity"), hydrogen_headers.index("soc_upper"))
        self.assertLess(hydrogen_headers.index("soc_upper"), hydrogen_headers.index("soc_lower"))
        self.assertLess(hydrogen_headers.index("soc_lower"), hydrogen_headers.index("self_discharge_rate"))
        self.assertEqual(payload["hydrogen_tanks"][0]["soc_upper"], 0.85)
        self.assertEqual(payload["hydrogen_tanks"][0]["soc_lower"], 0.15)

    def test_wind_turbine_rows_include_rated_wind_speed_between_cut_in_and_cut_out(self):
        payload = planning_store.default_payload("方案A")
        headers = planning_store.SHEET_SPECS["wind_turbines"][1]

        self.assertIn("rated_wind_speed", headers)
        self.assertLess(headers.index("cut_in_wind_speed"), headers.index("rated_wind_speed"))
        self.assertLess(headers.index("rated_wind_speed"), headers.index("cut_out_wind_speed"))
        self.assertIn("is_grid_forming", headers)
        self.assertLess(headers.index("cut_out_wind_speed"), headers.index("is_grid_forming"))
        self.assertIn("rated_wind_speed", payload["wind_turbines"][0])
        self.assertEqual(payload["wind_turbines"][0]["rated_wind_speed"], 12)
        self.assertIn("is_grid_forming", payload["wind_turbines"][0])
        self.assertEqual(payload["wind_turbines"][0]["is_grid_forming"], 0)

    def test_read_legacy_time_series_without_temperature_keeps_load(self):
        self.store.create_scheme("方案A")
        workbook_path = self.tmp_dir / "方案A" / "parameters.xlsx"
        workbook = Workbook()
        workbook.remove(workbook.active)
        sheet = workbook.create_sheet("8760时序数据")
        sheet.append(["hour_index", "datetime", "wind_speed", "solar_irradiance", "load"])
        for hour in range(1, 8761):
            sheet.append([hour, f"H{hour:04d}", 8.5 if hour == 1 else 0, 310 if hour == 1 else 0, 123.4 if hour == 1 else 0])
        for key, (sheet_name, headers) in planning_store.SHEET_SPECS.items():
            if key == "time_series":
                continue
            device_sheet = workbook.create_sheet(sheet_name)
            device_sheet.append(headers)
        save_test_workbook_over(workbook, workbook_path)

        payload = self.store.read_scheme("方案A")

        self.assertEqual(payload["time_series"][0]["load"], 123.4)
        self.assertEqual(payload["time_series"][0]["temperature"], "")
        self.assertIn("planning_parameters", payload)
        self.assertNotIn("design_life_years", payload["planning_parameters"][0])

    def test_read_legacy_planning_parameters_defaults_missing_new_fields(self):
        self.store.create_scheme("方案A")
        workbook_path = self.tmp_dir / "方案A" / "parameters.xlsx"
        workbook = Workbook()
        workbook.remove(workbook.active)
        time_sheet = workbook.create_sheet("8760时序数据")
        time_sheet.append(planning_store.SHEET_SPECS["time_series"][1])
        for row in planning_store.default_time_series():
            time_sheet.append([row.get(header, "") for header in planning_store.SHEET_SPECS["time_series"][1]])
        for key, (sheet_name, headers) in planning_store.SHEET_SPECS.items():
            if key in {"time_series", "planning_parameters"}:
                continue
            sheet = workbook.create_sheet(sheet_name)
            sheet.append(headers)
        planning_sheet = workbook.create_sheet("规划参数")
        planning_sheet.append(["diesel_price", "planning_load_factor", "green_power_ratio_lower"])
        planning_sheet.append([1.2, 1.1, 0.2])
        save_test_workbook_over(workbook, workbook_path)

        payload = self.store.read_scheme("方案A")
        row = payload["planning_parameters"][0]

        self.assertEqual(row["diesel_price"], 1.2)
        self.assertNotIn("planning_load_factor", row)
        self.assertEqual(row["green_power_ratio_lower"], 0.2)
        self.assertEqual(row["optimization_time_limit_minutes"], 60)
        self.assertEqual(row["diesel_minimum_on_hours"], 12)
        self.assertEqual(row["diesel_minimum_off_hours"], 12)
        self.assertEqual(row["initial_storage_soc_ratio"], 0.5)
        self.assertEqual(row["initial_hydrogen_storage_ratio"], 0.5)
        self.assertNotIn("storage_charge_efficiency", row)
        self.assertNotIn("storage_discharge_efficiency", row)
        self.assertEqual(row["load_up_disturbance_factor"], 0)
        self.assertEqual(row["load_down_disturbance_factor"], 0)
        self.assertEqual(row["renewable_down_disturbance_factor"], 0)

    def test_read_legacy_single_disturbance_factor_maps_to_split_fields(self):
        self.store.create_scheme("方案A")
        workbook_path = self.tmp_dir / "方案A" / "parameters.xlsx"
        workbook = Workbook()
        workbook.remove(workbook.active)
        time_sheet = workbook.create_sheet("8760时序数据")
        time_sheet.append(planning_store.SHEET_SPECS["time_series"][1])
        for row in planning_store.default_time_series():
            time_sheet.append([row.get(header, "") for header in planning_store.SHEET_SPECS["time_series"][1]])
        for key, (sheet_name, headers) in planning_store.SHEET_SPECS.items():
            if key in {"time_series", "planning_parameters"}:
                continue
            sheet = workbook.create_sheet(sheet_name)
            sheet.append(headers)
        planning_sheet = workbook.create_sheet("规划参数")
        planning_sheet.append(["diesel_price", "load_disturbance_factor"])
        planning_sheet.append([1.2, 0.12])
        save_test_workbook_over(workbook, workbook_path)

        payload = self.store.read_scheme("方案A")
        row = payload["planning_parameters"][0]

        self.assertEqual(row["load_up_disturbance_factor"], 0.12)
        self.assertEqual(row["load_down_disturbance_factor"], 0.12)
        self.assertEqual(row["renewable_down_disturbance_factor"], 0.0)

    def test_read_legacy_storage_efficiencies_from_planning_parameters_migrates_to_storage_pcs(self):
        self.store.create_scheme("方案A")
        workbook_path = self.tmp_dir / "方案A" / "parameters.xlsx"
        workbook = Workbook()
        workbook.remove(workbook.active)
        time_sheet = workbook.create_sheet("8760时序数据")
        time_sheet.append(planning_store.SHEET_SPECS["time_series"][1])
        for row in planning_store.default_time_series():
            time_sheet.append([row.get(header, "") for header in planning_store.SHEET_SPECS["time_series"][1]])
        for key, (sheet_name, headers) in planning_store.SHEET_SPECS.items():
            if key in {"time_series", "planning_parameters", "storage_pcs"}:
                continue
            sheet = workbook.create_sheet(sheet_name)
            sheet.append(headers)
        storage_sheet = workbook.create_sheet("储能PCS参数")
        storage_sheet.append(["name", "power_capacity", "cost", "quantity_lower", "quantity_upper", "is_grid_forming", "design_life_years"])
        storage_sheet.append(["旧PCS", 50, 0, 0, 1, 0, 20])
        planning_sheet = workbook.create_sheet("规划参数")
        planning_sheet.append(["storage_charge_efficiency", "storage_discharge_efficiency"])
        planning_sheet.append([0.91, 0.89])
        save_test_workbook_over(workbook, workbook_path)

        payload = self.store.read_scheme("方案A")

        self.assertNotIn("storage_charge_efficiency", payload["planning_parameters"][0])
        self.assertNotIn("storage_discharge_efficiency", payload["planning_parameters"][0])
        self.assertEqual(payload["storage_pcs"][0]["storage_charge_efficiency"], 0.91)
        self.assertEqual(payload["storage_pcs"][0]["storage_discharge_efficiency"], 0.89)

    def test_read_legacy_photovoltaic_sheet_does_not_shift_removed_capacity_columns(self):
        self.store.create_scheme("方案A")
        workbook_path = self.tmp_dir / "方案A" / "parameters.xlsx"
        workbook = Workbook()
        workbook.remove(workbook.active)
        time_sheet = workbook.create_sheet("8760时序数据")
        time_sheet.append(planning_store.SHEET_SPECS["time_series"][1])
        for row in planning_store.default_time_series():
            time_sheet.append([row.get(header, "") for header in planning_store.SHEET_SPECS["time_series"][1]])
        for key, (sheet_name, headers) in planning_store.SHEET_SPECS.items():
            if key in {"time_series", "photovoltaics"}:
                continue
            device_sheet = workbook.create_sheet(sheet_name)
            device_sheet.append(headers)
        pv_sheet = workbook.create_sheet("光伏参数")
        pv_sheet.append([
            "name",
            "capacity",
            "design_capacity_lower",
            "design_capacity_upper",
            "cost",
            "cut_in_wind_speed",
            "cut_out_wind_speed",
            "quantity_lower",
            "quantity_upper",
        ])
        pv_sheet.append(["旧光伏", 50, 10, 90, 3.5, 1, 2, 4, 5])
        save_test_workbook_over(workbook, workbook_path)

        payload = self.store.read_scheme("方案A")

        self.assertEqual(payload["photovoltaics"][0]["cost"], 3.5)
        self.assertNotIn("generation_efficiency", payload["photovoltaics"][0])
        self.assertEqual(payload["photovoltaics"][0]["design_life_years"], 20)
        self.assertEqual(payload["photovoltaics"][0]["quantity_lower"], 4)
        self.assertEqual(payload["photovoltaics"][0]["quantity_upper"], 5)

    def test_validate_quantity_limits(self):
        payload = planning_store.default_payload("方案A")
        payload["fuel_cells"][0]["quantity_lower"] = 5
        payload["fuel_cells"][0]["quantity_upper"] = 2

        messages = planning_store.validate_payload(payload)

        self.assertTrue(any("数量上限不能小于数量下限" in item["message"] for item in messages))

    def test_validate_device_numeric_field_rules(self):
        payload = planning_store.default_payload("方案A")
        payload["diesel_generators"][0]["quantity_lower"] = -1
        payload["diesel_generators"][0]["quantity_upper"] = 1.5
        payload["diesel_generators"][0]["design_life_years"] = 0
        payload["diesel_generators"][0]["cost"] = -0.1
        payload["diesel_generators"][0]["capacity"] = 0
        payload["diesel_generators"][0]["fuel_rate"] = 0
        payload["diesel_generators"][0]["inertia_constant_h"] = -0.1
        payload["diesel_generators"][0]["primary_frequency_coefficient_k"] = 10.1
        payload["diesel_generators"][0]["damping_coefficient_d"] = 20.1
        payload["diesel_generators"][0]["governor_time_constant_t"] = 20.1
        payload["wind_turbines"][0]["cut_in_wind_speed"] = -0.1
        payload["wind_turbines"][0]["rated_wind_speed"] = 0
        payload["wind_turbines"][0]["cut_out_wind_speed"] = -0.2
        payload["storage_battery_packs"][0]["battery_capacity"] = 0
        payload["storage_battery_packs"][0]["soc_upper"] = 1.2
        payload["storage_battery_packs"][0]["soc_lower"] = -0.1
        payload["storage_pcs"][0]["is_grid_forming"] = 2
        payload["storage_pcs"][0]["storage_equivalent_inertia_constant_h"] = -0.1
        payload["storage_pcs"][0]["storage_equivalent_primary_frequency_coefficient_k"] = 10.1
        payload["storage_pcs"][0]["storage_equivalent_damping_coefficient_d"] = 20.1
        payload["hydrogen_electrolyzers"][0]["electric_to_hydrogen_efficiency"] = 0
        payload["hydrogen_electrolyzers"][0]["power_lower"] = -0.1
        payload["fuel_cells"][0]["hydrogen_to_electric_efficiency"] = 0

        messages = planning_store.validate_payload(payload)
        message_text = "\n".join(item["message"] for item in messages)

        for expected in (
            "数量上下限必须为非负整数",
            "设计年限(年）必须为正整数",
            "成本(万元/台)必须为非负浮点数",
            "容量(kW)必须为正实数",
            "容量(kWh)必须为正实数",
            "SOC上限(0.0-1.0)必须在0到1之间",
            "SOC下限(0.0-1.0)必须在0到1之间",
            "是否构网必须为0或1",
            "电-氢效率(Nm3/kWh)必须为正实数",
            "氢-电效率(kWh/Nm3)必须为正实数",
            "油耗率(kg/kWh)必须为正实数",
            "惯量常数H(s)必须在0到20.0之间",
            "一次调频系数K必须在0到10.0之间",
            "阻尼系数D必须在0到20.0之间",
            "调速时间常数T(s)必须在0.0001到20.0之间",
            "等效惯量常数H(s)必须在0到20.0之间",
            "等效一次调频系数K必须在0到10.0之间",
            "等效阻尼系数D必须在0到20.0之间",
            "功率下限(kW)必须为非负实数",
            "切入风速(m/s)必须为非负实数",
            "额定风速(m/s)必须为正实数",
            "切出风速(m/s)必须为非负实数",
        ):
            self.assertIn(expected, message_text)

    def test_write_scheme_sanitizes_invisible_device_names(self):
        payload = planning_store.default_payload("方案A")
        payload["diesel_generators"][0]["name"] = " 柴\u200b发\r\n1 "

        self.store.write_scheme("方案A", payload)
        saved = self.store.read_scheme("方案A")

        self.assertEqual(saved["diesel_generators"][0]["name"], "柴发1")

    def test_write_scheme_retries_when_existing_workbook_is_locked_temporarily(self):
        self.store.create_scheme("方案A")
        payload = self.store.read_scheme("方案A")
        payload["time_series"][0]["load"] = 456
        original_replace = Path.replace
        calls = {"count": 0}

        def flaky_replace(self, target):
            name = Path(self).name
            if name.startswith(f".{planning_store.WORKBOOK_NAME}.") and name.endswith(".tmp"):
                calls["count"] += 1
                if calls["count"] == 1:
                    raise PermissionError("simulated workbook lock")
            return original_replace(self, target)

        with patch.object(Path, "replace", new=flaky_replace):
            self.store.write_scheme("方案A", payload)

        self.assertGreaterEqual(calls["count"], 2)
        self.assertEqual(self.store.read_scheme("方案A")["time_series"][0]["load"], 456)

    def test_validate_time_series_messages_use_display_label(self):
        payload = planning_store.default_payload("方案A")
        payload["time_series"] = payload["time_series"][:12]

        messages = planning_store.validate_payload(payload)

        message_text = "\n".join(item["message"] for item in messages)
        self.assertIn("时序数据行数应为8760", message_text)
        self.assertNotIn("8760时序数据", message_text)

    def test_validate_planning_parameter_ranges(self):
        payload = planning_store.default_payload("方案A")
        payload["planning_parameters"][0]["green_power_ratio_lower"] = 1.2
        payload["planning_parameters"][0]["diesel_minimum_on_hours"] = 24.5
        payload["planning_parameters"][0]["diesel_minimum_off_hours"] = 25
        payload["planning_parameters"][0]["optimization_time_limit_minutes"] = 9
        payload["planning_parameters"][0]["initial_storage_soc_ratio"] = -0.1
        payload["planning_parameters"][0]["initial_hydrogen_storage_ratio"] = 1.1
        payload["storage_pcs"][0]["storage_charge_efficiency"] = 0
        payload["storage_pcs"][0]["storage_discharge_efficiency"] = 1.1
        payload["planning_parameters"][0]["load_up_disturbance_factor"] = -0.1
        payload["planning_parameters"][0]["load_down_disturbance_factor"] = 0.6
        payload["planning_parameters"][0]["renewable_down_disturbance_factor"] = "bad"

        messages = planning_store.validate_payload(payload)

        self.assertTrue(any("绿色电量占比下限(0.0-1.0)不能大于1" in item["message"] for item in messages))
        self.assertTrue(any("柴发开机持续工作小时数下限必须为整数" in item["message"] for item in messages))
        self.assertTrue(any("柴发关机持续工作小时数下限不能大于24" in item["message"] for item in messages))
        self.assertTrue(any("规划求解时间上限(分钟)不能小于10" in item["message"] for item in messages))
        self.assertTrue(any("初始电储SOC(0.0-1.0)不能小于0" in item["message"] for item in messages))
        self.assertTrue(any("初始氢储SOC(0.0-1.0)不能大于1" in item["message"] for item in messages))
        self.assertTrue(any("充电效率(0.0-1.0)必须在0到1之间，且必须大于0" in item["message"] for item in messages))
        self.assertTrue(any("放电效率(0.0-1.0)必须在0到1之间，且必须大于0" in item["message"] for item in messages))
        self.assertTrue(any("负荷向上扰动系数(0.0-0.5)不能小于0" in item["message"] for item in messages))
        self.assertTrue(any("负荷向下扰动系数(0.0-0.5)不能大于0.5" in item["message"] for item in messages))
        self.assertTrue(any("新能源向下扰动系数(0.0-0.5)必须为数值" in item["message"] for item in messages))

    def test_validate_planning_parameters_accepts_preferred_solver_text(self):
        payload = planning_store.default_payload("方案A")
        payload["planning_parameters"][0]["preferred_solver"] = "cplex"

        messages = planning_store.validate_payload(payload, require_time_series=False)
        message_text = "\n".join(item["message"] for item in messages)

        self.assertNotIn("优先求解器必须为数值", message_text)
        self.assertNotIn("优先求解器选项无效", message_text)

    def test_modeling_interface_defaults_and_solver_options(self):
        payload = planning_store.default_payload("方案A")
        row = payload["planning_parameters"][0]
        headers = planning_store.SHEET_SPECS["planning_parameters"][1]

        self.assertEqual(row["modeling_interface"], "cvxpy")
        self.assertIn("modeling_interface", headers)
        self.assertLess(headers.index("preferred_solver"), headers.index("modeling_interface"))
        for solver in ("gurobi", "cplex", "mosek", "copt", "mindopt", "scipy"):
            with self.subTest(solver=solver):
                row["preferred_solver"] = solver
                messages = planning_store.validate_payload(payload, require_time_series=False)
                self.assertFalse(any("优先求解器选项无效" in item["message"] for item in messages))

    def test_modeling_interface_aliases_normalize_and_invalid_value_is_rejected(self):
        native = planning_store.normalize_planning_parameter_row({"modeling_interface": "优化求解器原生接口"})
        cvxpy = planning_store.normalize_planning_parameter_row({"modeling_interface": "CVXPY通用接口"})
        self.assertEqual(native["modeling_interface"], "native")
        self.assertEqual(cvxpy["modeling_interface"], "cvxpy")

        payload = planning_store.default_payload("方案A")
        payload["planning_parameters"][0]["modeling_interface"] = "invalid"
        messages = planning_store.validate_payload(payload, require_time_series=False)
        self.assertTrue(any("建模接口方式选项无效" in item["message"] for item in messages))

    def test_frequency_security_planning_parameters_include_extended_defaults_and_ranges(self):
        payload = planning_store.default_payload("方案A")
        row = payload["planning_parameters"][0]
        headers = planning_store.SHEET_SPECS["planning_parameters"][1]

        expected_defaults = {
            "nominal_frequency_hz": 50.0,
            "frequency_nadir_lower_hz": 49.5,
            "frequency_peak_upper_hz": 50.5,
            "frequency_lower_security_margin_hz": 0.0,
            "frequency_upper_security_margin_hz": 0.0,
            "load_frequency_coefficient_d": 0.0,
            "rocof_upper_hz_per_s": 1.0,
            "steady_state_frequency_lower_hz": 49.5,
            "steady_state_frequency_upper_hz": 50.5,
            "frequency_governor_time_constant_s": 0.6,
            "frequency_nadir_evaluation_duration_s": 20.0,
            "nadir_linearization_samples_per_axis": 4,
            "nadir_linearization_interval_ratio": 0.5,
            "network_synchronization_coefficient_base": 1.0,
            "network_synchronization_coefficient_slope": 0.0,
            "network_synchronization_reference_load_kw": 0.0,
        }
        for key, default in expected_defaults.items():
            with self.subTest(key=key):
                self.assertIn(key, headers)
                self.assertEqual(row[key], default)
        self.assertLess(headers.index("frequency_security_constraint_enabled"), headers.index("nominal_frequency_hz"))
        self.assertLess(headers.index("nominal_frequency_hz"), headers.index("frequency_nadir_lower_hz"))
        self.assertLess(headers.index("frequency_nadir_lower_hz"), headers.index("frequency_peak_upper_hz"))
        self.assertLess(headers.index("network_synchronization_reference_load_kw"), headers.index("storage_frequency_regulation_enabled"))

        row["nominal_frequency_hz"] = 44.9
        row["frequency_nadir_lower_hz"] = 44.9
        row["frequency_peak_upper_hz"] = 65.1
        row["frequency_lower_security_margin_hz"] = -0.1
        row["frequency_upper_security_margin_hz"] = 2.1
        row["load_frequency_coefficient_d"] = -0.1
        row["rocof_upper_hz_per_s"] = 0
        row["steady_state_frequency_lower_hz"] = 50.1
        row["steady_state_frequency_upper_hz"] = 49.9
        row["frequency_governor_time_constant_s"] = 20.1
        row["frequency_nadir_evaluation_duration_s"] = 0
        row["nadir_linearization_samples_per_axis"] = 1.5
        row["nadir_linearization_interval_ratio"] = 0.049
        row["network_synchronization_coefficient_base"] = -100.1
        row["network_synchronization_coefficient_slope"] = "bad"
        row["network_synchronization_reference_load_kw"] = -1

        message_text = "\n".join(item["message"] for item in planning_store.validate_payload(payload))
        for expected in (
            "额定频率(Hz)不能小于45",
            "频率最低点下限(Hz)不能小于45",
            "频率最高点上限(Hz)不能大于65",
            "频率下限安全裕度(Hz)不能小于0",
            "频率上限安全裕度(Hz)不能大于2",
            "负荷频率系数D不能小于0",
            "RoCoF上限(Hz/s)不能小于0.0001",
            "稳态频率上限(Hz)不能小于稳态频率下限(Hz)",
            "频率等效调速时间常数T(s)不能大于20",
            "频率Nadir评估时长(s)不能小于1",
            "Nadir线性化每轴采样点数必须为正整数",
            "Nadir线性化区间比例不能小于0.05",
            "网络同步系数基值不能小于-100",
            "网络同步系数斜率必须为数值",
            "网络同步系数基准负荷(kW)不能小于0",
        ):
            self.assertIn(expected, message_text)

    def test_validate_storage_soc_upper_not_below_lower(self):
        payload = planning_store.default_payload("方案A")
        payload["storage_battery_packs"][0]["soc_upper"] = 0.2
        payload["storage_battery_packs"][0]["soc_lower"] = 0.8
        payload["hydrogen_tanks"][0]["soc_upper"] = 0.1
        payload["hydrogen_tanks"][0]["soc_lower"] = 0.9

        messages = planning_store.validate_payload(payload)
        message_text = "\n".join(item["message"] for item in messages)

        self.assertIn("储能电池组参数第1行SOC上限不能小于SOC下限", message_text)
        self.assertIn("储氢罐参数第1行SOC上限不能小于SOC下限", message_text)

    def test_validate_initial_hydrogen_soc_within_active_tank_limits(self):
        payload = planning_store.default_payload("方案A")
        payload["hydrogen_tanks"][0].update({"quantity_upper": 1, "soc_lower": 0.6, "soc_upper": 0.85})
        payload["planning_parameters"][0]["initial_hydrogen_storage_ratio"] = 0.5

        messages = planning_store.validate_payload(payload)
        message_text = "\n".join(item["message"] for item in messages)

        self.assertIn("初始氢储SOC(0.0-1.0)必须位于储氢罐SOC范围0.6-0.85内", message_text)

    def test_validate_initial_hydrogen_soc_ignores_inactive_tank_limits(self):
        payload = planning_store.default_payload("方案A")
        payload["hydrogen_tanks"][0].update({"quantity_upper": 0, "soc_lower": 0.6, "soc_upper": 0.85})
        payload["planning_parameters"][0]["initial_hydrogen_storage_ratio"] = 0.5

        messages = planning_store.validate_payload(payload)
        message_text = "\n".join(item["message"] for item in messages)

        self.assertNotIn("初始氢储SOC(0.0-1.0)必须位于储氢罐SOC范围", message_text)

    def test_validate_initial_storage_soc_within_active_battery_limits(self):
        payload = planning_store.default_payload("方案A")
        payload["storage_battery_packs"][0].update({"quantity_upper": 1, "soc_lower": 0.55, "soc_upper": 0.9})
        payload["planning_parameters"][0]["initial_storage_soc_ratio"] = 0.5

        messages = planning_store.validate_payload(payload)
        message_text = "\n".join(item["message"] for item in messages)

        self.assertIn("初始电储SOC(0.0-1.0)必须位于储能电池组SOC范围0.55-0.9内", message_text)

    def test_validate_initial_storage_soc_ignores_inactive_battery_limits(self):
        payload = planning_store.default_payload("方案A")
        payload["storage_battery_packs"][0].update({"quantity_upper": 0, "soc_lower": 0.55, "soc_upper": 0.9})
        payload["planning_parameters"][0]["initial_storage_soc_ratio"] = 0.5

        messages = planning_store.validate_payload(payload)
        message_text = "\n".join(item["message"] for item in messages)

        self.assertNotIn("初始电储SOC(0.0-1.0)必须位于储能电池组SOC范围", message_text)


def corrupt_zip_member(path: Path, member_name: str) -> None:
    with zipfile.ZipFile(path) as archive:
        info = archive.getinfo(member_name)
        if info.compress_size <= 0:
            raise AssertionError(f"cannot corrupt empty member: {member_name}")
        data_offset = info.header_offset + 30
        with path.open("rb") as handle:
            handle.seek(info.header_offset + 26)
            name_length, extra_length = struct.unpack("<HH", handle.read(4))
            data_offset += name_length + extra_length
    with path.open("r+b") as handle:
        handle.seek(data_offset + min(10, info.compress_size - 1))
        original = handle.read(1)
        if not original:
            raise AssertionError(f"cannot read member byte: {member_name}")
        handle.seek(-1, 1)
        handle.write(bytes([original[0] ^ 0xFF]))


def save_test_workbook_over(workbook: Workbook, workbook_path: Path) -> None:
    tmp_path = workbook_path.with_name(f".{workbook_path.name}.test-tmp")
    try:
        planning_store.file_ops.save_workbook_with_retry(workbook, tmp_path, "测试参数文件")
        planning_store.replace_workbook_with_retry(tmp_path, workbook_path)
        (workbook_path.parent / planning_store.TIME_SERIES_WORKBOOK_NAME).unlink(missing_ok=True)
    finally:
        workbook.close()


if __name__ == "__main__":
    unittest.main()
