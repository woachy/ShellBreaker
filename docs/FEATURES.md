# ShellBreaker 产品功能与契约清单 (FEATURES)

本文档记录 ShellBreaker（便捷解压）面向用户的核心能力、历史存在理由、兼容契约与已移除项。
**使用约定**：优化、重构、性能改造与代码清理默认保持本清单中的外部行为不变；如需删除、隐藏或实质弱化任何 `Active` / `Compatibility` 能力，必须先经用户明确授权。

> 状态定义：`Active`（现行正式能力）｜`Compatibility`（仍需维持的兼容契约，满足解除条件并获授权后可迁移）｜`Deprecated`（已决策弃用、迁移中）｜`Removed`（已明确移除，禁止擅自加回）。

测试引用是回归入口，部分用例只覆盖条目中的特定分支。分发能力另需脚本或实机验收。

---

## 一、核心解压与数据安全（P0）

### `CORE-001` 伪装后缀与媒体图种识别
- **存在理由与易误删点**：网络资源常将压缩包改后缀为 `.mp4`/`.jpg`/`.png`/`.pdf` 或拼接在图片/视频尾部；偏移 `> 0` 强校验代码较长，极易被误判为过度复杂而简化。
- **行为边界**：
  - 保留：统一经 `detect_embedded_archive` 探测；偏移 `0` 识别传统归档与 `.lz4`/`.zst`；偏移 `> 0` 对识别出的媒体载体在有限范围内探测，优先尾部 ZIP/ZIP64 EOCD 反算，7z/RAR 做头结构与 CRC 强校验防大视频误报；单点失败继续向后扫描；`.lz4`/`.zst` 短魔数不进入偏移 `> 0` 扫描。
  - 可重构：内部缓冲区大小、扫描数据结构与辅助函数拆分。
- **代码与测试**：`core/sandbox.py`、`core/pipeline.py`；`tests/test_disguise_and_whitelist.py`、`tests/test_v121_bugfixes.py`、`tests/test_phase3.py`、`tests/test_v140_new_features.py`。
- **状态与权限**：`Active`｜严禁未经授权删减支持格式或放宽/撤除偏移强校验。

### `CORE-002` 受保护终点后缀白名单与显式放行
- **存在理由与易误删点**：`.apk` 本质是 ZIP，`.exe`/`.msi` 可能是自解压包，自动扫描误拆会毁掉安装包；但用户偶尔确实想手动拆解某个安装包，因此存在 `allow_protected` 显式放行通道，容易在“统一过滤逻辑”时被抹平。
- **行为边界**：
  - 保留：`detect_embedded_archive` 对 `.apk`/`.exe`/`.msi` 一律返回 `(None, -1)`。目录与监听默认排除，单文件入口显示跳过原因。「纳入待解压」、任务重新解压与历史重解可逐任务传 `allow_protected=True` 至 `SandboxManager.prepare_file`。即使显式放行且开启永久删除，也不得自动删除受保护源文件。
  - 可重构：白名单判定辅助结构。
- **代码与测试**：`core/sandbox.py`、`core/task_queue.py`、`core/pipeline.py`、`ui/main_window.py`；`tests/test_disguise_and_whitelist.py`、`tests/test_v140_new_features.py`、`tests/test_contracts.py`。
- **状态与权限**：`Active`｜变更需用户授权。

### `CORE-003` 四级降维试错解压链
- **存在理由与易误删点**：现实压缩包存在改后缀、头部受损或图种偏移等混合异常，四级链（① 盲解 → ② 伪装来源同盘硬链接 `.zip` 重试 → ③ `supports_repair_for` 守卫修复 → ④ 合法偏移图种切片剥离）容易被优化者误合并成单一解压调用。
- **行为边界**：
  - 保留：密码问题中止后续试错，明确不支持 `.lz4`/`.zst` 时保留错误提示。链①普通失败后，对未知后缀或非 `.zip` 的伪装来源文件尝试链②，优先硬链接，失败回退复制，仅清理沙箱临时项。链③按 `supports_repair_for` 判定修复能力，链④要求探测命中且 `0 < offset < file_size - 32`。
  - 可重构：试错链状态封装与内部步骤函数划分。
- **代码与测试**：`core/pipeline.py`、`core/sandbox.py`；`tests/test_v121_bugfixes.py`、`tests/test_phase2.py`、`tests/test_phase3.py`。
- **状态与权限**：`Active`｜变更需用户授权。

