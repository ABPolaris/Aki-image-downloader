# Aki-image-downloader

把 USB 读卡器、U 盘、移动硬盘里的照片和视频导入到指定目录，可按拍摄日期自动归入子文件夹。

- 技术栈：Python 3 + PyGObject（GTK4 + libadwaita）
- 许可证：MIT
- 项目地址：https://github.com/ABPolaris/Aki-image-downloader

需求说明（第七版）在 [docs/requirements.md](docs/requirements.md)，界面布局草图在 [docs/index.png](docs/index.png)。

## 状态

基础框架已搭好，模块实现进行中。`src/aki_image_downloader/` 下除 `core/paths.py`、`core/cancel.py`、
`core/formats.py`、`core/models.py` 外，其余模块目前是接口桩（函数体为 `NotImplementedError`），由子代理分批实现。

## 目录结构

```
src/aki_image_downloader/
├── app.py               应用入口与装配：AppContext、单实例、main()
├── core/                纯逻辑，不依赖 GTK
│   ├── models.py        跨模块共享的数据模型（已实现）
│   ├── paths.py         XDG 目录（已实现）
│   ├── cancel.py        取消令牌（已实现）
│   ├── formats.py       扩展名白名单与主文件优先级（已实现）
│   ├── capture_time.py  拍摄时间判定与时间偏移（4.3、4.4）
│   ├── sidecars.py      附属文件匹配（4.2）
│   ├── humanize.py      大小显示
│   ├── mounts.py        挂载表
│   ├── devices.py       udisks2 设备枚举与热插拔（4.1）
│   ├── scan.py          扫描与扫描范围（4.1）
│   ├── scan_cache.py    扫描缓存（4.1）
│   ├── settings.py      设置的保存（5）
│   ├── fsops.py         安全的底层文件操作
│   ├── target.py        目标卷校验与写入时绑定（4.5）
│   ├── naming.py        子文件夹命名、冲突判定与执行计划（4.5、4.6）
│   ├── importer.py      导入流水线（4.7）
│   ├── inflight.py      残留清理记录（4.7）
│   └── reports.py       导入记录与冲突报告（4.9）
├── metadata/            EXIF / 容器时间读取（4.3、7）
├── thumbnails/          缩略图生成、缓存与服务（4.8）
└── ui/                  GTK4 界面（3）
```

## 开发约定

- 需求以 docs/requirements.md 为准，注释里用"4.6"这样的写法引用对应小节。
- `core/` 不导入 GTK。耗时操作在工作线程里跑，结果用 `GLib.idle_add` 送回主线程。
- 跨模块接口以各模块文件里的签名为契约。实现时不要改动其他模块的公开签名；
  确需改动时保留原签名可用，并在汇报里说明。
- 界面文案用简体中文，直接写字符串，不做 gettext。
- 文件名不是合法 UTF-8 时，Python 用 surrogateescape 表示；报告和日志里转义成 `\xNN`。
- 任何情况下都不写源文件系统；不覆盖、不删除目标中已有的文件（4.6 所述回退情况除外）。

## 测试

```
python3 -m pytest
```

需要图形显示的测试标记为 `gui`，没有显示时自动跳过。

## 运行

实现完成后：

```
bin/aki-image-downloader
```

