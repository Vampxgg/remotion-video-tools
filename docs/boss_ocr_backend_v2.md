# BOSS 采集后端 V2 · 单地址切换设计

首版已实现，生产配置保持原值。下方先给出运行方法，后续章节保留迁移设计和验收边界。

## 0. 首次部署与验证

在 Windows 已登录的交互桌面中，从 script_tools 根目录执行。运行时需要 Windows ego-lite 和 Python 3.12。若 SDK 未在标准位置，可设置 BOSS_OCR_EGO_SDK 指向本机 ego-browser.exe。以下安装命令只在首次部署时使用。

~~~powershell
uv venv --python 3.12 .venv-ocr
uv pip install --python .venv-ocr\Scripts\python.exe -r requirements-boss-ocr.txt
~~~

**首次绑定需要本人确认窗口及登录。** 此步骤在 2936 停止时操作。请勿选择对照实验或日常使用的窗口，也不要复制独立项目里的绑定文件。

~~~powershell
$python = ".\.venv-ocr\Scripts\python.exe"
& $python -m services.boss_ocr.setup open
# 如显示登录或验证提示，请在新 Space 人工完成，再运行下面一行
& $python -m services.boss_ocr.setup resume
# 将专属 Space 放到单独的新 ego 窗口并最小化，下面这行只列出候选窗口
& $python -m services.boss_ocr.setup place
# 确认是专属窗口，替换示例数字。此命令会创建独立虚拟桌面并移动指定窗口
& $python -m services.boss_ocr.setup place --hwnd 123456
~~~

如果 ego 只提供一个窗口且不宜移动它，可在独立 Space 登录后最小化窗口，改用下面一行替代两条 place 命令。仅在唯一窗口持续最小化、未切换桌面归属时可采集，恢复窗口或新开窗口会暂停。请勿与独立实验同时运行。

~~~powershell
& $python -m services.boss_ocr.setup minimized
~~~

open 创建名为 script-tools-boss- 开头的独立 Space。place 排除 open 之前已有的窗口，无法自动证明所选窗口的内容。若没有可选窗口，请确认专属 Space 位于新窗口且 p1 标签未被关闭或替换。窗口或 Space 失效时，先停止服务检查原绑定，确认不再使用后归档 runtime/boss-ocr，再重新绑定。遇到访问限制必须先人工处理。

**每次启动**使用一个进程，保持所选窗口隔离或最小化。

~~~powershell
.\.venv-ocr\Scripts\python.exe boss_ocr_server.py
~~~

另开终端在同一目录验证。verify 从代理配置自动选取鉴权头，先检查后端标识，再请求异步验证并轮询结果。未配置相关密钥时沿用原服务行为，服务仅监听本机。

~~~powershell
.\.venv-ocr\Scripts\python.exe -m services.boss_ocr.setup verify
Invoke-RestMethod http://127.0.0.1:2936/health
~~~

仅在 verify 成功、ready 为 true、无在途任务时安排切换。按第 6 节排空并改主服务配置，统一重启 2906 的 worker。新任务启用 2936，回退用 2926。同一时刻只配置一行。

~~~dotenv
BOSS_SERVICE_URL=http://127.0.0.1:2936
# BOSS_SERVICE_URL=http://127.0.0.1:2926
~~~

