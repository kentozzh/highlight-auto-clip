# highlight-auto-clip

Upload drama episodes through the local dashboard and choose how many highlights to produce. Qwen ranks events across one upload-ordered timeline. FFmpeg exports each selected highlight as an MP4.

[Chinese version](../README-zh.md)

## Install

Download the source using **Code → Download ZIP**, extract it and open PowerShell 7.1+ in the project directory. Install Python 3.11+, FFmpeg and ffprobe on PATH with H.264 (libx264) and AAC support. The service needs internet access and a DashScope key with access to a model that accepts video and audio.

```powershell
py -3.11 -m venv .venv
.venv/Scripts/python.exe -m pip install -e ".[test]"
.venv/Scripts/python.exe -m playwright install chromium
```

## Run

Add the project's `scripts\windows` directory to your Windows user `Path` once and open a new PowerShell window. To use it in the current window immediately, run `$env:Path += ";" + (Resolve-Path .\scripts\windows).Path` from the project root.

```powershell
hac web --port 8000
```

Replace `8000` with your preferred local port. If `DASHSCOPE_API_KEY` is unset, enter it at the prompt. The command opens the dashboard in your default browser when the service is ready and prints the URL. Press `Ctrl+C` to stop the service.

Check the episode order, enter a positive highlight count (default 1), select the output formats and submit. Results appear in order of their post-screening score. Several winners may come from one episode, and a highlight may cross an episode boundary. The prefixed format plays the entire highlight followed by the complete episode in which it starts. If the model finds fewer distinct events than requested, the dashboard shows the actual count and reason.

### Import and history

Each series accepts 1–200 MP4/MOV episodes, up to 500 MB each and 50 GB in total. The first episode number defaults to 1 and may start at 0.

- Local files sort numerically by filename. Use the up and down buttons to change the order before submitting.
- Paste public HTTP(S) video links or import a UTF-8 TXT file, one link per line. Blank lines are ignored. Reordering also updates the text.
- Download the XLSX template and fill in `短剧名`, `短剧集号`, and `video_url` on the first sheet. Preview groups episodes by title and checks consecutive numbers. Downloads start on submission. If a multi-series import partially fails, correct and resubmit only the failed series.

Keep the page open until submission finishes. Matching filenames, content, order, numbering and processing settings reuse an eligible batch by default. Forcing a new submission may incur additional model charges. Open `/batches` for server-side submission history or `/history` for usage, downloads and links to result pages.

### Finished videos

New batches deliver MP4 files under `成片/<series>/`. The series name comes from the first filename without the episode suffix or from the spreadsheet title. The fallback is `未命名剧`. Independent submissions use separate folders such as `重逢（第2批）`. Downloads use the same filenames as local exports.

- A single standalone highlight uses the actual episode range, e.g. `重逢第5-6集.mp4`. A narrower cut also shows the submitted range, e.g. `重逢第5集（提交第5-8集）.mp4`.
- Multiple highlights include their rank. Dual exports include the version, e.g. `重逢第5集（提交第5-8集）（高光2）（独立高光）.mp4`. Prefixed videos always include `（高光＋完整原片）`.
- Existing batches keep their original paths. Older published videos can still live under `jobs/.../work`. Keep that directory intact.

### Automatic media cleanup

**Keep your own originals.** As soon as the entire batch finishes, including partial success or failure, the dashboard removes staged uploads and downloads, temporary previews, unpublished renders and superseded backups. Published videos are retained indefinitely. SQLite keeps history, errors and checkpoints. Local files selected for upload stay untouched.

Startup also cleans finished legacy batches and interrupted uploads recorded by this version. Queued and running batches keep their inputs for recovery. A worker checks for pending deletions about every five minutes when available. The dashboard pauses new submissions below 10 GiB of free space on the job volume. Offline regression tools manage their own fixtures.

Use one service process per job directory. Set `MAX_PARALLEL_EPISODES` to change the default of two concurrent jobs. Each new batch uses one job. `CLIPPER_ROOT` defaults to `jobs` and stores uploads, checkpoints and temporary files. A directory named `jobs` has a sibling `成片` folder. Other directory names use `<CLIPPER_ROOT>/成片`. Restart with the same directory to resume interrupted jobs.

The defaults are Beijing (`DASHSCOPE_BASE_URL=https://dashscope.aliyuncs.com/compatible-mode/v1`) and `QWEN_MODEL=qwen3.8-omni-flash`. For another region, supply the compatible-mode base URL, key and audiovisual model enabled in that region. The service indexes the original files and analyzes windows of up to four minutes. It sends video, shot boundaries, pause markers and subtitle evidence to the model with a 7 MB inline video budget per request. Global ranking cites identified events and original-language dialogue. The shortlist can include up to three times the requested count.

