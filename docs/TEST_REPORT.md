# 个人知识库助手 V1.0 测试报告

## 1. 测试环境与隔离说明

- **操作系统**：Windows 11 (10.0.26200, x64)
- **Python 运行环境**：CPython 3.12.13（独立虚拟环境，运行时零第三方依赖）
- **测试与打包工具**：`pytest 9.2.0`、`psutil 7.2.2`、`PyInstaller 6.22.3`
- **隔离原则**：全部功能测试、异常破坏性测试与性能压测均在独立临时目录（`pytest tmp_path` / `tempfile.TemporaryDirectory`）中执行，未对用户正式知识库目录做任何破坏性测试。

---

## 2. 自动化测试总览

执行命令：

```powershell
.venv\Scripts\python.exe -m pytest tests -v
```

- **总计用例**：**31 项**
- **通过 / 失败**：**31 passed, 0 failed**（耗时 `13.90s`）
- **打包成品 UI 冒烟验证**：`个人知识库助手.exe` 四个按需窗口（`index` / `settings` / `history` / `wizard`）全部正常拉起、渲染并通过 `WM_CLOSE` 正常退出（退出码 `0`）。

---

## 3. 17 项必测场景验收矩阵

| 序号 | 必测场景 | 对应自动化测试用例 | 实测结果 |
|---:|---|---|---|
| 1 | 正常编号文件归档 | `test_archiver.py::test_single_normal_archive` | **PASS** — 自动移动至目标目录、去除四位编号及空格，SHA-256 校验正文逐字节一致，生成单篇通知与日志 |
| 2 | 多个文件同时归档 | `test_archiver.py::test_batch_multiple_files_and_summary_notification` | **PASS** — 单次批量处理 3 篇成功 + 1 篇错误编号；非 `.md` 文件、二/三级子目录文件均不受影响；输出汇总通知（≤ 255 字符） |
| 3 | 同名文件冲突 | `test_conflicts.py::test_same_name_collision_creates_numbered_copy_without_overwrite` | **PASS** — 绝不覆盖原文件，依次生成 `NFA转DFA算法 (1).md`、`NFA转DFA算法 (2).md`，三份内容均完整保留 |
| 4 | 无编号文件 | `test_archiver.py::test_uncoded_and_date_prefixed_files_ignored` | **PASS** — `我的随笔.md`、`00 知识库首页.md`、`2026-11-27 每日随想.md` 及图片/文档/代码均保留原位且不报失败 |
| 5 | 错误编号文件 | `test_conflicts.py::test_invalid_code_not_moved_and_reported` | **PASS** — `9999 测试笔记.md` 不移动、不删编号，明确提示“分类编号 9999 不存在” |
| 6 | 已停用编号文件 | `test_conflicts.py::test_retired_code_not_moved_and_reported` | **PASS** — 已停用编号文件保留原位，明确提示“分类编号已停用” |
| 7 | 新增分类 | `test_categories.py::test_add_new_subcategory_and_new_top_group` | **PASS** — 现有大类下新增子目录自动获得下一未用编号（`0306`）；新增无数字前缀大类（开源通用场景）自动分配新分组前缀（`06xx`） |
| 8 | 删除分类 | `test_categories.py::test_delete_subcategory_retires_code_and_never_reuses` | **PASS** — 删除目录后原编号永久停用（`0102`），即使后续新建同名目录也分配全新编号（`0104`），已有笔记不移动 |
| 9 | 重命名分类 | `test_categories.py::test_rename_category_requires_confirmation_and_preserves_code_or_retires`、`test_top_level_parent_rename_preserves_codes_on_confirmation` | **PASS** — 检测到疑似重命名时不擅自猜测，输出待确认候选项；支持用户选择「保留原编号」或「停用旧编号+分配新编号」；未确认前其他分类仍可正常归档 |
| 10 | 文件被占用 | `test_links_and_locks.py::test_locked_file_skipped_safely` | **PASS** — 通过真实 Win32 `CreateFileW` 持锁模拟占用，程序安全跳过并提示“文件正在被其他程序占用”，释放后再次归档成功 |
| 11 | 文件尚未保存完成 | `test_links_and_locks.py::test_actively_writing_file_skipped_safely` | **PASS** — 后台线程每 30ms 分块追加写入，程序在稳定性采样窗口检测到文件大小/修改时间变动，安全跳过并提示；写入完成后完整归档 |
| 12 | 撤销归档 | `test_history.py::test_undo_last_batch_restores_original_paths_and_names`、`test_undo_never_overwrites_existing_root_file`、`test_undo_handles_manually_deleted_target_gracefully` | **PASS** — 完整还原原始路径与原编号文件名（含避重名文件）；若根目录已新建同名文件则拒绝覆盖并明确提示 |
| 13 | Obsidian 正在打开的笔记被归档 | `test_links_and_locks.py::test_obsidian_open_note_simulation` | **PASS** — 模拟 Obsidian 两种状态：自动保存刷盘持锁期安全跳过；已落盘打开状态通过 NTFS 原子重命名安全归档，内容 100% 保持一致 |
| 14 | 附件链接及内部笔记链接安全 | `test_links_and_locks.py::test_obsidian_wikilinks_and_attachments_archive_safely`、`test_relative_markdown_links_detected_and_protected` | **PASS** — Obsidian 双链（`[[笔记]]`、`![[图片.png]]`、`![[99 附件资源/...]]`）与代码块内示例不受误报并正常归档；标准 Markdown 相对路径（`./99 附件资源/...`、`00 使用说明.md`）在默认安全模式下被准确识别、优先保留原文件并提示原因 |
| 15 | 快捷键冲突 | `test_hotkeys.py::test_hotkey_conflict_preserves_original_and_reports_reason` | **PASS** — 真实 Win32 `RegisterHotKey` 冲突触发系统错误码 `1409`，拒绝覆盖并自动回滚恢复原快捷键，返回明确冲突说明 |
| 16 | 快捷键修改后立即生效 | `test_hotkeys.py::test_live_daemon_hotkey_change_immediate_effect_via_ipc` | **PASS** — 启动真实后台守护进程并通过 Win32 `WM_COPYDATA` 热更新快捷键，立即释放旧热键、独占生效新热键并持久化至 `config.json`；冲突时自动保留旧热键 |
| 17 | 后台待机 CPU 与内存占用 | `test_resources.py`（分别实测源码与打包 exe） | **PASS** — 详见第 4 节实测数据 |