### `CORE-004` 三引擎协作与错误分流兜底
- **存在理由与易误删点**：Bandizip CLI、WinRAR/UnRAR 与内置 7-Zip 在加密 7z/RAR5/AES-ZIP 退出码、修复能力及系统环境上各有差异，切勿以“内置 7-Zip 够用”为由裁掉第三方引擎或合并特殊分流逻辑。
- **行为边界**：
  - 保留：自动发现与手动指定三大引擎；`Bandizip.exe` 自动纠偏为 `bz.exe`/`bc.exe`；内置 `assets/bin/7z.exe + 7z.dll` 兜底。内置引擎遇 `.lz4`/`.zst` 优先寻找扩展解码器，不支持时提示切换；加密/错密/损坏分流与回显路径清洗（`_strip_archive_path_echo`）；已确认需要密码时，大包多密预检失败可回退常规尝密。单纯损坏不能误触密码弹窗，WinRAR 静默漏解加密成员不能报成功。
  - UnRAR 含空格的长输出路径使用无尾分隔符的 `-op`，不支持该开关时兼容旧参数。WinRAR 创建失败（9）与写入失败（5）不能触发尝密。仅对从空沙箱目录开始的 RAR 创建失败，允许在更短的同级目录重试，再用内置 7-Zip 兜底。重试沿用任务中止状态和当前密码，拒绝警告、空产物及上次残片。命令日志隐藏密码参数。见 `tests/test_rar_output.py`。
  - 验密超时不得把含密码的命令写入日志。引擎回显中的密码在日志截断前遮盖，错误分类仍使用原始输出。见 `tests/test_password_logging.py`。
  - 可重构：进程调度与子进程输出解析内部实现。
- **代码与测试**：`core/engine.py`、`core/pipeline.py`；`tests/test_phase3.py`、`tests/test_winrar_engine.py`、`tests/test_encrypted_7z_and_retry.py`、`tests/test_matrix_classification_fixes.py`、`tests/test_v121_bugfixes.py`。
- **状态与权限**：`Active`｜变更需用户授权。

### `CORE-005` 多层嵌套剥离、本体熔断与密码取消护栏
- **存在理由与易误删点**：多层套娃解压既要防误拆游戏/程序原生目录，又要防嵌套过深死循环，更严禁在用户取消内层密码输入时“软跳过”并误报整包成功。
- **行为边界**：
  - 保留：原生业务文件夹熔断，`.iso` 不作为伪装后缀改名。保留 `__MACOSX` 元数据清理；双计数器（`total` 累计驱动绿格进度，`cycle` 触发三态暂停确认弹窗：继续/停止并保留/彻底取消）；错密、预检及试探回滚不增加层数。内层加密包用户取消密码输入必须清理沙箱、报失败且绝不删源；纯数字分卷合卷后孤儿包继续走魔数与密码解密。
  - 已确认的落盘失败无法恢复，或有归档签名的唯一标准嵌套主体解压失败时，任务失败、不交付、不删源。配件和次卷不算独立本体。保留普通伪装试探回滚和附属包软跳过。见 `tests/test_rar_output.py`。
  - 可重构：嵌套循环控制结构与弹窗 UI 组件内部实现。
- **代码与测试**：`core/pipeline.py`、`ui/widgets/nested_limit_dialog.py`；`tests/test_nesting_layers.py`、`tests/test_phase0_phase1.py`、`tests/test_matrix_classification_fixes.py`、`tests/test_v130_phase0.py`。
- **状态与权限**：`Active`｜变更需用户授权。

### `CORE-006` 分卷识别、同目录索引与完整度校验
- **存在理由与易误删点**：支持 `.7z.001`、`.zip.001`、`.z01/.zip`、`.part1.rar`、`.r00`、纯数字 `.001`（含 100+ 卷），并区分无关同名数字后缀文件；为性能优化引入了 `VolumeIndex`，但索引绝不可复用于删源校验。
- **行为边界**：
  - 保留：`core/volumes.py` 集中分卷匹配与索引，独立数字后缀不能仅凭编号判次卷，需匹配等宽 ASCII 数字首卷。目录扫描标记次卷跳过，监听用次卷唤醒首卷；缺卷阻断并提示缺失标签（最多 128 项，余项省略号）；扫描跳过文件软链接。
  - 可重构：`VolumeIndex` 内部数据结构与匹配算法。
- **代码与测试**：`core/volumes.py`、`core/sandbox.py`、`core/directory_scan.py`；`tests/test_volume_index.py`、`tests/test_phase3.py`、`tests/test_matrix_classification_fixes.py`、`tests/test_feature_updates.py`。
- **状态与权限**：`Active`｜变更需用户授权。

