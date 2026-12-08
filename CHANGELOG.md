# Changelog

本文档记录 ShellBreaker 各正式版本的功能新增、优化调整与缺陷修复。

## [1.3.3] - 2026-12-09

### 修复
- **加密 7z 三态探测与 WinRAR / Bandizip 全链路密码分流 (`core/engine.py`)**：
  - 新增 7z 归档头与首卷加密三态解析（`_get_7z_encryption_state`），精准区分未加密、仅加密内容（`-mhe=off`）与加密文件名（`-mhe=on`）三种模式，并覆盖 `.7z`、`.7z.001`、7z 风格分卷 `.zip.001` 及字节切分卷 `.rar.001`（`_is_rar_archive` 排除 `.rar.001` 避免误派发 `UnRAR.exe`，`_is_encrypted_zip` 兼容分卷探测）；
  - 修复 WinRAR 解压加密 7z 时 `-mhe=off` 返回 `exit=3`、`-mhe=on` 与 `-mx=0` Store 静默返回 `exit=0/1`（含空子目录及混合明文/加密成员包）被误判为「文件损坏」或静默漏解加密文件的问题，通过 `_has_any_regular_file` 与成员落盘 / 7z 复核守卫确保正确触发密码库验证；
  - 统一 `_classify_bandizip_result` 分流逻辑，修复旧版 Bandizip 6.x（`bc.exe` 加密 7z 仅输出 `err at SetOperationResult() - 2`）及 `bz 7.06`（RAR5 `-hp` 错密返回 `rc=2 + 0xa0000003`）被误判为损坏包跳过密码库的问题。
- **混合 Store 7z 与纯数字无后缀分卷合卷后解密 (`core/engine.py` & `core/pipeline.py`)**：
  - 修复同时包含明文与加密成员的 7z / ZIP 混合包在 WinRAR 下静默遗漏加密成员的问题；
  - 修复纯数字分卷（如 `.001` / `.002`）合并出无后缀加密孤儿文件后直接交付未解密产物的问题，管线现可对无后缀孤儿包执行魔数识别并继续走密码库解密，且嵌套层已通过魔数确认归档格式的伪装文件不再被 `min_file_size_mb` 体积阈值误拦截跳过。
- **7-Zip RAR5 偏移图种探测与命令行开关防注入 (`core/engine.py`)**：
  - 修复 7-Zip 解压偏移 `> 0` 的内嵌加密 RAR5 图片图种时需显式指定 `-trar5` 才能正确识别的问题（在加密报错与非归档报错分支均允许按探测类型附加 `-t` 参数重试）；
  - 7-Zip 命令行参数统一补充 `"--"` 开关终止符，防止路径或文件名以 `-` / `@` 开头引起参数解析歧义。
- **路径与内部成员名回显清洗防误判 (`core/engine.py`)**：
  - `BaseEngine._classify_result` 与 `SevenZipEngine._is_password_error` 统一先经 `_strip_archive_path_echo`（含 Bandizip 成员错误行清洗）剔除归档路径、父目录名与内部成员名回显，修复未加密损坏包因文件名/目录/成员包含「无密码」「密码」「encrypted」等关键词在 Bandizip / 7-Zip 下误判加密并弹出密码框的问题。
- **单任务引擎与输出目录覆写重试继承 (`ui/main_window.py`)**：
  - 修复对单个任务右键切换解压引擎或单独指定输出目录后，点击「重试失败」、「重新解压」或从任务详情弹窗触发重试时未继承单任务覆写配置、静默回退至默认引擎/默认目录的问题。
- **分卷完整性校验补齐 (`core/sandbox.py`)**：
  - 完善 `check_volume_completeness` 校验逻辑，补齐 `.z01` 缺失主卷 `.zip`、`.r00` 缺失主卷 `.rar` 的主卷缺失拦截，并扩展支持超过 99 卷（`100+` 卷）的分卷编号序列检查。

### 优化
- **多引擎验密与失败重试提速 (`core/engine.py`)**：
  - WinRAR 对非 RAR 格式跳过低效的 GUI `WinRAR.exe lt` 探测步骤，消除密码预检时的 10 秒超时等待卡顿；
  - 新增 `early_abort_repeat_token` 机制，在旧版 Bandizip（`bz 7.06`）解压 AES-256 加密 ZIP 错密刷屏 `Enter password:` 时提前终止子进程，并移除 Bandizip 失败时的重复冗余重试。
