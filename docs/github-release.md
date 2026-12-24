# 使用 GitHub Releases 发布大文件

本文面向第一次使用 GitHub 的维护者。目标是把**源码提交到 Git 仓库**，把约几十 MB 或更大的便携发布包作为 **GitHub Release 资产**上传。不要用 Git LFS 保存每次构建的 `dist` 产物，也不要把 100 MB 以上的 ZIP 放进普通 Git 提交。

## 先分清三个概念

| 位置 | 用途 | 本项目应放什么 |
| --- | --- | --- |
| Git 提交 | 保存可审查、可修改的源码历史 | `src/`、`assets/`、`packaging/`、`scripts/`、测试和文档 |
| Git tag | 给某个提交起固定版本名 | 例如 `v2.0.3`，必须与源码版本一致 |
| GitHub Release | 给 tag 附加下载文件和发布说明 | `GOH_Mod_Workbench_v2.0.3_Portable.zip` 与其 `.sha256` |

GitHub 自动生成的 “Source code (zip)” 是源码快照，不是可以运行的程序。用户可以下载便携 ZIP 或 Setup.exe，使用对应 .sha256 核验。

普通 Git 提交中的单个文件超过 **100 MiB** 会被 GitHub 拒绝。GitHub 网页直接上传普通文件还有更小的限制，具体以当前上传页面和官方限制为准。**GitHub Releases 的单个资产上限为 2 GiB**，也应以 GitHub 当前官方限制为准。本项目的便携 ZIP 应上传到 Releases，而不是普通 Git 提交或 Git LFS。

## 准备工具和账号

- 注册并登录 GitHub。
- 安装 Git。可在 PowerShell 运行 `git --version` 检查。
- 安装 `uv`，用于按 `uv.lock` 重建环境。
- 首次推送时还需要 GitHub 认证，见下面的 **Authentication**。

## 第一次把源码放进 GitHub

### 1. 在 GitHub 创建空仓库

在 GitHub 网页右上角选择 **New repository**。填写仓库名并创建。第一次导入时不要勾选自动创建 README、`.gitignore` 或 License，以免远端先有提交而增加冲突。

不要把发布 ZIP 上传到仓库文件列表。仓库只需要源码和文档。

### 2. 在项目根目录初始化 Git

打开 PowerShell，进入本项目根目录。下面的路径只是示例，应替换成自己的实际路径：

```powershell
cd "C:\你的路径\GoH_Mod_Manager"
git init
git branch -M main
git status --short
```

当前机器可能没有 `~/.gitconfig`。首次 `git commit` 前还必须配置提交身份，否则 Git 会报 `Author identity unknown`。先检查：

```powershell
git config --global --get user.name
git config --global --get user.email
```

如果命令没有输出或提示键不存在，就设置自己的名称和 GitHub 账户邮箱：

```powershell
git config --global user.name "你的 GitHub 显示名或用户名"
git config --global user.email "你的 GitHub 账户邮箱"
git config --global --get user.name
git config --global --get user.email
```

最好使用 GitHub 账户中已经验证的邮箱。这里的姓名和邮箱只用于 Git 提交记录，不是 GitHub 登录密码或访问 token。

先检查 `git status --short`。正常提交前不应看到以下目录中的文件：

```text
.venv/
.hypothesis/
build/
dist/
data/
docs/evidence/**/appdata/
pytest-of-*/
```

`.gitignore` 还会排除大量 `.log` 文件。`docs/evidence` 中的证据 JSON、Markdown 和截图可以提交；`docs/evidence/**/appdata/` 是运行时 Profile、数据库和缓存，不能提交。尤其不要把其中的 `vfs_index.sqlite3` 加进 Git 或 Git LFS。`.hypothesis/` 是测试生成的缓存，也不应提交。

确认没有运行缓存和发布包后：

```powershell
git add .
git status --short
git commit -m "Import GOH Mod Workbench source"
```

如果 `git status --short` 中仍出现 `dist/`、`build/`、`data/`、`.venv/`、`.hypothesis/`、`docs/evidence/**/appdata/` 或 `pytest-of-*`，先停止，不要继续推送。可用以下命令查看哪条规则忽略了某个文件：

```powershell
git check-ignore -v "dist/GOH_Mod_Workbench_v2.0.3_Portable.zip"
git check-ignore -v "docs/evidence/某个证据目录/appdata/GOHModWorkbench/vfs_index.sqlite3"
```

### 3. Authentication（认证）

GitHub 不接受用账号密码直接推送。推荐使用 Git Credential Manager，首次 `git push` 时按浏览器提示登录。也可以在 GitHub 创建 Personal Access Token，并把 token 作为 HTTPS 密码输入；不要写进 README、脚本、Git remote URL 或提交历史。