- 临时停采可创建 runtime/boss-ocr/STOP。服务在下次操作前停止，正在执行的 SDK 调用需要收尾。确认安全后移除该文件，再执行 verify。服务创建的 PAUSED 标记表示登录、限制或归属异常，停止服务并人工核查后用 resume 重新验证，确认正常才会清除。服务关闭保留绑定和专属 Space。
- 专用后端只接受单来源 boss_zhipin 的区域请求。混合查询走主 API。单次最多核验 4 个详情候选，超过 4 个详情组合须拆分。summary 单独按列表预算运行。旧页宽、余量缩小和重排的限制见第 5 节。
- `BOSS_OCR_DETAIL_INTERVAL_SECONDS` 只由 2936 在启动时读取，支持进程环境变量和 script_tools 的 .env，默认 25 秒，必须是有限正数。排空后重启 2936 并执行 verify，在 `/health` 的 `detail_interval_seconds` 核对实际值。只调间隔无需重启 2906 或 data_server。
- 同一进程的相邻新详情按开始时间计间隔，跨请求和跨页共用。截图、OCR 和调度都计入已用时间。例如间隔 18 秒，上个详情耗时 7 秒，紧接着处理下一条时仅需补等约 11 秒。慢详情结束前不会并发启动下一条。首次详情、缓存命中和 summary 不需补等。间隔属于本地调度参数，不能据此推断站点允许的访问频率。
- 响应缓存 120 秒，最多 16 个组合页结果。已核验详情和已见前缀各缓存 300 秒，分别最多 64 条和 32 个范围。缓存进程内有效，过期或重启后只按当前列表定位。SDK 暂存目录在调用结束后清理，不保存截图和业务游标。
- 运行代码由本地 boss_OCR 工作树的 ego_sdk、ego_watch、ego_desktop、page、ego_capture、ego_sample、ego_lines、ocr、schema 选择性移植。独立工程中部分文件未纳入版本控制，不能仅按其 HEAD 还原这次移植。后续同步以 script_tools 内实际文件和回归结果为准。

### 本地验收记录

- 新后端和现有 BOSS、区域查询、筛选等相关测试共 129 项通过。单独运行新增测试时，在上述环境额外安装 pytest、pytest-asyncio、playwright。页面测试需要已安装 Chrome，全程阻断外部页面请求。

~~~powershell
.\.venv-ocr\Scripts\python.exe -m pytest tests/test_boss_ocr_backend.py tests/test_boss_ocr_capture.py -q
~~~

- 实测 2906 代理路由与 2936 之间的 TCP 请求，浏览器层使用测试会话，详情第 1、2 页连续返回各 4 条。另用未绑定的真实后端检查拒绝接单和健康快照，快照通过 data_server 的 valid_sample 校验。2926 回切测试使用模拟旧健康端点。
- 9 轮已核验的历史样本共 274 条，经过实际 flat_job、共享归一化及 data_server 转换，除 raw_job 外与保存的 Silver 字段一致。另取其中 17 条原始截图重跑 RapidOCR，标题、薪资、正文一致。历史数据只在开发时只读回放。另查 883 条历史列表卡片，其中 15 条缺少请求要求的区县。详情模式允许使用实际详情补证，仍无法核实则排除并告警。若整窗均未通过则返回失败。
- 2026-12-28 使用独立 ego Space 进行真实小样本验证。通过 data_server 的 ScriptToolsClient、主服务 main.app 的 2906 区域路由、2936 OCR 服务及 normalize_region_jobs，深圳“工业机器人编程”真实返回 5 条摘要，随后两页各 1 条详情，薪资分别为 15-18K、15-30K，正文分别为 460、473 字。详情页游标依次为 2、3，未重复，结束后空闲容量恢复到 1。主服务跳过与测试无关的 lifespan 初始化。仅测试进程覆盖地址和密钥，未连接远端 12906，未执行 PostgreSQL 入库、调度或生产切换。测试结束关闭临时 Space 并归档绑定。

## 1. 决策

在 script_tools 内提供两个可独立启动的 BOSS 服务进程。V1 继续由 boss_server.py 监听 2926，V2 由 boss_ocr_server.py 监听 2936。主 API 仍监听 2906，按已有 BOSS_SERVICE_URL 选择一个后端。首次部署完成后，切换仅需改变这一项配置、排空请求、重载主 API 并刷新来源健康。切换不触发第二次采集。

~~~text
data_server                         任务、租约、专业筛选、去重、入库
    │ 原 HTTP 协议
script_tools 主 API 2906             原转发、混合来源、智联
    │ BOSS_SERVICE_URL
    ├── 2926  boss_server           V1 原实现
    └── 2936  boss_ocr_server       V2 公开页面、截图、OCR、核验

独立 boss_OCR 项目                   实验和对照，不在生产依赖链上
~~~

约束如下。

