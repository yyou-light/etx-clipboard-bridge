# 单文件通道路由与回执

**默认只用离线剪切板。** 未指定通道和显式 `--transport offline` 都不会自动切换通道。即使站点保留其他配置，默认规则也相同。

- 先用 `plan` 检查项目范围和离线能力，正常结果为 `transport=clipboard`、`fallback=null`。
- 新任务用 `read` 读取已授权的普通 UTF-8 文本。不支持的文件类型、队列超时或发送失败会返回错误。
- 已有请求保持原有配置和编号，用 `resume` 查询原请求，避免重复发送。命令示例见[安装指南](QUICKSTART.md)。

<details>
<summary>仅当用户明确指定其他通道时展开</summary>

调用项目填写可读范围和结果目录。桥接器的站点配置提供已配对的剪切板和可选的 Runner。

| 场景 | 选路 |
| --- | --- |
| 用户指定通道 | 只用该通道。offline 只用剪切板。 |
| 混合模式下的小文本 | 优先剪切板。已知的长时间退让可在派发前选用 Runner。 |
| 显式混合模式下，已知传输量至少 4 MiB，或 PDF、Office | 优先使用支持该文件的 Runner。 |
| 剪切板回执确认未发送 | 在混合模式中，符合分流条件且 Runner 可用时才切换。 |
| 已发送或发送状态不明 | 沿原通道和请求号用 resume 查询。 |

剪切板收发使用其本机互斥锁。Runner 可同时读取另一份独立文件。两条通道均按已登记的路径校验请求，返回文件长度和 SHA256。Runner 还通过原 GitHub Run 的加密 Artifact 及密文摘要核对结果。

单文件读取由传输端点处理。站点若也部署了可由两路派发的 Terminal Worker，Worker 分配取决于对应的站点队列和项目能力。

[站点和项目配置](CONFIGURATION.md#单文件读取) · [自建 Runner 只读入口](CONFIGURATION.md#自建-runner-只读入口)

</details>