Local Silero VAD checks speech near the proposed cuts. The model watches each rendered candidate to verify the event and dialogue, check for misleading cuts and write a title. A rejected candidate may get one repair attempt before a backup is tried. These additional requests incur charges. The review flag indicates a weak score or possible dependence on backstory. Voice activity detection cannot guarantee complete sentences.

Failed episodes and analysis windows are reported as gaps that a clip cannot cross. Submit the inputs again to recover from a failed batch or a missing export. This may incur new model charges. Once cleanup starts, `POST /batches/{id}/retry` returns `queued: false`. Set `CLIPPER_MEDIA_TIMEOUT_SECONDS` to change the per-process media timeout (default 1800).

### Event diversity, endings and titles

Before rendering a preview, the editor checks the retained dialogue against accepted clips. Blocking a replay with different event IDs requires at least two substantial lines in the same order, 82% coverage of the shorter text and 65% of the longer one, plus length and speech coverage checks. Silent clips require identical detailed event and action descriptions. A partial replay with additional dialogue can be flagged for comparison while both clips remain available. The decision records skipped events in `duplicate_events`. Selection continues within the existing candidate budget.

The same screening call supplies `review.beats` with evidence of conflict and the final action. One-sided announcements cap conflict at 3, opposing demands at 4. A flat ending caps at 3 and a reaction at 4. When conflict scores at least 4, an accepted reversal or a completed beat with a specific unresolved question can lift an ending from 3 to 4. Missing payoffs and clipped speech still fail screening. The original grades remain in `review`. See `ranking_detail` for adjusted grades. Older reviews without evidence retain their scores.

Expand the review details in the dashboard to inspect the supporting observations. Title checks flag unsupported motives, identities, amounts, outcomes and possible spoilers. Only well-supported visible actions from substantially retained scenes qualify for automatic rewrites. Original wording stays in `title_check.original`. Review flagged titles before publishing. The rules cannot resolve every ambiguity or language.

### Pacing

Pacing is enabled for ranked batches. Set `$env:CLIPPER_PACING = "0"` before startup to keep continuous cuts with tail correction. Clips under 15 seconds skip this step. The editor checks source frames, dialogue records and local speech activity before shortening a quiet opening or a long hold. It keeps at least one second of a still reaction. Removing a repeated long line requires matching speakers, words, audio waveforms and individual frames.

Each clip can lose at most 20% of its duration or 9 seconds, whichever is smaller, with up to two internal joins. In a live job the primary model reviews the actual edit with its join times. Failed optional probes leave the continuous cut intact. A render failure or rejected edit spends the existing repair attempt on a separately screened continuous version. Listen for changes in background music between episodes.

The dashboard shows playback duration and any trims or fallback. Each decision records retained source intervals in `spans`, pacing cuts in `omissions` and actual playback time in `duration_ms`. Batch timings include `pacing_probe_seconds` when probes ran, `pacing_removed_ms`, `jump_cuts` and `pacing_fallbacks`.

### Dialogue timing, opening checks and audio joins

Before ranking, the editor checks for dialogue compressed into roughly the first tenth of the window. It requires at least eight lines, a median duration of at most 550 ms and five or more unique quotations in at least three scenes. All matched quotations must fall in the right scenes after scaling by 10, with at most 20% already matching. Only the working copy of dialogue spans changes. Scene times, line IDs and source records are preserved. See `timings.dialogue_repairs` for evidence. Times remain estimates.

Each newly accepted preview gets an `opening_check` for the first three seconds or less. The dashboard distinguishes measured speech onset from a fallback estimate. Black frames and low motion with late or absent speech can prompt a closer look. Silence or a long shot alone carries no penalty. During live screening the reviewer identifies the actual hook or its absence. Probe time is recorded in `opening_probe_seconds`.

By default `CLIPPER_AUDIO_JOINS=adaptive` checks deliberate jumps between episodes. The outgoing side must be at least 10 dB louder across both 40 ms and 100 ms windows on either side, sufficiently loud and free of nearby speech or an existing fade. A gentle ramp attenuates its last 96–144 ms. Cut positions and playback duration are preserved. Continuous transitions and full-episode suffixes are unaffected. Set `$env:CLIPPER_AUDIO_JOINS = "legacy"` for the previous short fades. File recovery uses the recorded mode.

