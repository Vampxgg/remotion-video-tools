# BOSS OCR V2 运行与接口约定

## 服务边界

- `data_server` 的 [采集控制台](http://127.0.0.1:8000/control) 管理公共任务、来源预算、重试、入库和专业匹配。
- `script_tools` 的 2906 接收区域请求，按 `BOSS_SERVICE_URL` 转发。使用 OCR 时将该地址指向 `http://127.0.0.1:2936`。通过 2906 的 BOSS 健康接口核对实际节点 `boss-ocr-1`。
- 2936 串行访问已绑定的专属 Space，读取页面、核验候选和识别详情。单实例同时只执行一个任务。`/health` 中的 `ready` 表示能否接单，`drained` 表示在途工作是否排空。详情间隔由 `BOSS_OCR_DETAIL_INTERVAL_SECONDS` 配置，默认 25 秒，修改后重启并检查 `detail_interval_seconds`。
- [2937 本地管理台](http://127.0.0.1:2937/) 负责窗口绑定、登录核验和 OCR 运维。部署、停采与恢复按 [Windows 操作指南](boss_ocr_windows_guide.md) 执行。

普通绑定只用一个专属 ego 窗口，允许前台观看、切换到其他应用或最小化。保留命令与绑定文件中的 `minimized` 以兼容已有安装。独立桌面绑定仍需遵守桌面隔离检查。人工操作先接管，勿更换专属标签。

## 网关与后端

| 2936 路径 | 职责 |
|---|---|
| POST /api/jobs/region-search | 复用区域请求模型、城市与筛选映射、错误封装、来源状态及岗位转换，支持 summary 和 description |
| GET /api/jobs/sources/boss_zhipin/health | 读取本进程状态，不导航，返回与 V1 同格式的 v2 健康快照 |
| POST /api/jobs/sources/boss_zhipin/health | 受控发起验证并返回受理状态，保留 manual、worker_id 与 operation_id 语义 |
| POST /api/scrape/boss/search | 兼容单城市单关键词专用请求，返回旧版扁平 jobs、summary、warnings |
| POST /api/scrape/boss/batch-search | 兼容多城市多关键词预算、顺序、分配和限时 |
| GET /health | 标明服务、版本、工作槽和是否排空。存活不代表能采集 |

## 公共任务的动态分页

区域请求 `collection.boss_seen` 传本轮已处理的岗位 ID，首批显式传 `[]`。ID 区分大小写，字符集为 `[A-Za-z0-9_~-]`，单项最多 100 字符，最多传 48 项。省略或传 `null` 会走兼容分页。不要把旧页码当作已处理 ID，也不要对动态请求复用旧页缓存。

每次请求使用单城市、单关键词、单批筛选、`detail_level=description` 和 `max_pages_per_source=1`。`start_page` 是逻辑批次。每次从当前列表开头扫描，跳过已处理 ID，最多检查 48 个位置。同一次追加需核对先前列表顺序。短列表要看到明确的结束信号才可确认到尾。追加未确认且已有可靠候选时可保留部分结果并预留一个位置。

返回的 `source_status.boss_zhipin.boss_batch` 使用以下字段。调用端需同时读取来源状态和警告。

| 字段 | 解释 |
|---|---|
| `version`、`page` | 协议版本 1 和本次逻辑批次 |
| `slots`、`positions` | 候选 ID 与从 0 开始的位置。未确认的位置允许 ID 为 `null`。岗位详情以实际返回并通过核验的记录为准 |
| `scanned`、`bounded` | 本次扫描的位置数及是否因扫描上限无法判断后续 |
| `complete` | 本批是否可结算。为假时不能推进页码，可信结果仍可交上游保存 |

`has_more` 为真表示还有候选，为假表示已确认结束，为 `null` 表示尚不能确定。仅当批次完成时才可能返回 `next_page`。不要用岗位数量、短页或 HTTP 200 推断结束。业务进度与重试由上游持久化，OCR 不另建业务队列。发生登录失效、账号限制、绑定失效或主动停采时先检查节点状态，不重复发起采集。

安全验证返回 `boss_workers_security_verification`，节点原因是 `security_verification`。人工验证并交还原 Ego 会话后，2936 自动检查页面和窗口。成功后节点进入 `candidate`，上游保持人工阻塞，直到申请业务恢复。明确的账号限制仍返回 `boss_workers_account_restricted`，不会触发自动核验。

## 字段核验

| 可见字段或核验结果 | 旧客户端字段 | 约束 |
|---|---|---|
| 公开详情路径中的原始 ID | encrypt_job_id | 区分大小写，保留完整 ID，不能用标题或哈希替代 |
| 标题、企业、薪资 | job_name、company_name、salary | 月薪保留 K 文本，日薪不强行折算。清理特殊字形，核对小数和薪数 |
| 正文和章节 | job_description、responsibilities、requirements、description_status | 只有详情真实通过才为 success |
| 实际搜索词、城市、页码 | keyword、query_city_code、page | 实际搜索词写入 metadata.query_keyword，matched_keyword 继续沿用旧版匹配逻辑 |
| 行业、规模、标签 | company_industry、company_scale、skills、welfare | 未显示留空，不以查询条件伪造 |
| 旧接口原始平台字段 | raw、security_id、lid、gps 等 | 仅提供可验证字段。include_raw 表示可见原始字段，专用下游如依赖旧私有字段需先验证兼容 |

## 维护与回归

动态分页见 `services/boss_ocr/paging.py`，列表增长、结束信号和详情截图见 `services/boss_ocr/ego_capture.js`，区域契约见 `api/jobs_region.py`。改动后核对 `tests/test_boss_ocr_backend.py`、`tests/test_boss_ocr_capture.py` 和 `tests/test_boss_ocr_control.py`。浏览器夹具测试使用本地页面。真实采集需另外确认来源状态与授权范围。
