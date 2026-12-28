# 在这台 Windows 电脑启用 BOSS OCR V2

适用目录为 `E:\pythonprojects\script_tools`，核对版本为 `c4b68eb`。下文用 Windows PowerShell，逐段执行。任一验收项不通过就停在该步。服务地址按本机部署填写，若实际采集在另一台机器上运行，应在那台机器重新检查。

## 已安装环境可直接使用 2937 本地管理台

在登录 ego 的同一 Windows 会话打开 PowerShell，运行以下命令并保留终端。

```powershell
Set-Location E:\pythonprojects\script_tools
.\.venv-ocr\Scripts\python.exe -X utf8 .\boss_ocr_control_server.py
```

进入[本地管理台](http://127.0.0.1:2937/)。每 5 秒刷新本机服务、已保存绑定和窗口状态。只有点击「检查绑定」才向浏览器查询 Space。服务运行时仅核对空间清单，停服后可以核对原始 p1 标签。检查失败时保留现有绑定，先确认 ego 已打开。

1. 如果显示「外部启动」，先等任务结束，在原 2936 终端按 Ctrl+C 正常停止服务，保留 ego 和管理台。管理台只会停止自己启动且身份匹配的 2936。管理台退出后，受管的 2936 可以继续运行。
2. 点击「检查绑定」。若原 Space 已丢失，选择「重建采集环境」，核对将归档的原编号及保留的其他空间。首次使用选「创建专属采集页」。若只需重新登录，使用「交给我登录」或直接在已交接的原页登录。
3. 按页面显示的实际编号和名称找到专属 Space，在 p1 完成人工登录。不要手动另建标签替代。最小化模式下，只保留一个 ego 窗口并将它最小化。原为独立桌面模式时，按提示确认新专用窗口句柄，不能选用原有个人窗口。
4. 历史标记只有 `paused` 时，先人工排查并解决问题，再点「人工核查旧暂停」。确认只对当前绑定有效。原标记在登录和窗口核验成功后归档。STOP、账号受限、未识别的暂停均不能通过此按钮解除。
5. 点击「我已登录，绑定并验证」。确认窗口、服务及验证结果。没有其他阻塞时会自动开放接单，若上游已允许调度，可能立即收到任务。即使本机可接单，data_server 的人工阻塞仍需在上游处理。
6. 修改 `BOSS_OCR_DETAIL_INTERVAL_SECONDS` 后，重启受管的 2936 并检查「详情间隔」。若节点待验证，点击「验证 Worker」。受管服务会先停止接受新任务，最长等待 120 秒排空，超时不会强行结束进程。

操作记录可按时间和操作编号核对。管理日志位于 `runtime\boss-ocr\control.jsonl`，归档位于 `runtime\boss-ocr\archive`，Worker 诊断日志默认位于 `logs\boss_ocr\worker.*.log`。旧记录没有保留原因时无法追溯准确故障。

## 首次部署时的历史状态（请以管理台实时状态为准）

2026-12-28 本机检查结果如下。操作前请在[采集控制台](http://127.0.0.1:8000/control)的「岗位来源与专业额度」重新核实。

| 检查项 | 当时的结果 | 需要做什么 |
|---|---|---|
| 本机主 API | `2906` 未监听，BOSS 默认指向 `2926`，旧服务也未监听 | 新服务验收后再改地址和启动主 API |
| OCR 服务 | `2936` 未监听，未发现 `.venv-ocr`、标准路径的 ego SDK 和 `runtime\boss-ocr` 绑定 | 先按第 1 至 4 步部署 |
| 环境 | uv 和 Python 3.12.13 可用，主 API 有单独的 Conda 环境 | 两套解释器分开用 |
| 上游 | `data_server-app-1` 运行中，指向 `http://host.docker.internal:2906`，采集总闸开启 | 保持上游地址，切换点在主 API |
| BOSS 来源 | `blocked / account_restricted`，另有健康服务不可达，无在途岗位租约，未申请恢复 | 先人工核实平台账号，再处理业务恢复 |
| 待办规模 | 调度器当时计算出 1,119,503 个符合任务筛选条件的单元，实际可派单数为 0 | 仅试用时停在第 6 步。第 7 步成功后可能持续派单 |

**先核实账号。** 调度记录可能来自上次运行，不能证明平台当前仍限制账号。请本人通过 BOSS 官方界面查看登录和账号状态。仍有访问限制时，先按平台提示处理，暂停在线验证、采集和恢复派单。安装依赖及本地检查可以先做。切换后端不会解除平台限制。

**确定是否允许真实派单。** 本流程按当前 BOSS 已阻塞、尚未申请恢复来安排。若复查时来源已可派单或已申请恢复，启动 2906 后就可能自动接单。请先安排维护窗口，暂停所有相关专业的 BOSS 来源、[关键词挖掘](http://127.0.0.1:8000/keyword-mining)和直接调用方，记录原开关并等在途请求完成。勿仅暂停一个专业。若有旧任务在续页，请在新任务或已完成的分页边界切换。V1 默认详情上限 10，V2 每轮最多核验 4 个候选，沿用旧页码可能漏采或重复。

## 1. 准备终端和依赖

用已登录、可操作桌面的同一个 Windows 用户打开 3 个 PowerShell 窗口。A 运行 OCR 服务，B 用于验证，C 运行主 API。**每个新窗口先执行**下面三行，后续若重开窗口也一样。

~~~powershell
Set-Location -LiteralPath 'E:\pythonprojects\script_tools'
$ocr = '.\.venv-ocr\Scripts\python.exe'
$main = 'G:\software\miniconda\envs\script_tools\python.exe'
~~~

在 A 检查环境。若端口已有进程，先确认用途及任务状态，避免重复启动。没有输出表示这些端口未监听。

~~~powershell
uv --version
uv python find 3.12
Test-Path -LiteralPath $main
Get-NetTCPConnection -State Listen | Where-Object { $_.LocalPort -in 2906,2926,2936 } |
    Select-Object LocalAddress,LocalPort,OwningProcess
~~~

首次安装仅在 A 执行。已有虚拟环境时跳过第一行，避免重建。最后一行应输出 `RapidOCR`。

~~~powershell
uv venv --python 3.12 .venv-ocr
uv pip install --python $ocr -r .\requirements-boss-ocr.txt
& $ocr -c "from services.boss_ocr.ocr import engine; print(type(engine()).__name__)"
~~~

从 [ego lite 官网](https://lite.ego.app/)下载并安装 Windows 版，打开一次完成初始化。优先使用标准安装位置，见[官方 Windows 安装说明](https://github.com/citrolabs/ego-lite/blob/main/skills/ego-browser/references/install-windows.md)。项目直接使用随应用安装的 `ego-browser.exe`，无需导入日常浏览器的个人资料。

~~~powershell
& $ocr -c "from services.boss_ocr.ego_sdk import sdk_path; print(sdk_path())"
~~~

应输出实际的 `ego-browser.exe` 路径。找不到时，先检查安装是否完整。若 SDK 在其他位置，在 A 中用 `$env:BOSS_OCR_EGO_SDK = '实际的完整路径\ego-browser.exe'` 指定，随后重做检查。该变量由 SDK 直接读取进程环境，每次新开 A 都需重设。窗口检测还会核对浏览器进程路径是否以 `\Citro Labs\ego lite\Application\ego.exe` 结尾。

## 2. 创建并登录专属 Space

先保持 2936 停止。不要同时运行独立的 boss_OCR 实验或复制其他项目的绑定文件。仅第一次在 A 执行下列命令。

~~~powershell
& $ocr -m services.boss_ocr.setup open
~~~

找到命令打印的 `script-tools-boss-…` 专属 Space。如果页面出现登录、扫码或验证，由本人在该 Space 内完成。保留原有 `p1` 标签。若 `open` 已显示「页面状态 ok」，直接进入第 3 步。若发生过人工接管，处理完成后执行以下命令。

~~~powershell
& $ocr -m services.boss_ocr.setup resume
~~~

必须看到「页面状态 ok」。已有绑定时用 `resume`，不要重复 `open`。若仍显示 `blocked`、`login`、`unknown` 或窗口归属异常，请先检查对应页面。

## 3. 绑定窗口，以下两种方式只选一种

**方式 A，独立虚拟桌面，适合长期运行。** 把专属 Space 放进本次 `open` 之后新建的独立 ego 窗口。保留原标签，将窗口最小化，然后在 A 列出候选窗口。

~~~powershell
& $ocr -m services.boss_ocr.setup place
~~~

核对窗口确实属于专属 Space，且已最小化。候选列表只显示句柄与窗口状态，不能自动证明窗口内容。下面的命令会创建虚拟桌面并移动该窗口。无法辨认时不要猜句柄。

~~~powershell
$windowId = Read-Host '请输入已确认的专用窗口数字句柄'
& $ocr -m services.boss_ocr.setup place --hwnd $windowId
~~~

看到「已绑定独立桌面」后保持该桌面在后台。运行中不要切到采集桌面，也不要把窗口固定到所有桌面。

**方式 B，唯一最小化窗口，适合只有一个 ego 窗口时。** 仅在确认唯一窗口可以专供采集且已最小化时执行。后续恢复窗口、新开 ego 窗口或改变桌面归属都会触发暂停。

~~~powershell
& $ocr -m services.boss_ocr.setup minimized
~~~

两种方式都需检查绑定文件。前两行应为 `True`，后两行应为 `False`。

~~~powershell
Test-Path .\runtime\boss-ocr\ego-space.json
Test-Path .\runtime\boss-ocr\desktop.json
Test-Path .\runtime\boss-ocr\STOP
Test-Path .\runtime\boss-ocr\PAUSED
~~~

## 4. 先单独验收 2936

在 A 启动并保持运行。只启动一个进程，不加多 worker 或自动重载。

~~~powershell
& $ocr .\boss_ocr_server.py
~~~

在 B 执行下面的验证。这会检查浏览器当前页面和绑定，尚未发起岗位搜索。刚启动时 `ready=false` 是正常现象。

~~~powershell
& $ocr -m services.boss_ocr.setup verify
$health = Invoke-RestMethod 'http://127.0.0.1:2936/health'
$health | Select-Object service,version,ready,drained,detail_interval_seconds
$health.workers.'boss-ocr-1' | Select-Object state,can_accept,unavailable_reason
~~~

必须看到「2936 已核验，可接单 boss-ocr-1」，且服务为 `boss_ocr`、版本为 `2`、`ready`、`drained`、`can_accept` 都为 `True`。默认相邻新详情开始时间间隔为 25 秒，首次启用建议保持默认。若需调整，在主目录 `.env` 设置 `BOSS_OCR_DETAIL_INTERVAL_SECONDS` 为有限正数，排空后重启 2936、重新验证并核对实际值。

## 5. 切换主 API 并检查实际转发

再确认当前没有自动派单风险、在途任务和直接调用。2906 还承载其他 API，已有服务时需安排统一重载，避免重复启动。

在 C 用编辑器打开 `E:\pythonprojects\script_tools\.env`，记下原来的 `BOSS_SERVICE_URL`。本机检查时没有显式设置，默认使用 2926。仅新增或替换这一项，保持同名配置只有一条，不要覆盖整份文件。

~~~dotenv
BOSS_SERVICE_URL=http://127.0.0.1:2936
~~~

检查配置并启动主 API。第一条必须显示目标为 2936。若仍是旧值，检查启动脚本或进程环境中优先级更高的同名变量。用现有主环境启动，避免用仅安装 OCR 依赖的虚拟环境启动 `main.py`。

~~~powershell
& $main -c "from utils.settings import settings as s; print(s.APP_HOST, s.APP_PORT, s.BOSS_SERVICE_URL)"
~~~

本机检查时主服务监听配置是 `0.0.0.0:2906`，区域和 BOSS 内部密钥均未设置。启动前请确保 2906 仅对受信任的调用方开放，保留 Docker 容器的访问路径。2936 只监听本机，无需对外开放。若要增加区域接口鉴权，主服务的 `REGION_JOBS_API_KEY` 与上游的 `SCRIPT_TOOLS_REGION_JOBS_API_KEY` 必须一致。变更容器环境变量时需重新创建对应容器，单纯切换 BOSS 地址无需改上游。

~~~powershell
& $main .\main.py
~~~

等 C 显示启动完成，保留窗口。**回到 B**，执行以下命令并保留变量供下一步使用。通过项目设置读取密钥，不打印密钥。

~~~powershell
$api = 'http://127.0.0.1:2906/api/jobs'
$headers = @{}
$key = & $main -c "from utils.settings import settings as s; print(s.REGION_JOBS_API_KEY or '')"
if ($LASTEXITCODE -ne 0) { throw '未能读取主 API 配置' }
if ($key) { $headers['x-api-key'] = $key }
$snapshot = (Invoke-RestMethod -Uri "$api/sources/boss_zhipin/health" -Headers $headers -TimeoutSec 15).data
$snapshot.service | Select-Object backend,instance_id
$snapshot.workers.'boss-ocr-1' | Select-Object state,can_accept
$snapshot.dispatchable_workers
if ($snapshot.service.backend -ne 'boss_ocr' -or
    $snapshot.workers.'boss-ocr-1'.can_accept -ne $true -or
    $snapshot.dispatchable_workers -ne 1) { throw '主 API 未连到空闲、已验证的 OCR 服务' }
~~~

验收看 `service.backend=boss_ocr` 和 `boss-ocr-1`。旧服务也可能返回 `schema_version=2`，只看版本字段无法确认后端。若用不同终端注入过鉴权变量，确保 B 读取的是与 C 相同的配置。

## 6. 经 2906 只试一条真实详情

**这一步会访问 BOSS。** 仅在账号正常、已获准采集、没有其他派单时执行。普通 `summary` 查询只取列表，无法验证详情截图与识别。下面在 B 用一座城市、一个关键词、一个候选测试 `description`。可替换为业务允许的城市和关键词。这条请求不经过 data_server 调度或入库。

~~~powershell
$body = @{
    region = @{ city = '深圳' }
    sources = @('boss_zhipin')
    query = @{ keywords = @('工业机器人编程') }
    collection = @{
        detail_level = 'description'
        start_page = 1
        max_pages_per_source = 1
        max_records_per_source = 1
        timeout_seconds = 180
    }
} | ConvertTo-Json -Depth 6
$request = @{
    Method = 'Post'
    Uri = "$api/region-search"
    Headers = $headers
    ContentType = 'application/json; charset=utf-8'
    Body = [System.Text.Encoding]::UTF8.GetBytes($body)
    TimeoutSec = 210
}
$result = Invoke-RestMethod @request
$status = $result.data.source_status.boss_zhipin
$status | Select-Object ok,worker_id,count,has_more,next_page,error_code,error,warnings
if (-not $status.ok -or $status.worker_id -ne 'boss-ocr-1' -or -not $result.data.jobs) {
    throw '未能验证 OCR 详情，请检查来源状态、错误和警告'
}
$job = $result.data.jobs[0]
$job | Select-Object job_name,source_job_id
$job.salary.text
$job.description.status
$job.description.text.Length
if ($job.description.status -ne 'success' -or [string]::IsNullOrWhiteSpace($job.description.text)) {
    throw '详情正文未通过验收'
}
Invoke-RestMethod 'http://127.0.0.1:2936/health' | Select-Object ready,drained
~~~

通过条件为来源 `ok=True`、`worker_id=boss-ocr-1`、有岗位 ID 和标题、正文状态为 `success` 且长度大于 0。核对薪资和岗位是否合理。有后续页时检查 `next_page` 是否前进，最后一页可以为空。任务结束后应恢复 `ready=True` 和 `drained=True`。若没有结果，不把 HTTP 200 或空列表当成 OCR 已通过。检查错误和警告，不连续重复试采。

**只想确认 OCR 能用，到这里就停。** 若暂不接业务，保持业务阻塞状态并按第 8 步停采。若只做临时测试，也可以恢复原主 API 配置。

## 7. 恢复 data_server 正式调度

1. 打开 [采集控制台](http://127.0.0.1:8000/control) →「岗位来源与专业额度」→「BOSS 直聘」，点击「刷新下游状态」。这一步会从 2906 获取新快照。单点「刷新调度状态」只重读已有调度信息。
2. 检查服务可达、快照有效、节点为 `boss-ocr-1`、空闲可接单节点为 1/1。节点待验证时才使用「验证 Worker」并等状态更新。若显示账号受限或登录异常，请人工区分平台现状、当前节点和上游历史阻塞。不要在账号仍受限时申请恢复。
3. **先确定允许继续采集的范围。** 检查各专业 BOSS 行的「来源启用」、每日额度、关键词挖掘和未完成任务的页宽。只允许一条测试请求时不要点恢复。若只放行一个专业，须确保其他专业和其他入口均已停发；无法确认范围时停在第 6 步。
4. 账号问题已处理、保护期已结束且允许连续派单后，若来源仍为 `blocked` 或 `cooldown`，点击一次「申请业务恢复」。若已经是 `ready`，不需要重复申请。控制台先安排一个合格的真实任务试运行，无合格任务时等待。**试运行成功后会按现有开关和额度继续派单，不会自动停在第一条。**
5. 观察「任务进度」、岗位进度和最近日志，确认试运行成功、岗位写入和关联符合预期、翻页正常、没有连续报错或重复派发。上游的来源上限即使是 2，OCR 单实例同时只能接 1 单。历史 `blocked` 任务需另外审查，恢复来源不会批量重置它们。

## 8. 日常重启、暂停、恢复和回退

**日常重启。** 同一 Windows 登录会话、窗口及标签仍有效时，保持原绑定。先确认调度状态和窗口隔离，再执行第 4 步启动与验证。若 2906 已在运行且地址未变，只需复查第 5 步的代理健康。若 Windows 或浏览器已重启，原句柄或标签可能失效，先检查绑定。每次 2936 重启都要重新确认就绪状态。

**临时停采。** 先暂停上游新请求，再在 B 执行以下命令。`STOP` 在下次操作检查时阻止采集，不会瞬间中断已执行的底层调用。等待 `drained=True` 后，若要关闭服务，在 A 按 Ctrl+C。

~~~powershell
New-Item -ItemType File -Path .\runtime\boss-ocr\STOP -ErrorAction Stop
Invoke-RestMethod 'http://127.0.0.1:2936/health' | Select-Object ready,drained
~~~

**取消主动暂停。** 确认业务允许、环境正常，且这个 `STOP` 是自己创建的临时标记后，再删除该文件。若服务已关闭，先按第 4 步启动。若服务仍在运行且没有 `PAUSED`，直接重新执行 `verify`。始终复查 2936 和 2906 两层健康。

~~~powershell
Remove-Item -LiteralPath .\runtime\boss-ocr\STOP
~~~

**自动暂停。** 若出现 `PAUSED`，先隔离流量、排空并停止 2936。检查登录、限制、窗口和标签状态，处理完成后在 A 运行 `& $ocr -m services.boss_ocr.setup resume`。只有页面正常时工具才会清除此标记。恢复原有窗口隔离，执行第 4、5 步。不要手删 `PAUSED` 或锁文件。若原窗口或 Space 确认已失效且不再使用，停服后可在 A 将原目录改名归档，再从第 2 步创建新绑定。归档不代表关闭旧 Space，需本人确认原窗口归属。

~~~powershell
Rename-Item -LiteralPath .\runtime\boss-ocr -NewName ('boss-ocr.archive-' + (Get-Date -Format 'yyyyMMdd-HHmmss'))
~~~

**回退至 V1。** 仅在账号和业务允许的前提下回退。先停发、等在途请求收尾并核对页码。当前旧服务没有运行，先在另一个已执行第 1 步三行初始化的窗口启动旧服务。旧版依赖其原有 Chrome 和 worker 配置。

~~~powershell
& $main .\boss_server.py
~~~

在 B 通过 `(Invoke-RestMethod 'http://127.0.0.1:2926/health').data.service` 确认返回 `boss`。确认旧 worker 已就绪后把 `.env` 中的 `BOSS_SERVICE_URL` 恢复为原值。本机原来未设置，可移除本次添加的那一行，或显式设为 `http://127.0.0.1:2926`。统一重启主 API，在 B 读取下列状态。确认请求已指向旧 worker 且容量可用，再刷新上游、按新任务边界放量。旧版不可用时保持停采。旧版 `2927` 控制台不管理 OCR 服务。

~~~powershell
$old = (Invoke-RestMethod -Uri "$api/sources/boss_zhipin/health" -Headers $headers -TimeoutSec 15).data
$old.workers.PSObject.Properties.Name
$old.dispatchable_workers
~~~

## 常见问题

| 现象 | 优先检查 |
|---|---|
| 找不到 ego-browser 或 SDK 连接失败 | 检查 Windows 应用是否运行，SDK 是否对应实际应用版本，A 是否设置了正确路径 |
| `place` 候选为空 | 创建 Space 前已有窗口会被过滤。检查专用新窗口，或满足条件后选唯一最小化方式 |
| 提示已有服务占用 Space | `open/resume/place/minimized` 需要停服。`verify` 需要服务运行。锁文件存在本身不代表进程在运行 |
| `2936` 正常但 `2906` 不通或仍显示旧 worker | 确认 C 已完整启动、使用正确环境、无旧变量覆盖并已重载全部进程。查看 C 的首个启动异常及 `logs\main\app.log` |
| 401、403 或内部健康检查失败 | 核对上游区域密钥、主 API 的区域密钥和 2936 的内部密钥配置，不把密钥粘贴进日志 |
| 2906 本机正常但控制台显示不可达 | 核对容器的 `SCRIPT_TOOLS_BASE_URL`、主 API 的监听地址及 Windows 防火墙。容器内的 127.0.0.1 指向容器自身 |
| `申请业务恢复` 不可用 | 检查总闸、保护期、已有申请、快照是否晚于阻塞、可派容量、账号状态。先刷新下游状态 |
| 超时、忙碌或暂停 | 等待 `drained=True`，查看 `unavailable_reason`，确认窗口没有切前台。避免并发重试 |

实现依据见[项目部署设计](boss_ocr_backend_v2.md)、[绑定工具](../services/boss_ocr/setup.py)、[会话保护](../services/boss_ocr/session.py)、[主服务代理](../api/jobs_region.py)和[OCR 入口](../boss_ocr_server.py)。上游行为对应本机 `E:\Vampxgg\x-pilot\data_server` 的 `app/services/job_source_recovery.py`、`app/services/job_dispatch_service.py` 和 `app/static/control.html`。