先检查现有远端：

```powershell
git remote -v
```

如果没有 `origin`，添加自己的仓库地址：

```powershell
git remote add origin https://github.com/<你的用户名>/<你的仓库名>.git
git push -u origin main
```

如果已经有错误的 `origin`，先查看地址，再改为自己的：

```powershell
git remote set-url origin https://github.com/<你的用户名>/<你的仓库名>.git
git push -u origin main
```

使用 GitHub Actions 自动发布时不需要在仓库里保存个人 token。工作流会使用 GitHub 自动提供的短期 `GITHUB_TOKEN`，权限被限制为当前仓库的 Release 写入。

## 发布前同步版本号

当前版本号有三个来源，发布前必须同时修改（已由 `check_release_contract.py` 强制校验）：

- `pyproject.toml` 的 `project.version`
- `src/goh_mm/__init__.py` 的 `__version__`
- `packaging/build_exe.py` 的 `APP_VERSION`

例如三者都改为 `2.0.3`，GitHub tag 使用 `v2.0.3`。脚本会自动拒绝版本不一致、tag 与源码不一致或产物命名不一致的情况。

官方发布仓库：`https://github.com/otto-karius/GOH_Mod_Workbench`（应用设置页「检测更新」默认对接此仓库）。

提交源码后，本地可以先运行契约预检：

```powershell
uv run python scripts/check_release_contract.py --version 2.0.3
```

## 本机一键生成 Release 文件

使用 Windows x64、Python 3.13、uv、Rust MSVC 工具链和 Inno Setup 6。请在隔离构建目录中执行。脚本会重建原生模块并重映射本地路径。发布前校验会拒绝带有 Windows 用户目录的原生模块。GitHub Actions 优先读取 docs/releases/v2.0.3.md 作为对应版本的发布说明。

从项目根目录运行：

```powershell
powershell -ExecutionPolicy Bypass -File .\scripts\build_release.ps1 -Version 2.0.3
```

脚本会：

1. 按 `uv.lock` 安装构建依赖；
2. 复用现有 `packaging/build_exe.py --portable-zip` 完成 onedir 构建、自检、便携打包和哈希生成；
3. 再次检查 ZIP 根目录、EXE、清单、是否混入 `data/`，以及 SHA-256 是否匹配。

成功后，只需上传以下四个文件：

```text
dist/GOH_Mod_Workbench_v2.0.3_Portable.zip
dist/GOH_Mod_Workbench_v2.0.3_Portable.zip.sha256
dist/GOH_Mod_Workbench_v2.0.3_Setup.exe
dist/GOH_Mod_Workbench_v2.0.3_Setup.exe.sha256
```

如果同版本文件已经存在，脚本会停止，避免误覆盖旧发布包。确认确实是修复同一版本且可以替换本机构建时，才加 `-Force`。不要在源码已经变化后悄悄覆盖一个已经公开的版本；通常应发布新的补丁版本。

## 方法 A：在 GitHub 网页手动上传到 Releases

1. 先把源码提交并推送到 GitHub。
2. 打开仓库网页，点击右侧 **Releases**，再点击 **Draft a new release**。
3. 在 tag 中选择或创建 `v2.0.3`，目标选择包含本次源码的 `main` 分支或对应提交。
4. 标题填写例如 `GOH Mod Workbench v2.0.3`。
5. 在附件区域上传 ZIP、Setup.exe 及各自的 SHA-256 校验文件。不要上传整个 `dist` 文件夹，也不要上传 `dist/GOH_Mod_Workbench/` 构建中间目录。
6. 检查 ZIP 大小、tag 和版本完全一致，然后点击 **Publish release**。
7. 在未登录或另一浏览器窗口打开 Release，确认两个资产都可下载。

手动上传时，GitHub 的 “Source code” 自动归档仍会出现。它是源码，不是本工具的可执行发布包。

## 方法 B：推送 tag 自动构建和发布

### 1. 先推送源码

版本修改和发布相关文件必须已经在目标提交中：

```powershell
git status --short
git add .
git commit -m "Release v2.0.3"
git push origin main
```

### 2. 创建并推送 tag

tag 必须与源码版本一致，并带小写 `v` 前缀：

```powershell
git tag -a v2.0.3 -m "GOH Mod Workbench v2.0.3"
git push origin v2.0.3
```

推送 `v*` tag 后，`.github/workflows/release.yml` 会在 Windows runner 上执行构建、自检、生成 SHA-256，并通过 GitHub CLI 创建 Release。不要再用 `git push --tags` 把无关或旧 tag 一起推送。

打开仓库的 **Actions** 页面，选择 **Build Windows release**，可以看到每个步骤。成功后到 **Releases** 检查 `GOH_Mod_Workbench_v2.0.3_Portable.zip` 和 `.sha256`。

