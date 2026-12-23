# Local workflow adapters · 本地工作流适配器

The editor tools work without a game engine. Runtime and design tools run **your own Python scripts**. The repository includes a [configuration example](fgui-workflows.example.json), no game files or runtime binaries. The local integration was tested with Unity on macOS. Cocos Creator coverage uses a test script only.

1. Copy the example to `fgui-workflows.local.json` in a trusted workspace outside the public checkout. Review every script and dependency. Keep the file and project assets private.
2. Set `project` to the relative path of your `.fairy` file and `engine` to its `projectDescription.type`. Remove unused sections. Paths must stay under the workspace and cannot traverse symlinks.
3. Add `--workflow-root /absolute/path/to/trusted-workspace` to the MCP server arguments, alongside `--project /absolute/path/to/trusted-workspace/ui/Example.fairy`. Restart the client connection and call `fgui_platform_capabilities`.
4. Inspect `runtime[projectType].available` and `designPreset`. Switching projects or changing the declared engine disables mismatched adapters. Availability checks file presence and host platform. A successful run requires both `executed` and `passed`.

The server reads this configuration on each call. Scripts inherit the server's environment and permissions. They run with the workspace as their working directory and the server's Python interpreter. Send diagnostics to stderr and print a single UTF-8 JSON object to stdout. Exit zero to return a report. Reserve nonzero exits for adapter failures. Do not enable this option for untrusted directories.

| Section | Contract |
| --- | --- |
| `verify` | Set `platform` to Python's `sys.platform` (e.g. `darwin`, `linux`, `win32`) and `target` to the build target. `fgui_verify_screen(build=True)` adds `--build`. Return `engine`, `target`, integer `exitCode` and boolean `passed`. Omit `exitCode` and supply `reason` if nothing ran. A mismatch, missing code or nonzero code cannot pass. |
| `design` | With no arguments, compute a read-only preview and return `dryRun: true` and a 64-character lowercase hex `planId`. With `--apply <planId>`, recompute the plan, reject stale or conflicting changes, back up files, apply, then return the same ID and `dryRun: false`. The bridge checks the project heartbeat and result format. The script is responsible for the actual safety checks and backups. |
| `bindings` | Optional code lookup. Supply `file`, `package` and `page`. The bridge locates literal `Part("toolbar.confirm")` calls and reports the source file and line. Dynamic references require separate review. |

Both script sections accept a `requires` list of additional files. A missing dependency disables that adapter. To use a different engine, provide a matching project type, target and verification script. An editor snapshot alone cannot verify a build.

## 中文配置说明

编辑器通用功能不需要运行引擎。运行验证和设计稿导入由项目提供 Python 脚本。仓库只提供[配置模板](fgui-workflows.example.json)。Unity 在 macOS 做过本地实测，Cocos Creator 仅通过测试脚本验证了接口。

1. 将模板复制到仓库外的受信工作区，命名为 `fgui-workflows.local.json`。配置 `project` 相对路径和与工程一致的 `engine`，删除不用的分区。所有路径都必须位于工作区内，禁止符号链接。
2. MCP 启动参数中增加 `--workflow-root /受信工作区绝对路径`，同时将 `--project` 指向配置中的工程。重新连接后用 `fgui_platform_capabilities` 检查当前工程、引擎、平台和可用性。
3. 脚本使用服务端 Python 解释器，在工作区根目录执行。标准输出只写一个 UTF-8 JSON 对象，日志写到标准错误。返回报告时进程退出码为零。脚本异常时使用非零退出码。可用 `requires` 列出额外依赖文件。

- **运行验证**。指定宿主 `platform` 和构建 `target`。请求构建时脚本收到 `--build`。结果须返回匹配的 `engine` 和 `target`，以及实际运行的整数 `exitCode` 和布尔值 `passed`。未运行时省略 `exitCode` 并说明 `reason`。只有 `executed` 和 `passed` 同时为真才算通过。
- **设计导入**。无参数时只预览，返回 `dryRun=true` 和 64 位小写十六进制 `planId`。工程关闭且心跳过期后才可执行。脚本收到 `--apply <planId>` 后必须自行复核计划、拒绝冲突、备份并写入，返回原计划 ID 和 `dryRun=false`。
- **代码定位**。指定文件、包和页面，按 `Part("toolbar.confirm")` 字面量匹配。动态绑定另查。

配置每次调用重新读取。脚本继承服务进程的权限和环境，启用前请审查全部脚本及依赖。请勿把私有配置、游戏资源或运行日志提交到公开仓库。
