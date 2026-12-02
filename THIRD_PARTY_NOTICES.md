# 第三方组件说明

拾影的界面和调度代码与第三方组件分别保留各自版权。发布包中的 `licenses/` 目录包含构建环境中相关组件的许可证原文；运行目录内原有的 `LICENSE`、`NOTICE`、`COPYING` 等文件同时保留。

| 组件 | 来源 | 许可说明 |
| --- | --- | --- |
| Python | https://www.python.org/ | PSF License 及发行版附带许可 |
| yt-dlp | https://github.com/yt-dlp/yt-dlp | 源码 Unlicense；发行组件以所附许可为准 |
| FFmpeg / ffprobe | https://www.gyan.dev/ffmpeg/builds/ | 本机使用 9.0.2 essentials GPLv3 构建 |
| Playwright / Node.js | https://github.com/microsoft/playwright-python | Apache-2.0；Node.js 及其内含组件另附许可 |
| CustomTkinter | https://github.com/TomSchimansky/CustomTkinter | MIT |
| Pillow | https://github.com/python-pillow/Pillow | HPND 及内含组件附带许可 |
| Mutagen | https://github.com/quodlibet/mutagen | GPL-2.0-or-later |
| 其他 Python 依赖 | `requirements.txt` | 各自发行元数据中的许可证 |

## FFmpeg 构建来源

- 版本：`9.0.2-essentials_build-www.gyan.dev`，未修改二进制。
- 原始构建包：https://www.gyan.dev/ffmpeg/builds/packages/ffmpeg-9.0.2-essentials_build.zip
- FFmpeg 对应源码提交：https://github.com/FFmpeg/FFmpeg/commit/946fcce07b
- FFmpeg 对应源码归档：https://github.com/FFmpeg/FFmpeg/archive/946fcce07b.tar.gz
- 本次发行同时附带同版本源码归档：`ffmpeg-9.0.2-source.tar.gz`，与程序位于同一 GitHub Release。
- 构建配置及外部库版本：`tools/FFmpeg-README.txt`。
- 许可证原文：`tools/FFmpeg-LICENSE.txt`。

第三方名称及商标属于各自权利人。拾影未声称拥有这些组件。