### Shortlist and preview safeguards

When screenings leave vacancies, a shortage explanation no longer ends the search. The editor requests a separate pass over windows with no nominated scenes, interleaves their picks, then searches the remaining windows if necessary. Each pool adds at most one ranking request before retries. All nominations together stay within three times the target. Duplicate, overlap and screening checks still apply. Additional rankings and screenings can incur charges. See `timings.recovery` for nominations and selections.

If a dialogue clock appears to use seconds and overshoots the window by about one second to 10%, the editor estimates its scale from the window length. This requires at least eight lines with a median raw length of at most 10 ms, five matching unique quotations across three scenes, at least 80% agreement after scaling and no remaining quote more than five seconds away. Only working timestamps change. See `timings.dialogue_repairs` for the estimates.

Set `$env:CLIPPER_PREVIEW_REFINEMENT = "0"` before startup to disable this group. Disabling pacing alone keeps the shortlist check and dialogue evidence for screening.

- Reorder a chronological prefix only when it contains at least eight picks, spans at least three starting episodes and covers at least two thirds of the list. Prefer supported single-episode picks, retaining every nomination and its order within each group. See `timings.priority`.
- Shorten a walk-in only with supporting scene, picture and speech evidence. For a single event, include a nominated line in the review only when timed captions agree and the entire line survives the cut. A short reaction after the last line can continue to the next verified cut for up to 1.5 seconds.
- A brief picture hold protects speech at an outgoing cut. A quiet, confirmed leak of the next episode can be trimmed. Both adjustments are bounded by three frames and 120 ms. Peak protection reduces the level by up to 6 dB, with the same gain for both output types.
- A sustained background can fade over the final 96–144 ms. Default batch previews also check captions and estimated dialogue in the last 800 ms and run speech detection with two different lead times. A sustained bed with sufficient speech clearance can receive a 320, 480 or 640 ms fade. Pictures, playback duration and the appended episode's envelope stay unchanged. See `tail_fade_ms` per clip and `timings.music_releases` per batch. Every changed preview requires a new verdict.

### Standalone viewing and repair decisions

Set `$env:CLIPPER_STANDALONE = "0"` before launch to disable these selection and repair rules. They are also off when preview refinement is disabled.

- For at least three episodes the shortlist prompt includes event duration and episode joins. On ranked lists of at least six picks across three starting episodes, keep the first two picks and prefer complete excerpts among the rest. The chronological fallback takes precedence. Every accepted edit still needs its own screening.
- If the first line is an answer, restore up to 3.8 seconds of a missing question only with dialogue, shot and speech evidence on the same episode. Roll back overlaps and record `restored_reason=question_answer`.
- A single decode can check a music bed with two speech contexts before the initial preview. For an explicit audio-only ending rejection, skip a retry that changes only the opening or still cuts through the quoted line. The rejection stands. Inspect `timings.screening_order` and `timings.skipped_repairs` for details.
- A short fade through white into another stable scene can hold the outgoing picture for 160–400 ms (5–12 frames). This requires a continuous single-episode clip of at least six seconds with audio, a dialogue anchor starting before the transition and no new caption in the held interval. Audio timing and the episode restart stay intact. The preview still needs a verdict. The hard-cut limit stays at 120 ms.
- Oversized review proxies use a faster encoding preset with the same frame rate, resolution and byte budget. Final exports keep their own encoding settings.
- Repeated nominations can reuse a screening in the same batch when the preview, evidence and review settings match. Changes to the reserve count or exclusions invalidate the reserve shortlist.
- Long-scene recovery is experimental and off by default. Set `$env:CLIPPER_EXCHANGE_REPAIR = "1"` to try it. After the regular shortlist is exhausted, an unfilled batch may restore dialogue omitted from a cropped single-episode scene. This can incur one additional paid review under the same acceptance criteria. See `timings.exchange_repair` for the outcome.

### Event boundaries and responses

Multi-episode analysis now supplies episode breaks on the local window clock. A long scene can cite a setup and response alongside the anchor. The editor validates these dialogue IDs, their order, episode and duration before using local timestamps. It checks the actual edit against the source evidence. Existing valid analysis checkpoints can still be reused. Compare fresh runs to measure changes in scene extraction.

Set `$env:CLIPPER_EVENT_BEATS = "0"` before launching to disable the new scene prompt, paired dialogue, walk-in changes and adjacent-conflict checks. These features also require standalone and preview refinements. Lists with at least six candidates across a batch of three or more episodes prioritize different conflicts. Related replies can remain eligible with a review note.

