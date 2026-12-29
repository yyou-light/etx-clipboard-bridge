# 配置

实际配置位于 `.private/site.json`，Linux 由当前账号持有且权限为 `0600`。公共仓库仅提供 `config/site.example.json`。环境变量 `ETX_X11_SITE` 可以显式指定同样受保护的配置文件。

| 字段 | 含义 |
| --- | --- |
| `remote.user` | Linux 账号，启动时核对当前身份 |
| `remote.install_root` | Linux 中本发布包的准确安装根 |
| `remote.project_root` / `regression_root` | 工程工作目录及原生日志/结果根 |
| `remote.queue_root` / `lock_root` | 此实例自己的队列与锁；所有参与者使用一致的配置 |
| `remote.python` / `openssl` | Linux 工具路径，单个程序名或准确路径，不是 Shell 命令 |
| `remote.environment_script` / `lsf_module` | 可选项目环境脚本和 LSF 模块 |
| `remote.lsf_queue` / `target` / `simulator` | 现有 LSF/simmer 适配的队列、target 与输出命名信息 |
| `remote.fsdb_name` | 本 flow 的 FSDB 文件名，默认 `waves.fsdb` |
| `permissions.read_roots` / `write_roots` | 显式文件范围；写范围必须在读范围内，不能为 `/` |
| `permissions.wave_fsdbs` | 已授权且停止写入的 FSDB 精确路径。原生模式另支持精确的 SHM 目录 |
| `wave.enabled` / `root` / `release` | 可选外部后端或原生工具存储根与准确摘要，默认关闭 |
| `wave.native` | 可选原生后端，参见[参数表、安装和回退](WAVE.md)及[配置样例](../config/wave.example.json) |
| `wave.compatibility_patch` | `none` 或已验证的 `time-loop-v1`，不能静默适配未知后端 |
| `monitor_interval_seconds` | 跟进运行任务的默认间隔，当前为 `300` 秒 |

文件范围来自操作者自己的配置，不自动开放整个 NFS 或安装/凭据目录。Linux 账号、路径、工具和波形后端须按自己的站点填写；共享目录可见不代表已有派单权限。

配置文件中的 `simulator` 用于现有输出命名，不代表包已支持所有仿真器。业务执行适配目前沿用 LSF + `simmer`；其他 flow 要单独适配并验收。

Windows 和 Linux 的私钥分别生成，不打入公共发布包。Windows `.private/` ACL 限制到当前身份及 SYSTEM；Linux 配置、身份和队列使用当前用户的私有权限。

原生查询需要站点自行提供 xverif、Verdi、NPI、LSF 和许可。工具目录和版本由站点指定。配置摘要必须匹配，站点验收需核对探测和实际查询回执。

## 单文件读取

默认采用离线纯剪切板模式。按[安装指南第 5 节](QUICKSTART.md)创建两份私有配置，分别指定站点和当前项目。

| 配置 | 填写内容 |
| --- | --- |
| [站点模板](../config/read-site.example.json) | 保留默认值，复用安装目录的 `.private/x11/session/client.json` 和现有配对。 |
| [项目模板](../config/read-project.example.json) | 设置项目 `id`、绝对路径 `state_dir` 和授权目录 `read_roots` 或精确文件 `read_paths`。仅授权单个文件时保留 `read_roots: []`。 |

`plan` 只做本地检查。`read` 返回请求号、本地文件路径、字节数、SHA256 和回执路径。使用原配置和 `resume` 查询已有请求，不会切换其通道。支持普通 UTF-8 文本。默认不自动分流。

<details>
<summary>仅当用户明确指定其他通道时展开</summary>

可显式使用 `--transport hybrid` 或 `--transport runner`。两者都需要按实际用途配置。将私有站点文件的 `runner` 字段从 `null` 替换为含 `repository`、`ref`、`workflow`、`recipient_cert` 及 `recipient_key` 的对象。证书和私钥使用绝对路径。默认从 PATH 查找已登录的 GitHub CLI 和 OpenSSL。

### 自建 Runner 只读入口

Linux Runner 需要 Python 3 和 OpenSSL。使用自己的 GitHub 仓库及 self-hosted Runner。
将 [工作流模板](../templates/runner/etx-secure-read.yml) 放到该仓库的 `.github/workflows/`。
在 Linux Runner 所在站点安装 [读取程序](../templates/runner/secure_read.py)，再按
[Linux 读取配置模板](../templates/runner/secure-read.example.json) 填写准入范围和公钥。

| 配置位置 | 要填的值 |
| --- | --- |
| GitHub 仓库变量 | `ETX_BRIDGE_READ_HELPER` 填 Linux 上读取程序的绝对路径，`ETX_BRIDGE_READ_CONFIG` 填 Linux 私有 JSON 的绝对路径。 `ETX_BRIDGE_READ_RUNNER_LABEL` 可指定自托管 Runner 标签，默认为 `etx-read`。 |
| Linux 私有 JSON | 用当前 Runner 账号持有的 `0600` 文件。设准入目录 `read_roots`、精确文件 `read_paths`、站点 `lock_root` 和接收者**公钥证书** `recipient_cert`。锁目录为当前账号持有的 `0700` 目录。与剪切板服务共用工程时，填同一个源码锁目录。 |
| Windows 站点 JSON | 填自己的仓库、分支、工作流文件名和解密证书及私钥路径。私钥保存在该站点的私有目录。 |

Linux 侧接收单个授权的普通文本或 PDF、Office 文件，验证精确 NFS 路径并持共享读锁。
工作流按原请求号产生 Run，在 GitHub 返回加密结果和密文摘要。本机用原请求 `resume` 回查。
安装和现场确认使用无业务数据的合成文件。站点身份资料和实际授权配置进入用户自己的私有目录。

</details>