- **快速预检降级容错与专项回归测试 (`core/engine.py` & `tests/`)**：
  - `fast_precheck` 对已明确判定需要密码的压缩包在预检异常时自动降级回退至常规密码库逐一尝试，避免误中断；
  - 新增 `tests/test_encrypted_7z_and_retry.py` 与 `tests/test_matrix_classification_fixes.py` 回归测试套件（并同步补充 `tests/test_phase2.py` 与 `tests/test_v140_new_features.py`），全面覆盖加密 7z、多格式分卷、图种、路径清洗与单任务覆写重试场景。

## [1.3.2] - 2026-12-08

### 优化
- **全主题布局与视觉统一 (`ui/theme/` & `ui/widgets/` & `ui/pages/settings_page.py`)**：
  - 全部 7 套主题统一启用四页顶部大标题卡片底板（`HeaderPlate`）与底部卡片同系底色状态栏，设置页分组子标题统一保持无框裸标题并左缘平齐，消除切换主题与页面时的布局跳动；
  - 拖放卡（`DropCard`）常态改为与普通卡片一致的 1px 实线边框（隐藏虚线），仅在拖入文件悬停时切换为 2px 强调色虚线框与强调底色；
  - 扣除设置页垂直滚动条宽度实现四页大标题与卡片右缘 0px 对齐，加深自定义壁纸主题次级说明文字对比度并完善清除壁纸按钮禁用态反馈。

## [1.3.1] - 2026-12-08

### 新增
- **窗口几何与折叠侧边栏状态记忆 (`ui/main_window.py` & `ui/widgets/navigation.py`)**：持久化记录用户调整后的窗口宽高、最大化状态与侧边栏展开/收起偏好（启动时按当前屏幕可见区域安全夹紧）；侧边栏顶部新增汉堡折叠切换按钮，支持窄窗（`< 1008px`）自动收起与任意宽度下手动点击切换。
- **独立「历史记录」页面 (`data/history_manager.py` & `ui/pages/history_page.py`)**：左侧导航新增独立「历史记录」页，采用同目录临时文件 + 原子替换持久化至 `data/history.json`（上限 500 条滚动保留，自动忽略「已跳过」项）；支持按关键词实时检索、定位打开输出目录或源路径、一键再次解压（直通执行并自动切回任务看板）、单条删除与一键清空。
- **第 7 套「自定义壁纸」莫奈浅色拾色主题 (`ui/theme/monet.py` & `ui/pages/settings_page.py`)**：支持导入本地图片（超出 2560px 自动等比平滑缩放并便携缓存至配置目录）按 Cover 模式全窗铺底，基于 OKLCH 色彩空间自动提取壁纸主伴色生成浅色莫奈令牌，并提供 `30%–92%` 背景雾面遮罩浓度实时滑块。
- **拖入「确认开始」队列与跳过项重新纳入 (`core/task_queue.py` & `ui/pages/tasks_page.py`)**：设置页新增「拖入后自动开始解压」开关；关闭后手动添加的文件/目录先进入「待开始」队列（后台监听目录与 CLI 参数直通不受拦截），点击主页右上角「确认开始 (N)」统一启动；支持对因体积阈值或受保护后缀被跳过（非分卷副卷）的任务右键执行「纳入待解压」。
- **单任务引擎与输出目录覆写及 `.lz4` / `.zst` 识别 (`core/engine.py` & `core/sandbox.py`)**：任务表右键菜单与行尾悬停 `⋯` 拓展按钮支持针对单个任务（含待开始与已结束状态）独立切换本机可用解压引擎（Bandizip CLI / WinRAR / 7-Zip）或单独指定输出目录；补充偏移 `0` 处 `.lz4` 与 `.zst` 魔数探测及系统扩展 7-Zip（`7-Zip-Zstandard` / `Codecs`）自动路由。

