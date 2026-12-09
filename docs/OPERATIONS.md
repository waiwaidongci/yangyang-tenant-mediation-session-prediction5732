# 运维说明

CLI 及 HTTP 使用同一 SQLite 文件。SEARCH_DB 可配置路径，SEARCH_HOST
和 SEARCH_PORT 可配置 HTTP 监听。默认绑定 127.0.0.1:8080。服务面向可信操作人员，
对外部署时由调用方提供认证、网络访问控制和 TLS。

连接开启外键校验，WAL 允许读取已提交快照。动作、审计及可选回执在同一写事务内
提交。业务拒绝会完整回滚当前动作。只读审计可以和业务动作并行。

结算批次按 `batch` 写入 `settlement` 表，回执为唯一键。重跑同一批是幂等的
（`settled` 全部走 `reused`）；想重新计算某一批请换一个新 `batch` 名，并保留旧批
以便审计。迟到确认写入原 `outcome`，`read-settlement-batch` 的 `late_confirmations`
会显示它进入哪一批，因此不需要改动结算快照。

维护时用 SQLite 的备份接口创建一致备份。恢复前停止进程并确认目标路径；
重启后运行 `python3 -m service.probe` 检查状态。容器重建时保留 Compose 卷。
