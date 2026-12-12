"""换版交接 · 调版单的业务、签单、幂等与性能契约。"""
import contextlib
import io
import json
import sqlite3
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

import app
from domain import fuses, replates, scenario
from runtime import dispatch, storage
from runtime.errors import BusinessError
from tests.support import BusinessCase


class ReplateScenarioTests(BusinessCase):
    kind = "campaigns"

    def setUp(self):
        super().setUp()
        self.report = scenario.replay(self.conn)
        self.r = self.report["replate"]

    # ---- 场景全量 ---------------------------------------------------------

    def test_all_scenario_checks_pass(self):
        failed = [c for c in self.report["checks"] if not c["ok"]]
        self.assertEqual(failed, [])
        self.assertTrue(self.report["ok"])

    def test_fixture_counts_match_narrative(self):
        counts = self.report["counts"]
        self.assertEqual(counts["initial_distribution"],
                         {scenario.SOURCE: 14, scenario.TARGET: 18})
        self.assertEqual(len(counts["jia_stations"]), 14)
        self.assertEqual(len(counts["yi_stations"]), 18)
        self.assertEqual(counts["legacy_baseline_count"], 29)
        self.assertEqual(counts["handover_claims"], 192)
        self.assertEqual(len(self.report["handovers"]), 6)

    def test_latency_sla_at_least_183_of_192_under_6ms(self):
        stats = self.report["counts"]["handover_latency_ms"]
        self.assertEqual(stats["samples"], 192)
        self.assertGreaterEqual(stats["within_6ms"], 183)
        # 单次上限只作参考：题面要求“至少 183 次”而不是每次都达标。
        self.assertLess(stats["median_ms"], 6.0)

    def test_every_handover_resplits_only_the_source_share(self):
        for item in self.report["handovers"]:
            self.assertEqual(sum(item["split"]), 60, item["handover"])
            self.assertEqual(item["source_share"], 60, item["handover"])
            self.assertEqual(item["drifted_stations"], [], item["handover"])
            self.assertEqual(item["distribution"],
                             {scenario.SOURCE: 14, scenario.TARGET: 18},
                             item["handover"])

    def test_split_no_longer_displaces_stations(self):
        # 旧口径按“桶记录”累加会漂 29 站；修复后按款汇总零漂移。
        self.assertEqual(len(self.report["counts"]["legacy_displaced_stations"]), 29)
        for check in self.report["checks"]:
            if check["name"].startswith("handover_") and check["name"].endswith("_keeps_original_variant"):
                self.assertEqual(check["actual"], [], check["name"])

    # ---- 调版单与签单 -----------------------------------------------------

    def test_sheet_names_each_station_and_marks_two_moved(self):
        sign = {row["workstation"]: row for row in self.r["sign_stations"]}
        jia = self.report["counts"]["jia_stations"]
        self.assertEqual(sorted(sign), jia)
        self.assertEqual(self.r["station_count"], 14)
        self.assertEqual(self.r["packed_count"], 2)
        self.assertEqual(self.r["moved_count"], 2)
        packed = [s for s, row in sign.items() if row["packed"]]
        self.assertEqual(sorted(packed), sorted(self.r["moved_stations"]))
        for station in packed:
            self.assertTrue(sign[station]["moved"])
            self.assertTrue(sign[station]["requires_unpack"])
        for station in set(jia) - set(packed):
            self.assertFalse(sign[station]["moved"])
            self.assertFalse(sign[station]["requires_unpack"])

    def test_two_packed_stations_need_one_unpack_trip(self):
        sign = {row["workstation"]: row for row in self.r["sign_stations"]}
        packed = [s for s, row in sign.items() if row["packed"]]
        self.assertEqual(len({sign[s]["school"] for s in packed}), 1)
        self.assertEqual(self.r["unpack_trips"], 1)
        unpacked = [s for s, row in sign.items() if not row["packed"]]
        self.assertEqual(len({sign[s]["school"] for s in unpacked}), len(unpacked))

    def test_only_signed_stations_change_variant(self):
        moved = set(self.r["moved_stations"])
        after = {row["workstation"]: row for row in self.report["wave_after_replate"]}
        for station in self.report["counts"]["yi_stations"]:
            self.assertEqual(after[station]["variant"], scenario.TARGET, station)
        for station in set(self.report["counts"]["jia_stations"]) - moved:
            self.assertEqual(after[station]["variant"], scenario.SOURCE, station)
        for station in moved:
            self.assertEqual(after[station]["variant"], scenario.TARGET, station)
            self.assertEqual(after[station].get("replate_ref"), scenario.RECALL_REF, station)
        # 甲站即使仍领甲，也不会被记到调版单上。
        for station in set(self.report["counts"]["jia_stations"]) - moved:
            self.assertNotIn("replate_ref", after[station], station)

    # ---- 签收与中断恢复 ---------------------------------------------------

    def test_receipt_records_target_variant(self):
        receipt = replates.inspect_receipt(
            self.conn,
            {"replate": scenario.RECALL_REF,
             "workstation": self.r["received_station"]},
            "viewer",
        )
        self.assertEqual(receipt["variant"], scenario.TARGET)
        self.assertEqual(receipt["replate_ref"], scenario.RECALL_REF)

    def test_receipt_retry_does_not_double_count(self):
        station = self.r["received_station"]
        body = {"replate": scenario.RECALL_REF, "workstation": station,
                "day": scenario.REPLATE_DAY, "lane": scenario.LANE}
        # 场景已让两站各签收一次；对既有签收重试只回放，不新增。
        rows_before = self.conn.execute(
            "SELECT count(*) FROM replate_receipts WHERE replate_ref=?",
            (scenario.RECALL_REF,),
        ).fetchone()[0]
        retried = replates.record_receipt(self.conn, body, "operator")
        self.assertTrue(retried["replayed"])
        self.assertEqual(retried["received_count"], 2)
        rows_after = self.conn.execute(
            "SELECT count(*) FROM replate_receipts WHERE replate_ref=?",
            (scenario.RECALL_REF,),
        ).fetchone()[0]
        self.assertEqual(rows_after, rows_before)

    def test_receipt_table_primary_key_blocks_duplicate(self):
        order = replates.current(self.conn, scenario.RECALL_REF)
        with self.assertRaises(sqlite3.IntegrityError):
            self.conn.execute(
                """INSERT INTO replate_receipts
                   (replate_ref, replate_revision, workstation, variant, day, lane)
                   VALUES (?, ?, ?, ?, ?, ?)""",
                (scenario.RECALL_REF, order["revision"],
                 self.r["received_station"], scenario.TARGET,
                 scenario.REPLATE_DAY, scenario.LANE),
            )

    def test_query_by_replate_ref_lists_received_and_pending(self):
        signed = replates.inspect(self.conn, {"ref": scenario.RECALL_REF}, "viewer")
        self.assertEqual(sorted(signed["received"]), sorted(self.r["final_received"]))
        self.assertEqual(signed["pending"], [])
        # 中断时刻：一站已收、一站仍待领，排印员凭单号仍能分辨。
        self.assertEqual(self.r["pending_station"], "station-03")
        self.assertEqual(self.r["received_station"], "station-02")
        receipts = replates.list_receipts(
            self.conn, {"replate": scenario.RECALL_REF}, "viewer",
        )
        self.assertEqual(receipts["returned"], 2)

    # ---- 前置条件 ---------------------------------------------------------

    def test_station_outside_sheet_cannot_be_moved(self):
        with self.assertRaises(BusinessError) as failure:
            replates.apply(self.conn, {
                "ref": "replate-bad-move",
                "campaign": scenario.CAMPAIGN,
                "from_variant": scenario.SOURCE,
                "to_variant": scenario.TARGET,
                "stations": [{"workstation": "station-02", "packed": False,
                              "school": "school-x"}],
                "move": ["station-99"],
            }, "operator")
        self.assertEqual(failure.exception.code, "replate_station_unknown")
        self.assertIsNone(replates.current(self.conn, "replate-bad-move"))

    def test_station_without_source_claim_is_rejected(self):
        # station-01 首轮领的是乙，不在甲的发样簿里。
        with self.assertRaises(BusinessError) as failure:
            replates.apply(self.conn, {
                "ref": "replate-unclaimed",
                "campaign": scenario.CAMPAIGN,
                "from_variant": scenario.SOURCE,
                "to_variant": scenario.TARGET,
                "stations": [{"workstation": "station-01", "packed": False,
                              "school": "school-x"}],
                "move": ["station-01"],
            }, "operator")
        self.assertEqual(failure.exception.code, "replate_not_in_ledger")
        self.assertIsNone(replates.current(self.conn, "replate-unclaimed"))

    def test_same_variant_replate_is_rejected(self):
        with self.assertRaises(BusinessError) as failure:
            replates.apply(self.conn, {
                "ref": "replate-same", "campaign": scenario.CAMPAIGN,
                "from_variant": scenario.SOURCE, "to_variant": scenario.SOURCE,
                "stations": [{"workstation": "station-02", "packed": False,
                              "school": "school-x"}],
                "move": ["station-02"],
            }, "operator")
        self.assertEqual(failure.exception.code, "domain_rejection")

    def test_duplicate_station_on_sheet_is_rejected(self):
        with self.assertRaises(BusinessError) as failure:
            replates.apply(self.conn, {
                "ref": "replate-duplicate", "campaign": scenario.CAMPAIGN,
                "from_variant": scenario.SOURCE, "to_variant": scenario.TARGET,
                "stations": [
                    {"workstation": "station-02", "packed": False, "school": "a"},
                    {"workstation": "station-02", "packed": True, "school": "b"},
                ],
                "move": ["station-02"],
            }, "operator")
        self.assertEqual(failure.exception.status, 400)

    # ---- 修订链 -----------------------------------------------------------

    def test_replate_revision_chain_and_admin_withdraw(self):
        ref = scenario.RECALL_REF
        history = replates.history(self.conn, {"ref": ref}, "operator")
        self.assertEqual([item["revision"] for item in history["revisions"]], [1])
        listing = replates.available(self.conn, {"campaign": scenario.CAMPAIGN}, "viewer")
        self.assertEqual([entry["ref"] for entry in listing["entries"]], [ref])
        self.assertEqual(listing["entries"][0]["station_count"], 14)
        withdrawn = replates.withdraw(
            self.conn, {"ref": ref, "expected_revision": 1,
                        "reason": "演练结束撤回登记"}, "admin",
        )
        self.assertEqual(withdrawn["status"], "withdrawn")
        self.assertEqual(
            replates.inspect(self.conn, {"ref": ref}, "viewer")["status"],
            "unavailable",
        )

    def test_ref_reuse_with_different_sheet_conflicts(self):
        with self.assertRaises(BusinessError) as failure:
            replates.apply(self.conn, {
                **self.r["request"],
                "move": list(self.r["moved_stations"])[:1],
            }, "operator")
        self.assertEqual(failure.exception.status, 409)
        self.assertEqual(failure.exception.code, "replate_ref_mismatch")

    def test_stale_editor_cannot_replace_current_revision(self):
        with self.assertRaises(BusinessError) as failure:
            replates.apply(self.conn, {
                **self.r["request"], "expected_revision": 9,
            }, "operator")
        self.assertEqual(failure.exception.code, "stale_revision")
        self.assertEqual(
            replates.current(self.conn, scenario.RECALL_REF)["revision"], 1,
        )

    # ---- CLI --------------------------------------------------------------

    def test_cli_scenario_command_emits_verified_json(self):
        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer):
            exit_code = app.main(["scenario"])
        self.assertEqual(exit_code, 0)
        report = json.loads(buffer.getvalue())
        self.assertTrue(report["ok"])
        self.assertGreaterEqual(
            report["counts"]["handover_latency_ms"]["within_6ms"], 183,
        )
        self.assertEqual(report["replate"]["unpack_trips"], 1)
        self.assertTrue(report["transport_idempotency"]["ok"])