Use `python -m scripts.audit_mismatches --help` for offline diagnosis of paired screenings. `python -m scripts.package_production --help` exports verified fresh results and a manifest into a new directory.

### Cross-series acceptance and offline review

Round 14 checks the rendered tail before screening and can prioritize self-contained exchanges in batches of three or more episodes. This requires pacing and event checks. Set `CLIPPER_PRODUCTION_QC=0` to disable both changes. A verified one-to-three-frame shot leak may trigger a picture hold of at most 120 ms, preserving the audio and cut. Only the final preview goes to screening. New exports include SHA-256 checkpoints for selective recovery.

Only discretionary upgrades after filling all slots skip substantial episode joins. Local media preparation is cached during retries of a single analysis window. A failed window of at least two minutes with three requests and at least two timeouts can split into two on the next job retry. Successful halves have separate checkpoints. New evidence may require paid selection and screening again.

Use `python -m scripts.report_production --help` to combine fresh batches of different shows with full verification results. Save the report beside the named run directories, then pass it to `scripts.package_production --comparison`. Run `python -m scripts.review_page PATH_TO_PACKAGE` to generate a portable offline player. It hides editorial details by default and lets viewers export their comprehension ratings before closing the page.

### Dialogue evidence and first screenings

With the default settings, batches of at least three episodes supply the shortlist model with source-language turns, window-local speakers and times relative to the scene. The editor checks the setup, anchor and response against the source. The anchor may also be the setup or response. A single-episode scene of at most 55 seconds stays whole at nomination. Later cuts protect the validated lines. Longer scenes can still yield excerpts.

With at least six candidates, this step can swap one pair in the preview queue. A nomination anchored on the preceding question may take priority over an isolated yes or no when both end at the same point in the same episode. A quote found only in the adjacent episode can trigger a review note. Set `CLIPPER_GROUNDED_EVENTS=0` to disable this group of changes. It also requires the round 14 preview checks. Use fresh jobs to compare scene prompts because retries retain valid story windows.

Run `python -m scripts.audit_exchanges --help` to check dialogue coverage, first screenings, recuts and actual selections offline. The production report counts complete analysis and full delivery separately. Its estimate of clips understandable without context comes from the model.

For prefixed exports, audio checks measure the full episode and the retained cuts separately. Both versions use the larger headroom requirement. Repeated source ranges reuse probe results. Verify encoded peaks with `scripts.verify_outputs`. This audio check is independent of the dialogue setting.

### Audio faults, clipped flashes and stalled reads

Ranked screenings can report where an audible cut occurs, the sound involved and what was heard. When that is the only rejection, a continuous cut can retain the unaffected edge. A trial that leaves the reported defect unchanged can be skipped. A new speech cutoff also requires transcript evidence and agreement from two local voice checks. A skipped trial leaves the rejection in force. Revised media still require approval by the reviewer.

If a preview ends during a white flash, the checker can look beyond the cut in the original footage. A short picture hold requires a return to the same shot after the flash, a completed anchor and no known speech or captions in the affected interval. The audio and duration stay unchanged. The new picture must pass another local check before review.

The initial story read timeout defaults to 180 seconds. After a read timeout, identical retries within the same story window use a 120-second read timeout. Explicit `QWEN_ANALYSIS_TIMEOUT_SECONDS` values remain fixed. The attempt budget and upload rules remain unchanged.

Use `python -m scripts.audit_audio --help` to compare audio faults and recovery offline. Use `python -m scripts.plan_runs previous/production.json --workers 2` to estimate the effect of starting longer jobs first. The planner never launches jobs or changes the service queue.

### Consecutive production trials

Run `python -m scripts.assess_rollout first/production.json second/production.json --exclude previous/production.json --out rollout.json` in launch order. Each trial defaults to three shows, 30 episodes and a target of ten highlights. The report checks original file hashes, coverage, delivery, first-pass acceptance, verified exports and elapsed time. It distinguishes later episodes of a returning show from reuse of the same input.

Add `--with-review` to `scripts.package_production` to publish the review page alongside the verified media. The CSV includes original filenames and source intervals in milliseconds. Watch the full standalone cut with audio before revealing notes or switching versions. Export responses before closing the page. Use `python -m scripts.review_feedback delivery records.json --out feedback.json` with the last export from each session for that package. Each question has its own eligible response count. Playback history cannot establish viewer identity, audible playback or prior viewing in another session.

