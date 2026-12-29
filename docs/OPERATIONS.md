# 运维与限制

## 在线与状态

有仿真运行时每 300 秒合并查询原任务状态，空闲不查询 Worker。ETX 本地空闲队列轮询约 2 秒，忙时心跳约 8 秒；30 秒内的心跳用于在线判断。这些本地文件操作不占 Windows 剪贴板。

端点可后台常驻，一小时是配对租约而非进程寿命。正常任务结束不调用 `close`。保持图形 ETX 和 Worker 终端可用；端点在线不等于有独立的永久 AI 轮询进程。

## 剪贴板

同一 Windows 会话里的请求经统一入口排队，最多等待 600 秒。锁释放后队列继续，同类请求的近期正常耗时用于调整本地检查间隔，范围为 0.5～2 秒。排队用本地锁与状态文件，无需通过剪贴板探测忙闲。一个请求是否已经发送，以对应的回执为准。

检测到新复制时，普通截图和文字都进入共享的 30 秒保护。每次再复制都重新计时，累计等待预算为 300 秒。静默期满后沿原请求继续。请先另存重要截图和大段文字。客户端可能跳过位图或超大内容的快照，保护结束后无法恢复这些内容。

Windows 客户端只在任务中检查变化后的开头。首行完整匹配 `ETX_SESSION_V1`（LF 或 CRLF）时跳过新增等待，保留已经生效的保护期限。恢复协议残留仍须核对本地发送摘要或对端签名。取用回复还须核对会话、请求号、请求摘要和有效期。迟到的已认证回复只允许同一请求号有限重试。

桌面队列所属工程可用空文件 `.private/x11/session/priority-clock.enabled` 启用计时。仅在用户授权后启用。首次任务启动一个本机进程，在共享内存中只保留最新变化的序号和单调时钟时间。空闲时不打开剪切板，不保存历史。撤下开关后进程在下次检查时退出，检查间隔为 10 秒。普通复制从变化时刻起保护 30 秒，再复制重新计时。缺少匹配时间戳时，从首次发现该变化起保守等待 30 秒。

发送前核对剪贴板变化序号。收发结束时只在仍持有本次内容的情况下恢复原内容。遇到不支持的自定义格式时可能在发送前返回错误。通信超时后沿原号查回执或续传。每个请求在等待回包时只写一次，同一通信包只回一次，已认证的旧回包不作为当前答案，按原请求号有限重试。

## 任务与恢复

一条 Worker 同时一个任务，最多五个不同编号。批量委托不是一个原子事务：每项独立校验、占用与回执。已完成提交由私有进度及回执摘要恢复；不确定项不自动重派，查询原请求。未开始项可以续接，不封锁其他编号。

源码上传必须带基线 SHA256，安装保留事务备份与原子校验。冲突时只处理冲突文件，不重装整套通道。不要为解除占用直接删除锁、任务、私有进度或 FSDB 读取记录。

需要远程中止正在运行/排队的任务，或释放超限/断连遗留的 `needs_review` 占位时，使用客户端内建受控命令（执行前均会备份 `state.json` 与 `active.json`，且只影响目标 `request_id`）：

- `python clients/etx_cli.py --operation-id <id> cancel --request-id <req_id> [--lsf-job-id <job_id>]`：吊销共享 `lease.json`，若存在活跃 LSF 作业则 `bkill` 并等待终态确认，确认 Worker 空闲后结算为安全终态并释放槽位。
- `python clients/etx_cli.py --operation-id <id> resolve --request-id <req_id> [--lsf-job-id <job_id>]`：不杀进程；严格核实租约已过期、Worker 空闲且无活跃 LSF 作业后，将 `needs_review` 结算为 `exited` 并释放槽位（若有活跃 LSF 作业则拒绝并报 `LSF_JOB_STILL_ACTIVE`）。

## 跨节点与 FSDB

接收端和 Worker 可选择不同节点，前提是准确安装根、队列和锁目录一致且可访问。锁使用 POSIX 文件锁；站点的 NFS 跨节点锁语义须先做自己的验收。来源环境的五路成功不等于每种 NFS 的竞争与断连行为都通过。

原生模式按精确文件路径保护读取。已停止写入的文件在读锁内检查两秒稳定性，并在结束时复核身份。没有正常结束标记也可读取。可使用任一匹配的空闲 Worker。缺少资源释放证据时保留该路径的读登记，无关文件可继续使用。详见[波形指南](WAVE.md)。

保留在旧外部后端模式的站点仍需核对仿真结束标记，带 Worker 后缀的输出仍由对应编号执行。没有匹配的空闲编号时等待释放，不取消其他任务。

## 双端升级

把 Windows 客户端和实际运行的 ETX 接收端作为一次升级。可以直接委托 AI 执行，已有配置、身份、Worker 和任务继续使用。分享版文件上传的范围由站点配置，端点自身的安装和重载需要站点维护入口。有该入口时，由 AI 代办。否则通过首次安装时获准的文件传递方式交接完整发布包一次，由可操作 ETX 安装目录的一方完成第 2、3 步。