### 优化
- **界面可读性与 Fluent 视觉细节打磨 (`ui/theme/` & `ui/widgets/`)**：
  - 针对自定义壁纸低遮罩（30%）场景增设 `HeaderPlate` 页头/分组头雾面底板、高不透明磨砂状态栏（消除壁纸角落水印与状态栏文字重叠）、`0xEA` 卡片底板下限及 2px 强调色虚线拖放框；
  - 新增 `SpacedPushButton` 统一全局图标与文字 7px 间距，全主题卡片圆角统一为 `8px`，经典深色警告色柔和化为 `#E8C36A` / `#332A18`（WCAG AA 对比度 `8.38:1`）；
  - 侧边栏宽度收敛至 `216px` 并改为 Win11 Fluent 圆角胶囊 + `3×16px` 短指示条；有任务时顶部拖放卡自动收起为 `56px` 单行紧凑条；任务与密码库空状态新增快捷操作入口；
  - 进度列非活跃态（等待 / 排队 / 失败 / 跳过 / 中止）隐藏空灰轨道降噪为 `—`，修复 `setCellWidget` 遮挡导致的行底分割线断口；四页统一 `PAGE_MARGIN = 24` 全宽对齐消除切页标题跳动，路径选择器横向拉伸并内嵌清除按钮，密码弹窗显示按钮内嵌，路径列改用 `ElideMiddle` 中间省略并扩宽历史页引擎与操作列。

### 修复
- **多层嵌套加密包取消密码输入误判「成功」(`core/pipeline.py`)**：修复外层归档解出内层加密压缩包（含内层伪装加密包）并弹出密码框后，用户点击「取消」被管线当作软跳过处理、进而将未解压内层加密包交付并误报整包「成功」的问题；现立即终止交付、完整清理沙箱并标记「失败」及对应内层包名，杜绝残缺交付与误删源文件。
- **中止状态分流、菜单并发重校与壁纸缓存清理**：补齐引擎与沙箱异常分支下的用户中止状态优先判定；阻塞右键菜单弹出期间按 `task_id` 动态重校行号与状态；修复恢复默认设置时的自定义壁纸缓存文件清理及全会话测试路径隔离。

## [1.3.0] - 2026-12-04

### 新增
- **单文件在线检查更新与零脚本热替换 (`core/updater.py` & `ui/widgets/update_dialog.py`)**：
  - 建立 `core/version.py` 作为运行时与构建期版本号唯一真相源，支持 `ShellBreaker.exe --version` 无锁快路径及 Windows PE `VSVersionInfo` 版本信息注入；
  - 支持三通道更新检查：主通道请求 GitHub Releases API（携带 `ETag`/`If-None-Match` 与 12 小时本地缓存节流），遇限流或连接异常自动回退 `latest.json` 清单通道与 GitHub Web 原生零配额解析通道（自动提取官方 `SHA-256` 摘要与更新说明），兼容系统代理与自定义下载加速前缀；
  - 支持 64KB 流式下载、HTTP `Range` 断点续传与四重完整性校验（文件大小、PE `MZ` 头、官方 64 位 SHA-256 摘要、子进程 `--version` 预演自检）；采用纯 `.exe` 同卷 `.old` 原子换名快路径与 `--apply-update` 自举兜底（等待父子双进程退出并支持 UAC 提权后经 `explorer.exe` 降权启动以保持拖拽功能），更新过程不触碰同级 `data/` 与 `logs/` 目录；
  - 新增侧边栏版本号与新版本圆点提示、设置页「关于与更新」分组卡片、自绘无边框 `UpdateDialog` / `UpdateNoticeDialog` 弹窗，以及在途解压任务与监听缓冲延迟重启守卫。
- **莫奈多主题引擎与桌面壁纸动态拾色 (`ui/theme/monet.py` & `ui/theme/tokens.py`)**：
  - 解除浅色/深色二元主题限制，在保留「经典浅色」「经典深色」基础上，新增「莫奈·睡莲晨雾」「莫奈·吉维尼花园」「莫奈·暮色鸢尾」及「莫奈·壁纸拾色」（基于 `QImage` 降采样与纯标准库 OKLCH 色相直方图提取当前 Windows 桌面壁纸主伴色，自动钳制低饱和色阶并维持 WCAG AA 正文对比度）；
  - 主窗口新增离屏 `QPixmap` 缓存的双径向光晕背景画布与 `#AARRGGBB` 半透明卡片表面令牌（与原生弹窗不透明底色严格隔离），设置页新增 3×2 可视化主题色卡选择器与手动重新拾色入口；
  - `ContentDialog` 新增父窗口半透明压暗遮罩（Modal Scrim）与标题/空白区鼠标拖拽移动支持。
