"""换版交接 · 调版单：只凭调版单把甲款指定工位改领乙款，并按发样簿签单。

业务口径（BingwuYear-11）：

* 分流桶把同一款拆成多笔只改分单份额，不改款式。路由按“款”汇总份额，
  拆分前后同款总额不变，32 个工位照领原款（见
  :func:`domain.proof_traffic.assign`）。
* 有调版单才调。单上逐站登记是否已装箱、各送哪所学校；已装箱又要改版的
  工位先拆箱，同一所学校的装箱工位由师傅一趟教完，``unpack_trips`` 记趟数。
* 单上定下的工位再领时拿乙款，其余工位照旧。签单结果逐条写明站号，不写
  汇总数字代替。
* 签收按 (单号, 工位) 唯一：交接中断后重试只回放既有签收，不重复记领。
  排印员凭单号可查到哪站已收乙、哪站仍待领。
"""
from hashlib import sha256
import json

from domain import campaigns as campaigns_module
from domain import variants as variants_module
from domain.contract import require_bool, require_int, require_text
from runtime.errors import BusinessError

MAX_STATIONS = 1000


# ---------------------------------------------------------------------------
# 修订链读取
# ---------------------------------------------------------------------------

def current(conn, reference):
    return conn.execute(
        "SELECT * FROM replates_current WHERE ref=?",
        (reference,),
    ).fetchone()


def read_live(conn, reference):
    row = current(conn, reference)
    if row is None or row["withdrawn"]:
        return None
    campaign = campaigns_module.read_live(conn, row["campaign"])
    source = variants_module.read_live(conn, row["from_variant"])
    target = variants_module.read_live(conn, row["to_variant"])
    if campaign is None or source is None or target is None:
        return None
    if source["campaigns_ref"] != row["campaign"] or target["campaigns_ref"] != row["campaign"]:
        return None
    return dict(row)


def station_rows(conn, reference, revision):
    rows = conn.execute(
        """SELECT workstation, position, packed, moved, school, requires_unpack
           FROM replate_stations
           WHERE replate_ref=? AND replate_revision=?
           ORDER BY position, workstation""",
        (reference, revision),
    ).fetchall()
    return [dict(row) for row in rows]


def active_for_station(conn, campaign_key, workstation):
    """The live replate order that moves this workstation, if one exists."""
    row = conn.execute(
        """SELECT s.replate_ref AS ref, s.workstation AS workstation,
                  r.revision AS revision, r.from_variant AS from_variant,
                  r.to_variant AS to_variant
           FROM replate_stations AS s
           JOIN replates_current AS r
             ON r.ref = s.replate_ref AND r.revision = s.replate_revision
           WHERE r.campaign=? AND r.withdrawn=0
             AND s.moved=1 AND s.workstation=?
           ORDER BY r.ref DESC LIMIT 1""",
        (campaign_key, workstation),
    ).fetchone()
    return dict(row) if row else None


# ---------------------------------------------------------------------------
# 签单解析与派生
# ---------------------------------------------------------------------------

def _parse_stations(body):
    raw = body.get("stations")
    if not isinstance(raw, list) or not raw:
        raise BusinessError(
            "stations expects a non-empty list of station records",
            400, code="invalid_field",
        )
    if len(raw) > MAX_STATIONS:
        raise BusinessError(
            f"stations accepts at most {MAX_STATIONS} entries",
            400, code="invalid_field",
        )
    seen = set()
    rows = []
    for position, item in enumerate(raw):
        if not isinstance(item, dict):
            raise BusinessError(
                "each station must be an object",
                400, code="invalid_field",
            )
        workstation = require_text(item, "workstation", limit=400)
        packed = require_bool(item, "packed")
        school = require_text(item, "school", limit=200)
        if workstation in seen:
            raise BusinessError(
                f"duplicate station {workstation}", 400, code="invalid_field",
            )
        seen.add(workstation)
        rows.append({
            "workstation": workstation,
            "position": position,
            "packed": packed,
            "school": school,
        })
    return rows


def _parse_move(body, rows):
    raw = body.get("move")
    if not isinstance(raw, list) or not raw:
        raise BusinessError(
            "move expects a non-empty list of workstations",
            400, code="invalid_field",
        )
    on_sheet = {row["workstation"] for row in rows}
    moved = []
    for item in raw:
        workstation = require_text({"workstation": item}, "workstation", limit=400)
        if workstation not in on_sheet:
            raise BusinessError(
                f"Station {workstation} is not on the sign-off sheet",
                409, code="replate_station_unknown",
            )
        if workstation in moved:
            raise BusinessError(
                f"duplicate moved station {workstation}",
                400, code="invalid_field",
            )
        moved.append(workstation)
    return moved