class ReplateDispatchTests(unittest.TestCase):
    def setUp(self):
        self.directory = TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.path = Path(self.directory.name) / "scenario.sqlite3"
        with storage.transaction(self.path) as conn:
            self.report = scenario.replay(conn)
        self.body = self.report["replate"]["request"]

    def test_idempotency_key_replays_stored_result(self):
        key = "replate-retry-key"
        first = dispatch.invoke("replate", self.body, "operator", self.path,
                                request_key=key)
        second = dispatch.invoke("replate", self.body, "operator", self.path,
                                 request_key=key)
        self.assertEqual(first, second)
        self.assertTrue(first["idempotent"])
        self.assertEqual(first["station_count"], 14)

    def test_same_key_different_body_conflicts(self):
        dispatch.invoke("replate", self.body, "operator", self.path,
                        request_key="conflict-key")
        changed = {**self.body, "reason": "different payload"}
        with self.assertRaises(BusinessError) as failure:
            dispatch.invoke("replate", changed, "operator", self.path,
                            request_key="conflict-key")
        self.assertEqual(failure.exception.status, 409)

    def test_role_authorization_on_replate_commands(self):
        with self.assertRaises(BusinessError) as failure:
            dispatch.invoke("replate", self.body, "viewer", self.path)
        self.assertEqual(failure.exception.status, 403)
        signed = dispatch.invoke(
            "inspect-replate", {"ref": scenario.RECALL_REF}, "viewer", self.path,
        )
        self.assertEqual(signed["station_count"], 14)
        receipts = dispatch.invoke(
            "list-replate-receipts", {"replate": scenario.RECALL_REF}, "viewer",
            self.path,
        )
        self.assertEqual(receipts["returned"], 2)
        commands = dispatch.list_for("operator")
        for name in ("replate", "inspect-replate", "history-replate",
                     "list-replate", "replate-receipt",
                     "inspect-replate-receipt", "list-replate-receipts"):
            self.assertIn(name, commands)
        self.assertIn("withdraw-replate", dispatch.list_for("admin"))
        self.assertNotIn("withdraw-replate", commands)
        self.assertNotIn("withdraw-replate", dispatch.list_for("viewer"))


