# Windows 安装与验证

[中文首页](../README.zh-CN.md) · [English README](../README.md) · [Windows MCP 配置模板](../.mcp.windows.example.json)

适用于支持 stdio 的本地 MCP 客户端。GitHub Actions 在 Windows 和 Linux 上运行离线测试，覆盖安装脚本、MCP 连接、资源查找、路径修复和模拟编辑器。实际 FairyGUI Editor 连接需按下面的步骤在本机验证。

## 1. 准备工具

安装 [FairyGUI Editor](https://www.fairygui.com/)，先手动打开一次目标 `.fairy` 工程并确认可以正常编辑。安装 Git 和 [uv](https://docs.astral.sh/uv/getting-started/installation/)。如果已安装，跳过下面两条命令。

```powershell
winget install --exact --id Git.Git
winget install --exact --id astral-sh.uv
```

新开一个 PowerShell 窗口。以下示例将代码放在 `D:\Tools`，使用 Python 3.12。没有 D 盘可改为当前用户有写入权限的其他目录。仓库和游戏工程分开放置。

```powershell
$env:PYTHONUTF8 = '1'
$Bridge = 'D:\Tools\fgui-agent-bridge'
$Project = 'D:\Game UI\界面\Example.fairy'
$Editor = 'C:\Tools\FairyGUI Editor\FairyGUI-Editor.exe'

git clone https://github.com/jiongboy/fgui-agent-bridge.git "$Bridge"
Set-Location -LiteralPath "$Bridge"
uv sync --frozen --python 3.12
Test-Path -LiteralPath '.\.venv\Scripts\fgui-agent-mcp.exe'
```

将 `$Project` 和 `$Editor` 改成自己的工程文件和实际编辑器可执行文件。已有仓库可跳过克隆，在仓库目录执行同步。最后一条命令应返回 `True`。不需要激活虚拟环境或修改 PowerShell 执行策略。

## 2. 安装工程插件

先预览插件将写入的位置。核对工程后执行带 `--apply` 的命令。

```powershell
uv run --frozen python scripts/sync_to_project.py --project "$Project"
uv run --frozen python scripts/sync_to_project.py --project "$Project" --apply
```

插件应位于 `.fairy` 所在目录的 `plugins\agent-bridge\`。用 `--choose-project` 可以替代 `--project "$Project"` 打开目录选择器。工程中有多个 `.fairy` 文件时请指定文件。保存正在编辑的内容，关闭并重新打开该工程，使编辑器加载插件。建议将工程的 `.agent/` 加入该工程的 Git 忽略列表。

## 3. 验证编辑器响应

在同一个 PowerShell 窗口中运行以下命令。

```powershell
$env:FAIRYGUI_EDITOR_PATH = $Editor
uv run --frozen fgui-agent --project "$Project" status
uv run --frozen fgui-agent --project "$Project" ping
uv run --frozen fgui-agent --project "$Project" project
uv run --frozen fgui-agent --project "$Project" packages
```

请手动打开目标工程并保持运行。Windows 下即使配置了 `--editor`，CLI 和 MCP 也不会在心跳过期、心跳缺失或请求响应慢时启动编辑器。若编辑器在后台暂停，请切回已打开的工程，确认心跳恢复。写操作超时后，先检查操作结果，避免重复执行。

`status` 仅读取本地心跳。请确认 `ping` 收到编辑器回复，`project` 返回正确的工程路径，`packages` 返回实际的包列表。检查版本是否一致。Windows 上可通过 `--editor` 或 `FAIRYGUI_EDITOR_PATH` 指定 exe。若系统已关联 `.fairy`，也可直接手动打开工程。

## 4. 连接 MCP 客户端

把 [Windows 配置模板](../.mcp.windows.example.json) 中的 `fgui` 合并到客户端的 `mcpServers`。将可执行文件、工程、编辑器三处示例路径改为本机绝对路径，保留其他服务。客户端若使用表单或 TOML，分别填写相同的 command、args 和 env。未指定编辑器时，删掉 `--editor` 及其后面的值。

- JSON 推荐写成 `D:/Game UI/界面/Example.fairy`。反斜杠要转义为 `D:\\Game UI\\界面\\Example.fairy`。参数数组里的路径各占一项，无需额外嵌入引号。
- 重启客户端连接，先调用 `fgui_status`、`fgui_ping`、`fgui_get_project`。可用 `fgui_locate_resource` 查询一个已保存的资源。编辑器未启动时，离线资源查询也可以工作。
- 资源查询接受 Windows 路径。FairyGUI 包内目录、`module` 和 XML `fileName` 使用正斜杠，例如 `03_图片/背包/药水.png`。保持工程内的资源路径为相对路径。
- 编辑器工具不要求 Unity 或 Cocos。运行验证需单独配置[受信的本地适配器](adapters.md)，Windows 宿主使用 `platform: "win32"`，构建目标由脚本决定。

## 常见问题

| 现象 | 处理方式 |
| --- | --- |
| 找不到 uv 或 Git | 重开 PowerShell，用 `Get-Command uv, git` 检查安装位置 |
| 客户端启动 MCP 失败 | 检查模板中的程序路径，使用 `.venv/Scripts/fgui-agent-mcp.exe`。仓库移动后重新创建虚拟环境并更新客户端路径 |
| 心跳过期或版本不匹配 | 确认插件安装在目标工程下，再次同步并重开工程。核对编辑器控制台和工程目录下的 `.agent/bridge.log` |
| 中文路径乱码或配置解析失败 | 保存为 UTF-8，检查 PowerShell 和客户端的 `PYTHONUTF8`，以及 JSON 的反斜杠转义 |
| 写入失败 | 确认编辑器和客户端对同一工程目录具有读写权限。重试前先检查目标文件和上次请求结果 |