def derive(rows, moved):
    """Attach per-station outcomes and count the unpack trips."""
    moved_set = set(moved)
    for row in rows:
        row["moved"] = row["workstation"] in moved_set
        row["requires_unpack"] = int(row["moved"] and row["packed"])
    schools = {row["school"] for row in rows if row["requires_unpack"]}
    return {
        "station_count": len(rows),
        "packed_count": sum(row["packed"] for row in rows),
        "moved_count": len(moved),
        "unpack_trips": len(schools),
    }


def sign_digest(rows):
    payload = [
        {
            "workstation": row["workstation"],
            "packed": row["packed"],
            "school": row["school"],
            "moved": row["moved"],
            "requires_unpack": row["requires_unpack"],
        }
        for row in rows
    ]
    text = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return sha256(text.encode("utf-8")).hexdigest()


def _ledger_stations(conn, campaign_key, variant_ref, workstations):
    """Verify every signed station actually took the source variant."""
    rows = conn.execute(
        """SELECT DISTINCT reader_key FROM proof_assignments
           WHERE campaign=? AND variant=? AND reader_key IS NOT NULL""",
        (campaign_key, variant_ref),
    ).fetchall()
    issued = {row["reader_key"] for row in rows}
    missing = sorted(ws for ws in workstations if ws not in issued)
    return issued, missing


# ---------------------------------------------------------------------------
# 调版登记
# ---------------------------------------------------------------------------

def save(conn, reference, revision, withdrawn, source, prior, record):
    conn.execute(
        """INSERT INTO replates_revisions (
               ref, revision, withdrawn, source, prior, campaign,
               from_variant, to_variant, reason, day, lane,
               station_count, packed_count, moved_count, unpack_trips,
               sign_digest, rank, score)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (reference, revision, withdrawn, source, prior, *(
            record[key] for key in (
                "campaign", "from_variant", "to_variant", "reason", "day", "lane",
                "station_count", "packed_count", "moved_count", "unpack_trips",
                "sign_digest", "rank", "score",
            ))),
    )


def _save_stations(conn, reference, revision, rows):
    for row in rows:
        conn.execute(
            """INSERT INTO replate_stations (
                   replate_ref, replate_revision, workstation, position,
                   packed, moved, school, requires_unpack)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
            (reference, revision, row["workstation"], row["position"],
             row["packed"], int(row["moved"]), row["school"],
             row["requires_unpack"]),
        )


def _view(conn, row):
    stations = station_rows(conn, row["ref"], row["revision"])
    return {**dict(row), "stations": stations}


