# ETX 剪切板桥接器安装指南

在 Windows 和已登录的图形 ETX 桌面之间收发文件。**默认用离线纯剪切板模式 `offline`**，只依赖现有 ETX 的双向文本同步。日常读文件只需接收器，安装验收不启动 Worker、仿真或波形工具。

## AI 执行入口

优先按[AI 安装指南](AI_INSTALL.md)使用非交互命令。下文是分步命令参考，已经完成的步骤直接跳过。两种方式使用相同的身份、接收端和验收规则。

## 可以直接交给 AI 的任务

> 先读仓库根目录的 AGENTS.md 和本指南。检查已有安装，按下表选择流程。只使用离线剪切板，遇到故障保持原通道。先复用现有设置，只询问缺失的站点信息。首次安装只授权读取指定目录，保持上传和波形功能关闭。能代办的步骤直接完成。需要我登录、传包或核对指纹时，把文件名、目标目录和下一条命令一起告诉我。以双端版本核对和一个小文件的 SHA256 回读为验收条件。最后报告版本、请求号和校验结果，不展示文件正文或私密配置。

| 当前状态 | 应执行的步骤 |
| --- | --- |
| Windows 和 ETX 都是空安装目录 | 按 1～5 首次安装 |
| 已有配对，准备更新程序 | 跳到第 6 节双端升级 |
| 只重启了图形 ETX 或机器 | 跳到第 7 节恢复服务 |
| Windows 已有 `.private/x11/session/client.json`，或 Linux 已有 `server-control-online.json` | 保留已有身份。先核对另一端状态，接着未完成的步骤做，避免重新生成配置 |

AI 直接将已知的指纹和 SHA256 赋给对应变量，无需重复询问。全程使用当前用户已有的图形 ETX。不要模拟按键或粘贴通信包。命令均从各自的安装根目录执行。某一步失败就先处理该步，原请求有编号时保留编号。

## 1. 核对环境和输入

**Windows** 使用 PowerShell 5.1、Python 3.10+ 和支持 CMS/OAEP 的 OpenSSL。将公开源码包解压到独立的本机目录，避开云盘同步目录。以下示例目录可以替换。

```powershell
Set-Location -LiteralPath 'D:\proj\etx-clipboard-bridge'
python --version
openssl version
python scripts/build_release.py --check
```

应看到 `checked_files` 为正数，`site_literal_or_secret_matches` 为 `0`。如果没找到 OpenSSL，后文用 `--openssl` 指定本机程序的绝对路径。

**ETX** 在已登录的图形终端里核对账号、解释器和显示环境。确认 Windows 与 ETX 能双向复制一小段普通文本。

```bash
id -un
command -v python3
python3 -c 'import os, sys, tkinter; assert sys.version_info >= (3, 10) and os.environ.get("DISPLAY"); print(sys.executable)'
openssl version
```

将以下示例换成自己的实际信息。安装目录和队列不要放入授权的业务读取目录。选一个已存在、允许回读的非敏感 UTF-8 小文件，建议不超过 1 KiB。

| 需要的信息 | 示例 |
| --- | --- |
| Linux 用户名 | `demo` |
| Linux 安装目录 | `/home/demo/etx-clipboard-bridge` |
| Linux Python 3.10+ 绝对路径 | `/usr/bin/python3` |
| 已授权的项目读取目录 | `/data/demo/project` |
| 验收文件 | `/data/demo/project/README.md` |

## 2. Windows 生成个人安装包

以下为**全新安装**的只读配置。AI 先替换开头的四个值。纯文件站点不需要单独的回归目录。已有 `.private/site.json` 时，配置器会优先使用它，先确认其来源和范围。

```powershell
$LinuxUser = 'demo'
$Install = '/home/demo/etx-clipboard-bridge'
$LinuxPython = '/usr/bin/python3'
$ProjectRoot = '/data/demo/project'

if (Test-Path -LiteralPath '.private') { throw '已有私有配置目录，请先核对现有安装' }
New-Item -ItemType Directory -Path '.private' | Out-Null
$Site = Get-Content -LiteralPath 'config/site.example.json' -Raw -Encoding UTF8 | ConvertFrom-Json
$Site.remote.user = $LinuxUser
$Site.remote.install_root = $Install
$Site.remote.python = $LinuxPython
$Site.remote.project_root = $ProjectRoot
$Site.remote.regression_root = $ProjectRoot
$Site.remote.queue_root = "$Install/.private/queue"
$Site.remote.lock_root = "$Install/.private/locks"
$Site.permissions.read_roots = @($ProjectRoot)
$Site.permissions.write_roots = @()
$Utf8 = [System.Text.UTF8Encoding]::new($false)
[System.IO.File]::WriteAllText("$PWD/.private/setup.json", ($Site | ConvertTo-Json -Depth 8), $Utf8)
python scripts/configure.py windows --site .private/setup.json
if ($LASTEXITCODE -ne 0) { throw 'Windows 配置失败' }
python -c "import hashlib, pathlib; print(hashlib.sha256(pathlib.Path('.private/bootstrap/etx-clipboard-bridge-setup.zip').read_bytes()).hexdigest())"
```

