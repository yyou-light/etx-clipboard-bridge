# 0.5.0 可选波形组件

只需要文件传输或 Confluence 时，请保持默认的 `wave.enabled=false`。本页面向使用 Linux、LSF、xverif 和 Verdi NPI 的站点。所有厂商工具、许可和 xverif 源码均由站点自行提供。桥接器只提交固定的只读任务。

## 1. 选择安装路径

- 新装时先完成[基础安装和小文件验收](QUICKSTART.md)，再按本页启用。也可先在 ETX 暂存工具，直接把第 3 节的完整配置交给首次安装的 `configure.py windows --site`。
- 已有配对时按[升级指南第 6 节](QUICKSTART.md#6-已安装版本升级)更新两端公开文件。保留现有身份、私有配置和队列。未添加 `wave.native` 的站点继续使用旧后端和原来的四条查询上限。旧后端的专用兼容补丁只适用于旧模式。
- 只更新工具时，新旧版本可以共存。先完成正在使用相应工具的任务。在没有在途任务的维护窗口应用配置。保留上一份配置和已安装的工具目录。

在 Windows 和 ETX 公开安装目录分别运行 `python scripts/build_release.py --check`。Linux 命令中的 `python3` 应替换为站点选定的 Python。使用桥接器要求的 Python 3.10 或更高版本，同时满足对应 xverif 的 Python 版本和依赖。用同一个解释器检查 MCP 包的依赖，安装到站点的独立虚拟环境。用户级 site-packages 在查询时关闭。

## 2. 在 Linux 暂存本地工具

运行账户应拥有一个专用的私有目录。登录节点和 LSF 计算节点必须能用相同绝对路径访问桥接器、配置、队列、锁目录、工具库和结果目录。文件系统需要支持 flock、POSIX 文件锁和原子改名。用真实目录，避免符号链接。不要把工具目录放在仓库或项目读写授权根中。

下面的路径仅为示意，请先替换变量。使用可信的、匹配同一版本的 xverif 完整工具树。

```bash
umask 077
STORE=/srv/private/wave-tools
SOURCE=/opt/eda/xverif
python3 scripts/wave_toolchain.py stage --root "$STORE" --source "$SOURCE"
```

已有构建须包含 `tools/xdebug`、`xdebug/xdebug`、`xdebug/libexec/xdebug-engine` 三个可执行文件，以及 xdebug 的 schema、请求示例、xverif_mcp 的源码和包版本元数据。保持原工具树的布局，保留匹配的 xif_agent、xentry、xbit、xloc、xsva 和 xdebug MCP 导入依赖。启动检查会核对实际导入的服务和 xdebug 启动脚本是否位于所选版本目录。程序选取运行所需目录，拒绝链接、缺失项和不安全的权限。输出的 `version` 来自 MCP 包元数据。把返回的 64 位小写十六进制 `release` 记录在私有配置中。每次加载会重新核对文件名、权限及内容。再次暂存相同内容会复用同一目录。

需要构建时，只对可信来源使用以下命令。它在私有临时目录内执行该版本的 Makefile，需要 make、nm、C++ 编译器、NPI 头文件和开发库。站点应依照本地资源政策在允许编译的节点运行。此方式针对提供 `npi-toolchain-check` 和 `all` 目标的 xdebug 源码布局。其他布局请按供应方说明先构建，再运行上面的暂存命令。

```bash
VERDI=/opt/eda/verdi
CXX=/usr/bin/g++
python3 scripts/wave_toolchain.py stage --root "$STORE" --source "$SOURCE" \
  --build --compiler "$CXX" --verdi-home "$VERDI" --jobs 4 --abi auto
```

自动检测依据 `libnpiL1.so` 的接口符号选择 C++ ABI。无法判断时构建停止。确认工具链要求后可以显式选择 `--abi 0` 或 `--abi 1`。切换 Verdi 版本时重新检查 ABI 和动态库。

## 3. 设置站点参数

把两端各自的 `.private/site.json` 复制为 `.private/wave-next.json`。在副本中用 [wave.example.json](../config/wave.example.json) 的完整对象替换顶层 `wave`，再设置 `permissions.wave_fsdbs`。保留其余字段。Linux 私有文件权限为 0600，目录为 0700。两端需使用一致的 Linux 路径、运行参数和文件清单。配置中不填许可证、口令或密钥。

| 字段 | 设置方法 |
| --- | --- |
| `wave.root` 与 `wave.release` | 第 2 节的 STORE 和摘要。程序从 `STORE/releases/<摘要>` 加载 |
| `wave.compatibility_patch` | 原生模式固定为 `none` |
| `wave.native.verdi_home` | Verdi 安装根。应包含 `share/NPI/lib/LINUX64` 下匹配的 libNPI、libnpiL1 和 libvfs |
| `library_dirs` | 需要的 GCC 运行库等绝对目录，按查找顺序给出，最多 16 项 |
| `shm_home` | 可选 Xcelium 根。优先在选定 Verdi 中找 shm2fsdb。缺少时才使用 simvisdbutil 和 vfast 或 vcd2fsdb |
| `open_seconds`、`lsf_seconds` | 普通文件打开和总时限，样例为 110 和 240 秒。总时限含排队和关闭，至少多留 45 秒，最长 7200 秒 |
| `large_bytes`、`large_open_seconds`、`large_lsf_seconds` | 按有效 FSDB 字节数分档。样例从 1 GiB 起使用 600 和 900 秒，单文件最高 16 GiB |
| `idle_seconds` | 0 表示每次批量查询后关闭。1 到 300 秒可在同一直接读取的文件上复用会话，会占用该 Worker 和许可。可先试 60 秒 |
| `remote.eda_bin`、`remote.lsf_queue` | bsub 所在目录或已加载的 PATH，以及站点队列名。要求支持阻塞提交 bsub -K 和标准 Job ID 回执 |
| `permissions.wave_fsdbs` | 只列 `remote.regression_root` 下已授权的精确 .fsdb 文件或 .shm 目录，最多 64 条。不要填通配符或上级目录 |

例子中假设结果根为 `/srv/results`。普通读取根、上传范围和波形清单分别授权。SHM 只处理普通的 .dsn 和 .trn 成员。带伴随文件的 FSDB 会先复制并校验，单次快照合计上限 32 GiB。预留足够的私有存储空间。转换缓存保存在队列的 `shm-cache` 下，只在相同源身份和相同工具配置下复用。

```json
["/srv/results/run/waves.fsdb", "/srv/results/other/trace.shm"]
```

在 ETX 目录执行下列命令。运行账户须能读取获准文件并通过已有环境取得许可证。请在与 Worker 相同的环境检查。

```bash
chmod 600 .private/wave-next.json
python3 scripts/wave_toolchain.py apply --site .private/wave-next.json
python3 scripts/wave_toolchain.py check
python3 scripts/start.py endpoint --reload
```

在 Windows 目录执行以下命令。检查两端输出的配置摘要 `wave_native` 一致。站点切换工具后，按顺序重新启动已经空闲、需要更新配置的前台 Worker。每个编号只启动一次，例如在一个可用的 ETX 终端执行 `python3 scripts/start.py worker work01`。不要打断正在执行的任务。

```powershell
python scripts/wave_toolchain.py apply --site .private/wave-next.json
python scripts/start.py verify
```

`apply` 只接受波形设置与授权文件列表的变化。Linux 同时更新接收器控制配置。私有备份位于 `.private/wave-backups/<返回编号>/`。回退时在两端分别用本机备份的 `site.json` 作为 `apply --site` 输入，随后重载并复核。只切换工具时也可在副本里填回上一个摘要。保留原版本直到真实查询通过。

## 4. 验收与恢复

在 Windows 的安装目录用同一份已配对的传输配置运行探测。探测会使用一个 Worker 和一个 LSF 作业，检查工具、NPI 动态链接和 MCP 工具目录，不打开波形。

```powershell
$Transport = '.private/x11/session/xverif-transport.json'
python clients/xverif_client.py --config $Transport probe
$RequestId = Read-Host 'request_id'
python clients/xverif_client.py --config $Transport result --request-id $RequestId
```

对已获准的已停止写入波形，把下面示例保存到私有目录 `.private/query.json`，替换文件名。先查根，再用实际层级查信号。

```json
{"fsdb":"/srv/results/run/waves.fsdb","queries":[{"action":"scope.roots","args":{}}]}
```

```powershell
python clients/xverif_client.py --config $Transport query --options-file .private/query.json
$RequestId = Read-Host 'request_id'
python clients/xverif_client.py --config $Transport result --request-id $RequestId
```

后续可使用 `scope.list`、`value.at` 和 `signal.changes`。每批最多 16 条，输入最多 16 KiB。每个 value.at 最多 32 个信号和 8 个时间点，整批最多 64 个采样信号。时间要写单位。示例查询项如下。

```json
{"action":"value.at","args":{"signals":["top.clk","top.valid"],"times":["20ns","25ns"],"value_format":"bin"}}
```

- `ready=false` 或通信中断时，沿原请求号再取结果。已有 `provisional` 时可在空闲时限内对同一文件提交新问题。每个会话最多追加 16 批。每批保留独立请求号和摘要，结束后再逐一取最终回执。
- 只有最终 `verified=true` 才通过。核对 `query_ok`、`session_closed`、`resource_release.confirmed` 和 `lsf.terminal_confirmed`。若关闭报错但有可核实的受管进程终止证据，结果可用，仍保留关闭告警。记录 `timings.open_s`、`query_exec_s` 和 `close_s`，分开比较排队和实际执行时间。
- 现场验收应至少包括一次获准文件的层级、定点和变化查询。合成测试不会验证站点许可、工具二进制兼容性或真实大文件速度。
- 文件仍在写入、两秒内身份发生变化或锁冲突时，停止读取。没有 stdout 结束标记也能检查已停止写入的波形。读取结束后再核对源身份。
- 出现 `LSF_TIMEOUT_NEEDS_REVIEW`、作业号缺失或释放未确认时保留该路径的读登记。用原请求的私有 bsub 和 LSF 日志核对作业与进程，交由站点维护者按现有恢复流程处置。不要清空队列或批量删除读登记。
- `WAVE_ABI_OR_NPI_MISMATCH` 时检查工具根、动态库目录和编译器 ABI。NPI 诊断只回传请求匹配的阶段词、长度与摘要。原始日志、私有配置、转换缓存和现场资料均不得上传到公开仓库。