def apply(conn, body, role):
    reference = require_text(body, "ref", limit=80)
    expect_present = "expected_revision" in body and body["expected_revision"] is not None
    expect = require_int(body, "expected_revision", 0, 1_000_000_000, default=0)
    source = require_text(body, "source", limit=80, default=role)
    campaign_key = require_text(body, "campaign", limit=80)
    from_variant = require_text(body, "from_variant", limit=80)
    to_variant = require_text(body, "to_variant", limit=80)
    reason = require_text(
        body, "reason", limit=400,
        default="换版交接：凭调版单把指定工位从甲款改领乙款",
    )
    day = require_text(body, "day", limit=10, default="", allow_empty=True)
    lane = require_text(body, "lane", limit=80, default="", allow_empty=True)

    if from_variant == to_variant:
        raise BusinessError(
            "A replate needs two different variants",
            400, code="domain_rejection",
        )
    campaign = campaigns_module.read_live(conn, campaign_key)
    if campaign is None:
        raise BusinessError("Campaign does not exist or is withdrawn", 404, code="not_found")
    source_variant = variants_module.read_live(conn, from_variant)
    if source_variant is None or source_variant["campaigns_ref"] != campaign_key:
        raise BusinessError("Source variant does not belong to the campaign", 404, code="not_found")
    target_variant = variants_module.read_live(conn, to_variant)
    if target_variant is None or target_variant["campaigns_ref"] != campaign_key:
        raise BusinessError("Target variant does not belong to the campaign", 404, code="not_found")

    rows = _parse_stations(body)
    moved = _parse_move(body, rows)
    outcome = derive(rows, moved)
    digest = sign_digest(rows)

    old = current(conn, reference)
    observed = old["revision"] if old else 0
    if expect_present:
        if old is None and expect != 0:
            raise BusinessError("Revision changed since last inspection", code="stale_revision")
        if old is not None and expect != observed:
            raise BusinessError("Revision changed since last inspection", code="stale_revision")
    if old is not None:
        if old["withdrawn"]:
            raise BusinessError("Withdrawn replate references are closed", code="withdrawn")
        if (old["sign_digest"] != digest or old["campaign"] != campaign_key
                or old["from_variant"] != from_variant
                or old["to_variant"] != to_variant):
            raise BusinessError(
                "Replate reference is already registered with a different sheet",
                409, code="replate_ref_mismatch",
            )
        # 同一张单重复登记：先回放，避免工位改款后发样簿核对误报。
        return {**_view(conn, old), "status": "current", "idempotent": True}

    # 首登必须逐个工位在发样簿里实际领过源款；重试走上面的幂等回放。
    issued, missing = _ledger_stations(
        conn, campaign_key, from_variant, [row["workstation"] for row in rows],
    )
    if missing:
        raise BusinessError(
            "Station has no recorded claim of the source variant: "
            + ", ".join(missing),
            409, code="replate_not_in_ledger",
        )

    record = {
        "campaign": campaign_key,
        "from_variant": from_variant,
        "to_variant": to_variant,
        "reason": reason,
        "day": day,
        "lane": lane,
        **outcome,
        "sign_digest": digest,
        "rank": 1,
        "score": max(0, 100 - 10 * outcome["moved_count"]),
    }

    save(conn, reference, observed + 1, 0, source, observed or None, record)
    _save_stations(conn, reference, observed + 1, rows)
    saved = current(conn, reference)
    return {**_view(conn, saved), "status": "current", "idempotent": False}


# ---------------------------------------------------------------------------
# 签单查询
# ---------------------------------------------------------------------------

def _status_payload(conn, row):
    stations = station_rows(conn, row["ref"], row["revision"])
    receipts = {
        item["workstation"]: dict(item)
        for item in conn.execute(
            "SELECT * FROM replate_receipts WHERE replate_ref=?",
            (row["ref"],),
        ).fetchall()
    }
    received, pending = [], []
    for station in stations:
        receipt = receipts.get(station["workstation"])
        if not station["moved"]:
            station["status"] = "unchanged"
            continue
        if receipt is not None:
            station["status"] = "received"
            station["received_variant"] = receipt["variant"]
            station["received_at"] = receipt["received_at"]
            received.append(station["workstation"])
        else:
            station["status"] = "pending"
            pending.append(station["workstation"])
    return {
        "stations": stations,
        "received": received,
        "pending": pending,
        "received_count": len(received),
        "pending_count": len(pending),
    }


def inspect(conn, body, role):
    reference = require_text(body, "ref", limit=80)
    row = current(conn, reference)
    if row is None:
        raise BusinessError("Reference does not exist", 404, code="not_found")
    live = read_live(conn, reference)
    if live is None and role == "viewer":
        return {"ref": reference, "revision": row["revision"], "status": "unavailable"}
    return {
        **dict(row),
        "status": "current" if live is not None else "unavailable",
        **_status_payload(conn, row),
    }


def history(conn, body, role):
    reference = require_text(body, "ref", limit=80)
    prior_to = require_int(body, "before_revision", 1, 1_000_000_001, default=1_000_000_001)
    maximum = require_int(body, "limit", 1, 100, default=25)
    rows = conn.execute(
        """SELECT * FROM replates_revisions
           WHERE ref=? AND revision<? ORDER BY revision DESC LIMIT ?""",
        (reference, prior_to, maximum),
    ).fetchall()
    if not rows and current(conn, reference) is None:
        raise BusinessError("Reference does not exist", 404, code="not_found")
    return {"ref": reference, "revisions": [dict(row) for row in rows]}


def withdraw(conn, body, role):
    reference = require_text(body, "ref", limit=80)
    expect = require_int(body, "expected_revision", 1, 1_000_000_000)
    reason = require_text(body, "reason", limit=400)
    old = current(conn, reference)
    if old is None:
        raise BusinessError("Reference does not exist", 404, code="not_found")
    if old["revision"] != expect:
        raise BusinessError("Revision changed since last inspection", code="stale_revision")
    if old["withdrawn"]:
        return {"ref": reference, "revision": expect, "status": "withdrawn"}
    record = {key: old[key] for key in (
        "campaign", "from_variant", "to_variant", "reason", "day", "lane",
        "station_count", "packed_count", "moved_count", "unpack_trips",
        "sign_digest", "rank", "score",
    )}
    save(conn, reference, expect + 1, 1, reason, expect, record)
    return {"ref": reference, "revision": expect + 1, "status": "withdrawn"}


