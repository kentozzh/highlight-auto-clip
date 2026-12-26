# Highlight Auto Clip · 短剧高光剪辑台

[英文说明](README.md) · [配置与测试指南](docs/guide-zh.md)

按剧集顺序批量筛选高光片段，复核后按评分交付 MP4。工作台在本机运行，视频、音频和对白证据会发送至云端 Qwen 进行分析和复核。

## 产品功能

- 支持 MP4、MOV、本地文件、视频直链和 XLSX 清单，可在提交前确认集序。
- 支持跨集选片，依据原声调整对白切点，并对实际试剪片段进行复核。
- 可选独立高光、高光后接起始整集，或同时导出两版。通过复核的片段不足时，工作台会提示实际数量和原因。

## 适用人群

需要从连续剧集中筛选候选片段，并在发布前查看成片的剪辑师和内容制作团队。

## 快速开始

安装 Python 3.11 或更高版本，以及支持 H.264、AAC 的 FFmpeg 和 ffprobe。将它们加入 PATH，在项目根目录使用 PowerShell 7.1 或更高版本执行以下命令。

```powershell
py -3.11 -m venv .venv
.venv/Scripts/python.exe -m pip install -e ".[test]"
.venv/Scripts/python.exe -m clipper.cli web --port 8000
```

按终端提示输入 DashScope 密钥，输入内容会隐藏。也可通过环境变量 `DASHSCOPE_API_KEY` 设置。浏览器会打开 `http://127.0.0.1:8000`。选择一集已获授权的素材，期望数量设为 1，提交后查看任务状态。若有片段通过复核，即可下载并播放 MP4。按 Ctrl+C 停止服务。

## 完整示例

按顺序导入三集，期望数量设为 1，同时勾选两种输出版本。如果入选场景从第 2 集延续到第 3 集，独立版会保留这段跨集高光。前置版先播放相同高光，再从头播放完整第 2 集。发布前请检查回接处的画面和声音。

## 交付内容

`clipper/` 包含工作台、任务队列和剪辑流程。`scripts/` 提供验收及审片工具。在项目根目录执行以下命令可运行离线测试。

```powershell
.venv/Scripts/python.exe -m playwright install chromium
.venv/Scripts/python.exe -m pytest -q --ignore=tests/test_live_quality.py
```

## 使用要求与限制

云端分析需要联网及可用的 DashScope 账户，调用可能产生费用。请确认素材允许提交至模型服务。自行保留原片。任务结束后会清理输入副本，本地记录仍可能保留文件名、对白和处理详情。请勿将密钥、媒体或任务数据库提交至版本库。

默认每批并行分析 3 个剧情窗口，同时最多导出 2 条前置版。复核请求仍按顺序发送。发布前请复看对白、切点和声音衔接。

## 许可与支持

此快照未附许可文件。安装和复现问题可查阅[使用指南](docs/guide-zh.md)，或通过 GitHub Issues 反馈。分享示例前请移除密钥、私有链接、日志和身份信息。
