# 租住调解会的语言协助确认邀请的操作演示

在工程根目录对新库运行 `python3 -m service --db state/demo.sqlite3 demo`。输出逐步列出结构化响应。使用 `python3 -m service actions` 获取其余操作，`rank-language-support` 是一个可单独调用的业务入口。按下表准备前置状态后，再执行该动作。

| 步骤 | 动作 | 核对字段或状态 |
| --- | --- | --- |
| 1 | `stage-mediation-language-offers` | `edition`、`accepted` |
| 2 | `publish-mediation-language-offers` | `edition`、`epoch` |
| 3 | `bind-support-provider` | `generation` |
| 4 | `ingest-provider-roster` | `recorded` |
| 5 | `bind-support-provider` | `generation` |
| 6 | `ingest-provider-roster` | `recorded` |
| 7 | `rank-language-support` | `selected`、`epoch` |
| 8 | `record-attendance-confirmation` | `recorded`、`item` |
| 9 | `read-feedback-summary` | 业务成功 |
| 10 | `ingest-provider-roster` | `recorded` |
| 11 | `rank-language-support` | `selected` |
| 12 | `bind-support-provider` | HTTP 409 |
| 13 | `read-decision-receipt` | 业务成功 |
| 14 | `sample-outcomes` | 业务成功 |
| 15 | `settle-overdue-attendance` | `inserted`、`states` |
| 16 | `read-settlement-batch` | `current`、`late_confirmations` |