1. 在目标版本的 Windows 源码目录运行 `python scripts/build_release.py --check` 和 `python scripts/build_release.py`，生成 `.work/dist/etx-clipboard-bridge-<版本>.zip` 及 SHA256 文件。将同一份包用于两端。等当前收发和安装事务结束，再备份两端将替换的公开文件和发布清单。
2. 用发布包更新两个现有安装目录中的公开文件，最后更新 `config/release.json`。保留 `.private/`、运行状态目录及原 Worker 进程。两端各运行一次 `python scripts/build_release.py --check` 校验安装文件，Linux 使用 `python3`。
3. 在原图形 ETX 的安装目录执行 `python3 scripts/start.py endpoint --reload`。0.5.2 会检查正在运行的版本和控制文件。仅接收器需要更新时复用 supervisor。旧版 supervisor 升级或波形控制文件变化时，核对进程身份和启动参数，先让原 supervisor 等接收器正常退出，再启动新一代并核对心跳。该过程保留队列、密钥和 Worker，并会短暂中断收发。请在无在途请求的维护窗口执行。普通 `endpoint` 遇到旧进程会提示 `upgrade_reload_required`。
4. AI 在 Windows 的安装目录执行 `python scripts/start.py verify`，使用现有配对向运行中的接收器核实版本及发布清单 SHA256。看到 `"state": "verified"` 后，用一小段普通文字检查双向粘贴，并按[安装指南第 5 节](QUICKSTART.md)用离线剪切板回读一个已授权的小文本文件，核对 SHA256。

`upgrade_reload_required` 表示磁盘版本和运行中的接收端版本不同。`upgrade_incomplete` 表示 Windows 收到的接收端版本缺失或发布清单不一致。核对两个安装目录及接收端重载结果后重新验证。升级中断时保留原任务号和回执。需要回退时，恢复两端各自的备份和旧发布清单，再按目标版本支持的方式重载接收端。

### 从 0.2.0 升级到 0.3.0

0.3.0 开始绑定回包和实际发送的请求，Windows 客户端与 ETX 接收端都需要更新。若目标版本就是 0.3.0，第 3 步使用站点现有维护方式重载接收端，第 4 步用同版 Windows 客户端做一次只读回读。0.3.1 才提供上述两个命令。

## 升级文件能力时保留现有 Worker

0.2.0 增加 256 MiB UTF-8 文本、分段校验及日志摘录。代码发布、本机测试与某个现有 ETX 端点已完成升级是不同状态；以该端点的 `hello` 能力和实际分块往返验收为准。旧端点仍可处理原大小范围内的文本上传；超出旧范围会明确要求升级。

Worker 和剪贴板接收端是独立进程。这次 Linux 核心只需更新 `etx/session_protocol.py`、`etx/session_files.py`、`etx/session_service.py`；Windows 更新 `local/windows_read_files.py` 和 `clients/etx_cli.py`。**保持现有 Worker 进程及其启动环境，保留配置文件原始字节、身份、安装根、队列、锁、任务号与回执。** 不替换 `worker-runtime/`、`session_jobs.py`、`session_control.py`，不清队列，也不重新执行首次配置步骤。正在执行及以后领取的固定任务仍依赖这些配置和模块的摘要。

建议的维护顺序：

1. 在隔离目录验证候选版本及发布摘要，记录安装前源文件 SHA256、现有配置摘要和接收端/Worker 的进程身份。暂停新的文件安装与提交，等待正在进行的文件事务结束；已派发的仿真可继续执行。
2. 使用已获准的核心维护安装流程，在原安装根内按基线 SHA 校验、备份及原子替换更新上述三个 Linux 文件，顺序为 protocol、files、service。普通 `upload` 受业务文件白名单保护，不能假定它能自更新通道安装目录；没有维护权限时停在已验证补丁，不扩大白名单或另建通道。 公开包还校验完整发布清单：升级公开包时，须同步该版本其他已变化的公开文件及匹配的 `config/release.json`，不能只换三个模块而保留旧摘要。未变化的 Worker/runtime 文件应核对摘要相同并保留原文件。内部现行旧安装布局按其自身维护验收更新三个模块，不可用公开包整目录覆盖、替换启动器或套用不匹配的发布清单。
3. 保留原有 supervisor。先用 `receiver.json` 的进程身份和 `/proc` 中的实际启动参数核对原接收进程，再只向该接收进程发送 SIGTERM，等待它完成当前请求并退出。不要使用宽泛的进程名匹配或终止 Worker。持久接收进程收到 SIGTERM 返回非零，既有 supervisor 将在同一配置、身份和状态目录中拉起新一代接收进程；这是短暂的收发中断，不是 Worker 重启。没有可核实的活跃 supervisor 时，先处理这一缺项，不盲目终止接收端。
4. 接收端就绪后完成原生路径/符号链接检查和多块 UTF-8 合成往返，核对 `hello.max_text_file_bytes=268435456`、`native_log_enabled=true`、原任务回执仍可读取，且 Worker 进程身份和占用未改变。Windows 使用匹配客户端；沿用原业务请求号，配对租约按原机制续接。没有完成这些检查前，不宣称线上升级成功。

