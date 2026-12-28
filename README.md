# Aki-image-downloader

把 USB 读卡器、U 盘、移动硬盘里的照片和视频导入到指定目录，可按拍摄日期自动归入子文件夹。

- 技术栈：Python 3 + PyGObject（GTK4 + libadwaita）
- 许可证：MIT
- 项目地址：https://github.com/ABPolaris/Aki-image-downloader

需求说明（第七版）在 [docs/requirements.md](docs/requirements.md)，界面布局草图在 [docs/index.png](docs/index.png)。

## 运行

系统依赖：Python 3.12+、PyGObject、GTK 4、libadwaita、GExiv2、glycin、exiftool、ffmpeg、libraw 或 GEGL、udisks2。
Python 包：Pillow、xxhash、pymediainfo。

从仓库直接运行：

```
bin/aki-image-downloader
```

安装到当前用户（启动脚本、桌面入口、图标）：

```
scripts/install.sh              # 卸载：scripts/install.sh --uninstall
```

### 单文件可执行程序

```
python3 scripts/build.py        # 生成 dist/aki-image-downloader
dist/aki-image-downloader       # 直接运行
```

产物是一个约 145 KB 的可执行文件，只包含本项目的 Python 代码。Python 3、PyGObject、GTK4、
libadwaita 等依赖仍然用系统的，目标机器上要装好。默认用 `python3` 启动；想让文件绑定某个
解释器，用 `python3 scripts/build.py --python /usr/bin/python3`。

## 目录结构

```
bin/aki-image-downloader    启动脚本
data/                       .desktop 与图标
scripts/install.sh          用户级安装
scripts/build.py            打包成单文件可执行程序
docs/                       需求说明、布局草图与验收对照表
src/aki_image_downloader/
├── app.py                  应用入口与装配：AppContext、单实例、main()
├── core/                   纯逻辑，不依赖 GTK
│   ├── models.py           跨模块共享的数据模型
│   ├── paths.py            XDG 目录
│   ├── cancel.py           取消令牌
│   ├── formats.py          扩展名白名单与主文件优先级（4.2）
│   ├── capture_time.py     拍摄时间判定与时间偏移（4.3、4.4）
│   ├── sidecars.py         附属文件匹配（4.2）
│   ├── humanize.py         大小显示
│   ├── mounts.py           挂载表
│   ├── devices.py          udisks2 设备枚举与热插拔（4.1）
│   ├── scan.py             扫描与扫描范围（4.1）
│   ├── scan_cache.py       扫描缓存（4.1）
│   ├── settings.py         设置的保存（5）
│   ├── fsops.py            安全的底层文件操作
│   ├── target.py           目标卷校验与写入时绑定（4.5）
│   ├── naming.py           子文件夹命名、冲突判定与执行计划（4.5、4.6）
│   ├── importer.py         导入流水线（4.7）
│   ├── inflight.py         残留清理记录（4.7）
│   └── reports.py          导入记录与冲突报告（4.9）
├── metadata/               EXIF / 容器时间读取（4.3、7）
├── thumbnails/             缩略图生成、缓存与服务（4.8）
└── ui/                     GTK4 界面（3）
tests/
├── unit/                   各模块的单元测试
└── acceptance/             按需求第 8 节验收标准编写的黑盒测试
```

## 测试

```
python3 -m pytest                  # 全部
python3 -m pytest -m "not gui"     # 不需要图形显示的
xvfb-run -a python3 -m pytest      # 界面测试需要图形显示
```

- `tests/acceptance/` 里每个测试的文档字符串标着对应的验收编号。
- 界面测试标记为 `gui`，没有显示时自动跳过。并行跑多个 `xvfb-run -a` 会抢同一个显示，
  用 `xvfb-run -n <显示号>` 各指定一个。

## 开发约定

- 需求以 docs/requirements.md 为准，注释里用"4.6"这样的写法引用对应小节。
- `core/` 不导入 GTK。耗时操作在工作线程里跑，结果用 `GLib.idle_add` 送回主线程。
- 跨模块接口以各模块文件里的签名为契约。实现时不要改动其他模块的公开签名；
  确需改动时保留原签名可用，并在汇报里说明。
- 界面文案用简体中文，直接写字符串，不做 gettext。
- 文件名不是合法 UTF-8 时，Python 用 surrogateescape 表示；报告和日志里转义成 `\xNN`。
- 任何情况下都不写源文件系统；不覆盖、不删除目标中已有的文件（4.6 所述回退情况除外）。

## 已知的取舍与限制

- **真实设备没有在开发环境里验证过。** 开发环境里没有块设备，读卡器、U 盘、相机 RAW 的
  读取和热插拔需要在桌面会话里实测；自动化测试用临时目录和构造的样本代替。
- **整图解码限流。** 本机实测 GdkPixbuf 的 at-scale 和 glycin 的 set_scale 都不是真正的缩放解码
  （24MP 的图峰值内存约 104 MB），所以 HEIF/JXL/AVIF、PNG、TIFF 等格式是整图解码后缩小。
  这类解码同时最多 2 个（`thumbnails/service.py` 的 `MAX_FULL_DECODES`），这是需求 4.8 之外
  加的限制；JPEG 走 Pillow 的 draft 缩放解码，不受它限制。
- **缩略图内存。** 需求 6 的 300 MB 目标不含整图解码的瞬时峰值；应用自身在 5000 个文件时
  约占 56 MB，其余是 GTK 及其渲染器。
