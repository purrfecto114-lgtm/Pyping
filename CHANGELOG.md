# Changelog

## v0.5.2

从 v0.4.0 源码重写测量、故障时段和图表查询。行为基准为远端 v0.5.1（`0e504a6737d4887f975436d838ceeeb7ca95f89d`）。

相对基准的主动调整

- 停止期间，ping3 若最终报超时，记录为「已取消（结果未知）」。若收到有效结果，继续记录该结果。
- 系统 Ping 以配置的探测超时作为进程期限。基准额外延长进程等待，本版按配置结束等待，避免探测超过用户设定的时长。
- Windows 锁文件与 CI 统一固定 `ping3==5.1.6` 与 `Pillow==13.0.0`，使用 Python 3.11–3.13 对应的已核验 wheel 哈希。静态校验覆盖 Windows 版本资源中的数值和文本字段。

## v0.4.0

### Security hardening update (version unchanged)

- Split Windows build and release publication into separate least-privilege jobs.
- Pinned every external GitHub Action to an immutable full commit SHA.
- Removed Chocolatey installation, shared dependency caching, wildcard release uploads and the third-party release Action.
- Added exact release manifests, SHA-256 verification, protected release output names and a read-only CI workflow.
- Added a complete SHA-256 hashed Windows dependency lock for Python 3.10–3.13, force-reinstallation, and an installed-distribution allowlist; unverified source distributions are disabled during frozen builds.
- Added safe project-bound cleanup that rejects external paths, never traverses reparse points, and removes stale `*.egg-info` metadata.
- Replaced the dangling vendored Inno Setup language-file reference with the compiler-provided Simplified Chinese language file.
- Changed SQLite writes from silent replacement to transactional duplicate rejection.
- Added atomic CSV, PNG and text exports, CSV formula neutralization and active-database overwrite protection.
- Required release tags to point to commits reachable from the default branch.
- Removed PATH-controlled font discovery, bounded PNG dimensions and chart sampling, limited stored error details, and cancelled pending Tk callbacks on chart close.
- Added `SECURITY.md`, Dependabot configuration and expanded security regression tests.

### Maintenance rewrite (version unchanged)

- Rewrote the visual shell while preserving the parameter/action/statistics/output/status layout order.
- Replaced mixed native-theme rendering with one controlled Fluent-inspired light/dark palette.
- Replaced label-frame interiors with explicit surface sections, eliminating mismatched label and container backgrounds.
- Standardized entry fonts, vertical padding, requested heights and column widths.
- Added adaptive startup sizing based on the usable desktop work area instead of DPI-multiplying a fixed geometry.
- Added a compact-height layout for small displays and guaranteed that the output log remains visible at startup.
- Reduced the statistics area to one responsive row so the log receives more vertical space.
- Rewrote the Windows build driver with Python 3.10–3.13 discovery, checked native exit codes and explicit build modes.
- Fixed batch exit-code propagation and Inno Setup paths that depended on the caller's working directory.
- Added a safe clean mode and removed generated caches and obsolete validation artifacts from release sources.
- Updated the Windows workflow and added packaging regression tests.

### GUI

- Preserved the existing parameters/actions/output/status layout while standardizing spacing, alignment and typography.
- Added responsive statistic cards and a live status bar.
- Added system, light and dark themes.
- Added keyboard shortcuts for start, stop, chart creation and CSV export.
- Added colored log categories, auto-scroll control, copy, clear and TXT export.

### Data and export

- Added streaming CSV export through an independent SQLite read connection.
- Added current-session data clearing with confirmation.
- Added a 24-hour chart range preset.
- Added application icons for source, wheel and frozen builds.

### Packaging

- Added reproducible PyInstaller onedir and onefile spec files.
- Added Windows PowerShell and batch build scripts.
- Added an Inno Setup installer definition using non-administrator installation by default.
- Added a Windows GitHub Actions build workflow and SHA256 generation.
- Added Windows version resources and packaging documentation.

### Validation

- Added CSV streaming tests and theme-switch GUI smoke coverage.
- Expanded static validation to check translation parity, version consistency and release files.


## v0.3.0

### Fixed

- Prevented `ping3` boolean `False` from being formatted as a successful zero-millisecond result.
- Rejected `NaN`, infinity, invalid integers, unsafe packet sizes and excessive ranges.
- Replaced mixed rolling/lifetime statistics with exact lifetime counters.
- Removed the unnecessary sleep after the final count-mode request.
- Switched elapsed-time control to `time.monotonic()` and interruptible `Event.wait()`.
- Added per-request sequence numbers.
- Replaced IPv4-only `gethostbyname()` with dual-stack `getaddrinfo()` resolution.
- Removed automatic chart creation after stop/completion.
- Added manual chart creation with selectable time ranges.
- Added SQLite-backed long-session storage and bounded UI queues.
- Added chart downsampling with exact range statistics.
- Broke latency lines at failed requests and separated timeout/other-error markers.
- Replaced screen-capture PNG export with deterministic Pillow rendering.
- Removed the old timed destructive unsaved-chart dialog.
- Preserved the real worker thread across language changes.
- Limited real-time log growth.
- Replaced deprecated locale fallback behavior.

### Added

- `pyproject.toml` and `requirements.txt`.
- Automated unit tests, GUI smoke test and static policy validator.
- Explicit per-ping timeout control.
- IPv4/IPv6 resolution details in the log.