- **任务列表批量管控与密码库检索掩码 (`ui/pages/tasks_page.py` & `ui/pages/passwords_page.py`)**：
  - 任务页新增四态筛选胶囊（全部 / 进行中 / 成功 / 失败·跳过）、「重试失败」与「全部中止」操作按钮、表格 `ExtendedSelection` 多选右键菜单，以及双击失败/跳过/中止行弹出的 `TaskDetailDialog` 详情卡片；
  - 密码库页新增实时关键词搜索框、明文/掩码一键切换按钮、无边框 `AddPasswordDialog` 添加弹窗，以及多选批量删除与右键/`Ctrl+C` 复制密码支持。

### 优化
- **单文件打包体积精简 (`ShellBreaker.spec`)**：显式排除未使用的 `QtQuick`、`QtQml`、`QtPdf`、`QtSvg`、`QtOpenGL`、`QtVirtualKeyboard`、`QtWebEngine`、`tkinter` 模块及孤儿二进制（`opengl32sw.dll` 等），剔除冗余 `assets/bin/7za.exe`、无用图像插件与非中英文 `.qm` 翻译文件，关闭 `upx` 压缩以降低杀软误报风险，单文件体积由约 `48.5 MB` 降至约 `29.4 MB`。
- **并发交互队列、目录扫描与配置持久化**：主窗口统一经由 FIFO 模态队列串行编排密码输入、嵌套确认与更新弹窗；目录递归扫描复用同目录条目将分卷校验复杂度由 `O(N^2)` 降至 `O(N)`；收敛 `main.py` 模块导入顶层的日志建锁副作用，并为设置页数值调整增加 200ms 写盘防抖及海量小文件体积采样动态退避。

### 修复
- **混合加密归档快速预检假阳性**：修复同时包含明文说明文件与加密主文件的压缩包在最小成员抽检时误判密码通过并跳过后续密码库的问题，统一三大引擎加密成员筛选、WinRAR 混合加密 ZIP `exit=1` 分流、中文 UnRAR `旗标` 字段识别及 Bandizip 空密码探针校验。
- **手动单文件体积阈值拦截与监听目录过滤 (`ui/main_window.py` & `core/system_integration.py`)**：修复手动拖入/选择单文件误套用 `min_file_size_mb`（默认 50MB）导致常规小体积压缩包被跳过的问题；监听目录对非标准归档后缀先经魔数探测确认含内嵌归档再入队，过滤普通图片与文档。
- **`__MACOSX` 元数据目录、数字伪装后缀与监听分卷自愈**：排除并自动清理多层 `__MACOSX` 目录以避免误触发原生文件夹熔断；修复无 `.001` 首卷的独立 `.666`、`.888` 等纯数字伪装文件被误判为分卷次卷跳过的问题；补齐监听目录对下载中同族分卷的等待、次卷落盘唤醒首卷及同名文件删后重下触发逻辑。
- **沙箱与运行时细节修复**：跨实例共享 `SandboxManager` 活跃沙箱集合以防止运行中清空缓存误删工作目录；追踪热重载引擎前的在途子进程句柄；修复链 ② `_renamed.zip` 绕过 `WinRAREngine.supports_repair_for` 盲扫大体积媒体文件及降级重试间目标目录残留问题；补齐禁用设置行主标题变灰、`PathPicker` 等宽样式、窄窗描述省略与表格整行悬停高亮。

## [1.2.1] - 2026-11-24