### Paired regression and later episodes

Nominations prioritize self-contained scenes. A retry for an isolated music or ambience cutoff can use a quieter ending within the proposed extension. Each new cut still requires a separate screening.

Use `python -m scripts.audit_windows --run series path/to/run --out windows.json` to count complete recoveries and remaining gaps across fresh runs offline. Repeat `--run` for more series. For delivery checks, `scripts.verify_outputs --workers 2` checks two exports concurrently. The default is one. Both modes reuse source indices and matching reference frames within a single report and fully decode each export.

If the only issue is a true peak warning, `python -m scripts.repair_peak production.json --series label --rank 1 --out new_directory` renders a new pair from verified local sources. It checks the video bitstreams against the originals and repeats the technical audit before saving the revision record.

### Screening and runtime

Before screening, the editor inspects original frames and audio around the end of each cut. It can trim a few leaked frames from the next shot and an adjacent black hold. Dialogue and intentional fades are protected. Accepted clips are ranked by opening (40 points), conflict (30), ending (25) and initial order (5). Dependence on backstory costs 10 points. Duration beyond 45 seconds costs one point per 2.5 seconds up to 15 points. This score helps prioritize review.

When the requested count is reached, an edit scoring below 70 with a weak dimension (conflict ≤ 3, ending ≤ 3 or opening ≤ 2) may be replaced. Untried nominations with at least two speaker changes are prioritized by speaker changes, questions, single-episode continuity and duration. These signals only prioritize previews. With pacing enabled, an extra trial may start on a verified cut just before the first spoken line. The removed lead must be silent, with at least 160 ms before speech and the existing action and dialogue protections.

`CLIPPER_EXTRA_REVIEWS` defaults to `2`. Set it to `0` to disable extra trials. The maximum is `3`. Each candidate has one preview version, without requesting another shortlist. **Live screening may incur extra charges.** Existing request retries and caching still apply. Failed, rejected and cached trials all consume slots.

A replacement must pass screening, cite conflict and ending evidence, stand alone, score at least 3 for opening and 4 each for conflict and ending, and have no flagged title, opening or dialogue overlap. It receives no initial ranking bonus and must reach 72 and beat the incumbent by at least 8 points. Other scores remain fixed. An optional failure preserves the accepted edit. See the dashboard, `timings.contenders` and `timings.extra_review_seconds`.

`CLIPPER_WINDOW_WORKERS` sets the number of concurrent story windows per batch (1–4, default 3). Two simultaneous jobs can therefore analyze six windows at once. Reduce to 2 or 1 if resources are tight or requests are rate limited. Use `timings.wall_seconds` for the duration of the latest run because parallel stages overlap. Uploads share a batch budget. Every third disconnect retry lowers the speed limit to 80% with a floor of 1 MB/s. Slower rates stay unchanged. Every five minutes without a disconnect retry, the previous cap is restored by one step up to the task's original setting. The timer resets after a rate change or disconnect retry.

Dual exports finish the standalone highlights first, then render up to two full-episode versions per batch at once. Set `CLIPPER_EXPORT_WORKERS=1` for serial export. Any value other than `2` also falls back to serial execution. Each file retains its own full decode, validation and recovery checkpoint. `timings.exports.prefixed.workers` reports the concurrency limit for this phase.

Set `QWEN_REVIEW_MODEL` to route ordinary single-episode, single-event first cuts to another audiovisual model. Cross-episode edits, multi-event edits and repairs use the primary model. The default uses the primary model throughout. Each version goes to one model.

| Environment prefix | Default output tokens | Read timeout in seconds |
|---|---:|---:|
| `QWEN_ANALYSIS` | 12288 | 180 |
| `QWEN_RANKING` | 8192 | 90 |
| `QWEN_REVIEW` | 1024 | 60 |

Append `_MAX_TOKENS` or `_TIMEOUT_SECONDS` to override a setting. Request retries and evidence validation share two retries per stage.

## Verify with a sample

Run the offline suite before setting the sample folder. The live test sends every direct MP4 in that folder to the model and incurs usage charges. Set a separate output directory to retain MP4s and the JSON report with source spans, stage timings, model usage and, for Beijing qwen3.8-omni-flash, estimated cost. The estimate uses CNY 0.8 per million input tokens and 2.7 per million output tokens. Actual billing may vary.

```powershell
.venv/Scripts/python.exe -m pytest -q
$env:CLIPPER_SAMPLE_DIR = "./samples/authorized"
$env:CLIPPER_LIVE_OUTPUT_DIR = "./samples/results"
.venv/Scripts/python.exe -m pytest -q -s tests/test_live_quality.py
```

