# 给安装 AI 的执行指南

从用户的目标和当前目录开始。默认只安装双端桥接器、配置获准目录的读取权限并验收。用户明确要求的可选组件单独处理。不要让用户逐条执行本页命令，也不要要求用户手填 JSON。

## 先识别现状

1. 先读根目录的 [AGENTS.md](../AGENTS.md)。区分用户的原安装目录与刚下载的源码目录。优先从已有项目配置、既往回执或用户给的安装位置定位原目录。下载副本显示空目录，不能据此认定用户从未安装过。
2. 需要下载时，从本仓库 Releases 选择用户指定版本，未指定时选最新稳定版。下载同版本的 `etx-clipboard-bridge-<版本>.zip` 和同名 `.sha256`，核对文件名和摘要后解压到独立的本机目录。避免覆盖旧目录、工作盘同步目录和私有状态。已有源码副本时可直接核对发布清单。
3. 从安装根执行下面的只读检查。Windows 使用 PowerShell 和 Python 3.10+，Linux 使用图形 ETX 中的 Python 3.10+。安装命令的 `python` 或 `python3` 均应替换为选定的解释器。0.5.0 及更早版本没有这个脚本，对旧目录执行原版的 `scripts/build_release.py --check`，先走[双端升级](OPERATIONS.md#双端升级)。

```powershell
python -B scripts/ai_install.py inspect
```

```bash
python3 -B scripts/ai_install.py inspect
```

每次只执行当前一侧的命令。结果是一行 JSON。先检查进程退出码和 `ok`，再按 `next_action` 走。检查不访问剪切板、不查询 Worker、不打印站点路径。不要把 `ok=true` 当成已经配对或验收通过。

| next_action | AI 下一步 |
| --- | --- |
| `resolve_prerequisites` | 按 `missing` 补齐环境。Windows 自动查找 PATH 和 Git 安装中的 OpenSSL，可用 `--openssl` 指定可信路径。Linux 确认用户已登录图形桌面且有 tkinter 和 DISPLAY。修复后复查 |
| `prepare` | 仅对确认是全新安装的 Windows 目录生成个人包 |
| `await_bundle` | Linux 尚缺启动材料。未配置时只交接一次 Windows 生成的个人包 |
| `receive` | 确认包来源与摘要后，在 Linux 配置接收端 |
| `handoff_or_pair` | Windows 已有身份和个人包。核对 ETX 端进度，已交接则继续配对，切勿重新生成 |
| `check_peer` | 已有客户端但缺少对端证书和个人包。先找原交接材料与对端状态，保留身份 |
| `verify_or_start` | Linux 已配置。已有接收器时先从 Windows 验证，确认服务未运行再按第 7 节恢复 |
| `verify` | Windows 已保存对端证书，先运行 `python -B scripts/start.py verify` 确认实际在线版本。升级或安装验收时再回读 |
| `review_partial` | 检测到残留配置、身份不全或两端目录混用。核对原目录和备份，从最后成功步骤继续。不删目录、不覆盖身份、不自动配对 |

Linux 关注 `private_directory_action`。如果父目录有 setgid，单独使用 `umask 077` 仍可能产生 2700。遇到 `normalize_new_setgid` 可以继续首次安装，脚本仅把自己新建的 2700 私有目录改为 0700。遇到 `review_existing` 时核实已有私有目录的属主、模式和链接。不得递归修改家目录、项目或共享目录，不删除旧身份。

若发现 `RELEASE_FILE_CHANGED`，检查发布文件、换行和清单，使用原包修复。禁止直接重建该目录的摘要来消除报错。日常重启只用[重启流程](QUICKSTART.md#7-重启与剪切板保护)，不要重复执行首次安装。

## 新装时只补齐缺失输入

从已授权的上下文读取账号、Linux 安装目录、Linux Python 绝对路径、获准读取的项目根和一个非敏感 UTF-8 小文件。若有可用的 ETX 操作入口，使用 `id -un`、`pwd -P`、`command -v python3` 核对。不要用 Windows 账号推断 Linux 账号。没有入口时一次询问缺失的值。凭据、私钥、许可证和文件正文不进入对话。

选择 1 至 1024 字节的普通文本，禁止链接、密钥、日志大文件和波形。安装目录、队列与锁目录应在项目读取根和回归根之外。回归目录与项目不同且已知时单独传入 `--results`，它只设置结果位置，不增加读取权限。

### Windows 生成一次个人包

AI 把下列变量绑定到已核实的值。不要把空变量或示例目录用作实际参数。保留返回的相对文件名与 SHA256。只读安装不会打开上传或波形，也不会自动启动仿真。

```powershell
$Prepare = @('prepare', '--user', $LinuxUser, '--install-root', $Install,
             '--python', $LinuxPython, '--read-root', $ReadRoot)
if ($Results) { $Prepare += @('--results', $Results) }
python -B scripts/ai_install.py @Prepare
```

返回 `state=handoff_or_pair` 后，只通过站点允许的方式将 `.private/bootstrap/etx-clipboard-bridge-setup.zip` 交给对应用户的 ETX 安装目录。个人包包含路径设置和客户端公钥。绝不公开发布、上传到公共仓库或发送整个 `.private` 目录。

### ETX 配置与启动

优先通过已有授权的安装入口完成。用户需要亲自登录或传包时，只交代这次缺少的动作、目标目录和校验信息。若只有用户能操作 ETX 终端，AI 用真实的、正确转义的值生成可直接执行的一段命令。不要模拟按键，不要要求用户填写变量。下例中的 `INSTALL`、`LINUX_PYTHON`、`BUNDLE_SHA256`、`SAMPLE` 均由 AI 填好。首次解压前确认目标目录只有个人安装包。

```bash
(
  set -eu
  umask 077
  cd -- "$INSTALL"
  package=etx-clipboard-bridge-setup.zip
  printf '%s  %s\n' "$BUNDLE_SHA256" "$package" | sha256sum -c -
  test -z "$(find . -mindepth 1 -maxdepth 1 ! -name "$package" -print -quit)"
  "$LINUX_PYTHON" -B -m zipfile -e "$package" .
  "$LINUX_PYTHON" -B scripts/ai_install.py inspect
  "$LINUX_PYTHON" -B scripts/ai_install.py receive --sample "$SAMPLE"
  "$LINUX_PYTHON" -B scripts/start.py endpoint
)
```

`receive` 再次核对图形环境、引导配置、账号、安装位置和样本范围，返回 `server_fingerprint` 和 `sample_sha256`。这两个值仅用于配对和验收。待接收器返回 `ready`，保持图形桌面在线。若此前已解压，从 `inspect` 接续。若已返回 `configured`，启动失败只处理启动步骤。若错过首次输出，在可信 ETX 终端从原证书恢复指纹并重新核对同一样本，无需重新生成身份。

```bash
openssl x509 -in .private/identity/server.pem -fingerprint -sha256 -noout
sha256sum -- "$SAMPLE"
```

只取证书输出中等号右边的十六进制摘要，去掉分隔符并转成小写，确认正好 64 位。不要从未验证的配对响应中取指纹。

### Windows 配对、验收、断点恢复

只在首次配对且已从可信渠道取得指纹时运行下面的配对命令。成功应返回 `paired=true`。已有对端证书时跳过本步，指纹冲突先核实身份。

```powershell
python -B scripts/start.py pair $Fingerprint
```

由 AI 保存原始样本绝对路径、ETX 源摘要、版本和请求号。每次全新验收只生成一次编号，发送前先记录。这里的 `$Expected` 是样本摘要，和个人包摘要、证书指纹不同。

```powershell
$RequestId = [guid]::NewGuid().ToString('N')
$Check = @('accept', '--sample', $Sample, '--sha256', $Expected, '--request-id', $RequestId)
Write-Output "request_id=$RequestId"
python -B scripts/ai_install.py @Check
```

- `accept` 核对运行中的双端版本和发布清单，只沿离线剪切板读取这一个样本。要求源、回执和本地内容三份摘要一致。只在 `state=accepted` 且 `verified=true` 时报告基础安装成功，给出版本、请求号、字节数和摘要。不会永久增加项目读取范围。
- 中断后沿用同一请求号和参数，检查 `.work/bridge-read/install-check/<请求号>/request.json`。有原记录时运行 `python -B scripts/ai_install.py @Check --resume`。若原进程仍在工作，等它结束。未建立读记录时先处理配对或版本错误，确认尚未发送才沿用同号执行原命令。身份、样本或校验冲突时不要重新发起读取。
- `UPGRADE_INCOMPLETE` 表示两端版本或发布清单不一致。按[运维指南](OPERATIONS.md#双端升级)备份和更新两端，保留身份与任务，再重载原接收器。升级不交接个人安装包。

## 统一验收

0.5.2 起，在两侧的实际安装根分别运行下面的命令。默认仅检查本地，Linux 不加载厂商程序，Windows 不发起配对或派单。命令输出 JSON，`ok` 表示检查命令执行成功。未检查的项目保留 `not_checked`。不要把它当成失败或通过。

```bash
python3 -B scripts/ai_install.py audit
```

```powershell
python -B scripts/ai_install.py audit
```

- Linux 启动仍用 `python3 -B scripts/start.py endpoint`。前 45 秒未就绪会继续检查原进程，最多再检查约 135 秒。若返回 `starting_or_reconnecting`，只用 audit 复核。要求 `receiver=ready`，由同一代进程、近期心跳及匹配的发布版本和波形配置共同确定。
- 需要启动 Worker 时，确认编号空闲，在独立的 ETX 前台终端运行 `python3 -B scripts/start.py worker work01` 并保持终端在线。在另一终端运行 `python3 -B scripts/ai_install.py audit --worker work01`。这是一次本地登记检查，`idle` 或 `busy` 表示看到新鲜心跳。只有 idle 可接新任务。不要因此启动仿真。
- Linux 已启用波形且允许检查真实工具时，可追加 `--check-linkage`。要求 `npi=linked`。链接成功仍需要计算节点上的实际探测。
- Windows 的 `pairing=peer_saved` 仅表示已保存对端证书。经授权使用 `audit --online` 发送一次 hello，检查在线发布版本和原生波形配置。基础安装验收仍需前面的 `accept`，核对小文件的三份摘要。
- Windows 原生波形配置和文件清单就绪后，audit 会实际启动本地 stdio 并检查目录。即使尚未配对也可独立诊断。只有 `local_mcp=local_mcp_ready` 表示本地通过，宿主注册单独核对。正式的 `mcp-check` 保留配对前提。

已经按[波形指南](WAVE.md#4-验收与恢复)取得探测和实际查询的两个最终结果后，AI 使用原始请求号执行下列命令。缺回执时先按原号取结果，不重复派单。

```powershell
python -B scripts/ai_install.py audit --online --probe-id $ProbeId --wave-id $WaveId
```

`backend` 和 `waveform` 分别核对本地保存的最终回执。要求请求类别、编号、缓存摘要、原生配置、对端证书和发布清单一致。旧版本缺少这些凭据时保留原结果，不能计入本次验收。只有在线版本匹配、本地 MCP 通过、两项均为 `verified_receipt` 时，本命令才返回 `verified=true`。这说明该安装有匹配的历史成功回执，不保证许可证此刻可用。Linux 本地检查和只安装文件通道均按分项判断，无需启用波形。

## 验收后如何工作

| 用户意图 | AI 应执行的动作 |
| --- | --- |
| 读取指定文件 | 复用已有读取配置。首次使用按[第 5 节](QUICKSTART.md#5-windows-离线回读验收)由 AI 为获准文件建立最小范围，再用 `etx_bridge.py` 的 `plan`、`read`、`resume`。基础验收用的范围不会代替日常项目配置 |
| 检查已有仿真报错 | 用已核实的请求号和精确日志路径。优先取首错和结束摘要，不重跑仿真 |
| 启用波形查询 | 按[波形组件指南](WAVE.md)检测、安装、回退和验收。MCP 注册单独授权。只有查询请求才用 Worker |
| 读取 Confluence | 先核对[站点配置和授权页面](AI_HANDOFF.md#etx-端启用)，中断后沿原请求恢复 |
| 上传修改或启动仿真 | 只有用户明确要求且站点允许时才进入[业务操作流程](OPERATIONS.md)。基础安装不授予这类权限 |

向用户交付时区分已完成、未启用和仍需现场确认的内容。若无法完成，明确已保存的阶段、缺少的条件和恢复动作。不要把脚本自检、离线测试、MCP 工具发现或成功派单当成真实查询已经通过。
