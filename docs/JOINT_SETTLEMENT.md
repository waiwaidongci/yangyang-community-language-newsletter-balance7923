# 联刊结算（Joint Newsletter Settlement）

三栏各登一稿，甲、乙、丙三社各供两栏，稿位构成覆盖环：任一社对都能独立出齐三栏。
本模块在既有简报服务上增加联刊的署名核验、分成签付、两笔优化数、财务查付与下期预算扣减，
并保证十六路并发重试只拨款一次。

## 业务规则

- **版幅与必登栏每期可变**：`columns` 给出栏位顺序，`required_columns`（必登栏）是其中必须
  各登一稿的子集；`drafts` 是本期核验稿，每条含 `id`（稿号）、`society`（供稿社）、
  `column`（供栏）、`role`（`primary` 主供 / `substitute` 替补）与 `verified`。
- **署名只认稿号登记**：上版稿选定后，联刊署名、替补标记和付款社全部由核验稿登记反查。
  只把某栏稿号从甲的主稿换成丙的替补稿，署名就变为丙；客户端自带的 `byline` 不参与计算。
  `byline` 按栏序去重列出实际见报的社，`substitute_societies` 列出以替补稿上版的社，
  `all_round_substitutes` 列出供稿覆盖至少两栏的全能替补社。
- **同等贡献同酬**：每期稿酬固定 90 元；每个上版稿分得相等整数份，除不尽时按栏序用最大余数
  法补足，分配合计恰为 90。`contract.id = equal_contribution` 是服务选定的唯一分成签付。
- **另刊**：任何能只用某社子集的核验稿出齐必登栏的版面都是一份另刊，每份另刊同样有 90 元
  池。规范三社环中三对社各有两种排法（60/30 或 30/60），三元环约束使跨期最大价差最小只能压到
  **30 元**（`max_price_gap`），搜索对每组另刊选一份代表排法并以确定性次序破平。
- **留存借款**：签付后每社按留存底线（默认 `fee // 社团数`，规范场景为 30）兜底；不足部分之和
  即留住各社最少要向下期借的钱（`minimum_borrow`）。传入 `next_issue` 时，该补足额自动写成
  一条 `charge_issue=next_issue` 的实际预支；下期可签金额 = 下期预算 − 计入该期的实际预支。

规范换稿场景（`c1` 用丙的替补 `C1`、`c2` 乙主稿 `B2`、`c3` 丙主稿 `C3`）的结果：

| 量 | 值 |
| --- | --- |
| 联刊署名 `byline` | `["丙","乙"]`（丙为替补上版） |
| 稿酬分成 | 丙 60（两稿）、乙 30（一稿）、甲 0 |
| 留存补足（向下期借） | 甲 30 → `minimum_borrow=30` |
| 本期各社实付 | 甲 30、乙 30、丙 60，合计 120（含 30 预支） |
| 另刊最大价差 `max_price_gap` | 30 |
| 下期（预算 90）可签 | `90 − 30 = 60` |

主稿排法 `{c1:A1(甲), c2:B2(乙), c3:C3(丙)}` 下三社各一稿，实付各 30、`minimum_borrow=0`。

## 动作

所有动作与既有动作一样走 `POST /v1/actions/{name}` 或 `python3 -m service <name> --json ...`，
响应外层为 `{"result": ..., "replayed": ...}`。下列每个主名均有若干同义别名（如
`settle-joint-newsletter`、`issue-payments`、`next-issue-signable`、`record-advance`）。

| 动作 | 作用 | 持久化 |
| --- | --- | --- |
| `preview-joint-settlement`（及 `calculate-`/`simulate-`/`evaluate-` 别名） | 只计算署名、分成与两笔数，不落账 | 否 |
| `settle-joint-issue`（及 `settle-joint-newsletter` 等别名） | 校验并选定分成签付，写入期号结算、各社付款与预支 | 是，按期号幂等 |
| `inspect-joint-settlement` | 回看某期完整结算结果 | 读 |
| `list-joint-settlements` | 最近结算期摘要 | 读 |
| `joint-issue-payments`（`issue-payments` 等） | 财务按期号查各社实付、合计与该期预支；`paid` 为含留存补足的实际到账，`contract_paid_by_society` 为 90 元分成签付的合同分账 | 读 |
| `joint-signable-budget`（`next-issue-signable` 等） | 给定下期期号与预算，扣除实际预支得可签金额 | 读 |
| `record-joint-advance`（`record-advance` 等） | 财务登记一笔实际预支，`advance_id` 缺省按内容确定性生成 | 是，按 `advance_id` 幂等 |
| `list-joint-advances` | 按来源期/扣减期查预支台账 | 读 |
| `inspect-joint-coverage` | 只算社对出齐覆盖与另刊价差 | 读 |

`settle-joint-issue` 与 `record-joint-advance` 已加入 `workflow.REPLAY_ACTIONS`：带相同
`Idempotency-Key`（CLI 为 `--request-id`）的重试直接回执重放；即使不带键，同一期号的并发结算
也会在 `BEGIN IMMEDIATE` 串行化后命中已提交结算，付款台账只写一次。

## 演示

```sh
python3 -m service --db state/joint-demo.sqlite3 demo --scenario fixtures/joint-settlement-demo.json
```

场景逐步核对预览两笔数、主稿/换稿两期结算、财务各社实付、预支登记与重试、下期可签 60→50、
覆盖分析以及同期异参的 409 冲突。

## 并发与性能

`tests/test_joint_settlement_contract.py` 以 16 路线程对同一期号、同一幂等键并发结算，断言
恰好一路非重放、响应完全一致、`joint_issues` 仅一行、稿酬合计 90、留存/预支合计 30，
P95 ≤ 1 秒；另含不同键与无键的十六路去重和 HTTP 端到端爆发（本机实测 P95 约 22 ms）。
