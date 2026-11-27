# 个人知识库助手 (PersonalKnowledgeAssistant) V1.0

面向 **Windows 10/11** 与 **Obsidian** 用户的极致轻量级桌面自动归档助手。

> **设计原则：稳定 · 安全 · 极致轻量**  
> 纯本地运行 · 不联网 · 不接入 AI API · 不使用 Watchdog / 后台轮询 · 零第三方运行时依赖。

## 核心工作流

你只需要四步：

1. 按下 `Ctrl + Alt + K` 打开「分类索引」窗口，点击目标分类一键复制四位编号（如 `0301 `）。
2. 将编号粘贴到 Markdown 文件标题前，保存到知识库根目录（例如 `0301 NFA转DFA算法.md`）。
3. 保存完成后，按下 `Ctrl + Alt + G` 执行一键批量归档。
4. 程序自动去除编号前缀并移动文件到目标分类目录，同时弹出 Windows 桌面通知提示最终位置。

---

## 核心特性

- **桌面分类索引窗口 (`Ctrl + Alt + K`)**
  - 树状展示所有分类与四位编号，支持展开/折叠、按编号或名称实时搜索、窗口置顶。
  - 点击任意小分类即自动复制编号（默认带末尾空格），按 `Esc` 立即关闭释放全部界面内存。
- **主动触发批量归档 (`Ctrl + Alt + G`)**
  - 只扫描知识库根目录第一层 `.md` 文件，不递归子目录、不碰非 Markdown 文件、不碰无编号文件。
  - 无论笔记来自 ChatGPT、Codex、手动编写还是 Obsidian 新建，只要保存在根目录即可一键归档。
- **Windows 原生全局快捷键 & 可视化自定义**
  - 基于 Windows 原生 `RegisterHotKey` 实现，零键盘钩子、零轮询。
  - 支持直接按键录制快捷键、冲突检测、注册失败自动回滚保留原快捷键、保存后立即生效。
- **永久稳定的四位分类编号与动态目录适应**
  - 分类映射独立保存在用户本地配置目录（与源代码、知识库完全分离），绝不硬编码个人路径。
  - 新增分类自动分配未使用编号；删除分类永久停用旧编号（永不复用）；重命名分类时弹出明确确认对话框，不擅自猜测、不移动已有笔记。
  - 仅在启动、打开分类索引、执行归档、手动刷新时按需同步目录，无后台持续扫描。
- **多重文件安全保护**
  - **绝不覆盖同名文件**：自动重命名为 `笔记名 (1).md`、`笔记名 (2).md`。
  - **占用与写入保护**：使用 Win32 独占访问探测 + 写入稳定性检测，跳过正在被占用或未保存完成的文件。
  - **正文零修改**：同盘原子移动，不改动 Markdown 正文内容。
  - **Obsidian 链接安全保护**：完整支持 `[[双链]]` 与 `![[附件]]`；检测到可能在移动后失效的相对路径链接（如 `./img/a.png`）时，默认优先保留原文件并明确提示原因。
  - **支持撤销归档**：记录最近 50 个归档批次，支持安全撤销且绝不覆盖已有同名文件。
- **开箱即用的开源通用化设计**
  - 首次启动自动弹出配置向导，自动识别本机 Obsidian Vault 列表，适配任意用户的目录命名（不限于固定五大分类）。
  - 源代码、个人配置/历史/日志、用户知识库彻底分离。

---

## 极致轻量化架构

后台常驻进程**严格禁止** Watchdog、定时轮询、Electron、多常驻进程及后台加载 Tkinter：

- **后台常驻进程（单进程）**：纯 Python 标准库 + 原生 Win32 `ctypes`（`GetMessageW` 内核阻塞消息循环 + `RegisterHotKey` + `Shell_NotifyIconW`），**不导入 `tkinter`**，空闲 CPU 占用接近 `0%`，实测内存占用远低于 30 MB。
- **界面按需加载**：仅在打开分类索引 / 设置 / 历史记录 / 向导窗口时启动短生命周期 Tkinter 窗口进程，关闭窗口瞬间 100% 归还全部界面与 GDI 内存给操作系统。

---

## 目录结构

