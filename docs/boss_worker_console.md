# BOSS 本机 Worker 控制台

运行 `scripts/start_boss_control.ps1` 打开 2927，通过左侧的「Worker 管理」查看本机容量。控制台仅依赖本机 PostgreSQL、2926 和托管代理。浏览器会话有效期为 12 小时，重启 2927 后需重新运行入口脚本。不要分享带一次性令牌的地址。

## 如何判断能否接单

- 可接单数取自采集池的 `capacity.dispatchable`，与领取任务共用准入判断。未连接或无法确认时显示未知。外部派单、队列和业务额度由调用方自行管理。
- 账号验证通过后成为候选节点，真实采集成功才标为业务已确认。重建池后旧验证记录仅供参考。启动后的首次验证由操作员或现有来源验证客户端发起。
- 暂停会拒绝新任务，在途任务继续执行。解除暂停只改变手动暂停标志。明确指定单个节点的人工验证允许在暂停时运行，保留暂停，批量或自动验证跳过暂停节点。
- 节点检测使用独立代理监听端口。浏览器出口来自当前 Chrome 单独的网络探测。出口检查不验证登录。浏览器观测每 10 秒刷新，超过 30 秒未确认会停止接单。

## 更换代理及恢复

1. 在目标卡片选择「切换代理」。如没有目标，先在代理池检查网络状态。查看目标是否被占用、预留或冷却。
2. 确认后只等待目标节点排空。超过 300 秒可继续或取消。开始变更后由采集服务完成提交或回滚。成功后普通节点自动验证，登录失效、受限、冷却和暂停节点保留限制。
3. 租约随相同配置版本恢复。需要永久调整时点「保存当前绑定」。如关联其他节点，确认预览中的全部变化。保存只更新版本及期望关系，不重载转发和 Chrome。
4. 在「更多操作」中可以回到期望节点、检查浏览器出口或重启单个浏览器。全局导入应用和环境启停仍会进入全局维护。
5. 回滚失败会保留代理预留并隔离异常节点。核实 Chrome 的 PID、Profile、调试端口及代理归属后，等待工作排空，再重启 2926 进行租约恢复。重启会使全池需要重新验证。不要手动删除租约文件。绑定提交中断时恢复 2926 连接并在总览点「重试初始化 / 恢复」，以数据库活动版本为准。

## 本机接口

控制 API 使用 `/api/control/v1` 前缀。写入需要启动器建立的本机会话和 CSRF 头。接口仅接收节点标识，不接收任意代理 URL。

| 方法与路径 | 请求与回执 |
|---|---|
| GET /workers | expected、revision、runtime、capacity、active、error |
| GET /workers/{id} | Worker 快照、租约事件和最近控制操作 |
| POST /workers/{id}/actions | action 取 pause、resume、verify、restart、check_exit。旧 switch 走单节点事务 |
| POST /workers/{id}/switch/preview | proxy_id、expected_version，返回 changes、warning、preview_token |
| POST /workers/{id}/switch | 携带预览参数和 preview_token，支持 idempotency_key |
| POST /workers/bindings/preview | worker_id、expected_version，返回涉及的全部节点 |
| POST /workers/bindings/commit | 携带预览参数和 preview_token |
| GET /operations/{id} | 控制操作阶段、结果、验证编号和回滚提示 |
| GET /history | 支持 worker_id、action、status 查询参数 |

202 表示后台操作已创建。通过 operation_id 跟踪进度，验证结果通过 result.verification_id 关联。切换成功和账号验证结果分别核对。冲突或预览过期返回 409，需要重新预览。

沿用现有控制表的 JSONB 操作记录。控制服务初始化时建立按 Worker 和目标代理互斥的两个部分唯一索引。既有运行文件兼容读取。首次安装仍按现有流程运行数据库迁移。

## 回归检查

使用项目 Python 环境运行 `python -m pytest -q tests/test_boss_worker_console.py tests/test_boss_worker_health.py`。数据库集成测试使用 `BOSS_CONTROL_TEST_DATABASE_URL` 指向独立、名称以 `_test` 结尾的空 PostgreSQL 库。该套件会在测试库创建并清理控制表，严禁指向运行库。