For editorial acceptance, include fast dialogue, silent reactions, loud music and scenes that rely on backstory. Ask a first-time viewer to describe the conflict and whether they want to continue. Compare each edit with its source and record any changed meaning, clipped words or awkward audio cuts with timestamps.

To repeat a stored ranked batch in a new directory with the original order, count and variants, run `.venv/Scripts/python.exe -m scripts.regress_batch --live --baseline jobs --batch BATCH_ID --output outputs/regression-01`. This copies and hashes the inputs and makes billed model calls. The output includes before/after JSON files with local paths and story records. Use `--resume` only after the prior process exits.

Run `.venv/Scripts/python.exe -m scripts.verify_outputs --report outputs/regression-01/after.json --out outputs/regression-01/after-qa.json --compare-source` for offline decoding, timing, loudness and source frame checks.

Stop older services before upgrading. The scheduler and regression runner now lock their queue directory until all workers exit. Requests sent before a crash may incur another charge if the answer was never saved. On a fresh regression, add `--variants highlight prefixed` to publish all standalone clips before appending each clip's full starting episode. A resume keeps the original variants. Use `timings.model_usage` for per-run counters instead of summing cumulative checkpoints in `events.jsonl`. The default Beijing model also reports `timings.model_cost` at [list prices](https://help.aliyun.com/zh/model-studio/model-pricing). Missing usage, unreported cache hits, discounts and free quotas can affect billed amounts.

The verifier now samples both sides of episode restarts and jump cuts. Add `--max-sample-mae 5` to require matching source samples within five intensity levels of mean absolute error on 32×32 luma thumbnails. Run `.venv/Scripts/python.exe -m scripts.stress_batches --output outputs/stress-01 --batches 4` in a fresh directory to check serial and concurrent delivery, interruption recovery and missing-file repairs with marked synthetic videos and offline model responses.

For short final shots flagged by the audit, `.venv/Scripts/python.exe -m scripts.hold_tails --report outputs/regression-01/after.json --audit outputs/regression-01/after-qa.json --output outputs/tails-01` creates separate offline drafts. Only continuous, single-episode highlights with a confirmed hard cut within the last three frames and 120 ms qualify. The preceding picture stays on screen until the original audio boundary. The script checks the input and audio hashes and verifies the new files. Review drafts separately. They do not inherit the original screening verdict.

The audit flags black edges and possible shot changes in the last one to three frames. Review `possible_short_last_shot` manually. Transitions and reaction shots can also trigger this warning.

For offline comparisons, start from a continuous-cut report with story and candidate records, keep the original files in place and use new output directories. The benchmark compares serial and parallel proxy generation and scanning. Both replay runs verify source hashes, reuse accepted events and historical scores, correct tails, rerank, render and verify standalone clips. Match results by `original_rank`. The audit checks source frames on both sides of each internal join. In `edits.json`, `wall_seconds` covers editing, ranking and rendering. It excludes input verification and the subsequent audit. These commands make no model calls and provide no fresh semantic review.

```powershell
.venv/Scripts/python.exe -m scripts.benchmark_windows --report outputs/regression-01/after.json --output outputs/windows-02
.venv/Scripts/python.exe -m scripts.replay_batch --report outputs/regression-01/after.json --output outputs/continuous-02 --no-pacing
.venv/Scripts/python.exe -m scripts.replay_batch --report outputs/regression-01/after.json --output outputs/replay-02
```

The optional control uses the previous editor. Compare video payloads and actual audio levels only for identical inputs, events and retained intervals. The last command audits one suspected window. Adjust its offset and factor to the recorded data. Speech overlap measures timing only. The new replay includes opening checks in wall time.

```powershell
.venv/Scripts/python.exe -m scripts.replay_batch --report outputs/regression-01/after.json --output outputs/round3-control --round3
.venv/Scripts/python.exe -m scripts.compare_joins --before outputs/round3-control --after outputs/replay-02 --out outputs/joins.json
.venv/Scripts/python.exe -m scripts.audit_dialogue --report outputs/regression-01/after.json --offset-ms 1440000 --factor 10 --out outputs/dialogue.json
```

Use `--round4` to reproduce the earlier ranking. The default replay checks titles and skips duplicate events without requesting replacements. For historical reviews without `beats`, optionally supply a JSON object keyed by the original rank as a string. Each entry contains `event_ids`, the exact standalone MP4's `sha256` and `beats` (see `clipper.selection.Beats`). A mismatched event or video fails the run. Offline observations stay separate from recorded model grades and do not constitute fresh cloud screening.