```text
PersonalKnowledgeAssistant/
├── main.py                      # 程序入口（单实例互斥、Win32 常驻守护、按需 --ui 窗口模式）
├── build.py                     # 跨区域编码安全的 PyInstaller 打包脚本
├── build.bat                    # 一键打包 Windows exe
├── start.bat                    # 从源码无控制台窗口启动
├── config.example.json          # 脱敏开源配置示例（不含任何个人路径）
├── requirements.txt             # 运行时零第三方依赖说明
├── requirements-dev.txt         # 开发/测试/打包依赖（pytest / psutil / pyinstaller）
├── LICENSE                      # MIT 开源协议
├── .gitignore                   # 严格排除个人配置、日志、历史记录与构建产物
├── assets/
│   └── app.ico                  # 多分辨率矢量生成应用图标
├── pka/
│   ├── core/                    # 平台无关的通用归档核心（零 Win32 / 零 UI 依赖）
│   │   ├── paths.py             # 配置/日志路径隔离与 Obsidian Vault 自动发现
│   │   ├── config_store.py      # 原子化 JSON 配置读写与损坏备份保护
│   │   ├── directory_manager.py # 动态目录同步、永久编号分配、停用与重命名候选检测
│   │   ├── archiver.py          # 根目录批量归档、占用/写入检测、避重名、相对路径保护
│   │   └── history.py           # 归档批次记录、安全撤销与轮转日志
│   └── desktop/                 # Windows 桌面交互层
│       ├── hotkeys.py           # 原生 Win32 RegisterHotKey 管理与冲突回滚
│       ├── ipc.py               # 零网络 Win32 WM_COPYDATA 同步进程通信
│       ├── tray.py              # 原生 Win32 系统托盘与内核阻塞消息循环
│       ├── notification.py      # Windows 原生桌面通知格式化与点击回调
│       ├── startup.py           # 当前用户开机自启动（HKCU Run，无需管理员）与快捷方式
│       ├── icon_gen.py          # 纯 Python .ico 生成器
│       └── ui/                  # 按需加载的 Tkinter 窗口（分类索引 / 设置 / 向导 / 历史 / 重命名确认）
├── tests/                       # 覆盖全部 17 项核心与异常场景的自动化测试与资源基准
└── docs/
    └── TEST_REPORT.md           # 完整实测测试报告与内存/CPU 占用数据
```

---

## 快速开始

### 方式一：直接运行 Windows 可执行版本（推荐）

1. 从 [GitHub Releases](../../releases) 下载最新压缩包并解压（或本地运行 `build.bat` 自行打包）。
2. 双击运行 `个人知识库助手.exe`。
3. 首次运行会自动弹出「首次配置向导」，选择你的 Obsidian 知识库目录并确认分类编号即可开始使用。
4. 右键点击右下角系统托盘图标，可随时开关「Windows 开机自启动」（仅写入当前用户注册表，无需管理员权限）。

### 方式二：从 Python 源码运行

需要 Python 3.10+（推荐 Python 3.12，运行时无需安装任何第三方包）：

```powershell
# 直接后台无黑窗运行
.\start.bat

# 或命令行启动（支持 --data-dir 指定独立配置目录）
pythonw main.py
```

---

## 个人配置与数据存放位置

为保证开源代码仓库干净、避免误上传个人隐私，程序默认将个人配置、归档历史与日志保存在：

```text
%APPDATA%\PersonalKnowledgeAssistant\
├── config.json          # 你的知识库路径、快捷键与四位分类编号映射
├── history.json         # 最近归档批次记录（用于一键撤销）
├── last_run.json        # 最近一次归档结果详情
└── logs\
    └── archive.log      # UTF-8 轮转归档日志（单文件上限 1 MB）
```

> 如需便携模式，在 `个人知识库助手.exe` 同级目录放置空文件 `portable.flag`，数据将存放在同级 `data\` 目录；也可通过命令行 `--data-dir <目录>` 指定任意独立路径。

---

## 本地测试与打包发布

### 运行完整测试套件

```powershell
pip install -r requirements-dev.txt
pytest tests -v
```

### 运行待机内存与 CPU 实测基准

```powershell
# 测试源码模式
python tests/test_resources.py --duration 30

# 测试打包后的 exe
python tests/test_resources.py --exe "dist\个人知识库助手\个人知识库助手.exe" --duration 30
```

### 打包 Windows 可执行版本 & GitHub Releases 发布

```powershell
.\build.bat
```

打包产物位于 `dist\个人知识库助手\个人知识库助手.exe`（采用 `--onedir` 单进程模式，规避 `--onefile` 双进程自解压开销与启动延迟）。重新打包前请先从系统托盘右键退出正在运行的程序（[build.py](build.py) 已内置运行占用检测与构建完整性校验）。发布到 GitHub Releases 时，将整个 `dist\个人知识库助手\` 文件夹压缩为 `PersonalKnowledgeAssistant-v1.0.0-win64.zip` 上传即可。

---

## 关于 Obsidian 链接与相对路径的说明

- **完全安全（推荐）**：Obsidian 默认双链 `[[笔记名]]`、嵌入附件 `![[图片.png]]`、库根路径 `![[99 附件资源/图片/图片.png]]` 以及外部链接 `https://...` 在归档移动后均保持有效，程序正常归档且绝不修改正文。
- **存在失效风险（自动保护）**：标准 Markdown 相对路径（如 `![图](./99 附件资源/图片/a.png)` 或 `[说明](./foo.md)`）在文件从根目录移入二级分类目录后会因目录层级变化而失效。程序默认采用「安全模式」：检测到此类相对路径时**不移动文件、不修改正文，并明确提示具体路径**；你也可以在「设置 → 相对路径保护」中按需调整策略。

## 开源协议

本项目基于 [MIT License](LICENSE) 开源。