class SplitRoutingTests(unittest.TestCase):
    """同款拆单只改分单份额，路由按款汇总，每站照领原款。"""

    def setUp(self):
        self.directory = self.enterContext(TemporaryDirectory())
        self.path = Path(self.directory) / "split.sqlite3"
        self._tx = storage.transaction(self.path)
        self.conn = self.enterContext(self._tx)
        from domain import allocations, campaigns, proof_traffic, variants
        self._allocations = allocations
        self._proof_traffic = proof_traffic
        campaigns.apply(self.conn, {"ref": "braille-3", "client": "纸墨所",
                                    "quota": 9999}, "operator")
        for ref, label, percent in (("v-jia", "甲", 60), ("v-yi", "乙", 40)):
            variants.apply(self.conn, {
                "ref": ref, "campaign_key": "braille-3", "label": label,
                "active": True, "campaigns": "braille-3",
            }, "operator")
            allocations.apply(self.conn, {
                "ref": f"bucket-{'jia' if ref == 'v-jia' else 'yi'}",
                "variant_key": ref, "percent": percent, "exclusive": True,
                "variants": ref,
            }, "operator")

    def _claim_all(self, day):
        stations = [f"station-{index:02d}" for index in range(1, 33)]
        return {
            station: self._proof_traffic.assign(self.conn, {
                "campaign": "braille-3", "reader": station, "lane": "press",
                "day": day, "allow_trial": True,
            }, "viewer")
            for station in stations
        }

    def test_split_into_two_thirds_keeps_all_stations(self):
        before = self._claim_all("2026-12-01")
        self._allocations.withdraw(
            self.conn, {"ref": "bucket-jia", "expected_revision": 1,
                        "reason": "split"}, "admin",
        )
        for part in (1, 2):
            self._allocations.apply(self.conn, {
                "ref": f"bucket-jia-{part}", "variant_key": "v-jia",
                "percent": 30, "exclusive": True, "variants": "v-jia",
            }, "operator")
        after = self._claim_all("2026-12-02")
        for station, result in after.items():
            self.assertEqual(result["variant"], before[station]["variant"], station)
        counts = {}
        for result in after.values():
            counts[result["variant"]] = counts.get(result["variant"], 0) + 1
        self.assertEqual(counts, {"v-jia": 14, "v-yi": 18})

    def test_single_share_still_routes_to_boundary(self):
        before = self._claim_all("2026-12-01")
        # 未拆单时 60/40 的边界本身不变：同一天重试回放同一款式。
        again = self._claim_all("2026-12-01")
        self.assertEqual(before, again)

    def test_same_day_replate_moves_and_persists_target(self):
        stations = [f"station-{index:02d}" for index in range(1, 33)]
        first = self._claim_all("2026-12-05")
        jia = sorted(s for s, r in first.items() if r["variant"] == "v-jia")
        moved = jia[:2]
        replates.apply(self.conn, {
            "ref": "replate-same-day", "campaign": "braille-3",
            "from_variant": "v-jia", "to_variant": "v-yi",
            "day": "2026-12-05", "lane": "press",
            "stations": [{"workstation": s, "packed": s in moved,
                          "school": "school-shared" if s in moved else f"school-{s}"}
                         for s in jia],
            "move": moved,
        }, "operator")
        after = self._claim_all("2026-12-05")
        for station in moved:
            self.assertEqual(after[station]["variant"], "v-yi", station)
            self.assertEqual(after[station]["replate_ref"], "replate-same-day")
        for station in jia:
            if station not in moved:
                self.assertEqual(after[station]["variant"], "v-jia", station)
        # 台账已跟到乙款：下一次重试仍回放乙款，不再翻回甲。
        retried = self._proof_traffic.assign(self.conn, {
            "campaign": "braille-3", "reader": moved[0], "lane": "press",
            "day": "2026-12-05", "allow_trial": True,
        }, "viewer")
        self.assertEqual(retried["variant"], "v-yi")
        persisted = self.conn.execute(
            """SELECT variant FROM proof_assignments
               WHERE campaign='braille-3' AND day='2026-12-05'
                 AND reader_key=?""",
            (moved[0],),
        ).fetchone()
        self.assertEqual(persisted["variant"], "v-yi")
        # 工位改款后重放同一张单仍是幂等回放，不被发样簿核对误报。
        replay = replates.apply(self.conn, {
            "ref": "replate-same-day", "campaign": "braille-3",
            "from_variant": "v-jia", "to_variant": "v-yi",
            "day": "2026-12-05", "lane": "press",
            "stations": [{"workstation": s, "packed": s in moved,
                          "school": "school-shared" if s in moved else f"school-{s}"}
                         for s in jia],
            "move": moved,
        }, "operator")
        self.assertTrue(replay["idempotent"])
        self.assertEqual(replay["moved_count"], 2)


if __name__ == "__main__":
    unittest.main()