```powershell
.venv/Scripts/python.exe -m scripts.replay_batch --report outputs/regression-01/after.json --output outputs/control-04 --round4
.venv/Scripts/python.exe -m scripts.replay_batch --report outputs/regression-01/after.json --output outputs/replay-05 --observations outputs/observations.json
```

For an offline comparison use a report that reached its count from the original shortlist. Key the extra screenings file by the first event ID. Include the complete `event_ids`, preview MP4 `sha256` and `review` (see `clipper.selection.Screening`). Start with `{}` to generate previews. Missing or mismatched notes stop the run and leave previews and `incomplete.json`. Review the previews, complete the file and use a new directory. The two versions share the initial renders. The new time adds the measured extra trials to the baseline, excluding verification, copying comparison files and cloud work.

```powershell
.venv/Scripts/python.exe -m scripts.replay_contenders --report outputs/regression-01/after.json --observations outputs/observations.json --screenings outputs/screenings.json --output outputs/replay-06 --budget 2
```

### Shortlist and cross-series checks

These offline checks read saved regression and verification reports. Replace the sample paths and choose new output files. The shortlist comparison counts first verdicts only and leaves unseen candidates unknown. Give each series a stable identifier. The catalog checks source fingerprints, exports and QA records. Only fresh runs that meet the target and pass verification count towards `fresh_verified_series`.

```powershell
.venv/Scripts/python.exe -m scripts.compare_priority --report outputs/run-a/after.json --out outputs/priority-a.json
.venv/Scripts/python.exe -m scripts.check_catalog --run series-a outputs/run-a/after.json outputs/run-a/qa.json --run series-b outputs/run-b/after.json outputs/run-b/qa.json --out outputs/catalog.json
```

### Comparing production runs on identical inputs

Retain each run's `after.json`, `qa.json`, original `events.jsonl`, sources and outputs. Pass one series identifier and two directories per pair. The comparison checks file hashes, episode order, quotas and variants. It separates first screenings, recuts and network retries, and distinguishes fresh production from analysis reuse, restarts and supplementary trials.

```powershell
.venv/Scripts/python.exe -m scripts.compare_production --pair series-a outputs/before-a outputs/after-a --pair series-b outputs/before-b outputs/after-b --out outputs/comparison.json
```

Keep concurrency and machine load comparable. Schedule decode audits and CPU-heavy tests after production timing. Read the backstory rate alongside delivered counts and the actual cuts.

### Opening edits and offline comparison

Live batches with pacing enabled try two additional opening checks for single events anchored to a specific line. They share the existing edit budget and semantic screening. Regular candidates can still fall back to the continuous cut. Extra candidates keep their one-preview limit.

- `previous_scene` can remove dialogue from the preceding scene. This requires adjacent events in one window, matching quoted dialogue in each event, separate speakers and a verified cut with at least 250 ms of clearance from speech on both sides. The dashboard prompts a listening check.
- `setup` can shorten a quiet opening shot on a clip of at least 35 seconds with at least four lines. It requires consistent dialogue and voice timing, continuous visible frames and limited motion. It preserves at least 1.2 seconds before the estimated first voice and uses the original frame timestamps. Review the action in context before publishing.
- Inspect `omissions` for the actual cuts and `timings.previous_scene_trims` and `timings.setup_trims` for counts. Recovery of missing files preserves previously accepted cuts.

Offline tools `replay_batch` and `replay_contenders` reproduce the previous opening behavior by default. Use `--new-openings` with reviewed observations and screenings bound to the exact new MP4 hashes. Compare against the preceding sixth-round replay. Both groups must pass verification and have identical sources, events, anchors, internal cuts and endings. The comparison measures the first retained speech in each file. A prior speaker may be audible earlier in the old version.

```powershell
.venv/Scripts/python.exe -m scripts.replay_contenders --report outputs/regression-01/after.json --observations outputs/observations-07.json --screenings outputs/screenings-07.json --output outputs/replay-07 --budget 2 --new-openings
.venv/Scripts/python.exe -m scripts.compare_openings --before outputs/replay-06/optimized --after outputs/replay-07/optimized --output outputs/opening-comparison.json
```

### Review prefetch and timing comparison

