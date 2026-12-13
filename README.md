# macos-cleaner

[![skills.sh](https://skills.sh/b/Ferryyer/macos-cleaner?style=flat-square)](https://skills.sh/Ferryyer/macos-cleaner)

An open Agent Skill and Python 3 standard-library toolkit for **read-only macOS disk auditing, APFS copy-on-write (CoW) accounting, and mechanically gated cleanup planning**.

> **中文简介**：零第三方运行时依赖的 macOS 磁盘空间只读诊断、APFS 写时复制（`cp -c` / `clonefile`）共享块物理释放核算与机械门控清理 Agent Skill，覆盖缓存/日志、`*.code_sign_clone`、Docker/OrbStack 稀疏镜像与 Apple 内容缓存，通过 `check_gate_plan.py` 强制拦截高危 `prune` 命令与虚报释放空间。

## Try a read-only scan · 只读示例

From the repository root, run this Python 3.9+ command on the bundled test files. The zero threshold makes the small examples visible. The command only reads file metadata in the named directory.

```bash
python3 scripts/analyze_large_files.py --path tests/fixtures/corpus --threshold 0 --limit 2
```

The example prints five matches and lists the two largest. Selected lines from the report follow.

```text
📦 Found 5 large files
Showing 2 of 5 matches. Totals cover the displayed rows only.
Sizes are logical file lengths. Physical space released may differ.
1    21.8 KB      📄 Other      tests/fixtures/corpus/known-good-arm1.md
2    7.2 KB       📄 Other      tests/fixtures/corpus/known-good-round2-plan.md
```

在仓库根目录运行上面的命令，只查看自带的测试目录。示例中匹配 5 个文件，仅显示最大的 2 个，小计也只覆盖这两项。换成自己的路径前，请确认扫描范围。文件长度不代表 APFS 实际可释放空间。出现 `INCOMPLETE SCAN` 和退出码 1 时，结果可能有遗漏。

Use a different `--path` only with approval for that exact scope. Exit 1 with `INCOMPLETE SCAN` means findings may be missing. Review the [cleanup gates](SKILL.md) separately before proposing any changes.

## Core Capabilities

### 1. Read-Only Disk Auditing
- **Baseline & growth attribution**: Captures host identity, macOS version, boot time, swap usage, and `/System/Volumes/Data` allocation (`df -k` / `df -h`).
- **Bounded cache & developer environment scanning**:
  - [Cache inventory](scripts/analyze_caches.py) measures user caches and logs. Use `--user-only` to omit system caches. Add `--include-dev` only for approved developer cache paths. The `--min-size` threshold uses non-negative whole MiB. Nested paths covered by a measured root stay out of the subtotal. A protected nested tool cache keeps its parent marked **keep**. The system list shows up to ten known rows and all unknowns, with separate displayed and full measured subtotals.
    Missing or unconfirmed tool paths, redirected directories and unreadable measurements are flagged for review. Exit 1 means incomplete. Reported allocations cannot predict physical space recovered on APFS.

    仅盘点已批准的范围。`--user-only` 跳过系统缓存，`--include-dev` 增加开发工具缓存。大小阈值按非负整数 MiB 计算。父目录测量成功后不重复计入子目录，嵌套的重点保留项会使父目录也标为 **keep**。系统缓存区分前十项小计与全部已测项合计。未确认的路径或读数不完整时返回 1。请勿将分配量当作 APFS 实际可释放空间。

  - [Developer inventory](scripts/analyze_dev_env.py) requires approval for Docker, package managers and all five project roots in [the skill](SKILL.md). It reports distinct visible image IDs and the engine’s image allocation separately. An empty image list can still have allocated layers. Docker’s rounded 1.2 GB is about 1.1 GiB. Build cache stays separate. Neither figure predicts free space on the host.
    Missing tools are skipped. A failed Docker query, ambiguous cache path, failed size measurement or incomplete Git scan produces exit 1 with known readings preserved. The Git subtotal includes every match over 10 MiB, with up to ten shown. Preserve project history.
    开发环境盘点须先获准读取全部固定范围。镜像按可见 ID 去重，列表为空时仍单独查询引擎占用。构建缓存另列，不能据此推算宿主机可释放空间。工具缺失时跳过，查询失败、缓存路径不明确、计量失败或 Git 扫描不完整时保留已知结果并返回 1。Git 小计涵盖全部超过 10 MiB 的匹配项，最多展示十项，请保留项目历史。
  - `scripts/find_app_remnants.py` compares directory names with top-level applications in `/Applications` and `~/Applications`. Review unmatched directories manually. A nested app or shared service may still use them. Exit 1 flags incomplete inventory or measurements.
    此项须先批准两个应用目录和四个应用数据目录。结果只供核对归属。应用标识缺失或读取不完整时返回 1，请保留归属未明的数据。
  - `scripts/analyze_large_files.py` (`--threshold`, `--path`) discovers large files inside an explicitly approved root; incomplete `find`/`stat` passes exit `1` rather than reporting a false clean state.
  - `scripts/cleanup_report.py` records local before/after snapshots for `/System/Volumes/Data` (or an explicit `--volume`).

### 2. APFS CoW Clone Accounting & Guarded Path Preservation
- **Copy-verb & extent awareness**: Distinguishes independent copies (`cp`), APFS clonefile copies (`cp -c` / `cp -cR`), hard links (`ln`), and local APFS snapshots (`tmutil`), preventing false promises where deleting a clone frees `≈0` bytes on `df`.
- **`scripts/stream_accounting.py`**: Classifies bounded native observations to calculate internal full-clone allocation upper bounds.
- **`scripts/apfs_cow.py` (`prepare` / `check` / `execute`)**: Preserves explicitly authorized, inactive identical local files via native macOS `copyfile`/clone primitives (`_apfs_core.py`, `_apfs_native.py`), metadata verification, per-item `lsof` checks, atomic `renamex_np` swaps, pinned rollback, and `--approved-manifest-sha256` gating.
- **`scripts/batch_budget.py`**: Evaluates pilot timing, remaining reclaim ceiling, and free-space targets before scaling a batch.

### 3. Chromium `*.code_sign_clone` Analysis
- **`scripts/analyze_code_sign_clones.py`**: Inventories current-user `*.code_sign_clone/code_sign_clone.*` directories under `DARWIN_USER_TEMP_DIR` sibling `X/` (or an explicit `/private/var/folders/...` root).
- Uses canonical `lsof +D` scans to separate **active**, **inactive**, and **unknown** children, reports `du` totals strictly as path-accounted allocation, and supports `--write-manifest` only after explicit approval of an exact candidate SHA-256 hash.

### 4. Docker & OrbStack Analysis
- Follows `references/docker_analysis.md` for per-object inspection (`docker system df -v`, `docker images`, `docker ps -a`, `docker volume ls`, `docker builder du`) without ever using `prune`-family commands (`system prune`, `image prune`, `volume prune`, `builder prune`, `buildx prune`).
- Treats `UNIQUE SIZE` as an upper bound rather than guaranteed host reclaim, requires cross-checking container/volume references (including database directories), and accounts for OrbStack's sparse `data.img.raw` file and lagged automatic TRIM behavior.

### 5. Apple Content Caching Diagnostics
- Follows `references/apple_content_caching.md` using `AssetCacheManagerUtil status` / `settings` / `-j status` / `isActivated`.
- Distinguishes logical `CacheUsed` / `PersonalCacheUsed` from physical `ActualCacheUsed`, cross-checks the configured `DataPath` with `du -sk`, and separates service deactivation from cache flushing.

### 6. Guarded Deletion Gate Plans
- **`scripts/check_gate_plan.py`**: Mechanically enforces the Phase 2 entry gate over a Markdown classification table (`--table`) and plan (`--plan`) before any proposal is sent:
  - Verifies verbatim governing-rule quotes against `SKILL.md` and `references/*.md`.
  - Enforces preserve-by-default rules (`~/.cache/uv`, `~/.npm/_cacache`, Playwright browsers, etc.) and blocks unsanctioned category-wide commands (`uv cache prune`, `npm cache clean`, Docker `prune` family).
  - Checks target coverage across recognized destructive commands (including Finder Trash `osascript`, `_quarantine-` `mv` fallbacks, and `safe_delete.py` invocations) and validates release-ranking discipline and tool version/semantics checks.
  - Supports `--copy-budget <manifest.json>` to verify destination free-space headroom before backups or archives.
- **`scripts/safe_delete.py`**: Legacy interactive permanent-deletion helper with canonical path resolution and a hard denylist for system and credential roots (`/`, `/System`, `/usr`, `~/.ssh`, `~/.aws`, `~/.gnupg`, `~/Library/Keychains`). Recoverable Finder Trash moves or same-volume `_quarantine-<date>/` moves are preferred for approved ordinary files.

## Repository Structure

```text
.
├── SKILL.md                          # Core skill workflow & phase contract
├── pyproject.toml                    # Python metadata & pytest configuration
├── LICENSE                           # MIT License
├── references/                       # Domain playbooks & safety contracts
│   ├── apfs-shared-blocks.md
│   ├── apple_content_caching.md
│   ├── batch-selection.md
│   ├── chromium_code_sign_clones.md
│   ├── cleanup_targets.md
│   ├── docker_analysis.md
│   ├── growth_attribution.md
│   ├── mole_integration.md
│   ├── proving-redundancy-before-deletion.md
│   ├── report_templates.md
│   └── safety_rules.md
├── scripts/                          # Zero-dependency Python 3 utilities
│   ├── _apfs_core.py
│   ├── _apfs_native.py
│   ├── analyze_caches.py
│   ├── analyze_code_sign_clones.py
│   ├── analyze_dev_env.py
│   ├── analyze_large_files.py
│   ├── apfs_cow.py
│   ├── batch_budget.py
│   ├── check_gate_plan.py
│   ├── cleanup_report.py
│   ├── find_app_remnants.py
│   ├── safe_delete.py
│   └── stream_accounting.py
└── tests/                            # Unit tests & gate-checker calibration fixtures
```

## Agent Skill Installation (Claude Code / Codex / Cursor / Antigravity)

Install with the Agent Skills CLI (recommended):

```bash
npx skills add Ferryyer/macos-cleaner
```

Or clone/symlink directly into your Codex skills directory:

```bash
git clone https://github.com/Ferryyer/macos-cleaner.git ~/.codex/skills/macos-cleaner
```

```bash
git clone https://github.com/Ferryyer/macos-cleaner.git ~/Projects/macos-cleaner
ln -s ~/Projects/macos-cleaner ~/.codex/skills/macos-cleaner
```

## Running Tests

All runtime scripts use the Python 3 standard library (`>= 3.9`, no external runtime dependencies).

Run the test suite with `unittest`:

```bash
python3 -m unittest discover -s tests -v
```

Or with `pytest` via `uv`:

```bash
uv run --with pytest pytest -v
```

## License

[MIT](LICENSE)