### `CORE-007` 独占沙箱交付、删源二次核验与事务恢复
- **存在理由与易误删点**：用户直接对真实下载文件操作，任何“省一次磁盘核验”或“先查重再建目录”的简化都可能导致并发覆盖、假成功或误删用户替换后的新文件。
- **行为边界**：
  - 保留：优先同盘隐藏沙箱，权限不足可回退。逐项移动，跨卷可回退复制，失败可能留下部分输出，严禁因此删源；并发同名任务独占分配目标目录（重名自动编号）；仅有系统元数据时不报成功；删源支持 `keep` / `recycle_bin` / `permanent`，解压前拍整组快照，交付后实时重新核验卷组、文件身份、大小、修改时间与当前清理模式（严禁复用扫描期 `VolumeIndex`），组级核验失败、非普通源文件或任一卷位于交付目录内时保留整组。逐卷删除前再查身份，变化时停止后续清理。同组不同路径解析出相同卷号时保留整组，不影响首卷识别与正常进位。中间卷组有歧义时停止嵌套清理并保留外层源包。逐卷清理遇到首个失败即停止。
  - Windows 永久清理在同一文件句柄上核对身份和删除，无法独占写入和改名时保源。系统回收站仍按路径调用。元数据不能识别所有原地修改，逐卷操作无法整组回滚。
  - 元数据目录名只过滤目录，元数据文件名只过滤文件。暂存目录上移失败必须终止交付，不能递归清掉未搬完的子项。启用自动清理且有有效源快照时，再核对交付的顶层名称、类型和普通文件长度。沙箱残留按该次回收结果判断，避免路径被复用后误报。见 `tests/test_cleanup_guards.py`。
  - 保留：启动时按事务日志恢复中断的伪装改名，避开仍存活的进程。推广过滤须留有至少一个未命中的文件，全部命中时不清空产物。
  - 可重构：沙箱目录命名策略与内部搬运实现。
- **代码与测试**：`main.py`、`core/sandbox.py`、`core/pipeline.py`；`tests/test_delivery.py`、`tests/test_phase2.py`、`tests/test_phase3.py`、`tests/test_contracts.py`。
- **状态与权限**：`Active`｜变更需用户授权。

### `CORE-008` 密码库自学习与上下文嗅探
- **存在理由与易误删点**：批量处理同来源加密资源时，按频次排序尝密、自动从文件名与同目录文本（自适应编码）嗅探密码并把成功密码自动入库，是核心省力卖点。
- **行为边界**：
  - 保留：频次排序尝密、上下文密码置顶、新密码验证成功后入库；密码库页支持实时检索、明文/掩码切换、手动添加、批量删除与复制。
  - 密码库操作日志不得输出密码或标签。文件日志与控制台对路径、异常中形如 `密码=…`、`pwd:…` 的明确提示遮盖该行余文。无标记的文件名仍可能包含敏感内容。见 `main.py`、`tests/test_password_logging.py`。
  - 可重构：存储读写封装与嗅探正则集合优化（不得降低已有召回）。
- **代码与测试**：`data/password_manager.py`、`core/pipeline.py`、`ui/pages/passwords_page.py`；`tests/test_feature_updates.py`、`tests/test_phase2.py`、`tests/test_v130_phase2_monet_ui.py`。
- **状态与权限**：`Active`｜变更需用户授权。

### `CORE-009` 中止、进程回收与跨线程确认

关联 v1.4.0 的 CORE-005/007/008、FLOW-002–007 和 APP-002。任务队列通过 `core/continuation.py` 保存本次运行中的生成器。等待密码或嵌套确认不占工作线程，不超时，不交付，不记录终态。恢复时重新比对源包、卷组和沙箱目录树，后续仍执行交付与删源前原有核验。单项和全部中止都应覆盖没有运行中 Future 的挂起任务。退出确认前保留原状态，确认后停止接收、终止并等待工作结束，再退出。分卷入队预检及待开始任务向线程池交接期间仍属未完成工作，全部中止不能漏掉这些任务。挂起、在途扫描、待开始和监听缓冲均阻止无人确认的更新重启。见 `tests/test_queue_boundaries.py`。

密码窗按任务与请求标识匹配。关闭、Esc、稍后处理仅收起窗口，显式中止结束任务。同步调用中明确取消密码仍按原契约失败并保留源包。保存默认开，共享默认关。仅在当前目标成功后共享，临时命中不学习。单次拖放、文件选择、命令行、批量重试各自划分批次，同次目录扫描沿用原批次。单项重试、历史和监听新增各自独立。请求结束清草稿，批次结束释放共享值，退出不恢复队列。

