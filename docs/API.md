# HTTP 接口

| 方法 | 路径 | 响应 |
| --- | --- | --- |
| GET | /health | 数据库就绪状态与 WAL 模式 |
| GET | /v1/actions | 可执行的业务动作名 |
| POST | /v1/actions/{action} | 执行 JSON 对象并返回 result 及 replayed |
| GET | /v1/audit?limit=25 | 最近已提交动作，limit 可取 1–100 |

POST 请求使用 application/json 和固定 Content-Length，最多 256 KiB。错误返回
`{"error":{"code":"…","message":"…"}}`。400 表示请求格式错误，404 表示路由或动作
不存在，409 表示状态冲突，422 表示业务参数非法，503 表示暂时不可用。

只有明确声明可重放的动作才使用 Idempotency-Key。业务读取始终重新读取状态或权限。
审计接口只返回动作、时间和输入摘要。

## 联刊结算动作

联刊结算域 `service/domain/joint_settlement.py` 注册了以下主动作（每个主名另有同义别名，
完整列表以 `GET /v1/actions` 或 `python3 -m service actions` 为准）：

| 动作 | 用途 |
| --- | --- |
| `preview-joint-settlement` | 计算署名、按稿分成与 `max_price_gap`、`minimum_borrow`，不落账 |
| `settle-joint-issue` | 按期号保存唯一结算并写入各社实付与留存预支；同期同参重试返回原结果 |
| `inspect-joint-settlement` / `list-joint-settlements` | 回看单期 / 列出结算期 |
| `joint-issue-payments` | 财务按期号查各社 `paid` 实付、合计与预支 |
| `joint-signable-budget` | 输入下期 `issue` 与 `budget`，返回 `signable_amount = budget - 实际预支` |
| `record-joint-advance` / `list-joint-advances` | 登记 / 查询实际预支台账（按 `advance_id` 幂等） |
| `inspect-joint-coverage` | 社对出齐覆盖矩阵与另刊价差 |

`settle-joint-issue` 与 `record-joint-advance` 声明为可重放动作，支持
`Idempotency-Key`；领域层另以 `joint_issues` 期号主键和付款台账保证十六路并发重试
不重复拨款。业务规则与规范数值见 [联刊结算说明](JOINT_SETTLEMENT.md)，
端到端场景见 `fixtures/joint-settlement-demo.json`。
