# GOH Mod Workbench

**简体中文** | [English](README.en.md)

**GOH Mod Workbench** 是《战争号令：地狱之门》（*Call to Arms - Gates of Hell: Ostfront*）的 Windows 一站式**模组管理器**、加载顺序编辑器、预设管理、VFS 冲突排查、存档反查、崩溃诊断与开发工作台。

> **English summary:** All-in-one **Mod Manager** and **Mod Workbench** for ***Call to Arms - Gates of Hell: Ostfront*** on Windows 10/11 x64 — featuring load order sorting, presets & share codes, Last Mounted Wins + `{delete}` VFS conflict detection with 3-way diff, `.sav` mod token checking, `game.log` / minidump crash diagnostics, and an optional developer workbench. See [README.en.md](README.en.md) for the full English guide.

- 目标平台：Windows 10/11 x64（v2.0.3）。
- 发布形式：PyInstaller `onedir` 便携包与 Inno Setup 安装程序包（`Setup.exe`）。
- 界面：默认简体中文，支持 English 运行时热切换；提供 Tactical Dark、Clean Light 和跟随系统主题；支持设置页检查 GitHub Releases 更新。
- 核心能力：多顶层块 `{delete}` Mod 解析与异常目录告警、Last Mounted Wins + `{delete}` 抹除冲突解读、分层异步 Mod 静态检查、`.sav` 存档反查、日志真实挂载对比与崩溃诊断。
- 启动原则：程序初始化、扫描、导入预检、索引、诊断和测试都不会自动启动游戏。游戏只会在用户明确点击启动按钮、执行 `launch` CLI 或打开自己创建的快捷方式时启动。