- data_server 不改代码、表结构、定时任务、来源名、评分或计数规则。原有 PostgreSQL 是岗位数据和业务进度的唯一持久化位置。
- 主 API 不加载 OCR 模型，不创建浏览器。V2 使用独立可选依赖、一个进程和一个桌面会话，不需要另行安装 boss_OCR。
- 原 boss_OCR 源码、虚拟环境、实验数据库、截图和测试入口保持独立。V2 不调用其 HTTP 服务，不跨仓 import，不共享活动 Space 和锁，试验副本不同时使用 2936。
- 不增加 SQLite、Redis、业务表、任务进度文件或第二套调度器。允许保存独立 Space 绑定等运行配置、脱敏日志和可选的异常证据。禁用诊断截图后仍可工作。证据和日志都不承担重放职责。

## 2. 改动边界

### 沿用的真实接口

| 网关已调用的路径 | V2 应有的行为 |
|---|---|
| POST /api/jobs/region-search | 复用区域请求模型、城市与筛选映射、错误封装、来源状态及岗位转换，支持 summary 和 description |
| GET /api/jobs/sources/boss_zhipin/health | 读取本进程状态，不导航，返回与 V1 同格式的 v2 健康快照 |
| POST /api/jobs/sources/boss_zhipin/health | 受控发起验证并返回受理状态，保留 manual、worker_id 与 operation_id 语义 |
| POST /api/scrape/boss/search | 兼容单城市单关键词专用请求，返回旧版扁平 jobs、summary、warnings |
| POST /api/scrape/boss/batch-search | 兼容多城市多关键词预算、顺序、公平分配和限时；超出可执行容量要明确提示，不伪造完整结果 |
| GET /health | 标明服务、版本、工作槽和是否排空。存活不代表能采集 |

[区域代理](../api/jobs_region.py)和[专用代理](../api/boss_proxy.py)都读 BOSS_SERVICE_URL。上版担心的两个专用接口在此方案中由 V2 同步实现。筛选元数据仍由主 API 返回。旧 [2927 管理进程](../services/boss_control/processes.py) 对 2926 的进程名、端口和内部控制接口有直接依赖，URL 切换不会使其管理 2936。第一版保持 V1 管理范围，V2 以进程管理和自身健康接口运维。不要把旧 Chrome 代理、节点迁移控制指令直接套给 ego。

### 已实现的扩展点

复用 [jobs_region 的客户端入口](../api/jobs_region.py) 和 [专用搜索的客户端入口](../api/boss_zhipin.py)。旧客户端已经统一提供 scrape_many，复用边界放在该方法及健康接口。只移植一次必要采集代码，记录来源版本和样本集，后续按离线回归显式同步。

~~~text
script_tools/
  boss_ocr_server.py             新进程，单 worker，独立 lifespan
  services/boss_ocr/
    client.py                    BossOcrClient，对齐旧客户端协议
    session.py                   Space 绑定、会话检查、暂停和销毁
    ego_sdk.py + *.js            页面读取、列表增长、预览、截图和长图拼接
    recognize.py                 RapidOCR、按行识别、局部复读、字段核验
    paging.py                    页码、候选窗口、短期内存缓存
    mapping.py                   可见字段转旧扁平岗位
  requirements-boss-ocr.txt      独立可选依赖
  tests/test_boss_ocr_*.py        契约、回放、超时、切换和进程隔离
~~~

V1 默认取原 get_boss_client。V2 从 app.state 取得生命周期内唯一实例，经 FastAPI 依赖注入到请求级 ContextVar。区域、专用及健康路由使用同一个实例，直接执行本地调用，不改模块级代理开关。V2 不运行旧服务的 Chrome worker 对账、代理池、旧控制面初始化。

| 旧客户端协议 | V2 职责 |
|---|---|
| scrape_many(keywords, city_codes, max_pages, max_items_per_query, include_raw, include_description, start_page=1, page_size=None, filters=None) | 与专用 6 参数调用、区域 9 参数调用都兼容，按真实结果返回 summary、jobs、warnings |
| health_sample() / worker_status() | 一个独立 worker，启动时 unverified，已核验且空闲才允许接单 |
| begin_verification(...) / verification_in_progress(worker_id) | 异步验证，支持 started 集合及人工验证，校验 worker_id，受限时不自动重开 |
| shutdown() | 先停止接单再收尾，关闭归属确认的资源。退出超时则提示人工核验 |