任务页待处理含待开始、待输入密码和待嵌套确认。批次报告按当前列表展示分类、缺卷信息、层级、引擎与交付结果，可按原因重试。报告和过程记录不得包含密码。空间检查按实际沙箱与目标卷分别计算，考虑并发预留与已有挂起产物，空间不足保留源包并供重试。估算不能保证未知格式一定够用，运行中写入失败保护继续生效。见 `tests/test_batch_resume.py` 和 `ui/batch.py`。
- **存在理由与易误删点**：引擎热切换、并发密码请求和用户中止可能交错，漏唤醒会让任务一直等待。
- **行为边界**：
  - 保留：单项和全部中止，覆盖待开始、排队与执行中任务。保留在途旧引擎的终止能力。密码、嵌套确认和更新提示由统一模态队列串行处理，先于等待到达的答复不能丢失，中止须解除等待，已移除行不得因迟到回调复活。
  - 可重构：调度器与事件传递方式。
- **代码与测试**：`core/task_queue.py`、`core/engine.py`、`ui/main_window.py`；`tests/test_feature_updates.py`、`tests/test_v130_phase0.py`、`tests/test_v130_phase1_updater.py`、`tests/test_v140_new_features.py`。
- **状态与权限**：`Active`｜取消中止或等待保护需用户授权。

### `CORE-010` 便携数据损坏恢复
- **存在理由与易误删点**：直接覆盖损坏的 JSON 会丢失用户可手动恢复的配置、密码或历史。
- **行为边界**：
  - 保留：配置、密码库、历史记录在 JSON 解析损坏时尝试备份原件，分别回退默认配置、空库、空历史。历史尝试写回空列表。正常保存使用临时文件替换。
  - 可重构：备份命名与写入重试实现，保留恢复途径。
- **代码与测试**：`data/config_manager.py`、`data/password_manager.py`、`data/history_manager.py`；`tests/test_v130_phase0.py`、`tests/test_phase0_phase1.py`、`tests/test_contracts.py`。
- **状态与权限**：`Active`｜弱化原件保护需用户授权。

---

## 二、用户工作流与交互能力（P1）

### `FLOW-001` 入口差异化体积阈值语义
- **存在理由与易误删点**：文件夹批量扫描默认跳过小于 `min_file_size_mb`（默认 50 MB）的杂项文件，但用户手动拖入/选择单文件时意图明确，必须豁免该阈值；容易在“统一入口过滤”重构中被抹平。
- **行为边界**：
  - 保留：批量目录仅扫描 `SCAN_TARGET_EXTS` 候选与相关次卷，遵循 `min_file_size_mb`（`0` 表示不限制，严禁用 `or 50` 吞掉 `0`）；手动单文件、监听及嵌套层已确认的伪装归档不套用目录体积阈值。被跳过的文件（次卷除外）可「纳入待解压」，先待确认。
  - 可重构：过滤条件对象化封装。
- **代码与测试**：`core/directory_scan.py`、`core/task_queue.py`、`ui/main_window.py`；`tests/test_v130_phase0.py`、`tests/test_phase0_phase1.py`、`tests/test_matrix_classification_fixes.py`、`tests/test_directory_scan.py`、`tests/test_v140_new_features.py`。
- **状态与权限**：`Active`｜变更需用户授权。

### `FLOW-002` 后台目录扫描、取消隔离与同步入口保留
- **存在理由与易误删点**：大目录遍历已移入后台分批入队以防 UI 卡死，但 `TaskQueue.scan_directory` 同步入口仍供程序化调用与测试复用，不能因存在异步扫描就删除同步入口。
- **行为边界**：
  - 保留：后台扫描通过有界队列分批入队；「全部中止」同时终止扫描并丢弃未提交结果，旧扫描批次不得串入新一轮；丢弃结果后原读取线程可能仍在等待文件系统，确认退出后异步等它结束再关窗，更新须延后；目录扫描期间视为未完成工作（拦截/延后更新并推迟全局确认按钮放开）；保留 `TaskQueue.scan_directory` 同步入口。
  - 可重构：后台工作线程与批处理窗口大小。
- **代码与测试**：`core/directory_scan.py`、`ui/directory_scanner.py`、`core/task_queue.py`、`ui/main_window.py`；`tests/test_directory_scan.py`。
- **状态与权限**：`Active`｜变更需用户授权。

### `FLOW-003` 手动待确认队列与自动开始模式
- **存在理由与易误删点**：用户有时想先拖入一批文件检查清单或单独改引擎/目录，再统一点击开始；状态机略复杂，易被简化成“全部自动开始”。
- **行为边界**：
  - 保留：`auto_confirm_extract=False` 时手动添加的文件/目录先进入「待开始」队列，待扫描结束后开放右上角「确认开始 (N)」统一启动；后台监听目录与 CLI 参数直通启动，不受待确认拦截。
  - 可重构：队列状态机内部存储方式。
