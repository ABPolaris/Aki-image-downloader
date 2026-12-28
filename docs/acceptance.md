# 验收对照表

需求第 8 节的 42 条验收标准，逐条说明目前是怎么验证的。验证方式分四种：

- **核心自动化**：`tests/acceptance/` 里的黑盒测试（用临时目录和构造的样本走真实的扫描、导入流程）。
- **界面单元测试**：`tests/unit/test_ui_*.py`、`test_app.py`（在 Xvfb 下运行）。
- **端到端**：在 Xvfb 里启动真实应用，用构造的假设备走完整流程，人工看过截图（选设备 → 扫描 →
  时间偏移 → 设目标 → 导入 → 再导入一次）。
- **待真机**：只能在桌面会话里接真实设备验证。

| # | 标准 | 核心自动化 | 界面单元测试 | 端到端 | 待真机 |
|---|---|---|---|---|---|
| 1 | 5000 文件 10 秒内出列表、内存 ≤ 300 MB | 扫描与排序的耗时和内存增长（`test_scan_scope.py`） | — | 合成 5000 文件 0.66 秒出列表；应用自身约 56 MB | 真实 64 GB 卡、RAW 的耗时与总内存 |
| 2 | 同一张卡连续导入两次，第二次全部已存在 | `test_conflicts.py` | — | 第二批 5 个已存在、1 个附属文件跳过 | — |
| 3 | 两台相机同名不同大小，两张都保留并出报告 | `test_conflicts.py` | — | — | — |
| 4 | 同名同大小同时间跳过；同名同大小不同时间保留 | `test_conflicts.py` | — | — | — |
| 5 | 导入中拔出读卡器 | `test_import_safety.py` | — | — | 真实拔卡 |
| 6 | 导入中模拟断电 | `test_import_safety.py` | — | — | — |
| 7 | 目标空间不足，开始前拒绝 | `test_import_safety.py` | — | — | — |
| 8 | 识别内置设备时目标分区不出现在来源里 | `test_devices.py` | `test_ui_window.py` | — | 真实分区 |
| 9 | 拔掉目标盘后按钮禁用、重新接入后恢复 | `test_target_volume.py` | `test_ui_window.py` | 目标校验与按钮状态 | 真实拔盘 |
| 10 | 没有容器时间的视频按 mtime 归类并标注来源 | `test_capture_time.py` | `test_ui_preview.py` | 列表里显示"修改时间" | — |
| 11 | 偏移 +1h 后 23:30 进次日，首页有标记，重启恢复 | `test_capture_time.py` | `test_ui_settings.py` | 标记出现，文件进次日子文件夹 | — |
| 12 | 缩略图关闭或失败不影响导入 | `test_thumbnails.py` | — | — | — |
| 13 | U 盘照片不在常见目录：提示并可整盘扫描，重新插拔后仍是整盘 | `test_scan_scope.py` | `test_ui_preview.py` | — | — |
| 14 | 常见目录 3 张、别处 5000 张：只显示 3 张，可切整盘 | `test_scan_scope.py` | `test_ui_preview.py` | — | — |
| 15 | 附属文件开关开：CR3 与 XMP 一起导入；关：只导 CR3 | `test_sidecars.py` | — | 开关打开时 XMP 随主文件导入 | — |
| 16 | 目标已有同名 XMP：CR3 正常导入，XMP 跳过并报告 | `test_sidecars.py` | — | — | — |
| 17 | 目标已有 CR3（同大小同时间）：CR3 已存在，XMP 仍导入 | `test_sidecars.py` | — | — | — |
| 18 | 两张 UUID 相同的卡同时插入 / 先后插入 | `test_devices.py`、`test_scan_scope.py` | — | — | 真实双卡 |
| 19 | 删掉卡上若干照片后"重新扫描"，列表更新 | `test_scan_scope.py` | — | — | — |
| 20 | 第一次冲突改名 `_1`，再导入不出现 `_2` | `test_conflicts.py` | — | — | — |
| 21 | 源盘上仅大小写不同的两个同名文件都保留 | `test_conflicts.py` | — | — | — |
| 22 | CR3、JPG、XMP 同时导入：XMP 只导入一次并跟着改名 | `test_sidecars.py` | — | — | — |
| 23 | 导入进行中相关控件锁定，取消或完成后恢复 | — | `test_ui_window.py`、`test_ui_settings.py` | — | — |
| 24 | 时间偏移开关关闭时滑块为 0、无标记；打开后恢复 | — | `test_ui_settings.py` | — | — |
| 25 | 哈希校验显示"校验中"；不一致时失败并删临时文件 | `test_import_safety.py` | — | — | — |
| 26 | `P1013814.MP4` 这类视频取 00:01:06、日期 12 月 28 日 | `test_capture_time.py` | — | — | 真实相机视频 |
| 27 | `CON.JPG` 导入到 exFAT 目标：跳过并报告 | `test_import_safety.py` | — | — | 真实 exFAT 盘 |
| 28 | 把目标改到来源所在分区：拒绝并保留原目标 | `test_import_safety.py` | `test_ui_window.py` | — | — |
| 29 | 内置根分区整盘扫描不进入别的挂载盘 | `test_scan_scope.py`（模拟 st_dev） | — | — | 真实根分区 |
| 30 | 目标里指向源盘的符号链接子文件夹：文件失败，源盘无新增 | `test_import_safety.py` | — | — | — |
| 31 | 落盘时目标名被占用：失败、删临时文件、无 `_N` 副本 | `test_import_safety.py` | — | — | — |
| 32 | "不使用"或"固定名称"时未知日期的文件与其他文件同目录 | `test_subfolder.py` | — | — | — |
| 33 | 哈希校验开启、目标已有内容不同的同名 XMP：跳过并报告 | `test_sidecars.py` | — | — | — |
| 34 | 无内嵌缩略图的 PNG 能生成；损坏的 PNG 显示类型图标且不重试 | `test_thumbnails.py` | — | — | — |
| 35 | 导入中点退出并确认：取消导入、临时文件清理完才退出 | `test_import_safety.py`（取消与清理） | `test_ui_window.py`（确认与等待） | — | — |
| 36 | 导入中拔掉目标盘：进入"已中止、待清理"，可退出；重新接入后清理 | `test_import_safety.py` | — | — | 真实拔盘 |
| 37 | 目标里的 `2026` 是指向源盘的符号链接：源盘无新增，该批失败 | `test_import_safety.py` | — | — | — |
| 38 | 目标盘没有有效 UUID：换一块同卷标同类型但容量不同的盘，拒绝导入 | `test_target_volume.py` | — | — | 真实换盘 |
| 39 | 上次异常退出时目标盘没挂载：记录保留，之后接入时清理 | `test_residue.py` | — | — | — |
| 40 | 同批两个附属文件派生出同名目标：后一个跳过并报告 | `test_sidecars.py` | — | — | — |
| 41 | 目标里已有同名的悬空符号链接：该文件失败，链接还在 | `test_conflicts.py` | — | — | — |
| 42 | 全成功、无冲突的导入：汇总里没有"查看报告"按钮 | `test_conflicts.py`（不生成报告） | `test_ui_import.py` | 第一批的汇总里没有该按钮 | — |

## 真机验证时要看的

1. 插上读卡器后下拉框出现设备，拔出后自动消失；设备已插入但未挂载时出现提示。
2. 5000 个文件、64 GB 的卡：列表出现时间，以及系统监视器里的常驻内存。
3. 导入中途拔出读卡器、拔出目标盘：程序不崩溃，汇总和"待清理"状态正确，重新接入后残留被清理。
4. 相机 RAW 的缩略图和拍摄时间；视频的拍摄时间（对照相机里的时间）。
5. exFAT / NTFS 目标盘上的导入与冲突改名。
6. 打开"识别内置存储设备"后的来源列表。