原 scrape_many 签名不含 timeout_seconds。区域路由在调用 V2 时需另传执行截止时间，可用请求级上下文或显式可选参数，保持 V1 调用签名和原有 asyncio.wait_for。V2 的 SDK 和 OCR 要能感知剩余时间。禁止只在 HTTP 层取消等待就宣布空闲。

鉴权按实际代理头做契约测试。区域和健康代理优先用 BOSS_SERVICE_API_KEY，否则取 REGION_JOBS_API_KEY。专用代理优先用 BOSS_SERVICE_API_KEY，否则透传调用方密钥。V1 区域路由及专用路由的鉴权依赖不同。新进程使用已有内部凭据体系并分别验证，不要求所有密钥相同，不弱化外部校验。保留原 HTTP 码、错误码、ISO 时间戳和标准响应信封。

## 3. 采集逻辑取舍

| 独立项目里的能力 | 集成取舍 |
|---|---|
| ego_sdk、ego_desktop、ego_watch | 移植绑定、窗口归属和焦点保护。不移植整套实验会话管理 |
| page.js、ego_capture.js | 移植可见页面读取、状态判断、筛选核对、稳定预览、详情回退与截图 |
| ego_sample 中的 evidence、merge_segments、validate_ocr | 把依赖数据库的识别缓存改为纯函数或内存映射，保留 ID、标题、薪资、正文和重叠区域检查 |
| ocr、ego_lines | 模型进程复用，内存图像识别。SDK 必须写文件时使用请求私有临时目录，收尾清理 |
| ego_soak、ego_queue、Engine、Store | 仅借鉴已验证的时间预算和提取方法。固定计划、历史去重、SQLite 游标、复核任务库不带入生产 |
| 旧 UI、导出、评分、历史分析 | 保留在独立项目作为对照工具 |

**两条路径分开实现。** summary 服务于关键词探测，保留职位、公司、区县、技能和行业等列表证据，按请求加载足量列表，不逐岗抓详情。不可读薪资留空并告警，不输出特殊字形作为正常薪资。description 优先预览，必要时打开单独详情。只把身份可靠、正文完整且字段通过验证的岗位作为成功详情。单个确定的 OCR 冲突可以记录原因并按既定质量策略排除，不能自动当作已核验。缺失结果不做后台补写。若要求人工复核后必补交，则需要另行设计补采流程。

## 4. 数据格式与离线验证

新后端先构造 [旧采集客户端](../services/boss_zhipin_client.py) 的扁平中间结果，由 _normalize_boss_job、_build_response_data 和 [data_server 归一化函数](../../data_server/app/utils/transform.py) 继续处理。避免把独立项目的嵌套 job 对象再送进旧扁平映射器。

| 可见字段或核验结果 | 旧客户端字段 | 约束 |
|---|---|---|
| 公开详情路径中的原始 ID | encrypt_job_id | 区分大小写，保留完整 ID，不能用标题或哈希替代 |
| 标题、企业、薪资 | job_name、company_name、salary | 月薪保留 K 文本，日薪不强行折算。清理特殊字形，核对小数和薪数 |
| 正文和章节 | job_description、responsibilities、requirements、description_status | 只有详情真实通过才为 success |
| 实际搜索词、城市、页码 | keyword、query_city_code、page | 实际搜索词写入 metadata.query_keyword，matched_keyword 继续沿用旧版匹配逻辑 |
| 行业、规模、标签 | company_industry、company_scale、skills、welfare | 未显示留空，不以查询条件伪造 |
| 旧接口原始平台字段 | raw、security_id、lid、gps 等 | 仅提供可验证字段。include_raw 表示可见原始字段，专用下游如依赖旧私有字段需先验证兼容 |

2026-12-27 使用 9 轮中 274 条已通过核验的历史岗位记录，按上表手工构造扁平对象，离线执行现有转换函数。274 条转换后 Silver 字段与已保存的模拟 Silver 一致，不含 raw_job。261 条原始截图记录的薪资字段含特殊字形。274 条 metadata.query_keyword 均有值，旧 _guess_matched_keyword 在这批输入上均返回空。后者不应当成实际搜索词或相关性结论。

