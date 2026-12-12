# 点样 · 盲文印厂打样界面实验

盲文打样确认流程曝光 → 按合同互斥且故障降级的打样界面决定

## 工作台命令

| 操作 | HTTP / CLI 命令 | 主输入 | 结果字段 |
|---|---|---|---|
| 打样活动 | `campaign` | client, quota | rank, score |
| 界面方案 | `variant` | campaign_key, label, active | rank, score |
| 分流桶 | `allocation` | variant_key, percent, exclusive | rank, score |
| 曝光回执 | `exposure` | allocation_key, actor, converted | rank, score |
| 质量熔断 | `fuse` | exposure_key, failures, threshold | rank, score |
| 调版单 | `replate` | campaign, from_variant, to_variant, stations, move | station_count, moved_count, unpack_trips |
| 签收 | `replate-receipt` | replate, workstation, day, lane | status, replayed |

首次启动需要 Python 3.11.2，无需安装依赖。数据库默认写到 `data/service.sqlite3`。

```sh
python3 -m app seed
python3 -m app demo
python3 -m app scenario
python3 -m app commands --role operator
python3 -m app call inspect-fuse --body '{"ref": "fuse-1"}' 
python3 -m unittest
pytest -q
docker compose up -d --build --wait
```

HTTP 的 `POST /session` 接收 `role` 与 `password`，业务指令由 `POST /commands/<命令>` 执行。观测、操作、管理角色的本地开发密码依次为 `viewer-demo`、`operator-demo`、`admin-demo`。

每个业务命令都有 `inspect-`、`history-`、`withdraw-` 和 `list-` 对应入口。首次登记使用 0 版；更新携带 `expected_revision`。查询会逐层核对发布或撤回记录。只有管理角色可撤回记录，历史读取限于操作和管理角色。

运行说明见 [HTTP 命令](docs/http.md)、[持久化](docs/persistence.md)、[业务操作](docs/workflow.md)、[换版交接](docs/replate.md)。采用 MIT 许可证。


## 在线接口

稳定哈希映射读者，投放登记表按生产线、生产日和读者固定互斥范围。撤销同意或日限额先于投放，最不利的当前有效故障报告达到阈值时直接转基线。

分流桶把同款拆成多笔时只改分单份额，路由按款汇总，拆单前后每站照领原款。换版交接只凭调版单：单上逐站写明是否已装箱、送哪所学校；已装箱又要改版的工位先拆箱，同一学校的装箱工位一趟教完。单上定下的工位再领时改拿目标款，其余工位照旧；签收按 (单号, 工位) 唯一，重试不重复记领。

```sh
python3 -m app call select-proof-interface --body '{"campaign": "braille-1", "reader": "reader-7", "lane": "west-press", "day": "2026-12-09", "allow_trial": true}'
```

确认数据的在线传播时，查询 `inspect-fuse` 可读取持久化回执。