- **代码与测试**：`core/task_queue.py`、`ui/main_window.py`、`ui/pages/tasks_page.py`；`tests/test_v140_new_features.py`、`tests/test_directory_scan.py`。
- **状态与权限**：`Active`｜变更需用户授权。

### `FLOW-004` 单任务引擎与输出目录覆写及重试继承
- **存在理由与易误删点**：同一批压缩包里可能只有一个包需要换 WinRAR 或单独输出到别处，已有全局设置不代表单任务覆写冗余。
- **行为边界**：
  - 保留：通过任务右键菜单或行尾悬停 `⋯` 菜单为单任务设置/清除独立引擎或输出目录，不污染全局配置；任务行或详情重试继承未显式替换的覆写。历史重解按源路径新建任务。
  - 可重构：菜单构建与覆写字段存储结构。
- **代码与测试**：`core/task_queue.py`、`core/pipeline.py`、`ui/main_window.py`、`ui/pages/tasks_page.py`；`tests/test_v140_new_features.py`、`tests/test_encrypted_7z_and_retry.py`。
- **状态与权限**：`Active`｜变更需用户授权。

### `FLOW-005` 独立历史记录页与一键再次解压
- **存在理由与易误删点**：历史记录跨会话保留并支持搜索、定位与再次解压，不同于当前任务表中的单次重试；历史再次解压需直通启动并保留受保护文件放行语义。
- **行为边界**：
  - 保留：持久化至 `data/history.json`（原子写盘、上限 500 条），仅记录终态（成功/失败/中止），**严禁记录「已跳过」项**；支持搜索、定位输出/源路径、单条删除、清空及一键再次解压（直通 `force_auto_start=True`，按需传 `allow_protected` 并切回任务页）。
  - 全量行数据和搜索立即可用。操作按钮在行进入视口或直接调用 `cellWidget` 时创建。滚动、过滤、调整窗口及替换记录后，按钮仍须对应当前记录。可重构列表渲染与内部检索实现。
- **代码与测试**：`data/history_manager.py`、`ui/pages/history_page.py`、`ui/main_window.py`；`tests/test_v140_new_features.py`、`tests/test_v140_ui_polish_p3.py`、`tests/test_ui_quality.py`、`tests/test_contracts.py`。
- **状态与权限**：`Active`｜变更需用户授权。

### `FLOW-006` 监听文件夹自动破壳与单实例 IPC
- **存在理由与易误删点**：用户下载完成自动落盘即可自动解压，并等待分卷下载稳定后再触发；同时程序须保持单实例，二次启动传参转发给现有窗口。
- **行为边界**：
  - 保留：`WatchFolderService` 默认 3 秒稳定期并检查可读性，忽略启动时已有文件、下载临时文件和文件软链接。非标准候选后缀先经魔数探测再入队、同族分卷次卷落盘唤醒首卷、删后重下可再触发、直通自动开始；`SingleInstanceBridge` 单实例唤醒与参数转发。
  - 可重构：文件轮询或系统事件监听内部实现。
- **代码与测试**：`main.py`、`core/system_integration.py`、`ui/main_window.py`；`tests/test_v130_phase0.py`、`tests/test_phase3.py`、`tests/test_v140_new_features.py`。
- **状态与权限**：`Active`｜变更需用户授权。

### `FLOW-007` 任务看板布局、绿格进度与详情交互
- **存在理由与易误删点**：5 列结构、独立绿格折叠进度、四态筛选胶囊、双击定位/看详情、行尾 `⋯` 菜单与紧凑拖放条均经过多轮打磨。
- **行为边界**：
  - 保留：四页导航（任务/历史/密码库/设置）与侧边栏折叠/窗口几何持久化；任务表 5 列；显示文本可缩短（长文件名保留后缀、简化引擎名），但原值须供提示、详情弹窗与重试使用；终态行不被迟到进度回调覆写备注；仅活跃/成功态画进度条，等待/失败/跳过/中止降噪为 `—`。
  - 可重构：单元格委托与绘制优化。
- **代码与测试**：`ui/pages/tasks_page.py`、`ui/widgets/extraction_progress_bar.py`、`ui/widgets/drop_card.py`、`ui/widgets/navigation.py`；`tests/test_ui_quality.py`、`tests/test_phase0_phase1.py`、`tests/test_v130_phase2_monet_ui.py`、`tests/test_v140_new_features.py`、`tests/test_v140_ui_polish_p2.py`、`tests/test_v140_ui_polish_p3.py`。
- **状态与权限**：`Active`｜变更需用户授权。