失败时保留原请求、配置、任务与占用，只按本次维护备份恢复这三个核心文件，再按同一方式重载接收端。不要通过重跑 case 验证文件通道，也不要为回退重建 Worker。

## 大文本、日志与磁盘占用

单文件和单批文本总量最多 256 MiB，每批最多十个文件，每块最多 256 KiB；流式校验不将整份文件放入内存。默认剪切板单文件入口只读普通 UTF-8 文本，二进制文件和 FSDB 不通过该入口下载。接收端会话存储上限为 2 GiB，仍有文件数配额；不要以删除事务备份或任务记录绕过配额。

日志优先用 `native-log` 取得首错上下文和最后摘要；完整读取经 `SessionReadFiles` 落盘后，分析结束保留关键证据，再用同操作号的 `cleanup-logs` 清理本任务的完整本地日志。该操作先核对归属、长度和 SHA256，清理后在摘要中留下来源信息和已清理状态。待恢复的失败传输可暂存；其他读取方式留下的正文分块回执也应在处理完成后按精确路径清理。

该清理不删除 ETX 原始日志和接收端的不可变传输快照，也不删除源码基线及安装/恢复凭据。日志摘录不会生成完整日志快照；需要完整下载时，要将本地临时日志和远端传输缓存分别计入各自磁盘占用。

## 故障定位

- 遇到 `starting_or_reconnecting`，先用 `python3 -B scripts/ai_install.py audit` 复核同一安装。状态过旧、代次不一致、进程身份不符时不报 ready。不要重建身份或直接删除状态文件。
- `ENDPOINT_NOT_READY_FOR_RELOAD` 或 `ENDPOINT_STILL_STOPPING` 表示需要核实旧进程状态。等待它完成，保留原任务再复查。不要强杀进程。
- `CONFIG_CHANGED_RESTART_REQUIRED` 表示控制文件有波形以外的变更，或旧 supervisor 正在处理已变更的文件。对照备份核实配置和两端版本，不能禁用摘要校验。

- `CONFIGURATION_REQUIRED`：先完成一次私有配置；普通重启不要重新安装。
- `USE_AN_EXISTING_GRAPHICAL_ETX_TERMINAL`：在已经登录的图形 ETX 终端启动，普通 SSH 终端的 DISPLAY 可能为空。
- `ENDPOINT_ACTIVE_ON_OTHER_HOST`：保留现有端点，核对实际归属；不对远端 PID 盲目发信号。
- `ETX_QUEUE_WAIT_TIMEOUT`：请求在本机排队超时，尚未发送。继续时使用原请求。
- `CLIPBOARD_USER_BUSY`：用户复制使本次等待预算用尽。已提交的任务按原 ID 查询。
- `CLIPBOARD_NOT_PLAIN_TEXT`、`CLIPBOARD_FORMAT_NOT_RESTORABLE`：可恢复的文本或位图格式不足，收发保留当前内容。此类错误可能出现在应用自定义格式的剪贴板上。
- `CLIPBOARD_USER_PRIORITY_YIELD`：本地剪贴板 I/O 超时，已退让，按原请求核对回执。
- `PEER_REPLY_BINDING_REQUIRED`：接收端回包缺少 0.3.0 的请求摘要。核对 Windows 与 ETX 两端版本。
- `RELEASE_FILE_CHANGED`：当前文件与发布摘要不符，核对来源；不要关闭校验。
- `PasteClipbrdToXSelection() called too soon.`（Windows → Linux 原生粘贴与桥接器 `hello` 同时失效）：检查图形会话目录的 `etxproxy.log`。OpenText ETX `etxproxy`（已确认影响 12.5.4.9877）在 Windows → Linux 单次剪贴板写入超过 `65,504` 字节（约 64 KiB）时启用 X11 `INCR` 分块传输并置位内部 `PasteToXClientInProgress` 标志；若接收窗口中途退出或未完成读取，且此后 `etxproxy` 不再持有 Selection，所有运行期清零路径都会被门控跳过，导致后续所有 Windows → Linux 粘贴被拒绝。仅停止/重启桥接接收端或对会话执行 Suspend / Resume 无法解除死锁，必须在 ETX Dashboard 中 **Terminate** 当前图形会话并新建会话，再按常规流程重新启动接收端与所需 Worker。为避免复发，Windows → Linux 上传分块应保持默认 32 KiB（封帧后低于 64 KiB），不要调大到 128 KiB / 256 KiB，日常也避免通过 ETX 剪贴板直接粘贴超过 64 KiB 的大段文本。
- 波形版本/许可错误：先查该请求自己的启动诊断，不更换工具版本或清理共享会话来重试。
