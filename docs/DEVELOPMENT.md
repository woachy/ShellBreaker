# 开发与验收

使用 Windows 和独立的 Python 3.12 环境。运行时仅需 PySide6。以下命令在仓库根目录执行。

```powershell
python -m pip install -r requirements.txt
$env:QT_QPA_PLATFORM = "offscreen"
python -m pytest -q --tb=short -o addopts=""
python scripts/build_preview.py
```

预览构建写入 `dist/preview/ShellBreaker.exe`。脚本仅在构建子进程内限制 DLL 搜索路径，随后检查版本。预览版与正式版共用单实例机制，体验前请退出其他正在运行的实例。预览目录有独立的便携数据，勿将真实密码库复制到测试目录。

## 行为与回归入口

v1.4.0 先跑 `tests/test_batch_resume.py`。用临时嵌套加密包检查单、双并发，验证前两个任务都挂起时普通包仍可独立交付。检查四种保存与共享组合、过期答复、错密、草稿切换、不同批次隔离、源文件替换和嵌套停止保留。核对报告、历史和日志中没有模拟密码。退出确认要分别验证返回与退出，退出后检查工作线程、引擎、沙箱和源包。模拟空间不足不得填满真实磁盘。回归原有入口、待开始队列、分卷、更新和日志套件后再运行全仓测试与预览构建。

| 场景 | 必须保留的行为 | 可运行的测试模块 |
| --- | --- | --- |
| 手动、批量、监听 | 手动单文件不受体积阈值限制，批量 0 表示不限制。监听保留稳定期和自动提交 | `test_v130_phase0.py` |
| 文件夹 | 按目录顺序登记，次卷及小文件保留跳过原因。待确认可单项覆写，中止后旧结果不能入队 | `test_directory_scan.py`、`test_v140_new_features.py` |
| 归档识别 | 保护 APK、EXE、MSI，保留偏移校验、伪装重试、密码分流 | `test_disguise_and_whitelist.py`、`test_matrix_classification_fixes.py`、`test_v121_bugfixes.py` |
| 嵌套 | 层数与暂停确认独立计数，密码取消不可误报成功 | `test_nesting_layers.py`、`test_encrypted_7z_and_retry.py` |
| 密码日志 | 用模拟密码和标签核对入库、命中、删除及未命中日志。验密超时和引擎回显不泄露密码，保留原始分类结果。用临时目录核对文件和控制台中的密码标记遮盖 | `test_password_logging.py`、`test_rar_output.py` |
| RAR 落盘 | 用临时加密 RAR 在含空格、完整成员路径超过 260 字符的目录核对内容。创建失败重试不得混入残片，写入失败不再询密，主体失败不交付、不删源，命令日志隐藏密码 | `test_rar_output.py`、`test_winrar_engine.py` |
| 分卷 | 目录内复用索引，数字卷按等宽首卷判断，缺失标签最多展示 128 项，余项显示省略号 | `test_volume_index.py` |
| 交付 | 同名任务结果分离，交付失败不删源。清理前核验卷组、身份、大小、修改时间及模式 | `test_delivery.py` |
| 界面 | 四页、五列、七主题保留，表格仅缩短显示文本，原值供详情和重试使用 | `test_ui_quality.py`、`test_v140_ui_polish_p2.py`、`test_v140_ui_polish_p3.py` |
| 更新 | 运行中的目录扫描也算未完成工作，保留延后更新和失败回滚 | `test_v130_phase1_updater.py`、`test_directory_scan.py` |
| 单文件升级 | 隔离旧版实际点击更新，核对新版哈希、独立解包、主窗口就绪、旧进程退出、备份清理和设置保留 | `test_v130_phase1_updater.py`、实际打包版 |

### 清理与退出回归

先运行 `tests/test_cleanup_guards.py` 和 `tests/test_queue_boundaries.py`，再运行交付、分卷、批次恢复、目录扫描和更新用例。用临时四卷 7z 加入同号异宽文件，交付内容须正确且五份来源全部保留。对照常规卷组和 part9 到 part10 的进位。模拟第二个条目搬运失败、交付后缺项、首卷清理被拒、入队预检中止和扫描线程延迟退出。仅用模拟回收站和更新替身，禁用真实替换与关机。

## 模块边界

- `core/directory_scan.py` 遍历目录，按层构造 `VolumeIndex`。索引只表示扫描瞬间的目录内容，不能用它直接决定删源。
- `ui/directory_scanner.py` 用有界队列把后台结果交给 Qt 主线程。每轮中止丢弃专用队列，已提交任务仍交由 TaskQueue 统一中止。`TaskQueue.scan_directory` 继续提供同步入口。
- `core/sandbox.py` 独占创建目标目录，再逐项移动。跨卷回退复制或多项搬运可能留下部分输出，不能视为整组原子操作。
- `core/pipeline.py` 在启用删源时记录文件快照。文件元数据无法检测所有原地修改，Windows 永久删除在同一句柄上核验并标记删除，回收站及非 Windows 路径删除仍有时间差。重要文件建议保留源包。
- `ui/widgets/shell.py` 负责背景缓存，`ui/widgets/nested_limit_dialog.py` 负责嵌套确认。原主窗口模块继续提供对应名称。

## 单文件启动对照

退出所有 ShellBreaker 实例，测试期间不要另起实例或向程序发送文件。在 Windows 下传入两个可信的本地构建。脚本只复制 EXE 到新建的系统临时目录，生成模拟历史和测试 ZIP，关闭自动更新和监听。每轮先检查进程和单实例管道，再用系统窗口插件交替运行两版。脚本只向本轮启动日志匹配到的子进程主窗口发送关闭消息。保留临时目录中的样本、日志和输出以便复核。

```powershell
python scripts/benchmark_startup.py dist/ShellBreaker.exe dist/preview/ShellBreaker.exe --history 0 --runs 10
python scripts/benchmark_startup.py dist/ShellBreaker.exe dist/preview/ShellBreaker.exe --history 500 --runs 10
```

从父进程启动前计时，单位毫秒。child 为单文件子进程创建，log 为首条启动记录，show 为主窗口显示日志，accepted 为事件循环接收一个命令行路径。每次还要求历史新增成功记录且测试源包保留。日志轮询间隔约 10 ms。报告中位数、P90、文件大小及首轮差异。不能把 show 当作首帧完成，或把命令行接收当作鼠标拖放。另做历史页首次切换、滚动、搜索、替换记录与高 DPI 操作测试，避免只把等待移到首次点击。

## 安装包测试

在新的空目录验证 wheel，避免当前工作树掩盖入口或资源缺失。

```powershell
$target = Join-Path $env:TEMP ([guid]::NewGuid().ToString())
python -m pip install . --no-deps --target $target
python -I scripts/check_install.py $target
```

可用引擎取决于本机环境。除自动测试外，检查预览 EXE 的内置 7-Zip、同名 ZIP 并发交付结果和历史记录。截图仅使用隔离的数据与模拟任务。历史原型与分阶段设计文档用于追溯，当前行为以实现和回归测试为准。
