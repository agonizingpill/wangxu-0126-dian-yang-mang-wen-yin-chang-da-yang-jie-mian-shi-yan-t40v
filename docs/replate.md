# 换版交接 · 调版单

本篇把题面里的印厂故事逐条对应到本服务的命令、表和不变量。一键重放与核验：

```sh
python3 -m app scenario            # 一次性临时库，stdout 输出 JSON 核验报告
python3 -m unittest tests.test_replates -v
```

把场景装进持久库后可用 CLI/HTTP 继续查询：

```sh
python3 -m app --database ./data/handover.sqlite3 scenario
python3 -m app --database ./data/handover.sqlite3 call inspect-replate \
  --role viewer --body '{"ref": "replate-jia-20261209"}'
python3 -m app --database ./data/handover.sqlite3 call list-replate-receipts \
  --role viewer --body '{"replate": "replate-jia-20261209"}'
```

## 故事与机制对照

| 题面事实 | 系统落点 | 报告中的核验 |
|---|---|---|
| 32 个工位领过打样提示，14 站用甲、18 站用乙 | 活动 `braille-3` 下 `v-jia`/`v-yi` 两个 active 款，各挂一个互斥分流桶（60/40）；工位 `station-01..32` 按稳定哈希落桶 | `initial_distribution_14_jia_18_yi`、`jia_station_numbers` |
| 排印员把甲的六成拆成两笔三成，乙仍占四成 | `allocation` 撤回旧桶、登记 `bucket-jia-N-1`/`-2` 两笔 30，合计仍 60 | `split_parts_sum_to_source_share` |
| 版没换，交班后却有 29 站再领时只拿到常规提示 | 旧路由按“桶记录”逐行累加份额，拆单后 60% 的边界被重排；已领过原款的工位撞上 `previous_assignment_disabled` 转基线 | `legacy_row_order_would_displace_29_stations`、`legacy_displaced_fall_to_regular_prompt` |
| 跟发样簿对账，同款拆单后每站照领原款 | `proof_traffic` 先按款汇总份额（`GROUP BY variants_ref`）再排序；同款多笔只加总份额，不改变任何工位的款式 | `split_keeps_every_station_on_its_variant`、`split_distribution_unchanged` |
| 六次交班只改甲的分单份额，两笔加起来都是六成 | `HANDOVERS` 六组 `(30,30) (25,35) (35,25) (20,40) (40,20) (15,45)`，每次撤回上一组、登记新两笔 | `handover_N_split_sums_to_60` |
| 每次 32 站各领一次，192 次领样里至少 183 次不超过 6 毫秒 | 每轮顺序调用 `select-proof-interface`，`perf_counter` 计时 | `six_handovers_claim_192_samples`、`at_least_183_claims_within_6ms`（实测 192/192，最大约 0.2ms） |
| 有调版单才调，今天这张要从甲调两站给乙 | `replate` 必须带 `from_variant`/`to_variant`/`stations`/`move`；没有单就不改任何工位 | `moved_station_gets_target_with_replate_ref`、`other_jia_stations_keep_their_variant` |
| 排印员在单上登记哪些站已装箱、各送哪所学校 | `stations` 逐站写 `workstation`/`packed`/`school`，落 `replate_stations` | `sheet_lists_every_jia_station`、`unpacked_jia_stations_each_go_to_their_own_school` |
| 签单结果要写具体站号 | `apply` 返回逐站明细；`inspect-replate` 的 `stations` 每行都有站号与状态 | `sign_result_names_each_station`、`sign_result_marks_two_moved_stations` |
| 甲有两站已经装箱，同送一所学校，改这两站得拆箱，师傅去一趟就能教完 | `requires_unpack = moved ∧ packed`；`unpack_trips` 按需拆箱工位的学校去重计数 | `packed_moved_stations_need_unpacking`、`one_unpack_trip_covers_both_packed_stations` |
| 其余甲站还没封箱，每站各送一校 | 未装箱站各自一所学校，不产生拆箱趟数 | `unpacked_jia_stations_are_not_moved` |
| 单上定下的两站再领时拿乙，其余工位照旧 | `assign` 命中 `replate_stations.moved=1` 时改拿 `to_variant`，响应带 `replate_ref` | `other_jia_stations_keep_their_variant`、`yi_stations_keep_their_variant` |
| 调版后，一站已签收乙，另一站还没领 | `replate-receipt` 按 (单号, 工位) 唯一登记签收；`inspect-replate` 分列 `received`/`pending` | `query_by_replate_ref_shows_received_station`、`query_by_replate_ref_shows_pending_station` |
| 交接中断再恢复，已签收的重试不重复记领 | `replate_receipts` 主键 `(replate_ref, workstation)`；重复签收只回放既有行，`received_count` 不变 | `retry_replays_receipt_without_double_counting`、`receipt_table_keeps_one_row_per_station` |
| 排印员凭调版单号还能查到哪站已收乙、哪站仍待领 | `inspect-replate` 返回 `received`/`pending` 站号列表；`list-replate-receipts` 分页列签收 | `all_dispatched_stations_eventually_received`、`receipt_list_uses_the_replate_number` |

