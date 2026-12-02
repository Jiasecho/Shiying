<p align="center">
  <img src="art/shiying.png" width="112" alt="拾影 · 影框收纳">
</p>

<h1 align="center">拾影 · Shiying</h1>

<p align="center">一个简洁的 Windows 视频下载与无损合并工具。</p>

<p align="center">
  <a href="https://github.com/Jiasecho/Shiying/releases/latest">下载 Windows 便携版</a>
  · <a href="使用说明.txt">使用说明</a>
  · <a href="https://github.com/Jiasecho/Shiying/issues">反馈问题</a>
</p>

## 可以做什么

- 粘贴网页链接，识别可下载视频；支持 B 站等解析组件覆盖的网站。
- 下载完整视频、仅音频或无声视频，自动选择当前账号可获取的最高质量。
- 默认同时下载 **2 个**，可调整为 **1～4 个**；下载中继续添加、识别其他链接。
- 剪贴板监听与单视频自动下载可按需开启；多视频页面支持勾选。
- HLS 点播清单（`.hls`、`.m3u8`）及音画分离媒体自动整理成可播放文件。
- 音画合并、多段拼接均保留原始编码，不重新压缩。
- 独立登录窗口保存本机账号状态，之后识别和下载自动复用。

## 使用

1. 从 [Releases](https://github.com/Jiasecho/Shiying/releases/latest) 下载 `Shiying-版本号-windows-x64.zip`。
2. 解压到一个固定文件夹，双击 **拾影.exe**。保留旁边的 `_internal`、`tools` 和许可文件。
3. 粘贴链接，识别后选择下载方式，再点击“下载所选”。当前下载会继续，新任务自动安排。

想复制链接后直接下载：开启顶部“复制后识别”，再在设置开启“只识别出一个视频时，自动加入下载”。

首次需要登录时，点击左侧“登录 / 网页捕获”，在独立的 Edge / Chrome 窗口中正常登录。该会话与日常浏览器资料分开，只保存在本机。网站仍可能要求重新登录、验证码或临时限制访问。

便携程序适用于 Windows x64。已在本机完成识别、三种下载模式、HLS、同时下载、多视频页面和合并测试；不代表所有网站始终可用。仅支持点播及账号已有观看权限的内容，不绕过 DRM。

## 从源码运行

需要 Python **3.12**、Microsoft Edge 或 Google Chrome，以及 FFmpeg / ffprobe。

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\scripts\setup_ffmpeg.ps1
.\.venv\Scripts\python.exe app.py
```

也可以自行将 `ffmpeg.exe` 和 `ffprobe.exe` 放到 `tools`，保留其许可证及构建来源说明。

```powershell
# 生成图标；SVG 原稿与多尺寸图标位于 art/
.\.venv\Scripts\python.exe scripts/generate_brand.py

# 源码与界面验证；全部测试使用合成会话和本机测试媒体
$env:NO_PROXY = '127.0.0.1,localhost'
.\.venv\Scripts\python.exe -m unittest test_bilibili_access test_bilibili_transfer test_browser_login test_app_login test_task_engine test_media_cards test_output_lock test_media test_workbench

# 构建并检查便携程序
.\build.ps1
.\.venv\Scripts\python.exe -m unittest test_packaged.PackagedTests
```

## 项目结构

| 文件 | 用途 |
| --- | --- |
| `app.py` / `workbench.py` | 程序入口与桌面界面 |
| `task_engine.py` | 独立识别、并行下载、取消与重试 |
| `core.py` / `output_lock.py` | 下载、合并、时长检查和同名输出保护 |
| `capture.py` | 用户主动打开的独立浏览器与登录复用 |
| `bilibili_adapter.py` / `hls_adapter.py` | B 站与 HLS 适配 |
| `art/` / `scripts/` | 原创标识、构建及发布辅助工具 |

本机设置、浏览器资料、登录文件、下载文件、日志及运行环境均不提交到仓库。发行包从程序和运行组件的明确清单重新组装，不包含开发者的使用资料。

## 第三方组件

主要使用 [yt-dlp](https://github.com/yt-dlp/yt-dlp)、[FFmpeg](https://ffmpeg.org/)、[Playwright](https://github.com/microsoft/playwright-python)、[CustomTkinter](https://github.com/TomSchimansky/CustomTkinter) 和 [Pillow](https://github.com/python-pillow/Pillow)。第三方组件保留各自版权和许可证，详见 [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)。

本项目自有源码暂未指定开源许可证；公开仓库不改变第三方组件的许可条件。