本次回放覆盖字段转换，未验证 V1、V2 线上同岗原始输出相同，也未执行真实 HTTP 和 PostgreSQL 写入。[入库逻辑](../../data_server/app/services/job_persistence_service.py)依靠 source + source_job_id 标识同岗，但 raw 变化仍可能新增 Bronze 版本。临时路径、置信度、进程号、截图哈希、时间开销等诊断数据统一进日志，避免污染岗位内容哈希。验收要验证同一岗位重复交付和跨专业首次关联。

## 5. 无 SQLite 的分页方案

### 先说明能保证的范围

可以保证接口可互换、切换时只改 URL、源名和岗位 ID 兼容。稳定列表下可以验证页码连续。无持久快照且只有 start_page 一个整数时，跨进程重启或跨引擎不能承诺同一排名、精确重放、零漏岗。业务库能处理已见 ID 重复，无法发现从未返回的 ID。

已保存的深圳「工业机器人编程」两次同条件查询（20:47、22:12 轮）取前 75 个 ID，交集 69 个，只有 5 个位置相同。广州「自动化设备调试」两轮前 15 个 ID 有 13 个重合，只有 4 个位置相同。这是历史列表的真实变化，不是对新旧实现差异的测量。

### 推荐首发政策

1. **先切新任务或已结束的任务窗口。** 旧服务使用普通页码，默认单关键词详情上限为 10，实际 page_size 还随剩余请求数量变化。V2 按 25 秒候选间隔，180 秒内建议先验证每批 4 个新候选。若 V2 第 3 页按每页 4 个算，起点是第 9 个岗位。V1 回退到第 3 页若按 10 个算，会从第 21 个开始。不能把这称为连续续采。
2. **两端需要在同一批未完成任务间互换时，首次部署先统一页宽约定。** 最小改动方式是在新一轮任务前为两个服务进程统一既有 REGION_JOBS_BOSS_MAX_DETAIL_RECORDS，例如 4，保持 V1 代码不变。V2 使用区域路由实际传入的 page_size。避免对在途旧页宽任务直接生效。后续切换只改 URL。若要求 V1 配置也原封不动，则仅在干净任务边界切换，原有部分完成单元保留待核对。
3. **明确收尾不足一页的语义。** 旧版会根据剩余请求数缩减 page_size，两个进程统一上限仍不能消除页宽变化。剩余数量从 4 变 1 时直接计算起点会向前重扫。首发以单关键词为主，页宽变化和列表重排单独计数，重叠交给业务去重。需要严格连续位置时，应在 script_tools 两个后端一起实现固定窗口协议并明确末页短批处理，不能只改 V2。
4. **V2 按原始候选划分窗口。** 先按出现顺序与平台 ID 去重，按传入页宽计算窗口，页面实际每次追加 15 个与逻辑页独立。已知还有未消费候选时，单组合返回严格递增的 next_page。多组合沿用旧协议不伪造单一续页游标。只在窗口内所有候选均已处理或按明确的质量规则排除后才前进。达到时间上限却只完成半页时，不得跳到下一页。保留短期内存结果，走已有错误路径，让原页重试。不能把超时、顺序变化、全部未核验或不确定尾页包装为成功空页。
5. **内存缓存只做加速。** 按城市、词、规范化筛选、模式、页宽及会话版本分组，为列表 ID、已验证的 OCR 结果和完整响应设置 TTL 和条数上限。重试命中同一请求可原样返回，跨专业请求仍各自返回已验证岗位。清空缓存不改变业务库。页面发生重排时废弃未确认的偏移，失败时保留原进度并提示核对。重启后只能按当前搜索结果重新定位。
6. **预算不足必须显式失败。** [现有消费者](../../data_server/app/collectors/job_collector.py)把成功空数组、游标未推进等视为耗尽。短时间内无法验证整窗时返回 ok=false 和现有可识别错误码，不能以 success + 空数组跳过。连续无法通过时依赖原队列有限重试后人工核查。summary 单独按列表预算处理，不套 4 个详情候选的上限。

### 可选增强

如果业务确认必须跨后端接续到候选级，且允许一次性升级 V1 的适配层，可以给两个版本使用同一个无状态整数位置协议。普通旧页码只在存量任务边界迁移。新整数编码位置和版本，双方共同解码，在各自结果中从该位置开始，按实际处理数量推进。必须确保返回值单调递增且在现有整数范围内。原封不动的旧版 2926 不能消费这种游标，因此不作为首发方案。动态排序下仍然不能代替快照。