[下载最新版本](https://github.com/otto-karius/GOH_Mod_Workbench/releases/latest) · [v2.0.3 更新与迁移说明](docs/releases/v2.0.3.md)

## 品牌署名

界面品牌署名为 **by Otto Karius**。应用图标基于用户提供的 `goh_workbench.png`，仅进行确定性的等比缩放、透明方形留边和多尺寸格式适配；原始 PNG 完整保留在 `assets/branding/goh_workbench.png`，不裁切主体、不重绘、不改写原始文件。

## 安装与启动

### 解压完整发布文件夹

取得 `onedir` 发布包后，请解压整个文件夹，例如：

```text
GOH_Mod_Workbench\
├─ GOH_Mod_Workbench.exe
├─ README.md
├─ build-manifest.json
├─ _internal\
│  ├─ assets\
│  │  └─ icons\
│  │     ├─ app.ico
│  │     └─ app.svg
│  ├─ goh_mm\
│  │  └─ i18n\
│  │     └─ locales\
│  │        ├─ zh_CN.json
│  │        └─ en_US.json
│  ├─ PySide6\
│  ├─ qtawesome\
│  ├─ Python/Qt DLL
│  ├─ Qt 插件
│  └─ qtawesome 字体
└─ data\                         ← 仅便携模式运行时创建
```

发布包根目录**不应包含** `assets\` 或 `locales\`；实际图标和本地化资源在 `_internal\assets\` 和 `_internal\goh_mm\i18n\locales\`。`build-manifest.json` 由构建器放在根目录，`README.md` 是当前中文手册。不要寻找或手工创建根级 `assets`/`locales`。

必须保留 `GOH_Mod_Workbench.exe`、`README.md`、`build-manifest.json` 和完整 `_internal\`。不要只复制 `GOH_Mod_Workbench.exe`，也不要直接在 ZIP 预览窗口中运行。若缺少 `_internal`、Qt `platforms` 插件、本地化 JSON、图标或随附 DLL，程序可能无法启动或显示资源缺失。

建议解压到当前用户可写的普通目录，例如：

```text
C:\Users\<用户名>\Apps\GOH_Mod_Workbench\
```

若把所有文件解压到 `Program Files` 等受保护目录，默认 `%APPDATA%` 模式通常仍可用于用户数据；便携模式会尝试写入 EXE 同级的 `data\`，该目录必须可写。

### 应用数据位置

正常模式下，程序数据默认位于：

```text
%APPDATA%\GOHModWorkbench\
├─ config.json
├─ vfs_index.sqlite3
├─ snapshots\
├─ thumbs_cache\
└─ logs\
```

`APPDATA` 不可用时，程序可能按环境回退到 `LOCALAPPDATA` 或当前用户目录。迁移数据和排错时，应以“设置”页面实际显示的数据路径为准。

### 便携模式

1. 退出 GOH Mod Workbench。
2. 在 `GOH_Mod_Workbench.exe` 同级新建一个空文件，文件名必须为：

   ```text
   portable.flag
   ```

3. 重新启动程序。
4. 程序将使用 EXE 同级的 `data\`，例如：

   ```text
   GOH_Mod_Workbench\
   ├─ GOH_Mod_Workbench.exe
   ├─ portable.flag
   └─ data\
      ├─ config.json
      ├─ vfs_index.sqlite3
      ├─ snapshots\
      ├─ thumbs_cache\
      └─ logs\
   ```

普通模式与便携模式的数据目录不同。切换模式不会自动搬运原数据；请先退出程序并备份整个应用数据目录，再按需复制。

**权限处理原则：** 程序不会自动修改 NTFS ACL，也不会静默切换用户数据位置。若目录不可写，请将完整程序文件夹移到当前用户可写的位置，或在可写目录使用 `portable.flag`。不要通过修改 ACL、强制管理员运行或关闭系统安全软件来绕过权限问题。

### 首次运行

1. 启动 `GOH_Mod_Workbench.exe`。
2. 让程序自动探测 Steam AppID `400750`、游戏、Workshop 和 GoH 文档/Profile；也可在“设置”中手动选择路径。
3. 选择在线 Profile 或 `offline` Profile。顶栏会显示游戏版本、进程状态和当前草稿概况。
4. 在“模组”页整理加载顺序。修改首先进入草稿；只有用户明确点击“应用到游戏”才写入 `options.set`。
5. 需要换机时，优先备份整个 `GOHModWorkbench` 数据目录或便携 `data\` 目录。

## 推荐工作流

1. 使用 `F5` 刷新模组库，确认游戏、Workshop 和当前 Profile 路径。
2. 从“全部 / 本地 / 工坊”来源页签筛选模组，必要时使用高级搜索。
3. 双击模组或点击箭头加入激活列表，检查前置依赖、版本兼容、非法目录和高重叠提示。
4. 使用“一键拓扑排序”整理依赖顺序；越靠下的模组越后挂载，优先级越高。
5. 保存为预设，或明确点击“应用到游戏”。
6. 写入前程序创建快照并检查游戏/编辑器进程；成功后可用冲突、存档和诊断页继续只读检查。
7. 只有需要游玩时，才由用户明确点击“启动”或执行 `launch` CLI/快捷方式。

## 默认四页，开发者模式开启第五页

默认显示模组、冲突、存档和诊断。开启开发者模式后可离线打包。选择 0 输出 PAK，正整数 N 输出带 .patch 的 N.pat。输入目录只放准备分发的内容，增量由作者选择。输出位于工作台数据目录 builds，重复目标拒绝覆盖。

冲突页支持托管补丁 zz_workbench_patch。未解决冲突禁止提交，工作台只管理有有效归属记录和补丁标记的目录。

| 页面 | 主要用途 | 安全边界 |
| --- | --- | --- |
| 模组 | 浏览本地/Workshop 模组，搜索和筛选，编辑激活草稿，依赖检查，预设管理，应用到游戏。 | 增删、调序、拓扑排序和套用预设主要修改草稿；“应用到游戏”才写 `options.set`。 |
| 冲突 | 构建并查询 VFS 索引，按文件或按模组查看 Winner/Loser、覆盖原版、严重度和三方 Diff。 | `.pak`、`.pat`、散文件只读；调序反转只改草稿。 |
| 存档 | 读取当前 Profile 的 `campaign/*.sav`、`save/*.sav`，反查存档绑定 Mod；查看和恢复 `options.set` 快照。 | `.sav` 不会被自动改写；快照只针对 `options.set`，不是存档备份。 |
| 诊断 | 汇总运行环境、`game.log`、minidump 候选线索和着色器缓存状态。 | 日志关键词只作为候选证据；仅支持离线备份。 |
| 开发者工作台 | 源码到游戏 `mods/<id>` 的安全同步、Mod 静态体检、原版 VFS 检索/预览/导出。 | 默认隐藏，需开启开发者模式；同步、导入、备份缓存等写操作受进程锁与明确确认保护。 |

### 模组页

- 左侧是可用模组库，显示来源、版本状态、冲突角标、缩略图和详情。
- 中间箭头或双击将模组追加到草稿；右侧激活列表支持拖拽、`Ctrl+↑`、`Ctrl+↓` 和 `Delete`。
- “一键拓扑排序”按依赖关系稳定排序；缺失、倒置或循环依赖不会被伪装成排序成功。
- 预设支持保存、另存、删除、载入草稿、分享码和快捷方式。载入预设只替换草稿，不自动应用到游戏。
- 非法目录名、重复 Mod token、本地/Workshop 高重叠和游戏进程运行锁会用横幅或状态提示。

### 冲突页

- “按冲突文件”列出逻辑路径、最终生效方 Winner、被覆盖方 Loser 和是否覆盖原版。
- “按模组矩阵”显示某模组覆盖了谁、又被谁覆盖。
- 严重度分为 Critical、High、Medium、Low；零、未分析、过期和失败是不同状态，界面不会用未完成结果冒充“零冲突”。
- 可将某个 Loser 移到 Winner 下方以反转覆盖，但该操作只修改内存草稿。

### 存档页

- 读取 `.sav` 内 `status` 的游戏版本、阵营、战区、时间和精确 Mod token。
- 显示“可直接读档 / 顺序不同 / 有未激活项 / 缺失或来源不匹配”等状态。
- 可将完整存档加载顺序套用到草稿；缺失项不会被悄悄替换或删除。
- 快照列表显示原因、模组数、备注和快照 ID；恢复前会再保护当前 `options.set`，恢复结果不是对 `.sav` 本身回滚。

### 诊断页

- 按 Critical、Warning、Noise 分组展示 `game.log` 和最近崩溃日志的规则命中。
- 可疑 Mod、存档和冲突关联通过当前 VFS/Profile 信息提供候选导航。
- 可打开日志目录、刷新诊断并导出已脱敏用户名的 JSON 报告。
- 离线备份 shader_cache 会校验副本，原缓存保持不变。游戏或编辑器运行时拒绝执行。

### 开发者工作台

开发者页在设置中开启“开发者模式”后显示，包含：

1. **源码同步**：显示新增、修改、删除、文件大小变化和 SHA-256；同步前完整备份当前 `mods/<id>`，只处理该目标，不碰其他 Mod。
2. **静态体检**：检查 `mod.info`、目录名、高危全局覆盖、PO 文本、可选 `msgfmt --check`、`inf_*.set` 的 `r(...)`/`rm(...)` 和阵营槽位候选。
3. **原版检索**：复用 VFS 索引搜索原版路径、所在包、DLC 和大小，查看文本并只读导出单个文件。

## 六个弹窗

| 弹窗 | 入口 | 说明 |
| --- | --- | --- |
| 导入模组 | 拖放文件夹/归档或导入入口 | 先只读预检，确认 `mod.info`、目标名、文件数、大小和覆盖状态；完成后才允许提交。 |
| 三方 Diff | 冲突页“对比”或双击文本冲突 | 对比 Winner/Loser/原版，支持忽略空白、行号、二进制元数据和完整路径复制。 |
| 缺失模组 | 分享码、预设或存档流程 | 展示缺失项和完整来源；只有明确为 Workshop 的数字 ID 才提供 Steam/浏览器链接。 |
| 分享码 | 模组页预设工具 | 标准 GOHMW1 与旧版兼容格式的导入/导出；导入会完整重建草稿并列出匹配/缺失项。 |
| 快捷方式 | 模组页当前预设 | 仅为已保存预设生成 `.lnk`；源码运行或非打包环境不会制造指向 `python.exe` 的坏快捷方式。 |
| 设置 | 左侧“设置” | 路径、外观与语言、开发者模式、启动/安全参数、快照上限和旧版配置迁移。 |

## 草稿、应用、快照与进程锁

### 草稿与已保存状态

- **草稿**：当前正在编辑、尚未写入游戏的加载顺序。增删、调序、拓扑排序、预设载入、冲突反转和套用存档顺序都先落在草稿。
- **已应用**：`options.set` 中实际写入的顺序。界面会单独标记未保存更改。
- **预设**：保存在本工具配置中的可复用顺序。保存预设不等于应用到游戏。
- **应用到游戏**：明确执行真实写入；写前创建时间戳快照，检测进程锁，使用原子替换。

Profile 切换或关闭窗口时遇到未保存草稿，Save / Discard / Cancel 都必须真实生效。此处 Save 的含义是先将草稿成功应用到 `options.set`；失败或取消时不得切换 Profile/关闭窗口。运行中可“另存预设”，但不能把另存预设显示成 Apply 成功。

### 快照

恢复仅替换 Mod 加载顺序，其余配置逐字节保留。完整快照可离线导出。

- 每次应用、恢复和需要保护的写入会保留 `options.set` 快照。
- 每个 Profile 的快照上限可在设置页调整。
- 快照保存的是 `options.set` 内容，不包含 `campaign/*.sav`、`save/*.sav`、Mod 文件或着色器缓存。

### 游戏运行状态与文件管理

游戏运行时只显示 PID 和风险提示，允许写入。游戏退出可能覆盖配置，建议退出后再应用。编辑器运行中仍阻止写入，避免重复启动。

诊断页可清理 log 顶层的 .log 和 minidumps 下的 .crash.mdmp.log，不删除转储文件。存档页可删除当前档案中选中的单个 .sav。两项均需确认，先在工作台数据目录 recovery 下复制并校验。恢复时请退出游戏，按备份内的相对路径将文件复制回原目录，避免覆盖新进度。Steam 云同步可能重新下载或同步删除。

开发者页和冲突页提供使用教程。

仍可继续编辑草稿、保存预设、导出分享码和进行只读检查。进程轮询约每 2 秒在后台执行，不阻塞界面；进程锁不能被设置项绕过。

### 启动方式

顶栏可选择 Steam 启动或直接启动 `call_to_arms.exe`，并可附加：

- `-no_mods`
- `-safe`
- 用户提供的额外参数

UI 与 CLI 都把参数作为独立参数列表处理，不把用户文本拼成 shell 命令。游戏或编辑器已运行时拒绝重复启动。草稿有未保存更改时，界面会让你选择“先应用并启动”或直接启动；前者只有 Apply 真正成功后才继续。

## 导入模组与归档安全

### 支持格式

- 文件夹
- `.zip`
- `.7z`
- `.tar`
- `.tar.gz`
- `.tgz`
- `.rar`，仅在自动发现本机 `7z`、`7zz` 或 `unrar` 后端时启用

RAR 后端缺失时，程序会给出中文指引。可以安装 7-Zip/UnRAR，或先自行解压为普通文件夹、ZIP、7z 或 TAR 后重新导入。

### 预检与目标目录

- `inspect` 阶段只读，不安装任何文件。
- 自动寻找 `mod.info` 时只接受源根目录或单一包裹层；发现多个 `Mods` 候选时不会私自选择。
- 目标名必须是安全的单层 GEM2/Win32 basename。中文、空格、连字符、保留设备名、尾随点/空格、路径分隔符等不会静默改名。
- 需要清洗时，预览会提供合法建议并明确标记“尚未采用”；用户必须把建议作为合法目标名再次提交。
- 目标已存在时必须核验工作台归属记录及内容，再由用户明确确认覆盖。旧目标先完整备份并验证；失败会恢复，绝不触碰其他 Mod。
- 最终提交前会再次检查游戏进程、目标状态和 SHA-256；预览后若目标被外部修改，程序拒绝覆盖。

### 统一防线

- 声明大小和实际流式写入都受限额约束，默认上限为 **20 GiB、200,000 个成员**。
- 拒绝路径逃逸、符号链接、硬链接、junction/reparse point、设备或特殊文件。
- 拒绝 Win32 设备名、尾随点/空格别名、大小写折叠重名和文件/子路径冲突。
- ZIP 使用完整预检后再流式解压；7z、TAR、folder 和 RAR 走同等安全边界，绝不先 `extractall` 再事后检查。
- 取消时只清理自身暂存目录。

## 预设分享码

### 标准 GOHMW1

推荐使用标准格式。它保存：

- 预设名称；
- 游戏版本；
- 模组顺序；
- Local / Workshop 精确来源；
- 当前未安装但需要保留的 Missing 条目。

标准导入会重建完整草稿，并单独列出已匹配和缺失项。保存草稿、另存和再次标准导出会继续保留 Missing 来源。

### 旧版兼容格式

程序可导入和导出 GoH Mod Manager 1.5 系旧格式，用于兼容已有分享码。旧协议本身不携带 Local/Workshop 来源字段，因此：

- 数字 ID 通常按 Workshop 处理；
- 非数字 ID 通常按本地目录处理；
- 同 ID 的本地版与 Workshop 版可能在导入后产生来源歧义。

分享包含本地/Workshop 区分、Missing 精确来源或当前游戏版本时，请使用标准 GOHMW1。

## 预设快捷方式

- 只有 GOH Mod Workbench 的正式打包版才能创建快捷方式；源码运行会禁用该功能。
- 只有已经保存的预设才能创建 `.lnk`。快捷方式目标指向：

  ```text
  GOH_Mod_Workbench.exe --cli launch --preset "<预设名>"
  ```

- 图标使用应用图标，预设名中的中文、空格、引号和 Windows/PowerShell 特殊字符通过结构化参数传递。
- 创建过程在后台完成；目标已存在时先要求确认，失败不会破坏已有快捷方式。
- 创建 `.lnk` 本身不会启动游戏。用户双击该快捷方式时，程序会先安全应用预设（含进程锁和快照），再显式启动游戏。

## VFS、Last Mounted Wins 与三方 Diff

### 挂载顺序

引擎先挂载原版包，再按 `options.set` 的 `{mods ...}` 顺序从上到下挂载 Mod：

- 越靠下，后挂载，优先级越高。
- 后挂载文件覆盖先挂载文件及同路径原版文件。
- 前置依赖必须排在依赖方上方，也就是更早挂载。

程序按照这一真实规则计算 Winner/Loser，不按字母顺序猜测覆盖关系。

### 真实包与条目统计

VFS 索引会实际读取当前游戏中的原版包、DLC 包、本地 Mod 和 Workshop Mod，包括：

- 散文件；
- `.pak`；
- 数字顺序 `.pat`；
- `localizations/` 路径。

界面展示实际包数量、raw entry 数量、去重后的唯一 VFS 路径数量、构建耗时和缓存状态。当前 Phase 2 已验收的本机样本为 **47 包、351,267 raw、351,261 unique**；这是该次环境快照，不是写死值，其他安装以重新索引结果为准。

索引过期、加载中或失败时会明确显示状态，不会把陈旧数据当成当前零冲突。

### 三方 Diff

- 文本文件可查看“Winner vs Loser”“Winner vs 原版”“Loser vs 原版”。
- 行号、增删颜色、忽略空白、路径复制和来源包/成员信息均在只读视图提供。
- 大文件、高重复内容或计算预算受限区域可能显示为 `coarse` 粗粒度差异块。粗块提示不会声称其中每一行都改变；完整原文仍保留，可继续查看。
- 二进制文件显示存在性、大小、来源包、成员和哈希等元数据，不会把二进制内容错误当成文本渲染。

## 存档与 Missing 来源

`.sav` 是游戏读档状态，不是 `options.set`；程序不会把两者混为一谈，也不会自动修改存档。

存档 `status` 中的 Mod token 必须按精确来源处理，例如：

- 本地版：`super_menu:0`
- Workshop 版：`mod_3843004374:0`

即使两者内容看起来相同，也不是可互换 ID。用 Workshop 版替代本地版、或用另一个本地目录替代原 token，可能导致征服读档异常，包括 `load_dynamic_campaign` 崩溃。

遇到缺失或来源不匹配：

1. 确认原始 Mod 来自本地 `mods/` 还是 Steam Workshop。
2. 在对应来源恢复原 ID/目录。
3. 不要仅凭名称、数字或内容相似进行替换。
4. 如无法恢复，保留完整 Missing 条目并先处理为原来源。

`MissingModsDialog` 和标准分享码会保留完整 `core.ShareCodeEntry` / `ModRef` 来源；本地数字 ID 不会被伪装成 Workshop 链接。

## 日志与崩溃诊断

- 程序读取最新 `game.log` 和 `minidump` 候选，按规则分为 Critical、Warning、Noise。
- 中文 Windows 日志混用 UTF-8/GB18030 时会使用安全回退解码。
- 日志中的 `no breed found`、`load_dynamic_campaign`、资源缺失或护甲警告是候选线索，不是单独证明某个 Mod 根因。
- “候选 Mod”通常来自当前激活顺序和 VFS 路径关联；历史崩溃时的完整加载状态可能不可恢复。当前 `options.set` 只能作为当前基线，不能冒充崩溃时历史快照。
- 导出诊断报告默认将当前 Windows 用户名替换为 `<USER>`；仍建议分享前检查内容。
- 清除 `shader_cache` 前必须备份完整目录、校验备份并确认游戏/编辑器未运行。该操作只处理缓存，不是常规修复第一步。

## 开发者工作台

### 安全同步

源码目录是只读输入，目标必须严格是当前游戏 `mods/<合法id>`：

- 源码和目标不能相同，也不能互为祖先目录。
- 目标不能是根目录、越界路径、junction/reparse point 或非法 basename。
- 选择独立源码目录，包含 mod.info。同步会替换整个托管目录。
- 预览列出源文件 SHA-256 和相对路径。
- 同步前完整备份旧目标；只替换本目标，绝不删除 `mods/` 下其他 Mod。
- 暂存复制完成后再次核验源码；提交前再次检查游戏进程和目标 SHA，防止外部并发修改。
- 提交后核对目标与暂存时的完整清单，只有 `diff = 0` 才显示成功。

### 静态体检

体检为只读，包括：

- `mod.info` 语法、必需 `name` 和非法目录名；
- 高危全局 `.set` / `.inc` 覆盖；
- 中文 PO Header、引号、`msgid`/`msgstr` 配对；
- 可选 `msgfmt --check`；
- `inf_*.set` 的 `r(...)` / `rm(...)` 缺失；
- 合法自定义阵营槽 `0–4` 以外的 `army 5` 候选。

`msgfmt` 状态严格区分：

| 状态 | 含义 |
| --- | --- |
| `not_applicable` | 没有找到 PO，未执行工具检查。 |
| `passed` | 所有目标 PO 实际通过 `msgfmt --check`，并显示检查数量。 |
| `failed` | 工具返回失败、超时、无有效结果，或有文件因大小/编码/读取问题未完成检查。 |
| `unavailable` | 本机未找到 `msgfmt`，不能把跳过显示成通过。 |

静态体检只能发现结构和规则线索，不能证明游戏内兼容性。`player5`、ownership 等逻辑也不是阵营槽位 5，程序不会把它们误报为第六阵营。

## 主题、语言、搜索与快捷键

### 外观与语言

- 主题：Tactical Dark、Clean Light、跟随系统。
- 语言：默认简体中文，可即时切换 English。
- 热切换会保留当前筛选、选择、草稿和输入文本，不重新扫描目录。
- 开发者模式实时控制开发者工作台是否出现在导航中。
- 工具栏在英文长文案或窄窗口下会自适应为两行，避免挤压三栏主布局。

### 高级搜索

搜索词按空格组合并同时满足。支持：

```text
id:3843
tag:conquest
dep:core
source:local|workshop
conflict:critical|high|medium|low|any
ver:outdated
outdated:true
```

也可输入任意自由文本。左侧来源页签可继续限定“全部 / 本地 / 工坊”。

### 快捷键

| 快捷键 | 功能 |
| --- | --- |
| `F5` | 后台刷新模组库。 |
| `Ctrl+F` | 聚焦搜索框。 |
| `Ctrl+L` | 聚焦激活列表。 |
| `Ctrl+S` | 应用当前草稿到 `options.set`。 |
| `Ctrl+Shift+C` | 清空激活草稿，需确认。 |
| `Ctrl+↑` / `Ctrl+↓` | 在激活列表上下移动选中项。 |
| `Delete` | 从激活草稿移除选中项。 |

只有显式启动按钮或 `launch` CLI/快捷方式才开始游戏；快捷键不包含自动启动。

## 命令行接口

源码环境使用 `goh-mm`。每个命令和子命令都支持 `-h` / `--help`；以下参数已按当前源码和真实 `--help` 输出核对。

`goh-mm --help` 显示根命令树；`goh-mm preset --help` 和 `goh-mm snapshots --help` 显示两个命令组，实际执行时必须再选择 `list`、`apply` 或 `restore` 子命令。

打包版使用同一命令树：

```text
GOH_Mod_Workbench.exe --cli <命令与参数>
```

### 命令表

| 命令 | 参数 | 作用 |
| --- | --- | --- |
| `goh-mm status` | `[--profile PROFILE] [--json]` | 显示当前 Profile、版本、进程、索引、可用/已保存/草稿/缺失 Mod、冲突摘要和问题。 |
| `goh-mm preset list` | 无额外参数 | 按配置顺序列出预设及完整 Mod 引用。 |
| `goh-mm preset apply` | `[--profile PROFILE] name` | 刷新状态并安全应用命名预设；遵守进程锁、备份和快照。 |
| `goh-mm launch` | `--preset PRESET [--mode {steam,exe}] [--no-mods] [--safe] [--args ARGS]` | 刷新、安全应用预设后显式启动游戏。此命令会启动游戏。 |
| `goh-mm audit-conflicts` | `[--profile PROFILE] [--severity {critical,high,medium,low}] [--json]` | 建立/刷新只读 VFS 索引并输出 Last Mounted Wins 冲突审计。 |
| `goh-mm diagnose-log` | `[--json]` | 扫描日志、崩溃和缓存环境并输出诊断。 |
| `goh-mm snapshots list` | `[--profile PROFILE]` | 列出 `options.set` 快照 ID、时间、模组数和原因。 |
| `goh-mm snapshots export` | `[--profile PROFILE] snapshot_id` | 离线导出完整快照。 |
| `goh-mm snapshots restore` | `[--profile PROFILE] snapshot_id` | 安全恢复指定快照；遵守进程锁并创建保护备份。 |

`--args` 接收一个 Windows 参数字符串，由严格 Windows 参数解析器转为列表，不拼接 shell 命令。示例：

```powershell
uv run --no-sync goh-mm status
uv run --no-sync goh-mm status --profile offline --json
uv run --no-sync goh-mm preset list
uv run --no-sync goh-mm preset apply "征服主力套" --profile offline
uv run --no-sync goh-mm audit-conflicts --severity critical --json
uv run --no-sync goh-mm diagnose-log --json
uv run --no-sync goh-mm snapshots list --profile offline
uv run --no-sync goh-mm snapshots restore "snapshot-id-from-list" --profile offline
```

以下命令会显式启动游戏，请只在你确实需要游玩/测试时使用：

```powershell
uv run --no-sync goh-mm launch --preset "征服主力套" --mode steam --no-mods --safe --args "-windowed -novsync"
GOH_Mod_Workbench.exe --cli launch --preset "征服主力套" --mode exe
```

CLI 退出码：`0` 表示请求完成；`2` 表示参数错误、路径/进程锁或可识别的业务错误；`1` 表示未预期错误。诊断和审计会写入应用数据中的索引/缓存，但不会修改游戏原版包、已安装 Mod 或存档。

## 开发者指南

### 环境

- Python `>=3.12`，实际包管理使用 `uv`。
- 使用 Rust MSVC 工具链构建进程内只读扩展。运行依赖包括 PySide6-Essentials、psutil、vdf、py7zr、qtawesome。
- 开发和验收依赖按 `pyproject.toml` 的 lint/test/build 分组安装。

在项目根目录执行：

```powershell
uv sync --all-groups
uv run --no-sync maturin develop --release --features extension-module -m native/Cargo.toml
```

源码启动 GUI：

```powershell
uv run --no-sync goh-mod-workbench
```

查看 CLI：

```powershell
uv run --no-sync goh-mm --help
```

### 分层结构

```text
src/goh_mm/
├─ core/        不可变模型、路径、解析、文件安全与原版规则
├─ application/ 共享 WorkbenchFacade、冻结 State 与业务编排
├─ services/    扫描、VFS、存档、日志、导入、工作台、启动等
├─ cli/         无 GUI 依赖的命令树
├─ i18n/        中英文字典与热切换
└─ ui/          主题、后台任务 Context、页面、弹窗和控件
```

GUI 与 CLI 共享 Facade，不在 UI 复制核心解析与排序算法。磁盘扫描、索引、日志/存档读取、图片解码、SHA 比较、真实写入和外部调用都通过后台任务执行。

### 测试

```powershell
uv run --no-sync pytest tests/unit
uv run --no-sync pytest tests/integration
$env:QT_QPA_PLATFORM = "offscreen"
uv run --no-sync pytest tests/ui
```

开发与测试约定：

- 所有写测试使用 `tmp_path` 或隔离 fake 环境。
- 真实游戏、Workshop、`options.set`、存档和 `shader_cache` 只读。
- 测试不得启动 `call_to_arms.exe`、编辑器或 Steam 游戏 URI。
- 启动逻辑通过注入 runner/uri opener 验证。
- 快捷方式真实验证只写临时目录。

### 完整质量门禁

阶段门禁会运行 Ruff format、Ruff check、`ty check src/` 和完整 pytest，并保存命令、退出码、源码变化与证据：

```powershell
uv run python scripts/run_quality_gates.py --phase 4 --coverage
```

启用 `--coverage` 时，核心非 UI 范围要求不低于 85%。结果写入新的 `docs/evidence/phase4-gates-*` 目录；若门禁运行期间源码变化，`all_passed` 必须为 `false`。

### 构建 onedir 发布包

Phase 4 构建入口：

```powershell
uv run --no-sync python packaging/build_exe.py --portable-zip --inno-setup
```

目标产物：

```text
dist/GOH_Mod_Workbench\
├─ GOH_Mod_Workbench.exe
├─ README.md
├─ build-manifest.json
└─ _internal\
```

`_internal\` 内包含 `assets\icons\`、`goh_mm\i18n\locales\`、`locales\`、PySide6/Qt `platforms` 插件、qtawesome 字体和依赖 DLL。发布必须携带完整 `dist/GOH_Mod_Workbench/` 文件夹；不要发布单个 EXE，也不要只移动 `dist` 文件夹中的可执行文件。

构建成功后仍需在隔离临时目录测试：

- 正常 `%APPDATA%` 模式；
- `portable.flag` + 同级 `data\` 模式；
- GUI 启动、资源加载和主题/语言；
- `GOH_Mod_Workbench.exe --cli status`；
- 所有测试期间真实游戏/Workshop/options/saves/shader_cache 未经授权改动为 0 字节。

本地验收记录可能包含机器路径，请勿提交原始日志、个人配置或存档。

## 常见问题

| 问题 | 处理 |
| --- | --- |
| 解压后双击 EXE 报缺少 DLL、Qt 插件或翻译 | 重新解压完整发布文件夹，保留根级 EXE/README/build-manifest 与完整 `_internal`；资源和 locale 位于 `_internal` 内，不存在需要查找的根级 `assets`/`locales`。 |
| 应用数据目录不可写 | 将完整程序移到用户可写目录；便携模式使用同级 `portable.flag` 和可写 `data\`。程序不会改 ACL，也不建议手动修改 ACL 或强制管理员运行。 |
| 无法应用、导入、恢复快照、同步或备份缓存 | 编辑器正在运行。先完全退出 `call_to_arms.exe` / `call_to_arms_ed.exe`；草稿和预设仍可保存。 |
| 找不到游戏、Workshop 或 Profile | 在设置页核对游戏目录、Workshop 和 GoH 文档目录；确认 Steam AppID `400750` 与当前 Profile 的 `options.set`。 |
| 模组导入后说找不到 `mod.info` | 保证 `mod.info` 在源根目录或唯一一层包裹目录内；不要把多个 Mod 混在同一级自动候选。 |
| 目标名被拒绝或提示需要采用建议 | 采用预览中的合法建议名重新提交。程序不会替你静默改名，也不会接受中文、空格、连字符或 Win32 设备名。 |
| RAR 无法导入 | 安装或提供 `7z`、`7zz` 或 `unrar`，或先解压/另存为文件夹、ZIP、7z、TAR。 |
| 提示归档包含链接、设备、逃逸路径或超量 | 源归档不符合安全边界。移除链接/硬链接/特殊文件、路径别名或超量内容后再打包；默认上限 20 GiB/200,000 成员。 |
| 分享码缺少某个 Mod，或本地/Workshop 来源不对 | 标准分享码保留精确来源；旧版协议不携带来源。需要精确还原时改用 GOHMW1，并按 Missing 对话框恢复原来源。 |
| 存档提示缺失或来源不匹配 | 恢复与存档 token 一致的本地目录或 Workshop ID，不要使用“看起来相同”的另一来源替代。 |
| 快捷方式按钮不可用 | 只有打包版且已选择/保存预设时可创建。源码运行的 `python.exe` 不会生成正式快捷方式。 |
| 冲突表为空、过期或索引失败 | 重新构建 VFS 索引。程序不会把未分析、stale 或 failed 显示成真实的零冲突。 |
| 三方 Diff 出现 `coarse` 粗块 | 大文件或重复区域使用了保守粗粒度高亮；完整原文仍可查看，粗块不等于每一行都发生变化。 |
| 体检显示 `msgfmt unavailable` | 本机未安装/找不到 `msgfmt`，工具检查未执行。安装 Gettext 后重跑；这不等于 PO 已通过。 |
| 静态体检通过，游戏内仍报错 | 静态检查不能证明运行时兼容。继续结合 VFS、存档精确 token、日志和实际游戏复测。 |
| 诊断命中某个 Mod，但未复现 | 日志关联是候选证据，不自动等于根因；检查历史 Profile/加载顺序、GPU/驱动、缓存和原始日志上下文。 |
| CLI 返回 2 | 参数、路径、进程锁或业务错误。先运行对应 `--help` 并读取中文错误信息。 |

## 维护者文档

[构建、验证与发布](docs/github-release.md)
