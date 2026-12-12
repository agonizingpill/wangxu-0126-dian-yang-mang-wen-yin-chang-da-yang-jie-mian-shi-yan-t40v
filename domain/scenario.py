"""换版交接 · 六次交班与一张调版单的确定性重放与核验。

数据规模与叙事逐字对应：

* 32 个工位各领过一次打样提示：14 站用甲、18 站用乙；
* 排印员把甲的六成拆成两笔三成，乙仍占四成；版没换，旧的路由按“桶记录”
  逐行累加，32 站里有 29 站再领时会掉到常规提示（``previous_assignment_disabled``）；
* 六次交班只改甲的分单份额，两笔加起来都是六成；每次 32 站各领一次，
  192 次领样里至少 183 次在 6 毫秒内完成，且每站照领原款；
* 今天这张调版单从甲调两站给乙：甲有两站已经装箱、同送一所学校，改这两站
  要拆箱，师傅一趟教完（``unpack_trips=1``）；其余甲站尚未封箱，各送一校；
* 签单结果逐条写明站号；单上定下的两站再领时拿乙，其余工位照旧；
* 调版后一站已签收乙、另一站还没领；交接中断再恢复，已签收的重试不重复记领；
* 排印员凭调版单号能查到哪站已收乙、哪站仍待领。

``python3 -m app scenario`` 在一次性临时库中重放并打印 JSON 核验报告。
"""
from pathlib import Path
from tempfile import TemporaryDirectory
import time

from runtime import dispatch, storage
from runtime.errors import BusinessError
from domain import (
    allocations,
    campaigns,
    proof_traffic,
    replates,
    variants,
)

CAMPAIGN = "braille-3"
CLIENT = "纸墨所·换版交接车间"
LANE = "main-press"
STATIONS = [f"station-{index:02d}" for index in range(1, 33)]

SOURCE = "v-jia"
TARGET = "v-yi"
SOURCE_PERCENT = 60
TARGET_PERCENT = 40

# 六次交班的两笔分单份额，每次合计都是六成。
HANDOVERS = [(30, 30), (25, 35), (35, 25), (20, 40), (40, 20), (15, 45)]
# 首轮领样与事故现场各占一天，六次交班每天一批，共 6 批 × 32 站 = 192 次。
INITIAL_DAY = "2026-12-01"
INCIDENT_DAY = "2026-12-02"
HANDOVER_DAYS = [f"2026-12-0{day}" for day in range(3, 9)]  # 12-03 .. 12-08
REPLATE_DAY = "2026-12-09"
RECALL_REF = "replate-jia-20261209"

LATENCY_LIMIT_MS = 6.0
LATENCY_REQUIRED_OK = 183
EXPECTED_CLAIMS = len(HANDOVERS) * len(STATIONS)


# ---------------------------------------------------------------------------
# 旧路由复算：只用于把事故现场固定成可核验的数字
# ---------------------------------------------------------------------------

def legacy_route(conn, campaign_key, bucket):
    """The pre-fix routing: cumulative over raw bucket records, not variants.

    A split of one variant into several records reorders the cumulative bands,
    so stations on the boundary drift even though no variant changed.
    """
    rows = conn.execute(
        """SELECT a.variants_ref AS variant_ref, a.percent AS percent
           FROM allocations_current AS a
           JOIN variants_current AS v ON v.ref=a.variants_ref
           WHERE v.campaigns_ref=? AND v.active=1
             AND a.withdrawn=0 AND v.withdrawn=0
           ORDER BY a.exclusive DESC, a.percent DESC, a.ref""",
        (campaign_key,),
    ).fetchall()
    upper = 0
    for row in rows:
        upper += row["percent"]
        if bucket < upper:
            return row["variant_ref"]
    return None


