"""Choose a proof interface without double exposure within a production lane.

分流桶把同款拆成多笔只改“分单份额”，不改款式。路由先按款汇总份额、再决定
款式：拆单前后同款总额相同，32 个工位照领原款，不会因为多了一条桶记录
而在边界上漂移（见 :func:`routed_variant`）。

换版交接只凭调版单生效：单上定下的工位再领时改拿目标款，其余工位照旧
（见 :func:`domain.replates.active_for_station`）。
"""
from datetime import date
from hashlib import sha256

from domain import allocations, campaigns, exposures, fuses, replates, variants
from domain.contract import require_bool, require_text

# 先按款汇总分单份额再排序；同款拆成多笔不会改变任何工位的款式。
# 只统计逐环核对仍有效的桶：桶与款都未撤回，且桶挂在款的当前修订上。
SQL_ELIGIBLE = """
    SELECT a.variants_ref AS variant_ref,
           MAX(a.exclusive) AS exclusive,
           SUM(a.percent) AS percent,
           MAX(a.revision) AS allocation_revision
    FROM allocations_current AS a
    JOIN variants_current AS v
      ON v.ref = a.variants_ref AND v.revision = a.variants_revision
    WHERE v.campaigns_ref = ? AND v.active = 1
      AND v.withdrawn = 0 AND a.withdrawn = 0
    GROUP BY a.variants_ref
    ORDER BY exclusive DESC, percent DESC, variant_ref
"""


def stable_bucket(campaign, consent):
    digest = sha256(f'{campaign}\0{consent}'.encode()).digest()
    return int.from_bytes(digest[:8], 'big') % 100


def failure_report(conn, campaign):
    candidates = conn.execute(
        '''SELECT f.ref FROM fuses_current AS f
        JOIN exposures_current AS e ON e.ref=f.exposures_ref
        JOIN allocations_current AS a ON a.ref=e.allocations_ref
        JOIN variants_current AS v ON v.ref=a.variants_ref
        WHERE v.campaigns_ref=? ORDER BY f.ref''', (campaign,),
    )
    report = []
    for row in candidates:
        sample = fuses.read_live(conn, row['ref'])
        if sample is None:
            continue
        report.append((sample['failures'], sample['threshold'], sample['revision']))
    return max(report, key=lambda item: (item[0] / item[1], item[2]), default=(0, 1, 0))


def routed_variant(conn, campaign_key, bucket):
    """Variant whose aggregated share covers ``bucket``, plus its split metadata."""
    upper = 0
    for row in conn.execute(SQL_ELIGIBLE, (campaign_key,)):
        upper += row["percent"]
        if bucket < upper:
            return dict(row)
    return None


def assign(conn, body, role):
    campaign_key = require_text(body, 'campaign', limit=80)
    reader = require_text(body, 'reader', limit=80)
    lane = require_text(body, 'lane', limit=80)
    window = require_text(body, 'day', limit=10)
    consent = require_bool(body, 'allow_trial')
    try:
        day = date.fromisoformat(window).isoformat()
    except ValueError:
        return {'status': 'baseline', 'reason': 'invalid_production_day'}
    campaign = campaigns.read_live(conn, campaign_key)
    if campaign is None or not consent:
        return {'status': 'baseline', 'reason': 'inactive_campaign' if campaign is None else 'no_consent'}
    failures, threshold, revision = failure_report(conn, campaign_key)
    if failures >= threshold:
        return {'status': 'baseline', 'reason': 'quality_fuse', 'fuse_revision': revision}
    identity = sha256(reader.encode()).hexdigest()
    prior = conn.execute('SELECT campaign, variant FROM proof_assignments WHERE day=? AND lane=? AND reader=?',
                         (day, lane, identity)).fetchone()
    if prior and prior['campaign'] != campaign_key:
        return {'status': 'baseline', 'reason': 'mutual_exclusion'}
    if conn.execute('SELECT count(*) FROM proof_assignments WHERE campaign=? AND day=?', (campaign_key, day)).fetchone()[0] >= campaign['quota'] and not prior:
        return {'status': 'baseline', 'reason': 'daily_quota'}
    bucket = stable_bucket(campaign_key, reader)
    routed = routed_variant(conn, campaign_key, bucket)
    if routed is None:
        return {'status': 'baseline', 'reason': 'holdout', 'bucket': bucket}
    variant_ref = routed['variant_ref']
    # 调版单优先：单上定下的工位再领时改拿目标款，其余工位照旧。
    move = replates.active_for_station(conn, campaign_key, reader)
    moved_from = None
    if move is not None and move['from_variant'] == variant_ref:
        variant_ref = move['to_variant']
        moved_from = move['from_variant']
    variant = variants.read_live(conn, variant_ref)
    if variant is None:
        return {'status': 'baseline', 'reason': 'holdout', 'bucket': bucket}
    if prior and prior['variant'] != variant_ref and moved_from is None:
        return {'status': 'baseline', 'reason': 'previous_assignment_disabled'}
    if prior and moved_from is not None and prior['variant'] != variant_ref:
        # 同一天改版：台账跟到新款式，后续重试仍按乙款回放。
        conn.execute('UPDATE proof_assignments SET variant=? WHERE day=? AND lane=? AND reader=?',
                     (variant_ref, day, lane, identity))
    else:
        conn.execute('INSERT OR IGNORE INTO proof_assignments(day,lane,reader,campaign,variant,reader_key) VALUES(?,?,?,?,?,?)',
                     (day, lane, identity, campaign_key, variant_ref, reader))
    result = {'status': 'assigned', 'variant': variant_ref, 'label': variant['label'],
              'allocation_revision': routed['allocation_revision'],
              'campaign_revision': campaign['revision'], 'bucket': bucket}
    if moved_from is not None:
        result['replate_ref'] = move['ref']
        result['moved_from'] = moved_from
    return result
