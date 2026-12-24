# GOH Mod Workbench

[简体中文](README.md) | **English**

**GOH Mod Workbench** is an open-source, all-in-one **Mod Manager** and **Mod Workbench** for ***Call to Arms - Gates of Hell: Ostfront*** (Steam AppID `400750`) on Windows 10/11 x64.

It brings together **load order management**, **topological dependency sorting**, **mod presets & share codes**, **VFS conflict checking** (`Last Mounted Wins` + `{delete}` erasure semantics with 3-way diff), **`.sav` save mod-token inspection**, **`game.log` / minidump crash diagnostics**, and an optional **Developer Workbench** — with a live switchable Chinese / English UI and a strict safety-first design.

[Download Latest Release](https://github.com/otto-karius/GOH_Mod_Workbench/releases/latest) · [v2.0.3 Release Notes (zh-CN)](docs/releases/v2.0.3.md) · [Issues](https://github.com/otto-karius/GOH_Mod_Workbench/issues)

## Highlights

- **Platform:** Windows 10/11 x64 (`v2.0.3`, MIT License).
- **Distribution:** PyInstaller `onedir` portable ZIP and Inno Setup installer (`Setup.exe`), each published with SHA-256 checksums.
- **UI & Themes:** Runtime hot-switching between Simplified Chinese and English; Tactical Dark, Clean Light, and follow-system themes; built-in GitHub Releases update check.
- **Core Capabilities:** Multi-block `{delete}` mod parsing and abnormal-directory warnings, `Last Mounted Wins` + `{delete}` VFS conflict analysis, layered async static checks, `.sav` save reverse lookup, and log/minidump crash diagnostics.
- **Safe Launch Policy:** Initialization, scanning, import preflight, indexing, diagnostics, and tests never auto-launch the game. The game only starts when you explicitly click Launch, run the `launch` CLI command, or open a preset shortcut you created.
- **Credits:** **by Otto Karius**. The application icon is scaled proportionally from `assets/branding/goh_workbench.png` without cropping or redrawing.

## Installation & Quick Start

1. Download the latest **Setup.exe** or **Portable ZIP** from [GitHub Releases](https://github.com/otto-karius/GOH_Mod_Workbench/releases/latest).
2. If using the portable `onedir` ZIP, extract the **entire** folder (keep `GOH_Mod_Workbench.exe`, `README.md`, `build-manifest.json`, and the complete `_internal\` directory) to a user-writable path such as `C:\Users\<User>\Apps\GOH_Mod_Workbench\`. Do not copy only the EXE or run it from inside the ZIP preview.
3. Launch `GOH_Mod_Workbench.exe`. It automatically detects Steam AppID `400750`, the game directory, Workshop mods, and your GoH Documents/Profile folder (you can also set them manually in **Settings**).
4. Select an online or `offline` Profile, organize your load order as a draft, and click **Apply to Game** only when you are ready to write `options.set`.

### Data Directory & Portable Mode

- **Standard mode:** `%APPDATA%\GOHModWorkbench\` (`config.json`, `vfs_index.sqlite3`, `snapshots\`, `thumbs_cache\`, `logs\`).
- **Portable mode:** Exit the app, create an empty file named `portable.flag` next to `GOH_Mod_Workbench.exe`, and restart. Data will be stored in `data\` alongside the executable.
- Switching modes does not move existing data automatically; back up the data directory first if you want to migrate.

## Pages & Features

By default, four pages are shown (**Mods**, **Conflicts**, **Saves**, **Diagnostics**). Enabling **Developer Mode** in Settings reveals the fifth page (**Developer Workbench**).

| Page | Purpose | Safety Boundary |
| --- | --- | --- |
| **Mods** | Browse local and Workshop mods, filter/search, edit activation drafts, check dependencies, manage presets, share codes, and shortcuts. | Adding, removing, reordering, topological sorting, and loading presets only edit the in-memory draft; **Apply to Game** writes `options.set`. |
| **Conflicts** | Build and query the VFS index (`.pak`, `.pat`, loose files, `localizations/`), inspect Winner/Loser overrides, severity, vanilla overrides, managed patch `zz_workbench_patch`, and 3-way diffs. | Game packs and mod files are read-only; reversing an override only changes the draft. |
| **Saves** | Read `campaign/*.sav` and `save/*.sav` metadata (version, faction, time, exact mod tokens) and inspect/restore `options.set` snapshots. | `.sav` files are never auto-modified; snapshots only back up `options.set`, not saves. |
| **Diagnostics** | Inspect environment status, `game.log`, minidump crash clues, and `shader_cache` status; export sanitized JSON diagnostic reports. | Log hits are candidate evidence only; shader cache backup is offline and verified without modifying the original cache. |
| **Developer Workbench** | Safe source-to-`mods/<id>` sync with SHA-256 preview and backups, static mod checks (`mod.info`, PO / optional `msgfmt --check`, `inf_*.set`), vanilla VFS search/preview/export, and offline PAK/PAT packaging. | Hidden by default; write actions are guarded by process locks and explicit confirmations. |

### Share Codes (GOHMW1 & Legacy Compatibility)

- **GOHMW1 (recommended):** Preserves preset name, game version, load order, exact Local vs. Workshop source, and missing mod entries.
- **Legacy GoH Mod Manager 1.5 format:** Supported for importing/exporting older share codes (note: the legacy format does not store Local/Workshop source metadata, so numeric IDs default to Workshop and non-numeric IDs to local).

### Safe Mod Import & Archive Guards

Supports folders, `.zip`, `.7z`, `.tar`, `.tar.gz`, `.tgz`, and `.rar` (when `7z`, `7zz`, or `unrar` is available locally).

- Read-only `inspect` preflight before any file is written.
- Strict target name validation (safe single-level GEM2/Win32 basenames).
- Enforces streaming size/member limits (default **20 GiB / 200,000 members**), and rejects path traversal, symlinks, hardlinks, junctions/reparse points, special files, and Windows reserved device names.

### Game Process Safety & Snapshots

- Every apply or snapshot restore writes a timestamped `options.set` snapshot first and uses atomic replacement. Restoring replaces only the mod load order while preserving the rest of `options.set` byte-for-byte.
- When the game is running, the UI shows its PID and warns that exiting the game may overwrite config changes. When the editor is running, writes are blocked.

## Advanced Search & Shortcuts

Space-separated search terms combine with logical AND:

```text
id:3843
tag:conquest
dep:core
source:local|workshop
conflict:critical|high|medium|low|any
ver:outdated
outdated:true
```

| Shortcut | Action |
| --- | --- |
| `F5` | Refresh mod library in the background |
| `Ctrl+F` | Focus search box |
| `Ctrl+L` | Focus active load order list |
| `Ctrl+S` | Apply current draft to `options.set` |
| `Ctrl+Shift+C` | Clear active draft (with confirmation) |
| `Ctrl+↑` / `Ctrl+↓` | Move selected mod up / down in the draft |
| `Delete` | Remove selected mod from the draft |

## Command-Line Interface (CLI)

Source installs use `goh-mm`; packaged builds expose the same commands via `GOH_Mod_Workbench.exe --cli <command>`:

| Command | Arguments | Description |
| --- | --- | --- |
| `goh-mm status` | `[--profile PROFILE] [--json]` | Show current profile, version, processes, VFS index, mods, and conflicts summary. |
| `goh-mm preset list` | — | List saved presets and full mod references. |
| `goh-mm preset apply` | `[--profile PROFILE] name` | Safely apply a named preset (with process check and snapshot). |
| `goh-mm launch` | `--preset PRESET [--mode {steam,exe}] [--no-mods] [--safe] [--args ARGS]` | Apply preset and explicitly launch the game. |
| `goh-mm audit-conflicts` | `[--profile PROFILE] [--severity {critical,high,medium,low}] [--json]` | Refresh the read-only VFS index and report `Last Mounted Wins` conflicts. |
| `goh-mm diagnose-log` | `[--json]` | Scan logs, crash clues, and cache environment. |
| `goh-mm snapshots list` | `[--profile PROFILE]` | List `options.set` snapshots. |
| `goh-mm snapshots export` | `[--profile PROFILE] snapshot_id` | Export a full snapshot offline. |
| `goh-mm snapshots restore` | `[--profile PROFILE] snapshot_id` | Restore a snapshot safely with a protective backup. |

## Development

Requirements: **Python >= 3.12** managed with `uv`, plus a **Rust MSVC** toolchain for the in-process read-only native extension (`native/`). Core runtime dependencies include `PySide6-Essentials`, `psutil`, `vdf`, `py7zr`, and `qtawesome`.

```powershell
uv sync --all-groups
uv run --no-sync maturin develop --release --features extension-module -m native/Cargo.toml

# Run GUI from source
uv run --no-sync goh-mod-workbench

# Run CLI help
uv run --no-sync goh-mm --help

# Run tests
uv run --no-sync pytest tests/unit
uv run --no-sync pytest tests/integration
$env:QT_QPA_PLATFORM = "offscreen"
uv run --no-sync pytest tests/ui

# Build portable ZIP & Inno Setup installer
uv run --no-sync python packaging/build_exe.py --portable-zip --inno-setup
```

### Repository Layout

```text
src/goh_mm/
├─ core/         Immutable models, paths, parsers, file safety & engine rules
├─ application/  Shared WorkbenchFacade, frozen state & orchestration
├─ services/     Scanning, VFS, saves, logs, imports, workbench & launching
├─ cli/          GUI-free CLI command tree
├─ i18n/         zh_CN / en_US dictionaries & runtime hot-switching
└─ ui/           Themes, background task context, pages, dialogs & widgets
```

## License

MIT License — see [LICENSE](LICENSE).