### 修复
- **大体积媒体伪装包魔数误报与截断缺陷**：统一 `detect_embedded_archive` 为全链路魔数与图种探测唯一入口；在保留偏移 `0` 传统归档魔数宽容识别的同时，对偏移 `> 0` 的 7z 增加 32B StartHeader CRC32 及边界校验、对 RAR4/RAR5 增加主头/块头结构与 CRC 强校验；优先通过 O(1) 尾部 ZIP/ZIP64 EOCD 反算真实起始偏移并修复窗口偏移 `0` 边界漏检；取消非媒体文件的 64MB 体积截断限制，避免 2GB+ MP4 等大载体文件因随机字节碰撞被误判为 7z/RAR。
- **伪装来源回退链②短路问题**：当源文件本身为伪装后缀（`is_disguised_source=True`）且第一阶段改名尝试非密码失败时，不再因扩展名非 `.zip` 而短路链②，改为优先通过同盘硬链接（跨盘回退复制）临时改名 `.zip` 重试，且清理阶段仅删除沙箱内临时硬链接，不触碰原始文件。
- **Bandizip GUI 路径误用导致秒退**：抽取并统一 `resolve_bandizip_cli` 解析函数，在 `BandizipEngine`、`discover_engine` 与 `SettingsPage` 三处自动将误选的 `Bandizip.exe`（GUI 程序）纠偏为同目录命令行程序 `bz.exe` / `bc.exe`，缺失 CLI 时拒绝调用 GUI 并降级处理。
- **WinRAR 对非支持格式盲扫修复与加密 ZIP 退出码误判**：新增 `BaseEngine.supports_repair_for` 守卫，拦截 WinRAR `r` 命令对 `.7z` 等不支持格式的长时间盲扫修复，并在执行修复前上报 `-1` 不确定脉冲进度态；针对实机 WinRAR 解压加密 ZIP 统一返回 `exit=10` 的行为，结合 O(1) `_is_encrypted_zip` 判定按是否传密精准分流 `PasswordRequiredError` 与 `WrongPasswordError`，同时维持坏包直抛 `ExtractionFailedError`。
- **三引擎快速预检与偏移图种适配**：统一 Bandizip、WinRAR 与 7-Zip 快速验密预检路径，适配带非零偏移的图种归档探测与提取。

### 优化
- **专项回归测试补充**：补充 `tests/test_v121_bugfixes.py` 专项回归测试套件，覆盖上述魔数校验、伪装链②硬链接回退、Bandizip CLI 纠偏与 WinRAR 退出码分流场景。

## [1.2.0] - 2026-11-21

### 新增
- **独立解压进度列与绿格折叠组件 (`ExtractionProgressWidget`)**：任务表拆分为 5 列，独立「解压进度」列支持按已完成嵌套层数绘制绿色进度格（超出 `max_green_cells` 后自动折叠为 `1 格 + × N`），右侧同步展示当前层进度条、不确定态动画与终态状态标签。
- **双计数器与反复解压阈值暂停确认**：在 `ExtractionPipeline` 中拆分单层计数与累计子包计数；当单任务累计子包解压达到 `nested_confirm_limit` 且开启 `enable_nested_limit_confirm` 时暂停任务并弹出 `NestedLimitConfirmDialog`，由用户选择继续、停止并保留已解压成果或取消并清理沙箱。
- **内置 7-Zip 兜底内核 (`SevenZipEngine`)**：集成 `assets/bin/7z.exe` 与 `7z.dll`（附 `License.txt`），支持 `-bsp1` 实时进度百分比解析、`-slt` 加密头/最小成员快速验密，以及未安装 Bandizip / WinRAR 时的自动兜底发现。
- **图种偏移嗅探与剥离提取**：新增 `detect_embedded_archive` 魔数偏移嗅探（支持 JPEG/PNG/GIF/BMP/WebP/MP4/MKV 等载体中内嵌 ZIP/RAR/7Z/GZIP/XZ/ZSTD 载荷、跨缓冲区边界扫描及 ZIP 结构校验防误报），管线支持剥离媒体头部后独立提取。
- **同盘隐藏沙箱与重命名事务恢复**：在目标输出目录同盘建立 `.sb_tmp_<task_id>` 隐藏工作区实现零拷贝交付，并引入重命名事务日志（`record_rename_journal` / `recover_interrupted_renames`），在异常中断重启后自动恢复被临时改名的原始文件。
- **上下文密码嗅探与快速预检**：新增 `extract_contextual_passwords` 与 `read_text_safe`（编码自适应解码），可从文件名与同目录文本中提取候选密码；批量尝密前先通过引擎预检接口快速验证，减少大包全量试错耗时。
- **分卷连续性预检 (`check_volume_completeness`)**：任务入队与解压前校验 `.partN.rar`、`.7z.001`、`.z01/.zip` 等分卷序列完整性，缺失分卷时阻断任务并提示具体缺失卷。
- **源文件清理三模式与推广文件过滤**：支持 `keep`、`recycle_bin`、`permanent` 三种源文件清理模式（保持对旧版 `delete_source_after_extract` 键的向后兼容）；新增交付前推广/广告垃圾文件过滤（`enable_ad_filter` 与 `ad_filter_patterns`）。
- **监听文件夹与单实例 IPC (`core/system_integration.py`)**：新增 `SingleInstanceBridge`（基于 `QLocalServer` / `QLocalSocket` 转发二次启动传入路径）与 `WatchFolderService`（基于 `QFileSystemWatcher` 监测目录、忽略下载临时后缀并在文件稳定后自动入队）。
- **浅色 / 深色主题动态切换**：新增 `ThemeManager` 主题切换与 `theme` 配置项，支持在设置页实时切换浅色与深色主题并即时刷新界面样式。