也可以在 **Actions** 中选择该工作流，点击 **Run workflow**，输入不带 `v` 的版本号。此时工作流从所选分支或提交构建，并尝试创建 `v<版本>` Release 和 tag。运行前必须确保输入版本与源码一致。

工作流在构建前会先用 Git ref API 判断 tag 是否存在，再查询已有 tag 的实际 commit：

- 如果 `v<版本>` 已存在，它必须与当前 `GITHUB_SHA` 完全一致；否则立即失败。
- 如果手动运行时 tag 确实不存在，工作流允许在该提交上创建 tag。
- 如果 tag 查询返回 401、403、网络错误或其他非明确 404 错误，工作流会失败，不会把它当成“tag 不存在”。
- tag push 触发时若查询不到 tag，也同样失败。

因此，不能通过手动运行工作流把已有版本从另一个 commit 重新发布。需要修复代码时优先发布新的补丁版本。

## Release 资产和 Git 提交的区别

- Git 提交适合文本源码和小型必要资源，不适合每次构建都变化的 ZIP。
- Release 资产不进入仓库文件树，不增加下一次提交的仓库体积。
- `.gitignore` 已排除 `dist/`、`build/`、`data/`、`.venv/`、`.hypothesis/`、`docs/evidence/**/appdata/` 和根目录测试缓存 `pytest-of-*/`。
- 不要为了“让文件出现在仓库”而使用 `git add -f dist/...`。
- 不要用 Git LFS 跟踪 `vfs_index.sqlite3`、`docs/evidence/**/appdata/` 或每次构建的 `dist` ZIP。

## 失败恢复

### 构建失败

查看 Actions 中第一个红色步骤及其日志。修复源码后提交，优先递增补丁版本再推送新 tag。GitHub tag 发布后应视为不可随意移动；不要为了修复构建而静默把同一个公开 tag 指向另一个提交。

### 认证或权限失败

本地运行 `gh auth status`（若安装了 GitHub CLI）并重新登录；HTTPS 可清理旧凭据后由 Git Credential Manager 重新认证。Actions 发布失败时检查仓库 **Settings → Actions → General** 是否允许工作流写内容，并确认工作流保留了 `permissions: contents: write`。不要把个人 token 提交到仓库。

### 上传中断或 Release 只上传了一个文件

手工发布时打开该 Release 的 **Edit** 页面，删除不完整或错误的资产，再重新上传 ZIP、Setup.exe 及各自的 SHA-256 校验文件。

自动工作流发现同名 Release 已存在时会明确失败，不会覆盖资产。若自动发布只创建了 Release 但资产不完整，先人工检查 tag 指向的提交是否仍是当前源码；确认是同一提交后，删除这个未完成的 Release，再重新运行工作流。更安全的做法是递增补丁版本重新发布，尤其是同一个 tag 已被他人下载或引用时。

### 版本或 tag 不一致

检查 `pyproject.toml`、`packaging/build_exe.py`、workflow 输入、Release 标题和 tag。最安全的恢复是发布新的补丁版本，例如从 `2.0.3` 改为 `1.5.1`。如果错误 tag 尚未公开被使用，且仓库维护者确认可以删除，才考虑删除远端 tag 后重建。

若 `v2.0.3` tag 已指向另一个提交而尚未创建 Release，工作流会拒绝从当前提交发布。应先确认正确提交，再决定发布新补丁版本；不要为了绕过检查在不同提交上重复使用同一 tag。

### 本地误生成了大文件

不要删除 `docs/evidence` 中原有证据，也不要删除其他历史版本 `dist` 文件。先确认 `.gitignore` 生效，再检查暂存区：

```powershell
git status --short
git diff --cached --stat
```

如果误执行了 `git add`，可用：

```powershell
git restore --staged dist
git restore --staged docs/evidence
```

随后重新 `git add` 应提交的证据 JSON 和截图。不要用 `git reset --hard` 处理不了解的工作区内容。

## 发布完成检查清单

- [ ] 源码提交已推送到 GitHub。
- [ ] `dist/`、`build/`、`data/`、`.venv/`、`.hypothesis/`、证据 `appdata/` 和 `pytest-of-*` 未进入提交。
- [ ] 两处源码版本一致，tag 为 `v<版本>`。
- [ ] 本地 ZIP 和 `.sha256` 已生成并通过契约检查。
- [ ] Release 中只有预期的 ZIP 与 `.sha256` 发布资产。
- [ ] 下载 ZIP 后能完整解压，并保留整个 onedir 文件夹。
- [ ] 下载 `.sha256` 后核对哈希与 Release 中对应 ZIP 一致。
