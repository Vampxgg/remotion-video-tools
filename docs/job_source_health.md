# 岗位采集能力接口

## 读取快照

主服务透传 BOSS 单进程服务的 `GET /api/jobs/sources/boss_zhipin/health`。每次采样在池锁中生成 `snapshot_id`、`observed_at`（Unix 秒）、`service` 和节点状态。容量由该次采样计算，包含 total、dispatchable、busy、unavailable。服务维护和来源冷却期间可接单数为零。上游必须使用 `dispatchable_workers` 和 `can_accept`。旧字段 `available_workers` 包含可能忙碌的候选节点，仅供兼容。

## 验证节点

同路径 POST 支持 `{"manual":true,"worker_id":"boss-a"}`。省略 worker_id 表示批量。逐节点查看 `verification_operations` 的 accepted、started、operation_id、reason。重复操作复用编号，验证结束后从 GET 的 `workers[id].verification` 读取结果。验证通过只表示 candidate，真实业务成功后记录 healthy。维护状态可能直接返回 HTTP 503。智联返回 supported=false，表示暂无独立探针。

## 采集异常

[区域岗位查询](job_search_api.md)在 `source_status` 中返回 `error_code` 和 `failure_layer`。

| 错误码 | 处理方式 |
|---|---|
| `boss_workers_busy`、`boss_workers_unverified`、`boss_workers_recovering`、`boss_workers_paused`、`boss_workers_proxy_unavailable`、`boss_workers_maintenance`、`boss_workers_cooldown`、`boss_workers_unavailable` | 暂无可接单节点，等待新的健康快照。单节点故障不触发来源熔断。 |
| `boss_workers_login_required`、`boss_workers_account_restricted` | 节点池需要人工处理。检查各节点的登录和账号状态。 |
| `boss_service_auth`、`boss_service_unavailable`、`boss_service_timeout`、`boss_service_bad_response` | 检查 BOSS 内部服务的鉴权、连通性及响应。执行超时时需等待在途任务收尾。 |
| `boss_cooling_down`、`boss_access_limited`、`boss_timeout` | 遵守来源级保护期限。 |

## 部署与恢复

部署时先等待正在运行的采集与验证结束。BOSS 服务保持单进程，保留运行时健康文件、维护状态和暂停列表。重启后需重新验证节点。上游 `data_server` 管理接口的前缀为 `/api/control/job-dispatch/sources/{source}`，分别通过 `/health` 刷新、`/verify` 验证和 `/resume` 申请业务试运行。节点验证成功不能解除上游人工阻塞。
