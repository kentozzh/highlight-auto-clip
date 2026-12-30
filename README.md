# Highlight Auto Clip

[Read in Chinese](README-zh.md) · [Quick start](#quick-start) · [Worked example](#worked-example) · [Troubleshooting](#troubleshooting) · [Configuration and testing guide](docs/guide.md)

Import a drama series in story order and choose how many highlights you want. The dashboard ranks scenes across the series, screens the edits and delivers MP4s that play on their own or lead into a full episode.

> **Keep your originals and check your rights to the footage.** The dashboard and FFmpeg run locally. Analysis and review send video with its original audio, dialogue and other evidence to Qwen in the cloud. Requests can incur charges. The service removes staged input copies when the batch finishes.

## What it does

- **Rank scenes across episodes.** Each series has its own target and ranking. Several highlights can come from one episode, and one event can span episodes. The number delivered depends on how many distinct events pass review.
- **Check the actual edit.** The editor uses shot boundaries, dialogue and local speech detection to adjust cuts. It checks for repeated events and sends rendered previews to the model. Open the results to inspect scores, title evidence and review flags.
- **Choose one or both formats.** Export standalone highlights, highlights followed by their first full episode, or both. Three accepted highlights produce six MP4s if both formats export successfully.
- **Revisit results.** The batch history lists submissions. The clip history shows usage for the run, downloads and links to job details.

## Who it’s for

Editors can try a single episode to check dialogue and cut points before processing an entire series. Production teams can submit several shows in one spreadsheet and review each delivery separately.

## Quick start

### 1. Check your environment

Use **Code → Download ZIP** and extract the archive, or clone the repository. Open PowerShell 7.1+ in the directory containing `pyproject.toml`. You need Python 3.11+, FFmpeg with `libx264` and AAC encoders, ffprobe and a DashScope key for a model that accepts video and audio.

```powershell
python --version
ffmpeg -hide_banner -encoders | Select-String 'libx264|\baac\b'
ffprobe -version
```

Check for a Python version, both encoders and an ffprobe version. If you use the Windows Python launcher, substitute an installed version such as `py -3.11` for `python` below.

### 2. Install and start the dashboard

```powershell
python -m venv .venv
.venv/Scripts/python.exe -m pip install -e .
.venv/Scripts/python.exe -m clipper.cli web --port 8000
```

If `DASHSCOPE_API_KEY` is unset, paste your key at the hidden terminal prompt and press Enter. The service opens your default browser. You can also visit the [local dashboard](http://127.0.0.1:8000/). Leave the terminal running and press `Ctrl+C` to stop.

On subsequent runs, use `.\scripts\windows\hac.cmd web --port 8000` from the project root. To use `hac web` from a new terminal, add the full path to `scripts\windows` to your user `Path`.

### 3. Verify your first highlight

The dashboard labels are in Chinese. The local file option and standalone export are selected by default.

1. Drop one MP4 or MOV with a complete event into the file picker. Check the order and the first episode number.
2. Set the highlight count to `1`, leave only the first output option selected and click the start button. Keep the page open until submission completes.
3. Follow progress on the result page. Download and play the MP4 when ready. Listen for a complete first and last line. If no scene passes, check the job details for a shortfall explanation or processing errors.

### Import a batch

Each series accepts **1–200 episodes**, up to **500 MB per episode** and **50 GB per series**. Files and URLs receive consecutive numbers in the order you confirm. The starting number defaults to `1` and can be any valid nonnegative episode number, including `0`.

| Source | Prepare | Check before submitting |
| --- | --- | --- |
| Local files | Select or drop MP4 or MOV files. | Filenames sort numerically. Use the up and down buttons to reorder. For episodes 5–8, set the first number to `5`. |
| Download URLs | Paste public HTTP(S) video links or import a UTF-8 TXT file with one link per line. | Blank lines are ignored. Use distinct URLs within a series and keep them valid through the download. |
| Excel workbook | Download the template and keep the header row unchanged. On the first sheet, enter the series title in column A, the episode number in B and the direct video URL in C (`video_url`). | The XLSX limit is 5 MiB and 10,000 data rows. Use consecutive, unique episode numbers per title. Preview the groups first. Downloads start on submission. |

Each show in a workbook gets the same highlight target and format settings. If some submissions fail, keep the successful batches and resubmit only the corrected shows.

## Worked example

Load `Reunion-EP01.mp4`, `Reunion-EP02.mp4` and `Reunion-EP03.mp4` in order. Set the first episode and target count to `1` and select both formats. Suppose the selected confrontation starts near the end of episode 2 and continues into episode 3. When both exports finish, download the two MP4s from the result page or find them in the `Reunion` subfolder of the delivery directory.

| Output format | What to check |
| --- | --- |
| Standalone highlight | The highlight spans the episode boundary. Listen for clipped dialogue or a sudden volume change. |
| Highlight followed by the full episode | The same highlight plays first, then episode 2 restarts from the beginning. Check the transition into the full episode. |

The app uses Chinese labels in output filenames. In this example, `2-3` identifies the episodes used and `1-3` identifies the submitted range. The second range appears only when the two differ. Multiple highlights include a rank.

The series folder takes its name from the first filename without the episode marker or from the workbook title. If no title is available, the app assigns a placeholder. Each new batch of the same show gets a separate numbered folder.

## What’s included

| Location | Purpose |
| --- | --- |
| [clipper/](clipper/) | Local dashboard, job queue, model requests, editing and export. |
| [scripts/](scripts/) | Windows launcher, output verification, offline replay and review tools. |
| [tests/](tests/) | Offline tests and a separate paid integration test. |
| `jobs/` | Default job directory. `jobs.sqlite3` stores history and checkpoints. Working directories hold temporary media. |
| Delivery directory | By default, this folder sits alongside `jobs/` in the project root. Published videos remain on disk and are available through the dashboard. |

### Offline verification

The dashboard itself does not require Playwright. From the project root, install the test dependencies and browser, then run the suite with the live model test explicitly excluded.

```powershell
.venv/Scripts/python.exe -m pip install -e ".[test]"
.venv/Scripts/python.exe -m playwright install chromium
.venv/Scripts/python.exe -m pytest -q --ignore=tests/test_live_quality.py
```

See the [configuration and testing guide](docs/guide.md) for sample runs, output verification and offline review pages. Live model tests can incur charges.

## Requirements and limitations

### Common settings

Set environment variables in the same PowerShell window before launch. Restart the service after changes. Run only one service process per job directory.

| Environment variable | Default | Purpose |
| --- | --- | --- |
| `DASHSCOPE_API_KEY` | Interactive prompt | Set in advance for noninteractive use. Keep the key out of the repository. |
| `DASHSCOPE_BASE_URL` | `https://dashscope.aliyuncs.com/compatible-mode/v1` | Beijing endpoint. When switching regions, check the key and model access together. |
| `QWEN_MODEL` | `qwen3.8-omni-flash` | Primary model for analysis, ranking and review. It must accept video and audio. |
| `CLIPPER_ROOT` | `jobs` | If the job directory is named `jobs`, the delivery directory sits alongside it. Otherwise, the app creates the delivery directory inside the job directory. |
| `MAX_PARALLEL_EPISODES` | `2` | Concurrent jobs. Each new batch uses one job slot. |
| `CLIPPER_WINDOW_WORKERS` | `3` | Parallel analysis windows per batch, from 1 to 4. Review requests remain sequential within the batch. |
| `CLIPPER_EXPORT_WORKERS` | `2` | Up to two concurrent full-episode exports per batch. Set to `1` for serial export. |
| `CLIPPER_MEDIA_TIMEOUT_SECONDS` | `1800` | Timeout in seconds for each media process. |

If you see repeated rate limits, try one batch and one analysis window at a time on the next launch.

```powershell
$env:MAX_PARALLEL_EPISODES = "1"
$env:CLIPPER_WINDOW_WORKERS = "1"
.venv/Scripts/python.exe -m clipper.cli web --port 8000
```

### Recovery and retention

- **Repeat submissions.** Matching names, file contents, order, starting number, target count, formats and processing settings can reuse a queued, running or successfully completed batch. Forcing a fresh submission may incur new charges.
- **Interrupted runs.** Wait for the old process to exit, then restart with the same job directory to recover unfinished work. Find results in the batch history (`/batches`) or clip history (`/history`).
- **Finished batches.** Success, partial success and failure all trigger cleanup of uploaded and downloaded copies, previews and unpublished renders. Local originals stay untouched. History can retain filenames, dialogue and errors. Keep the job directory intact because older deliveries may still reside under `jobs/.../work`.

### Troubleshooting

| Symptom | What to do |
| --- | --- |
| `Cannot listen` or no browser window | Try `--port 8001` if the port is occupied. Once the service is ready, open the URL printed in the terminal. |
| Submission returns `507` | The service pauses new submissions below 10 GiB free on the job volume. Free space for input copies, previews and exports. |
| Fewer highlights than requested | Check the shortfall explanation, failed episodes and analysis windows. Clips cannot cross gaps. Duplicate events and rejected edits are skipped. |
| Failed batch or missing export | Once cleanup begins, the batch can no longer regenerate the file. Resolve the error and resubmit the originals. New charges may apply. |

Before publishing, check titles, dialogue, audio transitions and story context. Speech detection cannot guarantee complete sentences, and the model can misinterpret relationships or outcomes.

## License and support

Highlight Auto Clip is licensed under the [Apache License, Version 2.0](LICENSE).

For help, consult the [configuration and testing guide](docs/guide.md) or open a [GitHub issue](https://github.com/kentozzh/highlight-auto-clip/issues) with system and tool versions, reproduction steps and a sanitized error message. Remove keys, private URLs, media, full logs and identifying information.
