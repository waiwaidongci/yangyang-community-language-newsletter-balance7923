# 社区多语公告的分语种可读稿的操作演示

在工程根目录对新库运行 `python3 -m service --db state/demo.sqlite3 demo`。输出逐步列出结构化响应。使用 `python3 -m service actions` 获取其余操作，`balance-newsletter-editions` 是一个可单独调用的业务入口。按下表准备前置状态后，再执行该动作。

| 步骤 | 动作 | 核对字段或状态 |
| --- | --- | --- |
| 1 | `stage-community-news` | `accepted` |
| 2 | `publish-newsletter-input` | `version` |
| 3 | `record-translation-clearance` | `event` |
| 4 | `balance-newsletter-editions` | `status`、`version` |
| 5 | `open-newsletter-layout` | `state`、`sequence` |
| 6 | `record-translation-clearance` | `event` |
| 7 | `recheck-proposal` | `validity` |
| 8 | `review-newsletter-layout` | HTTP 409 |
| 9 | `balance-newsletter-editions` | `status` |
| 10 | `record-translation-clearance` | `event` |
| 11 | `balance-newsletter-editions` | `status` |
| 12 | `open-newsletter-layout` | `state` |
| 13 | `review-newsletter-layout` | `state`、`sequence` |
| 14 | `review-newsletter-layout` | `state`、`sequence` |