### 优化
- **合并最小文件体积配置**：将原「最小解压文件大小」与「伪装文件最小探测体积」合并为统一配置项 `min_file_size_mb`，支持设置为 `0` 表示不限制，并移除冗余的 `disguise_min_size_mb`。
- **精简系统集成能力**：移除「Windows 资源管理器右键菜单」开关与注册表读写逻辑，仅保留监听目录自动解压与单实例 IPC。
- **引擎进度与进程管理增强**：`BaseEngine` 支持流式进度回调与沙箱体积旁路采样估算；原子写盘改造覆盖 `ConfigManager` 与 `PasswordManager`，避免临时文件残留。

### 修复
- **原生弹窗黑底缺陷**：将 `ui/theme/qss.py` 中全局 `QDialog { background: transparent; }` 改为按 `[framelessDialog="true"]` 属性选择器隔离无边框卡片弹窗，并为 `QMessageBox`、`QInputDialog` 等原生弹窗补充高对比度样式，修复在 Windows 浅/深色主题下背景显示纯黑的问题。
- **终态备注被覆盖**：修复任务进入成功/失败/跳过等终态后，任务表备注列被迟到进度消息或「任务结束」文本覆盖的问题。
- **目录扫描源路径缺失**：修复 `TaskQueue.scan_directory()` 入队任务未向队列及主窗口登记 `src_path` 的问题。
- **非密码错误误跑密码库**：修复文件损坏等非密码类 `ExtractionFailedError` 仍遍历密码库并闪现「验证密码」状态的问题。
- **WinRAR 修复目录污染源目录**：修复 `WinRAREngine.repair_extract` 在源压缩包所在目录生成 `_repaired` 文件夹的问题，改为使用系统临时目录并在完成后回收。
- **嵌套分卷与队列退出/重载问题**：修复嵌套层 `.001` 与分卷次卷未被跳过清理的问题，以及 `BaseEngine.terminate_all()` / `TaskQueue.abort_all()` / `TaskQueue.reload_config()` 在中止或调整并发数时未清理活跃子进程或丢弃排队任务的问题。
- **体积阈值 `0` 值读取缺陷**：修复 `SettingsPage.reload_from_config` 与管线中使用 `or 50` 导致 `min_file_size_mb = 0` 被误覆盖为 `50` 的问题。

## [1.1.1] - 2026-11-10
- **新增**：支持原生文件夹（非压缩包）本体熔断保护；新增任务右键「打开源路径」与「中止任务」操作。
- **修复**：修复任务状态流转异常问题，同步更新文档说明。

## [1.1.0] - 2026-10-20
- **优化**：应用界面采用 Fluent 风格视觉与交互重构，显示名称升级为「便捷解压」。
- **改进**：补充 GitHub Actions CI 解压引擎安装与 Qt `offscreen` 测试环境配置。

## [1.0.6] - 2026-10-15
- **修复**：修复主窗口全局拖拽引发的 `NameError` 崩溃与多线程并发安全隐患；规范化 `ShellBreaker.spec` 打包配置并解耦解压管线。

## [1.0.5] - 2026-10-08
- **新增**：支持解压成功后将源文件及同族分卷移入回收站，任务入队自动过滤非首卷。
- **新增**：密码库记录使用频次与时间戳（高频密码优先尝试），支持按密码文本精确删除及从剪贴板/TXT 批量导入（含前缀清洗与预览弹窗）。

## [1.0.4] - 2026-10-03
- **优化**：将第一层解压容错逻辑平移至中间层伪装包处理；支持基础图种解压，完善核心回滚与白名单保护。

## [1.0.3] - 2026-10-03
- **新增**：强化嵌套层形态驱动伪装检测、受保护终点白名单（如 APK 等）与零拷贝解压交付。

## [1.0.2] - 2026-09-29
- **优化**：优化嵌套解压为两层结构，修复 WinRAR 静默解压与界面交互细节；补齐测试输出路径隔离并精简 `README.md`。

## [1.0.1] - 2026-08-12
- **修复**：修复 PyInstaller 单文件打包模式下资源路径解析异常导致的样式与图标无法加载问题。
