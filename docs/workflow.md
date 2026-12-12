# 业务操作路径

盲文打样确认流程曝光 → 按合同互斥且故障降级的打样界面决定

| 接续来源 | 操作 | 可核验结果 |
|---|---|---|
| 上游登记 | `campaign` | `{"rank": 1, "score": 78}` |
| campaigns | `variant` | `{"rank": 1, "score": 96}` |
| variants | `allocation` | `{"rank": 1, "score": 90}` |
| allocations | `exposure` | `{"rank": 1, "score": 100}` |
| exposures | `fuse` | `{"rank": 1, "score": 90}` |
| 领样台账 | `replate` | `{"station_count": 14, "moved_count": 2, "unpack_trips": 1}` |
| replates | `replate-receipt` | `{"status": "received", "replayed": false}` |

先执行 `python3 -m app demo`。示例会在临时数据库内重放当前结果、传入脏输入、撤回源记录、重新读取下游结果。`fixtures/desk.json` 可作为真实输入格式示例。

换版交接另有一键重放：`python3 -m app scenario` 在临时库中走完六次交班与一张调版单，并输出逐项核验报告，详见 [换版交接](replate.md)。