此外，还额外通过了 6 项开源通用性与轻量化隔离测试（`test_ui_and_open_source.py`）：
- 源码无任何硬编码个人路径（`test_no_hardcoded_personal_paths_in_source`）
- 后台守护模块零 `tkinter` 导入（`test_daemon_layer_never_imports_tkinter`）
- 所有 UI 窗口模块导入正常、`.ico` 多分辨率图标生成合法、Obsidian Vault 自动发现正常、当前用户开机自启动注册表读写（隔离测试键名）正常。

---

## 4. 实际内存与 CPU 占用实测结果

使用 `tests/test_resources.py` 在真实 Windows 桌面环境下对**打包成品 `个人知识库助手.exe`** 与 **源码运行模式** 分别进行持续待机采样（每秒采样一次）与真实归档后内存回归测试：

| 指标 | 打包成品 `个人知识库助手.exe`（实测 31.61s / 30 样本） | Python 源码模式 `pythonw.exe`（实测 21.11s / 20 样本） | 设计目标 | 是否达标 |
|---|---:|---:|---|---|
| 后台常驻进程数 | **1 个**（严格单进程） | 3 个（含 uv venv 跳转器与 conhost） | 单常驻进程 | **达标**（exe 严格单进程） |
| 私有提交内存 Private Bytes（均值 / 峰值） | **15.61 MB / 15.61 MB** | 15.94 MB / 15.94 MB（主解释器 13.85 MB） | 尽量 < 30 MB，上限 50 MB | **显著优于目标** |
| 活动工作集 Working Set / RSS（均值 / 峰值） | **1.09 MB / 1.09 MB** | 13.89 MB / 13.89 MB | 尽量 < 30 MB，上限 50 MB | **显著优于目标** |
| 空闲平均 CPU 占用 | **0.0000%** | **0.0000%** | 接近 0% | **达标** |
| 空闲峰值 CPU 占用 | **0.0%** | **0.0%** | 接近 0% | **达标** |
| 触发一次归档后内存（RSS / Private） | **2.69 MB / 15.61 MB** | 15.49 MB / 15.94 MB | 无持续增长 | **达标（无泄漏）** |
| 单次归档响应耗时（含 120ms 写入稳定性保护） | **205.7 ms** | 190.5 ms | 按需即时完成 | **达标** |
| 打包体积（`dist\个人知识库助手\`） | **30.70 MB**（入口 exe 1.97 MB） | — | 轻量便携 | **达标** |

> **指标说明**：同时报告 Private Bytes（私有提交内存 `15.61 MB`）与 Working Set（活动工作集 `1.09 MB`）。即使按更保守的 Private Bytes 口径衡量，打包后的 `个人知识库助手.exe` 依然仅为 30 MB 优化目标的一半左右，且在 `GetMessageW` 内核阻塞循环下空闲 CPU 为 `0.0%`。

---

## 5. 已知边界与使用限制说明（如实告知）

1. **Obsidian 尚未触发自动保存的内存草稿**：Obsidian (Electron) 编辑笔记时不会持续锁住磁盘上的 `.md` 文件，而是在停顿约 1～2 秒后自动落盘。如刚编辑完毕尚未自动保存就立刻按 `Ctrl + Alt + G`，移动的将是最近一次落盘版本。建议在 Obsidian 中按 `Ctrl + S` 或停顿 1～2 秒后再触发归档。
2. **标准 Markdown 相对路径**：由于严格遵循「绝不修改 Markdown 正文内容」的原则，程序不会自动改写正文中的 `./` 或 `../` 相对路径。默认安全策略会跳过含相对路径引用的文件并明确提示具体路径，优先保护文件不出现断链；推荐在 Obsidian 中使用双链语法 `[[笔记]]` 与 `![[附件]]`。
3. **Windows 系统通知静音 / 专注助手**：桌面通知通过原生 `Shell_NotifyIconW` 发送，受 Windows 系统的「通知」总开关与「专注助手（勿扰模式）」控制。若系统处于勿扰状态，通知会收纳至系统通知中心而不会强制弹窗，所有归档详情与失败原因均完整保存在「归档记录与详情」窗口与 `logs/archive.log` 中。
4. **单进程打包形态**：PyInstaller `--onefile` 会在运行时产生两个常驻进程（自解压父引导进程 + 实际子进程）且启动更慢，因此本工具采用 `--onedir` 单进程形态打包，配合桌面快捷方式实现严格单常驻进程与毫秒级响应。