def _latency_stats(samples_ms):
    ordered = sorted(samples_ms)
    count = len(ordered)
    return {
        "samples": count,
        "within_6ms": sum(1 for value in ordered if value < LATENCY_LIMIT_MS),
        "required_within_6ms": LATENCY_REQUIRED_OK,
        "min_ms": round(ordered[0], 4) if ordered else None,
        "median_ms": round(ordered[count // 2], 4) if ordered else None,
        "max_ms": round(ordered[-1], 4) if ordered else None,
    }


# ---------------------------------------------------------------------------
# 场景辅助
# ---------------------------------------------------------------------------

def _claim(conn, station, day):
    body = {
        "campaign": CAMPAIGN, "reader": station, "lane": LANE,
        "day": day, "allow_trial": True,
    }
    started = time.perf_counter()
    result = proof_traffic.assign(conn, body, "operator")
    return result, (time.perf_counter() - started) * 1000


def _wave(conn, day):
    results, latencies = {}, []
    for station in STATIONS:
        result, elapsed_ms = _claim(conn, station, day)
        results[station] = result
        latencies.append(elapsed_ms)
    return results, latencies


def _distribution(results):
    counts = {}
    for result in results.values():
        key = result.get("variant") or f"baseline:{result.get('reason')}"
        counts[key] = counts.get(key, 0) + 1
    return counts


def _ledger(conn, day):
    return {
        row["reader_key"]: row["variant"]
        for row in conn.execute(
            """SELECT reader_key, variant FROM proof_assignments
               WHERE campaign=? AND day=? AND reader_key IS NOT NULL""",
            (CAMPAIGN, day),
        ).fetchall()
    }


def _replace_source_split(conn, index, first_percent, second_percent):
    """Withdraw the current 甲 buckets and register two shares that sum to 60."""
    live = conn.execute(
        """SELECT a.ref AS ref, a.revision AS revision
           FROM allocations_current AS a
           JOIN variants_current AS v ON v.ref=a.variants_ref
           WHERE v.campaigns_ref=? AND a.variants_ref=? AND a.withdrawn=0
           ORDER BY a.ref""",
        (CAMPAIGN, SOURCE),
    ).fetchall()
    for row in live:
        allocations.withdraw(
            conn,
            {"ref": row["ref"], "expected_revision": row["revision"],
             "reason": f"handover {index}: re-split source share"},
            "admin",
        )
    for part, percent in enumerate((first_percent, second_percent), start=1):
        allocations.apply(conn, {
            "ref": f"bucket-jia-{index}-{part}",
            "variant_key": SOURCE,
            "percent": percent,
            "exclusive": True,
            "variants": SOURCE,
            "source": f"handover {index}",
        }, "operator")


def _source_share(conn):
    return conn.execute(
        """SELECT COALESCE(SUM(a.percent), 0) FROM allocations_current AS a
           JOIN variants_current AS v ON v.ref=a.variants_ref
           WHERE v.campaigns_ref=? AND a.variants_ref=? AND a.withdrawn=0""",
        (CAMPAIGN, SOURCE),
    ).fetchone()[0]


def _build_sheet(conn, packed):
    """Signed sheet: every 甲 station, packed flag and destination school."""
    rows = []
    jia = sorted(
        row["reader_key"]
        for row in conn.execute(
            """SELECT DISTINCT reader_key FROM proof_assignments
               WHERE campaign=? AND variant=? AND reader_key IS NOT NULL
               ORDER BY reader_key""",
            (CAMPAIGN, SOURCE),
        ).fetchall()
    )
    for station in jia:
        is_packed = station in packed
        rows.append({
            "workstation": station,
            "packed": is_packed,
            "school": "school-north" if is_packed else f"school-{station}",
        })
    return rows


# ---------------------------------------------------------------------------
# 重放
# ---------------------------------------------------------------------------

def replay(conn):
    checks = []

    def check(name, expected, actual, ok=None):
        passed = (expected == actual) if ok is None else bool(ok)
        checks.append({"name": name, "expected": expected,
                       "actual": actual, "ok": passed})
        return passed

    # ---- 0. 活动、甲乙两款与分流桶 -----------------------------------------
    campaigns.apply(conn, {"ref": CAMPAIGN, "client": CLIENT, "quota": 160}, "operator")
    for ref, label, percent in ((SOURCE, "甲款打样提示", SOURCE_PERCENT),
                                (TARGET, "乙款打样提示", TARGET_PERCENT)):
        variants.apply(conn, {"ref": ref, "campaign_key": CAMPAIGN, "label": label,
                              "active": True, "campaigns": CAMPAIGN}, "operator")
        allocations.apply(conn, {"ref": f"bucket-{'jia' if ref == SOURCE else 'yi'}",
                                 "variant_key": ref, "percent": percent,
                                 "exclusive": True, "variants": ref}, "operator")

    # ---- 1. 首轮领样：14 站甲、18 站乙 -------------------------------------
    wave0, _ = _wave(conn, INITIAL_DAY)
    baseline_variant = {station: wave0[station]["variant"] for station in STATIONS}
    check("initial_distribution_14_jia_18_yi",
          {SOURCE: 14, TARGET: 18}, _distribution(wave0))
    jia_stations = sorted(s for s, v in baseline_variant.items() if v == SOURCE)
    yi_stations = sorted(s for s, v in baseline_variant.items() if v == TARGET)
    check("jia_station_numbers", [f"station-{n:02d}" for n in (2, 3, 5, 8, 9, 10, 15, 16, 19, 20, 23, 24, 29, 30)], jia_stations)
    check("ledger_matches_first_wave", baseline_variant, _ledger(conn, INITIAL_DAY))

    # ---- 2. 事故现场：甲的六成拆成两笔三成，版没换却漂了 29 站 ------------
    _replace_source_split(conn, 1, 30, 30)
    check("split_parts_sum_to_source_share", SOURCE_PERCENT, _source_share(conn))
    legacy_results = []
    for station in STATIONS:
        bucket = proof_traffic.stable_bucket(CAMPAIGN, station)
        rerouted = legacy_route(conn, CAMPAIGN, bucket)
        # 当天重领时旧代码已有台账：款式变了就转常规提示，不再发样。
        if rerouted != baseline_variant[station]:
            outcome = {"status": "baseline", "reason": "previous_assignment_disabled"}
        else:
            outcome = {"status": "assigned", "variant": rerouted}
        legacy_results.append({"station": station,
                               "was": baseline_variant[station],
                               "would_route_to": rerouted,
                               **outcome})
    legacy_displaced = sorted(
        row["station"] for row in legacy_results
        if row["would_route_to"] != row["was"]
    )
    check("legacy_row_order_would_displace_29_stations", 29, len(legacy_displaced))
    legacy_baseline = sorted(
        row["station"] for row in legacy_results
        if row["status"] == "baseline"
    )
    check("legacy_displaced_fall_to_regular_prompt", legacy_displaced, legacy_baseline)
    check("legacy_no_station_silently_switches_variant", 0,
          sum(1 for row in legacy_results
              if row["status"] == "assigned" and row["would_route_to"] != row["was"]))

    # 同款拆单后每站照领原款：修复后的路由按款汇总，32 站零漂移。
    wave1, _ = _wave(conn, INCIDENT_DAY)
    drifted = sorted(s for s in STATIONS
                     if wave1[s].get("variant") != baseline_variant[s])
    check("split_keeps_every_station_on_its_variant", [], drifted)
    check("split_distribution_unchanged", {SOURCE: 14, TARGET: 18}, _distribution(wave1))

    # ---- 3. 六次交班：只改甲的分单份额，192 次领样至少 183 次 6ms 内 --------
    handover_rows = []
    latencies = []
    for index, (first_percent, second_percent) in enumerate(HANDOVERS, start=1):
        if index != 1:
            _replace_source_split(conn, index, first_percent, second_percent)
        share = _source_share(conn)
        wave, round_latencies = _wave(conn, HANDOVER_DAYS[index - 1])
        latencies.extend(round_latencies)
        drift = sorted(s for s in STATIONS
                       if wave[s].get("variant") != baseline_variant[s])
        handover_rows.append({
            "handover": index,
            "day": HANDOVER_DAYS[index - 1],
            "split": [first_percent, second_percent],
            "source_share": share,
            "distribution": _distribution(wave),
            "drifted_stations": drift,
        })
        check(f"handover_{index}_split_sums_to_60", SOURCE_PERCENT, share)
        check(f"handover_{index}_keeps_original_variant", [], drift)
        check(f"handover_{index}_distribution", {SOURCE: 14, TARGET: 18}, _distribution(wave))

    stats = _latency_stats(latencies)
    check("six_handovers_claim_192_samples", EXPECTED_CLAIMS, stats["samples"])
    check("at_least_183_claims_within_6ms", LATENCY_REQUIRED_OK,
          stats["within_6ms"], ok=stats["within_6ms"] >= LATENCY_REQUIRED_OK)

    # ---- 4. 调版单：从甲调两站给乙，逐站登记装箱与送校 ---------------------
    packed = jia_stations[:2]
    sheet = _build_sheet(conn, packed)
    sheet_stations = [row["workstation"] for row in sheet]
    check("sheet_lists_every_jia_station", jia_stations, sorted(sheet_stations))
    check("only_two_jia_stations_are_packed", 2,
          sum(1 for row in sheet if row["packed"]))
    check("packed_stations_share_one_school", 1,
          len({row["school"] for row in sheet if row["packed"]}))
    check("unpacked_jia_stations_each_go_to_their_own_school",
          len(jia_stations) - 2,
          len({row["school"] for row in sheet if not row["packed"]}))

    replate_request = {
        "ref": RECALL_REF,
        "campaign": CAMPAIGN,
        "from_variant": SOURCE,
        "to_variant": TARGET,
        "reason": "换版交接：甲两站已装箱同送一校，今天从甲调这两站给乙",
        "day": REPLATE_DAY,
        "lane": LANE,
        "stations": sheet,
        "move": packed,
    }
    order = replates.apply(conn, dict(replate_request), "operator")
    sign = {row["workstation"]: row for row in order["stations"]}
    check("sign_result_names_each_station", sorted(sheet_stations), sorted(sign))
    check("sign_result_marks_two_moved_stations",
          sorted(packed), sorted(s for s, row in sign.items() if row["moved"]))
    check("packed_moved_stations_need_unpacking", 2,
          sum(1 for row in sign.values() if row["requires_unpack"]))
    check("one_unpack_trip_covers_both_packed_stations", 1, order["unpack_trips"])
    check("unpacked_jia_stations_are_not_moved", 0,
          sum(1 for s, row in sign.items()
              if s not in packed and (row["moved"] or row["requires_unpack"])))

    # ---- 5. 调版后再领：单上两站拿乙，其余工位照旧 -------------------------
    moved = sorted(packed)
    signed_yet, not_yet = moved[0], moved[1]
    after = {}
    for station in STATIONS:
        if station == not_yet:
            continue
        result, _ = _claim(conn, station, REPLATE_DAY)
        after[station] = result
    check("moved_station_gets_target_with_replate_ref",
          {"status": "assigned", "variant": TARGET, "replate_ref": RECALL_REF},
          {"status": after[signed_yet]["status"],
           "variant": after[signed_yet]["variant"],
           "replate_ref": after[signed_yet].get("replate_ref")})
    other_jia = [s for s in jia_stations if s not in packed]
    check("other_jia_stations_keep_their_variant", [SOURCE] * len(other_jia),
          [after[s]["variant"] for s in other_jia])
    check("yi_stations_keep_their_variant", [TARGET] * len(yi_stations),
          [after[s]["variant"] for s in yi_stations])

    # ---- 6. 签收：一站已收乙，另一站还没领；中断恢复不重复记领 -------------
    first_receipt = replates.record_receipt(conn, {
        "replate": RECALL_REF, "workstation": signed_yet,
        "day": REPLATE_DAY, "lane": LANE,
    }, "operator")
    check("first_station_receipt_recorded", "received", first_receipt["status"])

    retried = replates.record_receipt(conn, {
        "replate": RECALL_REF, "workstation": signed_yet,
        "day": REPLATE_DAY, "lane": LANE,
    }, "operator")
    check("retry_replays_receipt_without_double_counting",
          {"replayed": True, "received_count": 1},
          {"replayed": retried["replayed"],
           "received_count": retried["received_count"]})
    receipt_rows = conn.execute(
        "SELECT count(*) FROM replate_receipts WHERE replate_ref=?",
        (RECALL_REF,),
    ).fetchone()[0]
    check("receipt_table_keeps_one_row_per_station", 1, receipt_rows)

    interrupted = replates.inspect(conn, {"ref": RECALL_REF}, "operator")
    check("query_by_replate_ref_shows_received_station",
          [signed_yet], interrupted["received"])
    check("query_by_replate_ref_shows_pending_station",
          [not_yet], interrupted["pending"])

    # 恢复交接：另一站再领并签收；两站都能凭单号查到。
    resumed, _ = _claim(conn, not_yet, REPLATE_DAY)
    check("resumed_station_gets_target",
          (TARGET, RECALL_REF), (resumed.get("variant"), resumed.get("replate_ref")))
    replates.record_receipt(conn, {
        "replate": RECALL_REF, "workstation": not_yet,
        "day": REPLATE_DAY, "lane": LANE,
    }, "operator")
    resumed_view = replates.inspect(conn, {"ref": RECALL_REF}, "operator")
    check("all_dispatched_stations_eventually_received",
          {"received": sorted(moved), "pending": []},
          {"received": sorted(resumed_view["received"]),
           "pending": resumed_view["pending"]})

    # 单号查询：已收乙、仍待领的站一屏可读。
    by_order = replates.list_receipts(conn, {"replate": RECALL_REF}, "viewer")
    check("receipt_list_uses_the_replate_number", 2, by_order["returned"])
    check("receipts_record_the_target_variant", [TARGET, TARGET],
          [row["variant"] for row in by_order["entries"]])

    # ---- 7. 其它工位不因调版单改变分流 ------------------------------------
    tail = dict(after)
    tail[not_yet] = resumed
    check("yi_station_count_after_replate", 18,
          len([s for s in yi_stations if tail[s]["variant"] == TARGET]))
    check("no_assignments_for_unmoved_jia_as_target", 0,
          len([s for s in other_jia if tail[s]["variant"] == TARGET]))

    report = {
        "ok": all(item["ok"] for item in checks),
        "campaign": CAMPAIGN,
        "client": CLIENT,
        "lane": LANE,
        "stations": len(STATIONS),
        "variants": [
            {"ref": SOURCE, "label": "甲款打样提示", "initial_share": SOURCE_PERCENT},
            {"ref": TARGET, "label": "乙款打样提示", "initial_share": TARGET_PERCENT},
        ],
        "counts": {
            "initial_distribution": {SOURCE: 14, TARGET: 18},
            "legacy_displaced_stations": legacy_displaced,
            "legacy_baseline_count": len(legacy_baseline),
            "legacy_outcomes": legacy_results,
            "handover_claims": stats["samples"],
            "handover_latency_ms": stats,
            "jia_stations": jia_stations,
            "yi_stations": yi_stations,
        },
        "handovers": handover_rows,
        "wave_after_replate": [
            {"workstation": station, **result}
            for station, result in sorted(tail.items())
        ],
        "replate": {
            "ref": RECALL_REF,
            "request": replate_request,
            "station_count": order["station_count"],
            "packed_count": order["packed_count"],
            "moved_count": order["moved_count"],
            "moved_stations": moved,
            "unpack_trips": order["unpack_trips"],
            "sign_digest": order["sign_digest"],
            "sign_stations": order["stations"],
            "received_station": signed_yet,
            "pending_station": not_yet,
            "receipt_retry_replayed": retried["replayed"],
            "final_received": sorted(resumed_view["received"]),
            "final_pending": resumed_view["pending"],
            "receipts": by_order["entries"],
        },
        "checks": checks,
    }
    return report


def transport_idempotency(path, report):
    """Exercise the HTTP/CLI Idempotency-Key replay path against the file store."""
    body = report["replate"]["request"]
    key = "scenario-replate-idempotency-key"
    first = dispatch.invoke("replate", body, "operator", str(path), request_key=key)
    second = dispatch.invoke("replate", body, "operator", str(path), request_key=key)
    third = dispatch.invoke(
        "replate", body, "operator", str(path), request_key="scenario-replate-retry-key",
    )
    with storage.transaction(path, write=False) as conn:
        station_rows = conn.execute("SELECT count(*) FROM replate_stations").fetchone()[0]
        receipt_rows = conn.execute("SELECT count(*) FROM replate_receipts").fetchone()[0]
    ok = (
        first == second
        and first["idempotent"] is True
        and third["idempotent"] is True
        and station_rows == report["replate"]["station_count"]
        and receipt_rows == 2
    )
    return {
        "ok": ok,
        "same_key_replay_identical": first == second,
        "retry_replayed": third["idempotent"],
        "station_rows": station_rows,
        "receipt_rows": receipt_rows,
    }


def run(database=None):
    """Replay in a disposable store by default, or into ``database`` when given."""
    if database is None:
        with TemporaryDirectory(prefix="replate-scenario-") as directory:
            path = Path(directory) / "scenario.sqlite3"
            with storage.transaction(path) as conn:
                report = replay(conn)
            if not report["ok"]:
                failed = [c["name"] for c in report["checks"] if not c["ok"]]
                raise BusinessError(
                    f"Scenario invariants failed: {', '.join(failed)}",
                    code="scenario_mismatch",
                )
            report["transport_idempotency"] = transport_idempotency(path, report)
            report["ok"] = report["ok"] and report["transport_idempotency"]["ok"]
            return report
    path = Path(database)
    with storage.transaction(path) as conn:
        report = replay(conn)
    if not report["ok"]:
        failed = [c["name"] for c in report["checks"] if not c["ok"]]
        raise BusinessError(
            f"Scenario invariants failed: {', '.join(failed)}",
            code="scenario_mismatch",
        )
    report["transport_idempotency"] = transport_idempotency(path, report)
    report["ok"] = report["ok"] and report["transport_idempotency"]["ok"]
    return report