### `FLOW-008` 设置页八组快速导航与浮条回顶
- **存在理由与易误删点**：设置项较多，分组跳转与回顶浮条显著降低翻找成本；跳至最顶部分组时浮条曾有提前消失 Bug，易被“简化滚动监听”改坏。
- **行为边界**：
  - 保留：右上角「跳转到分组」与 `Ctrl+G` 快捷键；支持八个分组定位；跳转后（含跳至最上方分组）及下滚时保留常驻浮条支持连续跳转与「回到顶部」，回到页首自动收起。
  - 可重构：滚动监听与浮条定位内部实现。
- **代码与测试**：`ui/pages/settings_page.py`；`tests/test_ui_quality.py`。
- **状态与权限**：`Active`｜变更需用户授权。

---

## 三、主题、打包与在线自更新（P1）

### `APP-001` 七套主题与自定义壁纸莫奈拾色
- **存在理由与易误删点**：经典浅/深色 + 3 套莫奈预设 + 桌面壁纸拾色 + 自定义壁纸浅色莫奈是用户高度投入的视觉体验，切勿精简成只有浅/深色。
- **行为边界**：
  - 保留：`VALID_THEME_IDS` 全部 7 套主题；自定义壁纸 Cover 铺底 + 自动缩放便携缓存 + 30%–92% 遮罩滑块 + 恢复默认清理缓存；`Tokens.card`/`window` 保持 6 位不透明 `#RRGGBB`，半透明一律 8 位 `#AARRGGBB`（禁 `rgba(...)`）；全主题统一样式盒模型零切换位移。
  - 可重构：背景缓存实现（`ui/widgets/shell.py`）与色相提取算法细节。
- **代码与测试**：`ui/theme/`、`ui/widgets/shell.py`、`ui/pages/settings_page.py`；`tests/test_v140_new_features.py`、`tests/test_v130_phase2_monet_ui.py`、`tests/test_ui_quality.py`、`tests/test_v140_ui_polish_p2.py`。
- **状态与权限**：`Active`｜变更需用户授权。

### `APP-002` 单文件在线自更新三通道与四重校验
- **存在理由与易误删点**：GitHub API 在无鉴权环境易遇 403 限流，因此保留了三通道回退（Releases API → `latest.json` → GitHub Web 解析）与四重校验（大小/`MZ` 头/SHA-256/`--version` 预演），不可合并删减。
- **行为边界**：
  - 保留：三通道检查与自动检查 12h 节流；支持代理与镜像加速前缀；断点续传，大小至少 2 字节，已知大小时须相等，缺 SHA-256 拒绝下载。保留 `MZ`、摘要和版本验证。仅打包版自替换，保留 `.old` 备份、失败回滚、`--apply-update` 自举与提权后降权重启。替换不得覆盖用户数据或清空日志，检查可写 `logs/update_cache.json`；队列有未完成任务、监听有待处理文件或目录扫描运行中时延后重启；版本号唯一来源 `core/version.py`。
  - 单文件更新后独立解包，避免旧版退出时清理新版正在使用的 Qt 插件。旧版直接拉起同路径新程序时，`scripts/pyi_update_restart.py` 在 Qt 初始化前转发一次，保留等待和清理参数。普通启动和版本检查不转发。
  - 可重构：HTTP 客户端封装与弹窗样式细节。
- **代码与测试**：`core/updater.py`、`core/version.py`、`ui/widgets/update_dialog.py`、`ui/main_window.py`；`tests/test_v130_phase1_updater.py`、`tests/test_v130_phase0.py`、`tests/test_directory_scan.py`。
- **状态与权限**：`Active`｜变更需用户授权。

### `APP-003` 便携模式、PyInstaller 单文件与独立 Wheel 安装
- **存在理由与易误删点**：正式分发为单文件便携 EXE（`data/`、`logs/` 同级存放），同时仓库维护可源码树外安装的 Python wheel 与预览构建脚本。
- **行为边界**：
  - 保留：便携数据目录隔离；`ShellBreaker.exe --version` 无锁快路径；`scripts/build_preview.py` 隔离预览产物和便携数据，但与正式版共享单实例；`pyproject.toml` 打包入口与内置 7-Zip/图标/许可资源并可通过 `scripts/check_install.py` 源码树外验证。
  - `--version` 读取元信息时不加载任务调度器和 QtWidgets。保留 `from core import ExtractionPipeline, TaskQueue` 的类身份。版本预检不代替真实 GUI 启动验收。
  - 可重构：打包排除列表优化（不得破坏运行时资源）。