def available(conn, body, role):
    cursor = require_text(body, "after", limit=80, default="", allow_empty=True)
    maximum = require_int(body, "limit", 1, 100, default=25)
    campaign_key = require_text(body, "campaign", limit=80, default="", allow_empty=True)
    sql = "SELECT ref FROM replates_current WHERE ref>? AND withdrawn=0"
    args = [cursor]
    if campaign_key:
        sql += " AND campaign=?"
        args.append(campaign_key)
    sql += " ORDER BY ref"
    entries = []
    for candidate in conn.execute(sql, args).fetchall():
        row = read_live(conn, candidate["ref"])
        if row is None:
            continue
        latest = current(conn, candidate["ref"])
        status = _status_payload(conn, latest)
        entries.append({
            **row,
            "received_count": status["received_count"],
            "pending_count": status["pending_count"],
        })
        if len(entries) >= maximum:
            break
    return {"entries": entries,
            "after": entries[-1]["ref"] if len(entries) == maximum else None}


# ---------------------------------------------------------------------------
# 签收
# ---------------------------------------------------------------------------

def _receipt_count(conn, reference):
    return conn.execute(
        "SELECT count(*) FROM replate_receipts WHERE replate_ref=?",
        (reference,),
    ).fetchone()[0]


def get_receipt(conn, reference, workstation):
    row = conn.execute(
        """SELECT * FROM replate_receipts
           WHERE replate_ref=? AND workstation=?""",
        (reference, workstation),
    ).fetchone()
    return dict(row) if row else None


def record_receipt(conn, body, role):
    reference = require_text(body, "replate", limit=80)
    workstation = require_text(body, "workstation", limit=400)
    order = current(conn, reference)
    if order is None:
        raise BusinessError("Reference does not exist", 404, code="not_found")
    if read_live(conn, reference) is None:
        raise BusinessError("Replate reference is not current", 409, code="unavailable")
    station = conn.execute(
        """SELECT * FROM replate_stations
           WHERE replate_ref=? AND replate_revision=? AND workstation=?""",
        (reference, order["revision"], workstation),
    ).fetchone()
    if station is None:
        raise BusinessError(
            "Station is not on this replate sheet", 404, code="not_found",
        )
    if not station["moved"]:
        raise BusinessError(
            "Station keeps its original variant and needs no receipt",
            409, code="replate_station_unchanged",
        )
    existing = get_receipt(conn, reference, workstation)
    if existing is not None:
        return {
            "status": "received",
            "replayed": True,
            "receipt": existing,
            "received_count": _receipt_count(conn, reference),
        }
    day = require_text(body, "day", limit=10,
                       default=order["day"] or "unspecified")
    lane = require_text(body, "lane", limit=80,
                        default=order["lane"] or "unspecified")
    conn.execute(
        """INSERT INTO replate_receipts
           (replate_ref, replate_revision, workstation, variant, day, lane)
           VALUES (?, ?, ?, ?, ?, ?)""",
        (reference, order["revision"], workstation, order["to_variant"], day, lane),
    )
    return {
        "status": "received",
        "replayed": False,
        "receipt": get_receipt(conn, reference, workstation),
        "received_count": _receipt_count(conn, reference),
    }


def inspect_receipt(conn, body, role):
    reference = require_text(body, "replate", limit=80)
    workstation = require_text(body, "workstation", limit=400)
    receipt = get_receipt(conn, reference, workstation)
    if receipt is None:
        raise BusinessError("Receipt does not exist", 404, code="not_found")
    return receipt


def list_receipts(conn, body, role):
    reference = require_text(body, "replate", limit=80)
    after = require_text(body, "after", limit=400, default="", allow_empty=True)
    maximum = require_int(body, "limit", 1, 500, default=200)
    rows = conn.execute(
        """SELECT * FROM replate_receipts
           WHERE replate_ref=? AND workstation>?
           ORDER BY workstation LIMIT ?""",
        (reference, after, maximum + 1),
    ).fetchall()
    entries = [dict(row) for row in rows[:maximum]]
    return {
        "replate": reference,
        "entries": entries,
        "returned": len(entries),
        "after": entries[-1]["workstation"] if len(rows) > maximum else None,
    }