## 命令与权限

| 命令 | 角色 | 作用 |
|---|---|---|
| `replate` / `issue-replate` | operator, admin | 登记调版单：逐站装箱/送校，从甲调指定站给乙；同号重跑走幂等回放 |
| `inspect-replate` | 全部 | 单头字段、逐站签单，以及 `received`/`pending` 站号 |
| `history-replate` | operator, admin | 单头修订链 |
| `withdraw-replate` | admin | 撤回调版登记（修订链留痕；已发生的签收作为事实保留，单上工位恢复原款分流） |
| `list-replate` | 全部 | 按 ref 游标或 `campaign` 列单，含收/待计数 |
| `replate-receipt` | operator, admin | 登记一站已签收目标款；重试只回放 |
| `inspect-replate-receipt` | 全部 | 按单号 + 工位查一条签收 |
| `list-replate-receipts` | 全部 | 按单号分页列签收 |

`replate` 请求字段：`ref`（单号）、`campaign`、`from_variant`、`to_variant`、
`stations`（每项 `workstation`、`packed`、`school`）、`move`（改版的工位列表）、
`reason`、`day`/`lane`（可选，签收默认沿用）、`expected_revision`（可选乐观锁；
省略时同 ref 重跑按幂等处理）、`source`。

业务前置条件：活动与甲乙两款必须当前有效；`stations` 里每个工位都必须在发样簿
`proof_assignments` 里实际领过甲款，否则 `replate_not_in_ledger`；`move` 里的工位
必须在同一张单上，否则 `replate_station_unknown`；单上出现重复工位按 400 拒绝。

## 失败与降级口径

* 同款拆单：路由按款汇总份额，`60 = 30 + 30` 与单笔 60 对每个工位给出同一款式，
  192 次领样零漂移。旧口径按桶记录累加，会把 29 站推到常规提示——报告里保留
  `legacy_outcomes` 作为事故现场的可核验证据。
* 调版只在 `move` 列出的工位上生效，且仅当该工位当日路由本来就落在 `from_variant`；
  已经改领乙款的工位重试时台账一并跟到乙款，不会翻回甲。
* 撤回调版单后 `read_live` 返回空，`assign` 不再套用该单，工位恢复原款分流；
  历史签收仍可按单号查询。

## 持久化与幂等

* 迁移 `060_replates.sql` 新建 `replates_revisions`（修订链 + `replates_current`
  视图）、`replate_stations`、`replate_receipts`，并给 `proof_assignments` 增加
  `reader_key` 保存原始工位号（`reader` 仍为 SHA-256 哈希，满足 64 字符约束）。
* 每个业务命令仍在同一事务内写 `service_events`；带 `Idempotency-Key` 的 `replate`
  走 `service_replies` 重放，同键不同体返回 409。
* 签收主键 `(replate_ref, workstation)` 是最后一道兜底：即使绕过命令层重复登记，
  数据库也只会保留一行，`received_count` 不会翻倍。

## 测试

```sh
python3 -m unittest tests.test_replates -v
python3 -m unittest            # 全量 65 个测试
pytest -q
```

`tests/test_replates.py` 覆盖：场景 52 项不变量、192 次 6ms SLA、六次交班只改
甲的分单份额、14 张逐站签单与两站改版、一趟拆箱、签收重试不重复记领、按单号查
收/待、同款拆单零漂移与同日调版台账跟款、前置条件拒绝（站不在单上、站未领过甲、
同款调版、重复站）、修订链与 admin 撤回、单号异单冲突、HTTP 幂等键/409/角色 403，
以及 `app scenario` CLI 输出可解析且 `ok=true`。
