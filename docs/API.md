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

## 逾期到场结算

`settle-overdue-attendance` 按 `batch` 归集一批已结束场次的曝光回执：

```json
{"batch": "french-sessions", "scope": "spring-appointments", "epoch": 1,
 "since": 0, "at": 4000}
```

- 无 `receipt` 时结算 `scope`、`epoch` 内 `since..at` 的全部已曝光场次；传 `receipt` 时只结算该场。
- 登记窗口（3600 秒）结束后仍未回传：记 `overdue`，进入到场率，同时保持可补录。
- 补录截止（2×3600 秒）后仍无回传：记 `closed_without_label`，仍算未到场。
- 窗口未结束：记 `pending`，不进入到场率，汇总中仍显示为待回传。
- 同一 `receipt` 重试不会重复计入；换批次会返回 409 `settlement_changed`。
- 可选 `next` 对象（同 `rank-language-support` 的上下文）返回 `next_selection`，即下一场首选。
- 已发邀请（`dispatch_receipt`）保持原样，结算只新增 `settlement` 行。

`read-settlement-batch` 按 `batch` 回读：`settled` 是结算时快照，`current` 按 `at` 重算，
`late_confirmations` 列出结算后补录的迟到确认及其所属批次，`next_selection` 同结算。