成功时显示 `state=configured`。如果 OpenSSL 不在 PATH，只在配置命令末尾追加 `--openssl '本机 openssl.exe 的完整路径'`。如使用交互配置，注意其默认会把项目目录加入写入范围。

**只交接一个文件** `.private/bootstrap/etx-clipboard-bridge-setup.zip`。通过站点允许的方式，放到上面指定的 Linux 安装目录。它包含个人路径和客户端公钥，严禁公开发布。私钥留在各自机器，禁止发送整个 `.private` 目录。

## 3. ETX 配置并启动接收器

进入刚才放置个人安装包的目录。先比较下面输出的摘要与 Windows 的 SHA256，忽略大小写。两端一致再继续。

```bash
cd /home/demo/etx-clipboard-bridge
sha256sum etx-clipboard-bridge-setup.zip
```

如果第 1 步选用的解释器不叫 `python3`，下列命令全部改用其绝对路径。只在首次安装的干净目录解压。

```bash
umask 077
python3 -m zipfile -e etx-clipboard-bridge-setup.zip .
python3 scripts/build_release.py --check
python3 scripts/configure.py linux
```

保存输出的 `SERVER_FINGERPRINT` 等号右侧 **64 位小写十六进制指纹**。接着在同一个图形 ETX 终端启动服务，并取得验收文件的源摘要。

```bash
python3 scripts/start.py endpoint
sha256sum /data/demo/project/README.md
```

收到 `ready` 后保持 ETX 桌面登录。只向 Windows 端提供已核对的指纹和验收文件摘要，不发送密码、私钥或证书正文。

## 4. Windows 配对并核对版本

仅首次配对时执行前两行。通过可信渠道核对来自本次 ETX 终端的指纹，只填等号右侧内容。

```powershell
$Fingerprint = Read-Host '输入 ETX 端的 SERVER_FINGERPRINT'
python scripts/start.py pair $Fingerprint
python scripts/start.py verify
```

配对应返回 `paired=true`，版本核对应返回 `state=verified`。后者会比较两端版本和发布清单摘要。看到 `upgrade_incomplete` 时先处理版本差异。

## 5. Windows 离线回读验收

首次使用时准备两份私有读取配置。下面将本次验证范围收窄到一个文件。已有配置时直接使用原文件，保留原请求对应的站点、项目及状态目录。

```powershell
$Sample = '/data/demo/project/README.md'
$ReadSite = '.private/read-site.json'
$ReadProject = '.private/read-project.json'
if (-not (Test-Path -LiteralPath $ReadSite)) {
    Copy-Item -LiteralPath 'config/read-site.example.json' -Destination $ReadSite
}
if (-not (Test-Path -LiteralPath $ReadProject)) {
    $Scope = [ordered]@{
        version = 1
        id = 'first-read'
        state_dir = "$PWD/.work/bridge-read"
        read_roots = @()
        read_paths = @($Sample)
    }
    $Utf8 = [System.Text.UTF8Encoding]::new($false)
    [System.IO.File]::WriteAllText("$PWD/$ReadProject", ($Scope | ConvertTo-Json -Depth 5), $Utf8)
}
$BridgeArgs = @('--site', $ReadSite, '--project', $ReadProject)
python etx_bridge.py @BridgeArgs plan $Sample --transport offline
```

`plan` 只检查本地范围和选路。确认 `ok=true`、`transport=clipboard`、`fallback=null` 后做一次真实回读。AI 可直接把第 3 步的摘要填给 `$Expected`。

```powershell
$Expected = Read-Host '输入 ETX 验收文件的 SHA256'
$RequestId = [guid]::NewGuid().ToString('N')
Write-Output "request_id=$RequestId"
$Reply = python etx_bridge.py @BridgeArgs read $Sample --transport offline --timeout-seconds 120 --request-id $RequestId | ConvertFrom-Json
if (-not $Reply.ok) { throw "读取失败 $($Reply.error)  保留请求号 $RequestId" }
$LocalHash = python -c "import hashlib, pathlib, sys; print(hashlib.sha256(pathlib.Path(sys.argv[1]).read_bytes()).hexdigest())" $Reply.local
if ($Reply.request_id -ne $RequestId -or $Reply.transport -ne 'clipboard' -or
    $Reply.sha256 -ne $Expected -or $LocalHash -ne $Expected) { throw '回执或文件摘要不一致' }
$Reply | Select-Object request_id, transport, bytes, sha256, receipt
```

