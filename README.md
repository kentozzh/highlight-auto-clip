# Highlight Auto Clip

[Read in Chinese](README-zh.md) · [Configuration and testing guide](docs/guide.md)

Turn a series of drama episodes into ranked MP4 highlights. You choose the episode order and how many clips to request. The dashboard runs locally and sends video, audio and dialogue evidence to Qwen for analysis and review.

## What it does

- Import MP4 or MOV files, direct video URLs or an XLSX list. Confirm the order before analysis.
- Find scenes across episode boundaries, adjust cuts around speech and review the rendered clips.
- Download a standalone highlight, a highlight followed by its first full episode, or both. If too few scenes pass review, the dashboard reports the shortfall.

## Who it’s for

Editors and production teams who want to shortlist scenes from episodic footage and check the results before publication.

## Quick start

Install Python 3.11+, FFmpeg and ffprobe with H.264 and AAC support. In PowerShell 7.1+ at the project root, run

```powershell
py -3.11 -m venv .venv
.venv/Scripts/python.exe -m pip install -e ".[test]"
.venv/Scripts/python.exe -m clipper.cli web --port 8000
```

Enter your DashScope key at the hidden prompt or set `DASHSCOPE_API_KEY` in your environment. The dashboard opens at `http://127.0.0.1:8000`. Submit one authorized episode with a target of one highlight. Check the job status and play the resulting MP4 if a scene passes. Press Ctrl+C to stop the service.

## Worked example

Load three episodes in order, request one highlight and select both formats. If the chosen scene starts in episode 2 and ends in episode 3, the standalone file contains that scene. The second file plays the same highlight and then restarts episode 2 from the beginning. Check the transition before sharing.

## What’s included

The `clipper/` package contains the dashboard, queue and editing pipeline. The `scripts/` directory contains verification and review tools. Run the offline tests from the project root with

```powershell
.venv/Scripts/python.exe -m playwright install chromium
.venv/Scripts/python.exe -m pytest -q --ignore=tests/test_live_quality.py
```

## Requirements and limitations

Cloud analysis requires internet access and a compatible DashScope account. Requests can incur charges. Use only footage you may send to the provider. Keep original files separately. Finished jobs clean up their input copies, while local records may retain filenames, dialogue and processing details. Keep credentials, media and job databases out of version control.

The default batch uses three analysis workers and two workers for full-episode exports. Review requests remain sequential. Check dialogue, cut points and sound by ear before release.

## License and support

No license file is included in this snapshot. For installation or reproducibility questions, use the [guide](docs/guide.md) and GitHub Issues. Remove keys, private links, logs and identifying details before sharing examples.