Once a review request is ready, one background worker can prepare the next local preview from the original shortlist. Screening stays in order. Prefetch never requests backups or extra trials. Selection checks overlaps and duplicates again and falls back to serial preparation if the worker fails. Set `$env:CLIPPER_REVIEW_PREFETCH = "0"` before launch to disable this on constrained machines. Retries of the same review verify the file contents before reusing prepared media. One rate limit or two timeouts during screening stop subsequent optional trials for this run. Required reviews continue and accepted results are retained.

The worker also prepares the next review video locally. Before sending, the client checks the path, SHA-256 and media budget again. A corrected tail, changed file or failed preparation triggers fresh preparation as needed. Set `CLIPPER_REVIEW_MEDIA_PREFETCH=0` to disable just this step. The `media_prepared`, `media_failures` and `media_seconds` fields in `timings.prefetch` report background successes, failures and elapsed time. `timings.model_usage.review` counts foreground preparations and reuse.

The workbench shows timing and usage for the latest run. The API reports requests, retries, media preparation, reuse and reported token counts by phase in `timings.model_usage`. Concurrent request times are added together. Prefetch overlap measures work done in advance. Compare wall times to measure the net saving.

Run this offline comparison using the replay above. It fixes the story, initial aligned intervals and recorded verdicts matched by video hash. It repeats the local edits, media preparation, selection and publication. The wait per review defaults to the median historical response time of single-request reviews. Override it with `--delay-ms`. Neither run calls the model service. Timing excludes initial story analysis, input verification and independent output checks. Choose a new output directory for every run.

```powershell
.venv/Scripts/python.exe -m scripts.benchmark_reviews --report outputs/regression-01/after.json --reference outputs/replay-07 --output outputs/reviews-serial
.venv/Scripts/python.exe -m scripts.benchmark_reviews --report outputs/regression-01/after.json --reference outputs/replay-07 --output outputs/reviews-pipeline --prefetch
.venv/Scripts/python.exe -m scripts.compare_reviews --serial outputs/reviews-serial --pipeline outputs/reviews-pipeline --output outputs/reviews-comparison.json
```

The comparison checks source hashes, preview hashes and order before proxy compression, decisions, final MP4 files and verification summaries. Encoder rate control can vary the inline payload lengths, which are reported separately. To compare multiple pairs, list the matching directories in order after `--serial` and `--pipeline`. Reverse the execution order for the second pair. The reported reduction uses the ratio of mean durations.

### Opening context and output verification

With pacing enabled, a short lead-in can recover the subject of an opening clause or a demand split from its reply by an analysis window. Checks use adjacent events, retained dialogue, speech gaps and original shots. The extension stays in one episode, is limited to single-event nominations and is capped at 3.8 seconds or one sixth of the original duration, whichever is shorter. It never reverses a previous opening trim. Uncertain or overlapping extensions keep the original start. A rejected lead-in uses the existing repair attempt to restore the start while preserving internal cuts. The new AAC frame alignment can change peaks, so extended edits check the true peak of retained audio and reserve headroom when necessary.

Tail cleanup preserves visible fades. It removes at most 160 ms of pure black at a confirmed transition with a sustained black interval, a following scene and a safe speech gap. The workbench shows overlapping measures of detected speech and sustained picture change in the first three seconds. Luma changes alone cannot establish story value. Title checks compare scene descriptions, complete retained lines and observed actions, distinguishing future plans from completed outcomes. Expand the review details to inspect the rationale. Uncertain claims remain flagged.

For offline replay use `--new-openings --quality` with `scripts.replay_batch`. Inspect changed videos and update their observations and SHA-256 hashes before running `scripts.replay_contenders`. Benchmarks select the rule set from the reference. The comparison requires two verified `benchmark_reviews` runs with matching sources, ranked events, wait settings and internal cuts. These examples disable simulated waiting to measure local work.

```powershell
.venv/Scripts/python.exe -m scripts.replay_contenders --report outputs/regression-01/after.json --observations outputs/observations-09.json --screenings outputs/screenings-09.json --output outputs/replay-09 --budget 2 --new-openings --quality
.venv/Scripts/python.exe -m scripts.benchmark_reviews --report outputs/regression-01/after.json --reference outputs/replay-07 --output outputs/control-09 --delay-ms 0
.venv/Scripts/python.exe -m scripts.benchmark_reviews --report outputs/regression-01/after.json --reference outputs/replay-09 --output outputs/updated-09 --delay-ms 0
.venv/Scripts/python.exe -m scripts.compare_quality --before outputs/control-09 --after outputs/updated-09 --output outputs/quality-09.json
```