- **代码与测试**：`main.py`、`tests/test_v130_phase0.py`、`pyproject.toml`、`ShellBreaker.spec`、`scripts/build_preview.py`、`scripts/check_install.py`、`.github/workflows/ci.yml`。
- **状态与权限**：`Active`｜变更需用户授权。

---

## 四、兼容契约（Compatibility）

> 下列条目用于保障旧配置迁移、既有测试与外部调用不断裂。**内部实现可按需重构，但在满足解除条件并获用户确认前，不得删除外部可见接口或键。**

### `COMPAT-001` 主题与删源隐藏兼容控件
- **存在理由与易误删点**：`SettingsPage.combo_theme` 与 `SettingsPage.cb_delete_source` 在界面上隐藏，极易被静态审查判为“死控件”删掉，但目前仍承担状态同步与既有测试访问契约。
- **行为边界**：
  - 保留：控件属性可访问、信号有效、与当前色卡/三态删源控件双向同步。
  - 可重构：内部主题/删源状态管理模型。
  - **兼容对象**：既有设置页调用方与 `tests/test_phase3.py`、`tests/test_v130_phase2_monet_ui.py`、`tests/test_v140_ui_polish_p2.py`。
  - **解除条件**：抽离独立状态模型 + 明确弃用决议 + 同步迁移全部调用与测试 + 用户授权。
- **代码与测试**：`ui/pages/settings_page.py`；见上列兼容对象中的三个测试模块。
- **状态与权限**：`Compatibility`｜删除前需满足解除条件并获用户授权。

### `COMPAT-002` 弹窗与组件兼容导出入口
- **存在理由与易误删点**：UI 架构重构拆分组件后，为避免历史导入路径报错保留了包装模块与重导出别名。
- **行为边界**：
  - 保留：`ui/password_dialog.py`（`PasswordDialog`）、`ui/settings_dialog.py`（`SettingsDialog`）、`ui/main_window.py` 对 `Shell`/`NestedLimitConfirmDialog` 的导出及 `MainWindow._watch_service` 可读写别名（与 `watch_service` 同一实例）。保留 `MainWindow.task_queue`、`_table`、`_cb_delete_source`、`_lbl_stats`、`drop_zone`、`btn_clean_finished` 和隐藏按钮 `btn_clear_cache`、`btn_password_mgr`、`btn_settings`。保留 `DropZone.clean_path_from_url`。
  - 保留：密码弹窗代理表格、操作按钮与 `_refresh_table()`。设置弹窗代理删源、路径与数值控件，`_on_save()` 调用 `SettingsPage.flush()`，校验失败返回假且不接受对话框。保留设置页 `edit_bandizip_path`、`edit_winrar_path`、`edit_sevenzip_path`、`edit_custom_path`、`edit_watch_folder_path`。
  - 可重构：被包装的目标组件内部实现。
  - **兼容对象**：既有模块导入方与回归测试。
  - **解除条件**：全仓无旧导入路径 + 确认无外部依赖 + 用户授权移除。
- **代码与测试**：`ui/password_dialog.py`、`ui/settings_dialog.py`、`ui/pages/settings_page.py`、`ui/main_window.py`；`tests/test_feature_updates.py`、`tests/test_phase0_phase1.py`、`tests/test_v140_new_features.py`、`tests/test_contracts.py`。
- **状态与权限**：`Compatibility`｜删除前需满足解除条件并获用户授权。

### `COMPAT-003` 核心控件公开属性与返回值契约
- **存在理由与易误删点**：多个控件属性和方法供主窗口与自动化测试直接交互，重命名或删减会导致交互测试批量失效。
- **行为边界**：
  - 保留：`DropCard` 的图标、标题、副标题、`btn_select_files`、`btn_select_dir` 及别名 `btn_select_folder`，拖放事件由主窗口接收、`PathPicker.btn_browse` / `btn_clear`、`PasswordInputDialog.btn_toggle_eye`、`ExtractionProgressWidget._right_label_text()` 的终态文本（成功为 `100%`，其余为 `失败`、`中止`、`跳过`），与任务表降噪显示区分。
  - 可重构：控件内部布局与绘制代码。
  - **兼容对象**：主窗口及 UI 回归测试套件。
  - **解除条件**：更新全部调用方与测试并获用户确认。
- **代码与测试**：`ui/widgets/drop_card.py`、`ui/widgets/path_picker.py`、`ui/widgets/content_dialog.py`、`ui/widgets/extraction_progress_bar.py`；`tests/test_phase0_phase1.py`、`tests/test_v140_ui_polish_p2.py`、`tests/test_v140_ui_polish_p3.py`。
- **状态与权限**：`Compatibility`｜变更公开契约需用户授权。

