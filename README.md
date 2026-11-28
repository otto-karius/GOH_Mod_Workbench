# GOH Mod Workbench

《战争号令：地狱之门》（*Call to Arms - Gates of Hell: Ostfront*）一站式模组管理、冲突排查与存档诊断工具（Windows 10/11 x64，当前版本 `v1.5.0`）。

## 核心功能

- **模组管理**：本地与创意工坊模组浏览、高级搜索（`id:` / `tag:` / `dep:` / `source:` / `conflict:`）、拖拽调序、依赖拓扑排序、预设管理与模组导入（文件夹 / ZIP / 7z / TAR / RAR）。
- **VFS 冲突审计**：按引擎 *Last Mounted Wins* 规则（列表越靠下优先级越高）扫描原版 `.pak` / `.pat` 与模组覆盖，提供三方文本 Diff。
- **存档与快照**：反查 `.sav` 所需模组及精确来源（区分本地目录与 Workshop ID），应用顺序前自动备份 `options.set` 快照。
- **日志崩溃诊断**：解析 `game.log` 与崩溃日志归类线索，支持脱敏导出与安全备份清理 `shader_cache`。
- **界面与分享**：简体中文 / English 热切换、深浅主题与自定义强调色/背景图、顶栏「分享码」（`GOHMW1` 与旧版兼容）及「❤ 赞赏」入口、5 页设置对话框。

## 安装与使用

### 方式一：Windows 安装程序（推荐）

从 **Releases** 下载 `GOH_Mod_Workbench_v1.5.0_Setup.exe` 直接双击安装：
- 支持 **简体中文 / English** 双语向导，默认单用户免管理员安装，可选桌面快捷方式与标准卸载。
- 配置文件、索引与快照默认存放在 `%APPDATA%\GOHModWorkbench\`，卸载不会删除个人模组预设。

### 方式二：便携免安装版

1. 下载 `GOH_Mod_Workbench_v1.5.0_Portable.zip` 并**完整解压整个文件夹**（保留 `_internal\`，切勿只复制单个 EXE）。
2. 双击 `GOH_Mod_Workbench.exe` 运行；目录内自带 `portable.flag` 时数据会保存在同级 `data\`，删除该文件则改用 `%APPDATA%`。

## 常用快捷键与命令行

| 快捷键 | 功能 | 快捷键 | 功能 |
| --- | --- | --- | --- |
| `F5` | 刷新模组库 | `Ctrl+S` | 应用加载顺序到 `options.set` |
| `Ctrl+F` | 聚焦搜索框 | `Ctrl+↑` / `Ctrl+↓` | 上下调整选中模组优先级 |
| `Ctrl+L` | 聚焦激活列表 | `Delete` / `Ctrl+Shift+C` | 移除选中项 / 清空草稿 |

CLI 入口（打包版将 `goh-mm` 替换为 `GOH_Mod_Workbench_CLI.exe`）：

```powershell
goh-mm status --json
goh-mm preset list
goh-mm preset apply "<预设名>"
goh-mm audit-conflicts --severity critical --json
goh-mm diagnose-log --json
goh-mm launch --preset "<预设名>" --mode steam
```

## 源码开发与打包

环境要求 Python `>= 3.12` 与 `uv`：

```powershell
# 安装依赖并源码启动
uv sync --all-groups
uv run goh-mod-workbench

# 运行静态检查与全量测试
uv run ruff format --check .
uv run ruff check .
uv run ty check src/
uv run pytest -q

# 构建 onedir 与便携压缩包（详见 docs/github-release.md）
uv run python packaging/build_exe.py --portable-zip

# 编译标准安装程序（需本机安装 Inno Setup 6）
uv run python packaging/build_installer.py
```

## 安全机制与署名

- **绝不静默改写与启动**：仅在用户明确点击「应用到游戏」或执行 `preset apply` 时写入 `options.set`，仅在主动点击「启动」或执行 `launch` / 快捷方式时启动游戏；游戏或编辑器运行时自动锁定写操作。
- **署名信息**：界面署名为 **by Otto Karius**，应用图标由原始源图 `assets/branding/otto_karius_1957.jpg` 等比适配生成。