**验收通过**要求版本核对成功、请求号匹配、ETX 源文件与回执及本地文件三份摘要一致。超时或回执不明时，在同一 PowerShell 会话中执行以下命令。若换了终端，先恢复上面的配置参数和原请求号，切勿重新生成编号。

```powershell
python etx_bridge.py @BridgeArgs resume $RequestId
```

日常读取继续使用 `read`。新文件需要同时处于 ETX 的 `permissions.read_roots` 以及项目的 `read_paths` 或 `read_roots` 授权范围内。不要把整个文件系统设为读取根。

## 6. 已安装版本升级

1. 两端使用同一份公开发布包。核对发布包 SHA256，等当前收发和安装事务完成，备份将要替换的文件及 `config/release.json`。保留身份、私有配置、队列和正在运行的任务。
2. 用站点已有维护入口更新两端公开文件，最后替换 `config/release.json`。没有维护入口时，只交接一次公开包。Windows 运行 `python scripts/build_release.py --check`，ETX 运行 `python3 scripts/build_release.py --check`。
3. 在原图形 ETX 终端执行 `python3 scripts/start.py endpoint --reload`。看到 `ready` 后，在 Windows 运行 `python scripts/start.py verify`，再按第 5 节回读。已有配对无需再次执行 `configure` 或 `pair`。
4. 任一端校验失败时停止更新，按备份还原两端原文件及清单，再核对接收器版本。不要通过重新生成摘要来掩盖文件不一致。

## 7. 重启与剪切板保护

ETX 重启后，在原安装目录执行 `python3 scripts/start.py endpoint`，再在 Windows 执行 `python scripts/start.py verify`。只读文件到这里即可。需要仿真或波形查询时，再按本站工具配置启动相应 Worker。

- **任务交接**按完整的 `ETX_SESSION_V1` 首行识别协议帧。协议帧不新增等待，也不会取消用户已经获得的保护。签名、请求绑定和摘要检查照常执行。
- **用户复制**文字或图片后保护 30 秒，再复制重新计时。默认没有空闲监听器，缺少时间戳时从任务首次发现变化起计时。剪切板由用户和通道共用，重要截图和大段文字请先另存，传输后可能无法恢复。
- **按实际复制时间计时**仅在用户明确允许后启用。在 Windows 安装目录创建空文件 `.private/x11/session/priority-clock.enabled`，下次任务自动启动。多个安装共用桌面队列时，只在队列所属工程启用。计时器在内存中只保存最近的变化序号和时间，不打开剪切板。撤下开关后约 10 秒内退出。

## 8. 可选的 Confluence 图文读取

完成常规安装和小文件验收后，按 [AI 交接指南](AI_HANDOFF.md)单独配置授权页面和 ETX 私有凭据。图文读取需要一名空闲 Worker。只使用文件功能时无需配置 Confluence。

## 9. 可选的原生波形查询

默认关闭波形功能。启用前先按[波形组件指南](WAVE.md)暂存本站工具并记录摘要，设置两端的精确文件清单、运行库和预算，完成探测与真实文件查询。已有配对使用指南中的波形专用配置更新命令。保留旧工具目录和私有备份供回退。

## 常见问题

| 提示 | 先检查什么 |
| --- | --- |
| `RELEASE_MANIFEST_OUT_OF_DATE` 或 `RELEASE_FILE_CHANGED` | 确认使用完整且匹配的公开版本，检查文件换行和解压位置 |
| `CONFIGURATION_EXISTS` | 保留原身份，按第 6 或第 7 节操作 |
| `WRONG_LINUX_ACCOUNT` 或 `WRONG_INSTALLATION_DIRECTORY` | 在 ETX 中核对 `id -un` 和 `pwd -P` 与 Windows 填写的值 |
| `ENDPOINT_ACTIVE_ON_OTHER_HOST` | 回到已有端点所在的图形会话，不要强行终止其他端点 |
| `upgrade_reload_required` 或 `upgrade_incomplete` | 核对两个安装目录的发布清单，按第 6 节重载并验证 |
| `PROJECT_READ_SCOPE_REJECTED` | 核对目标文件绝对路径及项目授权范围，避免自动扩权 |
| `CLIPBOARD_READ_UNAVAILABLE` | 本入口只读支持的普通 UTF-8 文本。确认类型、大小和站点配置，保持离线 |
| 长时间没有回执 | 检查桌面双向同步、用户复制保护和接收器状态，保留原请求号续查 |

只有通过版本核对及真实文件验收，才能报告安装完成。还缺现场操作时，说明已完成的步骤和下一项所需输入。