### `COMPAT-004` 删源配置新旧键双向兼容迁移
- **存在理由与易误删点**：`DEFAULT_CONFIG` 同时保留旧布尔键 `delete_source_after_extract` 与新三态键 `delete_source_mode`，且与 `data/config.example.json` 严格对齐；误删旧键可能导致升级用户的删源行为静默偏移。
- **行为边界**：
  - 保留：`ConfigManager.load` 缺新键时，旧键真值迁为 `recycle_bin`，假值或缺省为 `keep`。加载和 `update` 两键冲突时新键优先，非 `keep` 同步为真。单写旧键假值回到 `keep`，真值保留已有 `permanent`，其余转 `recycle_bin`；`data/config.example.json` 与 `DEFAULT_CONFIG` 键集合同步。
  - 可重构：配置校验与迁移辅助函数。
  - **兼容对象**：从旧版本便携 `data/config.json` 升级的用户及 `tests/test_phase3.py`。
  - **解除条件**：大版本明确放弃旧配置兼容并提供迁移提示 + 用户授权。
- **代码与测试**：`data/config_manager.py`、`data/config.example.json`、`core/pipeline.py`；`tests/test_phase3.py`。
- **状态与权限**：`Compatibility`｜删除键或改迁移语义需用户授权。

### `COMPAT-005` 旧密码记录与主题名称
- **存在理由与易误删点**：用户可能直接沿用早期便携目录或主题环境变量。
- **行为边界**：
  - 保留：密码库可读字符串和缺字段的旧字典，缺失计数按零处理。主题管理器识别 `v2-light`、`v2-dark`，分别映射为 `light`、`dark`。
  - 可重构：归一化与读写实现。
  - **兼容对象**：旧密码库、旧主题配置和 `SHELLBREAKER_THEME` 调用方。
  - **解除条件**：提供可验证的迁移路径，明确弃用旧格式并获用户授权。
- **代码与测试**：`data/password_manager.py`、`ui/theme/theme_manager.py`；`tests/test_feature_updates.py` 覆盖旧密码记录，`tests/test_phase3.py` 覆盖主题优先级，未直接断言旧主题别名。
- **状态与权限**：`Compatibility`｜解除前保留旧输入。

### `COMPAT-006` 任务队列与流水线委托
- **存在理由与易误删点**：解压逻辑迁往流水线后，旧程序化调用仍可能通过队列或下划线别名调用。
- **行为边界**：
  - 保留：`TaskQueue` 的 `fallback_extract`、`try_extract_chain`、`try_repair_chain`、`extract_with_smart_passwords`、`repair_with_smart_passwords`、`extract_with_passwords`、`extract_nested`、`find_and_convert_disguised_archive`、`handle_delete_source`、`cleanup_temp_files`、`has_archives` 及对应下划线别名。`ExtractionPipeline` 保留对应别名及 `_process_task`。
  - 可重构：委托实现，不改变参数转发、返回值和错误传播。
  - **兼容对象**：拆分前的队列调用方和直接调用流水线的旧代码。
  - **解除条件**：核对外部使用、迁移调用与测试并获用户授权。
- **代码与测试**：`core/task_queue.py`、`core/pipeline.py`；`tests/test_phase3.py` 覆盖清理行为，`tests/test_contracts.py` 通过 `TaskQueue._handle_delete_source` 验证交付目录保护及正常清理，其他别名未逐个验证。
- **状态与权限**：`Compatibility`｜删除旧入口需用户授权。

---

## 五、已明确移除的功能（Removed）

> 记录历史明确砍掉的功能，防止后续维护者在“完善功能”时擅自重新引入。

### `REM-001` Windows 资源管理器右键菜单集成
- **移除原因**：涉及写入系统注册表与全局系统环境，与便携无侵入定位冲突，已彻底移除。
- **约束**：严禁未经用户明确要求重新加入注册表右键菜单功能或对应设置项。
- **状态与权限**：`Removed`｜仅在用户主动提出新需求时才可重新评估。

### `REM-002` 冗余体积阈值配置键 `disguise_min_size_mb`
- **移除原因**：与 `min_file_size_mb` 语义高度重叠，造成用户认知冲突，`ConfigManager.load` 从内存配置移除该键，后续保存才反映到磁盘（见 `tests/test_v130_phase0.py`）。
- **约束**：全局仅保留单一 `min_file_size_mb`，禁止重新引入平行体积阈值项。
- **状态与权限**：`Removed`｜保持单一配置入口。