## 6. 运行、故障与切换

- 2936 只在已登录的 Windows 用户会话运行，使用一个 Space、一个串行浏览器执行槽和有界 OCR 工作进程。新旧服务可同时待命，只有选中的后端接业务请求。独立对照实验使用独立目录、端口和浏览器归属，优先离线回放，不复制一份线上请求。
- 先沿用半小时实测的候选间隔，下发 50 条是上限，单次详情预算按真实页宽和耗时动态检查。SDK 和 OCR 都使用剩余期限。按当前默认值，详情请求 180 秒、主代理 195 秒、上游约 210 秒。专用搜索默认 150 秒，来源健康代理 10 秒。多组合请求不能假定所有组合都有相同的独立时限。
- 健康快照提供独立实例 ID、递增序号、observed_at、service、workers、capacity 和校验结果。空闲且已核验返回 1，繁忙、人工查看、维护、未核实、超时收尾时返回 0。[调度器](../../data_server/app/services/job_dispatch_decision.py)会取自身上限与可派容量的较小值，无需为单槽改上游并发配置。服务内仍须原子互斥。区域、专用、验证请求都必须受同一把执行锁控制。
- 保持原错误分类。登录失效、限制或页面验证立即停，不能自动重试另一后端。HTTP 等待方取消不说明 SDK 已终止，必须等执行结束才释放容量。服务恢复后先核对归属与登录，不能因进程重启解除限制。

### 上线和回切

[settings.py](../utils/settings.py)在启动时缓存配置。直接编辑 .env 不会即时切换所有常驻 worker。首版使用重载方式，避免增加运行时配置系统。

1. 确认目标进程使用独立端口，完成 /health 和来源健康检查。确认独立实验没有占用 2936 或同一会话。
2. 暂停 BOSS 新流量，覆盖关键词挖掘和直接搜索调用。等正在执行的区域请求、专用请求、验证及底层 SDK 全部收尾。核对未完成任务页宽和进度。仅暂停一个专业不足以阻止所有 BOSS 请求。
3. 在主 API 的实际配置源切换 BOSS_SERVICE_URL 到目标地址，统一重载 2906 所有 worker。无需重启 data_server。注意重载会短暂影响主 API 的其他路由，应安排维护窗口。
4. 从 2906 读来源健康，确认实例版本和 worker_id 属于目标进程，刷新上游健康快照，先放行一条业务任务，核对返回、游标、首次关联及错误计数。
5. 回滚沿用同样动作，目标改回 2926。回滚后禁止直接续用不兼容的页宽或未知进度。因登录、访问限制触发的暂停保持有效。若以后要求零重载，再评估一个稳定本地反向代理或显式的全进程配置刷新功能。

## 7. 原定验收范围（完成情况见第 0 节）

| 次序 | 交付 | 验收 |
|---|---|---|
| 1 | 先建立 V1 契约测试和 V2 假客户端 | 同一个 2906 测试集切换两个 URL。区域、专用单查/批查、健康 GET/POST、鉴权、422、409、503 等响应一致。V2 不初始化旧 Chrome |
| 2 | 移植页面、OCR 与字段转换 | 使用固定本地 HTML 和授权历史截图。验证 ID、标题、薪资、正文和业务字段。无 SQLite、无独立项目运行时依赖 |
| 3 | 验证分页和超时 | 覆盖 15→30→45 列表增长、4→1 页宽变化、重复提交、同岗跨专业、重排、假空页、SDK 超时、取消后仍忙以及重启清缓存 |
| 4 | 经 2906 端到端验证 | 隔离业务库验证同 ID 不重复生成岗位、不同专业各获一次关联、旧值不被未知字段覆盖。验证关键词挖掘和正常智联请求 |
| 5 | 独立实机、切换、回滚 | 对照测试以同一范围的首次专业关联、字段准确率、访问量、中断率为准。通过两次相反方向的切换演练后再扩大使用 |

首版需要确认的业务取舍是能否接受切换和重启后可能重扫、排序变化时可能漏项、未通过核验的岗位只留诊断不自动补写。如果不接受，应先修订连续性目标，避免把一个 URL 开关解释成跨系统持久化保证。
