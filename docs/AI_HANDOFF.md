# AI 使用桥接器和 Confluence 图文读取

安装、升级或恢复先走[AI 安装指南](AI_INSTALL.md)。用户只要读取文件时无需启用下列组件。

## 可选波形组件

执行已授权的只读波形查询前，按[波形指南](WAVE.md)核对本站配置、精确路径和探测结果。先查询层级，再批量采样。临时结果仍需沿同一请求取最终回执。分别报告数据有效性、关闭状态和资源释放证据。真实日志、波形和站点配置仅保存在本地私有目录。

## Confluence

适用于同版本的 Windows 客户端和 ETX 接收器。Confluence Data Center 读取默认关闭，启用后只通过现有剪切板会话和一名空闲 Worker 回传。ETX 所在网络仍须能够访问获准的 Confluence 站点。没有页面写入、空间搜索或任意附件下载入口。

## 接手时先核对

1. 阅读 [AGENTS.md](../AGENTS.md) 和 [安装指南](QUICKSTART.md)。复用站点、配对、队列和 Worker。已有用户升级时先按[双端升级](OPERATIONS.md#双端升级)备份并核对发布摘要。保留运行中的任务，不为测试重启或清理队列。
2. 确认用户指定的数字页面 ID、ETX 站点的授权范围和当前账号权限。链接含 `pageId` 时先核对站点。仅有短链接或标题时，先取得明确的数字 ID，不猜测、不扩大范围。
3. 在 Windows 安装目录运行 `python scripts/start.py verify`。双端匹配并通过常规小文件验收后，再单独验证 Confluence。文件回读成功只能证明通道可用。
4. 如果有原请求号，先用下方 `resume`。提交回执丢失或结果未就绪时不得新建同一任务。仅在需要新版本、明确要求重新读取或已确认上次终止时启动新读取。

## ETX 端启用

只在 ETX 安装目录配置。站点管理员须允许该账号只读访问相应页面。需要可验证服务器证书的 `/usr/bin/curl`、Python 3.10+、可访问安装目录和队列的空闲 Worker。已有 Worker 在线时直接复用，确需启动时见[日常启动](../README.md#日常启动或-etx-重启后)。

在 ETX 端的 `.private/confluence.json` 保存站点与确切的页面清单。以下均为虚构示例。

```json
{
  "base_url": "https://wiki.example.org/wiki",
  "page_ids": ["123", "456"]
}
```

- `base_url` 使用站点的 HTTPS 根地址，可包含端口和部署路径。根路径部署时省略 `/wiki`。不要加尾部斜杠、查询参数或页面路径。
- `page_ids` 只能包含 1～1000 个互不重复的正整数 ID 字符串。请求没有站点参数，无法临时切换主机。配置变更后重新核对授权范围，旧缓存不会跨范围命中。
- 通过站点认可的凭据管理方式将当前账号的只读个人访问令牌存入 ETX 的 `.private/confluence.pat`，文件只含令牌这一行。无需向 AI 提供令牌。不得放入命令行、Windows、引导包、聊天或版本库。
- 两个文件均须为当前 Linux 账号拥有、权限 `0600`、无链接的普通文件，安装目录与私有目录应在工程读写根之外。可用 `stat -c '%a %U %n' .private/confluence.json .private/confluence.pat` 核对权限和归属，勿打印文件内容。
- 接收器和 Worker 分别核对授权。移走授权配置会关闭后续页面请求及远端结果查询。已存到 Windows 的副本由本地所有者依照站点要求保管。关闭前先处理在途请求。

## Windows 端操作

命令从安装目录执行。下面的 `123` 需替换为获准的页面 ID。

```powershell
python -B -X utf8 clients/confluence_read.py read 123
```

命令返回 JSON。保存 `request_id`，检查 `ok` 与 `ready`。如果尚未完成、回执中断或缺块，使用返回的原请求号续查。

```powershell
python -B -X utf8 clients/confluence_read.py resume <request_id>
```

- `read` 每次都会向站点核对当前版本。加 `--fresh` 可以跳过本地内容缓存。已完成请求的 `resume` 只做本地完整性复核。
- `ready=true` 后，`snapshot` 指向 UTF-8 JSON，正文在 `body.storage.value`。图片清单见 `image_manifest`，图文预览见 `preview`。预览只显示常用文字、表格和本地图片，宏、脚本和外站资源不会执行。以原始快照为准。
- 同页图片按页面、附件 ID、名称、版本、媒体类型和字节数逐项匹配，命中前复核本地 SHA256。正文命中看 `cache_hit`，图片看 `image_cache_hits` 和 `image_count`。重复引用同一图片只取一次。`transfer_bytes` 统计变化的正文快照与新增图片的原始字节，不含元数据、编码及加密开销。
- 本地快照在 `.work/x11/session/<request_id>/`，共享图片在 `.work/x11/confluence/images/`。预览使用相对路径，移动时要保留目录关系。请求材料在 `.private/x11/session/requests/`。这些目录以及 ETX 任务输出均可能包含受限内容，不得上传。
- 向用户汇报请求号、版本、图片命中数、传输字节数、耗时和校验结果。按用户任务提供必要的本地预览链接，勿把正文或完整回执写入公共日志。

## 范围、限制和恢复

只使用固定站点 HTTPS GET，连接超时 5 秒、单次请求最多 15 秒、整次抓取预算 120 秒，禁止跟随重定向。只处理正文 `ac:image` 里的同页 `ri:attachment`，支持 PNG、JPEG、GIF 和 SVG。跨页、同名歧义、内容类型不匹配及抓取期间版本变化均会拒绝交付。外链和正文未引用的附件不会下载。

单次页面或清单响应最多 8 MiB，附件清单最多 100 项。原始快照与编码后的增量包分别不得超过 16 MiB。增量包不超过 110 KiB 时随回执返回，其余按 192 KiB 分块，按原请求号和摘要校验。达到 4 MiB 也继续走剪切板，超出上限会返回错误。

| 提示或状态 | 处理方法 |
| --- | --- |
| `CONFLUENCE_DISABLED` | 检查接收器版本、ETX 私有配置、文件归属和权限、读写根重叠情况。默认安装不会启用该能力 |
| `CONFLUENCE_SCOPE_REJECTED` | 确认页面在授权清单中，且派单后策略未改变。不要自动扩大权限 |
| `CONFLUENCE_INSTALLATION_MISMATCH` | 核对安装根及两端发布清单，按升级流程修复版本差异 |
| `NO_MATCHING_IDLE_WORKER` | 等待已有 Worker 空闲或使用获准的空闲编号，原号续查 |
| `CONFLUENCE_HTTP_401` / `CONFLUENCE_HTTP_403` | 由凭据所有者核实凭据有效期与页面权限，不打印令牌 |
| `dispatch_uncertain` 或 `submitted` | 用原号查询。结果仍不明时保留原号和错误，核对该任务的登记与回执 |
| `CONFLUENCE_PART_PENDING` | 用原号续取缺失或损坏的块。已校验的块可复用 |
| `CONFLUENCE_SNAPSHOT_CHANGED` | 当前快照无法交付。确认原任务已结束后重新读取稳定版本 |

## 维护和验收

Windows 客户端入口为 [confluence_read.py](../clients/confluence_read.py)，缓存和预览在 [confluence_images.py](../clients/confluence_images.py)。固定 Worker 任务与授权在 [confluence.py](../etx/confluence.py)，派单及结果检查在 [session_control.py](../etx/session_control.py)。任务使用原有签名命令和加密会话，读取模块摘要随启动参数绑定。

从仓库根目录执行以下离线检查。修改发布文件后先运行 `python scripts/build_release.py` 更新清单。只将明确列入发布清单的源码、测试和文档提交到仓库。

```powershell
python scripts/build_release.py --check
python -B -m unittest discover -s tests -p "test_confluence.py" -v
python -B -m unittest discover -s tests -v
```

自动测试使用合成页面和模拟 HTTP，应与现场验收区分。站点启用后，用明确获准的含图页面执行首次读取和一次普通复读。核对标题、版本、正文 SHA256、图片数及逐图 SHA256，检查预览中的相对路径。内容未变时第二次应命中正文和全部图片，`transfer_bytes=0`。复读仍需请求版本和回执。没有完成这一步前，不能报告该站点已验收。

[更新日志](../CHANGELOG.md) · [版本与验收基线](BASELINE.md)
