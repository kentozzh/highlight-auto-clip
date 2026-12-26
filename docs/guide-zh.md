# highlight-auto-clip

在本机网页批量上传剧集，按上传顺序建立全局时间线。云端 Qwen 根据剧情证据选出候选，程序依据原声调整切点，从原片渲染并逐条复核，交付通过检查的 MP4。

[English version](../README.md)

## 安装

通过 **Code → Download ZIP** 下载并解压源码，在项目目录打开 PowerShell 7.1 或更高版本。安装 Python 3.11 或更高版本，将支持 H.264（libx264）和 AAC 的 FFmpeg、ffprobe 加入 PATH。运行时需要联网，并准备能调用视听模型的 DashScope 密钥。

```powershell
py -3.11 -m venv .venv
.venv/Scripts/python.exe -m pip install -e ".[test]"
.venv/Scripts/python.exe -m playwright install chromium
```

## 运行

首次使用时，把项目的 `scripts\windows` 目录加入 Windows 用户环境变量 `Path`，然后重新打开 PowerShell。要在当前窗口立即使用，可在项目根目录执行 `$env:Path += ";" + (Resolve-Path .\scripts\windows).Path`。

```powershell
hac web --port 8000
```

将 `8000` 换成所需的本机端口。若尚未设置 `DASHSCOPE_API_KEY`，按提示输入密钥。服务就绪后会自动打开默认浏览器，终端也会显示访问地址。按 `Ctrl+C` 停止服务。

在工作台确认剧集顺序，填写「期望高光数量」（默认 1），勾选输出版本并提交。结果按成片复核后的排序分展示，每条高光独立下载。同一集可以入选多条，高光也可以跨集。「高光＋完整原片」在每条高光后接其涉及的第一集完整视频。例如，高光从第 2 集延续至第 3 集，成片会先播放这段跨集高光，再从头播放完整第 2 集。素材中可选的独立事件不足时，工作台显示实际数量和原因。

### 导入与记录

每部剧支持 1–200 集 MP4/MOV，单集最多 500 MB，整剧最多 50 GB。起始集号默认 1，可从 0 开始。

- **本地文件**按文件名中的数字排序，可用「上移」「下移」调整。按确认后的顺序从起始集号连续编号。
- **下载地址**支持粘贴公网 HTTP/HTTPS 视频直链或导入 UTF-8 TXT。每行一集，跳过空行，调序时同步更新地址列表。
- **Excel 导入**可下载 XLSX 模板，在首张工作表依次填写「短剧名」「短剧集号」「video_url」。按剧名分组，每部剧集号须连续。选择后先预览，提交时才下载。多剧导入按剧显示结果，部分失败时只需修正并重传失败的剧。

下载和提交期间请保持页面打开。相同文件名、内容、集序、起始集号及处理设置默认复用排队中、执行中或成片完整的成功批次，勾选「仍重新提交」会新建批次，可能再次产生模型费用。「整剧记录」按提交时间倒序列出服务端批次。「剪辑记录」可展开本次用量和成片下载，进入任务详情可查看复核依据和失败原因。

### 本地成片

默认在项目根目录的 `成片/剧名/` 中交付 MP4。剧名来自首个文件名（去掉集号）或 Excel 的短剧名。无法识别时使用「未命名剧」。同剧独立提交依次使用 `剧名（第2批）` 等目录。下载文件名和本地成片一致。

- 单条独立高光按实际剪入的首尾集号命名，如 `重逢第5-6集.mp4`。与提交范围不同时补充范围，如 `重逢第5集（提交第5-8集）.mp4`。
- 同批多条高光追加排名。双版本追加版本名，如 `重逢第5集（提交第5-8集）（高光2）（独立高光）.mp4`。前置版始终标注「高光＋完整原片」。
- 升级前的成片沿用原路径。请勿手动清空 `jobs`，部分旧批次的成片仍在 `work` 下。

### 素材自动清理

**请保管好自己的原片。** 工作台在整批任务结束时立即删除上传、链接下载和 Excel 导入的素材副本、临时预览、未发布的导出和旧版备份。失败和部分成功也执行同样的清理。正式成片永久保留，任务记录、错误信息和检查点保存在 SQLite 中。清理只处理任务目录里的程序文件，不会删除你选择上传的本地原件。

启动服务时会补清已结束的历史批次和新版服务意外退出时未提交的素材。排队和运行中的任务保留素材供恢复。文件被占用时会标记为待清理，工作线程每隔约 5 分钟检查一次，忙碌时顺延。任务盘剩余空间不足 10 GiB 时暂停接收新提交，释放空间后可再次提交。离线回归脚本单独管理测试目录。

每个任务目录运行一个服务进程。`MAX_PARALLEL_EPISODES` 默认为 2，控制并行任务数，每个新批次占用一个任务。`CLIPPER_ROOT` 默认指向 `jobs`，保存素材、检查点和临时文件。目录名为 `jobs` 时，`成片` 与其同级，其他自定义目录则使用 `<CLIPPER_ROOT>/成片`。重启时使用同一目录可恢复中断的任务。

升级前先完全退出旧服务。新服务和回归脚本启动时会独占该目录的队列锁，最后一个工作线程退出或进程结束后释放。不同目录可同时运行。请保留任务目录中的 SQLite 文件。崩溃前已发出但未写入断点的请求，恢复时仍可能重复计费。

默认使用北京服务（`DASHSCOPE_BASE_URL=https://dashscope.aliyuncs.com/compatible-mode/v1`）和 `QWEN_MODEL=qwen3.8-omni-flash`。切换区域时，请一并设置该区域的兼容接口根地址、密钥和已开通的视听模型。每次视听请求的内联视频预算为 7 MB。程序按最多 4 分钟的窗口从原片生成分析视频，将视频、镜头、停顿和字幕发给模型。全局排名使用带唯一编号的事件和原语种对白，候选数量上限为目标数量的三倍。

本地 Silero VAD 在切点附近检测人声。模型观看实际剪出的片段，核对事件、对白、关键动作与上下文，并根据片段生成中文标题。检查失败时最多修剪一次，再尝试候补。复核会产生额外模型用量。「建议复看」表示可能依赖前情或吸引力偏弱。语音活动检测无法保证语义完整，发布前建议抽听。

无法读取的剧集和失败窗口会在结果中列出，剪辑不会跨越这些缺口。批次结束后，技术错误或成片丢失需要重新提交素材，可能重新计费。原批次的 `POST /batches/{id}/retry` 返回 `queued: false`。可用 `CLIPPER_MEDIA_TIMEOUT_SECONDS` 调整单次 FFmpeg、ffprobe 的超时，默认 1800 秒。

### 片尾和排序

试剪前检查原片切点附近的画面。确认新镜头只闪入几帧时，程序会尝试把出点收回到换镜处，或移除闪入镜头前的长黑场。检测到人声或可能损失关键对白时保留原切点。普通淡出不作处理。复核和导出使用同一个切点。

通过复核后再排序。开场、冲突和收尾分别占 40、30、25 分，初选顺序最多占 5 分。依赖前情扣 10 分，超过 45 秒的部分每 2.5 秒扣 1 分，时长最多扣 15 分。排序分用于安排复看顺序，不能预测观众留存。

满额后，如果有片段排序分低于 70，且满足冲突 ≤ 3、收尾 ≤ 3、开场 ≤ 2 中的任一项，程序会检查初选名单里尚未尝试的候选。只考虑片内有至少两次说话人切换的对话，按切换次数、问句数量、是否单集和时长安排试剪。这些信号只决定试剪顺序。开启节奏调整时，额外试剪还会尝试从首句前的真实切镜开始，要求开头无人声、首句前至少留 160 毫秒，继续保护关键动作及对白。

`CLIPPER_EXTRA_REVIEWS` 默认 `2`，可设为 `0` 关闭，最大 `3`。每条增审候选只试剪一个版本，不另请求补选名单。**正式任务可能增加付费复核**，缓存可复用，传输或响应异常时原有请求重试仍生效。拒绝、探测失败及缓存命中均占候选配额。

替代片需通过完整性复核，提供冲突和收尾证据，可独立理解，开场至少 3 分、冲突与收尾各至少 4 分，且无标题待核对、开场风险或部分对白重复提示。替代片不计初选加分，至少 72 分且高出原片至少 8 分才替换。未替换条目保持原分。额外复核失败时保留原片，工作台可展开核对。详见 `timings.contenders` 和 `timings.extra_review_seconds`。

### 事件去重、收尾与标题

每次试剪前，用实际保留区间内的原语种对白与已入选的高光对照。不同事件编号下，至少两句有实质内容的台词按相同顺序重现、短文本覆盖率至少 82%、长文本覆盖率至少 65%，并且通过长度和对白占比等检查，才按重复回放跳过。无对白时，须有一致的详细场景描述和动作证据。部分情节重合而长版还有后续时，工作台会提示对照，保留两条。被跳过的事件记录在决策的 `duplicate_events` 中。程序在现有候选预算内继续选片。

正式复核在同一次请求中记录 `review.beats`，说明冲突如何升级、最后发生了什么、还留下什么问题。单方告知的冲突分最高 3 分，正面对立最高 4 分。平淡收尾最高 3 分，单纯反应最高 4 分。冲突至少 4 分且通过完整性复核时，明确的反转或留下具体问题的完整悬念可把原收尾 3 分调至 4 分。缺失关键动作、说话被截断等仍拒绝入选。原分保存在 `review`，实际用于排序的分数见 `ranking_detail`。旧复核缺少结构化证据时沿用原分。

工作台可展开复核依据。标题检查会提示未经证实的动机、身份、金额、结果和可能剧透的表述。只有在可见动作证据充分、事件保留较完整时才自动改写，原文保存在 `title_check.original`。建议发布前核对标有「标题待核对」的条目。规则没有覆盖所有语言或歧义。

### 节奏调整

批量选片默认开启节奏调整。启动前设 `$env:CLIPPER_PACING = "0"` 可关闭，保留片尾校正和连续剪辑。长度不足 15 秒的片段跳过节奏调整。程序结合原片画面、对白记录和本地人声检测，尝试缩短无对白的开场铺垫和长时间停留的画面。静止反应至少保留 1 秒。只有相邻长句的说话人、文字、音频波形和逐帧画面都相符，才考虑删掉第二次回放。

每条最多缩短 20% 且不超过 9 秒，最多增加两个内部剪点。正式任务会把调整后的实际成片和接缝时间交给主模型复核。若局部探测不可用，保留连续版。若调整版渲染失败或未通过复核，使用原有的一次修剪机会尝试连续版，并单独复核。跨集配乐仍可能变化，建议抽听接缝。

工作台显示实际播放时长、缩短原因或回退状态。决策记录中 `spans` 是原片全局时间线上的保留区间，`omissions` 记录节奏调整删去的区间，`duration_ms` 是保留区间的总播放时长。每批的 `timings` 记录探测耗时 `pacing_probe_seconds`（发生探测时）、删减时长 `pacing_removed_ms`、接缝数 `jump_cuts` 和已采用的回退数 `pacing_fallbacks`。

### 对白、开场与跨集音频

对于疑似以秒填写、末句换算后超出窗口约 1 秒至 10% 的对白，系统会尝试按窗口长度估算比例。每窗至少 8 句，原始句长中位数不超过 10 毫秒，校正后至少 5 处唯一引句落入至少 3 个对应场景，匹配率须达到 80%，其余引句偏差不能超过 5 秒。只修改选片用的时间，保留原始记录供核对。该估算不能代替逐句听校。

批量排名前检查对白时间。若至少 8 句对白集中在窗口最初约十分之一、句长中位数不超过 550 毫秒，且至少 5 条不重复的台词能在 3 个或更多场景的证据中唯一定位，程序才尝试校正。所有可核对引句乘以 10 后都须落入各自场景，且原本匹配的比例不超过 20%。只调整排名和剪辑所用的对白区间，保留原始记录、台词编号和场景时间。`timings.dialogue_repairs` 记录校正依据。对白仍为估计时间。

通过复核的预览会检查开头最多 3 秒。`opening_check` 记录首段人声、片头黑场、镜头和画面变化。探测失败时可以用对白记录估计首句时间，工作台会区分估计和实测。单凭无人声或长镜头不会扣分。正式任务在复核时要求模型指出前三秒内具体吸引人的动作、对白或情境。开场探测耗时见 `opening_probe_seconds`。

跨集跳剪默认使用 `CLIPPER_AUDIO_JOINS=adaptive`。只有接缝前后各 40 和 100 毫秒的音量降幅均达到 10 dB，且前段足够响、无明显自然淡出、附近未检测到对白等条件成立时，才会把前段最后 96–144 毫秒逐步减弱。保留剪点与时长，不混入已删除的声音。连续跨集和片后附带的整集不参与此处理。可设 `$env:CLIPPER_AUDIO_JOINS = "legacy"` 恢复原有的短淡入淡出。补齐历史成片时沿用原决策的模式。

### 初选与试剪保护

初选试剪后仍未满额时，即使模型给出了素材不足说明，也会检查尚未提名的场景。先合并请求单独评估没有提名的剧情窗口，交替尝试不同窗口的候选，再按需从其他窗口的剩余场景补选。两轮各最多一次文本提名请求，模型异常仍可能重试。所有候选合计不超过目标的三倍，沿用去重、时间冲突检查和成片复核，满额即停止补选。额外提名和试剪复核可能增加费用。记录见 `timings.recovery`，原始说明保留在 `candidates` 检查点。

默认开启。启动前设置 `$env:CLIPPER_PREVIEW_REFINEMENT = "0"` 可关闭本组改动。仅关闭 `CLIPPER_PACING` 时仍会检查初选顺序和复核证据。

- 初选名单开头至少 8 条严格按时间递增、占全表至少三分之二，且涉及至少 3 个起始集时，优先尝试有明确台词或画面依据的单集片段。保留原候选和组内顺序。可在 `timings.priority` 查看实际调序数量。
- 精简走入镜头的铺垫前，同时核对剧情、画面变化和原声。对于有内嵌字幕的单事件，只有剪后仍完整保留关键对白且文本、时间吻合，才会把该句交给复核模型核对。关键台词恰好落在片尾时，可补足下一个硬切前的短反应镜头，最多延长 1.5 秒。新画面仍需通过完整性审核。
- 下一镜头误入末尾时，必要的对白可以配合上一画面短暂停留。跨集多带画面时只在确认是相邻新场景、接缝安静且不影响对白后收回。两种调整都限 3 帧、120 毫秒以内。峰值保护最多降低 6 dB，独立版和前置版使用同一增益。
- 持续较响的背景声可在最后 96–144 毫秒淡出。默认批量试剪还会检查末尾 800 毫秒的字幕与对白记录，以及两段不同长度的原声。确认配乐持续且有足够无人声空间时，按可用长度采用 320、480 或 640 毫秒淡出。保留高光的画面、时长和回接整集的原有包络。每条的淡出长度见 `tail_fade_ms`，长淡出入选数见 `timings.music_releases`。变更后的试剪须重新复核。

### 陌生观众与复剪

启动前可设 `$env:CLIPPER_STANDALONE = "0"` 仅关闭以下选片和复剪规则。关闭 `CLIPPER_PREVIEW_REFINEMENT` 也会关闭这些规则。原先的完整性审核、试剪去重和按需补选继续生效。

- 至少 3 集时，初选会参考事件时长和跨集位置，优先有明确起因和回应的独立冲突。常规名单至少 6 条、涉及 3 个起始集时，保留前两位，优先尝试其余候选中剪点较完整的片段。按时间排列的长名单仍走原调序逻辑。没有删除候选，也不会因为排序变化给成片免审。
- 开场只有回答时，对照提问与回答、说话人、字幕或片中引句、原声和硬切位置。证据充分才补回不超过 3.8 秒的同集内容。若与其他入选片重复，撤回补句。补回的内容记为 `restored_reason=question_answer`。
- 在首轮试剪前，同一次解码可对持续配乐做两种上下文长度的人声检查。语音不明确时保留原声。只因尾音突断被拒，且拟议复剪仅换开头或有证据显示它仍会切断同一句时，保留拒绝结果并继续选片。原因分别见 `timings.skipped_repairs` 的 `unchanged_audio_tail` 与 `incomplete_last_line`。其他调整仍需复核。
- 另有一类片尾会逐帧变白，再逐帧显出另一个场景。只有在原声单集片段至少 6 秒、对白锚点在转场前开始、两端稳定且没有新字幕起句时，才允许把转场前末帧延长 160–400 毫秒，覆盖 5–12 帧。原声音轨和前置回接时间不变。处理过的试剪仍须复核，普通硬切沿用 120 毫秒上限。
- 超过内联上限的视频采用较快的送审代理编码预设，帧率、尺寸和字节预算沿用原设置。最终导出的编码设置独立。
- 同批次内，试剪画面、声音、剧情证据和审核参数相同的重复提名可复用判定。候补的请求数量或排除名单变化时会重新提名。
- 长场景补剪默认关闭。可用 `$env:CLIPPER_EXCHANGE_REPAIR = "1"` 试验。仅在常规候选用尽仍缺片、单集事件被裁短且遗漏多句对白等条件同时满足时，尝试恢复一段完整对话。最多追加一次试剪复核，可能产生模型费用，仍按原标准验收。查看 `timings.exchange_repair` 可核对结果。

### 事件起因和回应

多集任务默认将窗口内的分集位置传给剧情分析。初选长场景时，模型可提供 `setup_id` 和 `response_id`。程序校验两句对白和锚点的归属、先后顺序、时长和分集位置，仅用本地时间轴确定剪点。试剪仍须经过完整复核。断点重跑会保留同源有效的剧情分析记录。若要比较新版分场效果，请使用不同的全新批次。

批次启动前可设 `$env:CLIPPER_EVENT_BEATS = "0"` 关闭本轮分场提示、成对对白选择、走近镜头缩短和同题判断。它们也受 `CLIPPER_STANDALONE` 和 `CLIPPER_PREVIEW_REFINEMENT` 控制。至少 3 集且 6 个候选时优先尝试不同情节。同一场争执中有不同回应的片段可以保留并提示复看。重复结尾并且对白与冲突高度一致才作为重复跳过。

可用以下命令离线核对两轮首审，或按完整验收结果导出新鲜批次的成片和校验清单。对照目录需包含同名剧组子目录，例如 `outputs/run13/v4`，以及该批次原始报告和媒体。可选的 `--labels` 文件按组名配置剧名、各名次标题与审片提示。输出使用新路径，已有目录不会被覆盖。

```powershell
.venv/Scripts/python.exe -m scripts.audit_mismatches --pair v4 outputs/run12/v4 outputs/run13/v4 --out outputs/run13/audit-v4.json
.venv/Scripts/python.exe -m scripts.package_production --comparison outputs/run13/comparison.json --out outputs/run13/export-01 --labels outputs/run13/labels.json
```



### 跨剧验收和交付

默认在至少 3 集、启用节奏剪辑和事件检查的批次中核对实际送审文件的片尾。候选不少于 6 个时，若相邻提名有明确的起因和回应，可提前试剪。片尾只有经原片确认的 1–3 帧误入镜头才会尝试保留上一帧，最多 120 毫秒。保持音轨和剪点，复查修订版后只送审最终选用的版本。异常、黑帧和证据不足的片尾交给编辑复看。可在启动前设置 `$env:CLIPPER_PRODUCTION_QC = "0"` 关闭这两项。新导出另存 SHA-256，文件失效后可按原决定补出受影响的版本。旧记录沿用文件指纹。

足额后只额外试剪单集候补，跨集边缘不超过 250 毫秒的零头除外。正常提名和不足时的补选没有此限制。一个窗口内重试可复用代理和上传内容，仍需重新请求并可能计费。窗口达到 120 秒、上次以失败结束、至少发过 3 次请求且至少 2 次超时，才会在下次重试任务时分段。优先在窗口中部的集间边界拆成两段，两段分别保存。若恢复了新证据，需要重新选片和审片。单个文件损坏且分析完整时，沿用已保存的选片决定。

不同剧目用独立批次汇总。每个目录需有原始 `after.json`、媒体和 `scripts.verify_outputs` 生成的 `qa.json`。下例以本轮目录为输入，汇总报告与各剧子目录同级。命令使用新的输出名，避免覆盖已有交付。

```powershell
.venv/Scripts/python.exe -m scripts.report_production --run v1 outputs/run14/v1 --run v3 outputs/run14/v3 --run v14 outputs/run14/v14 --out outputs/run14/report-01.json
.venv/Scripts/python.exe -m scripts.package_production --comparison outputs/run14/report-01.json --out outputs/run14/export-01 --labels outputs/run14/labels.json
.venv/Scripts/python.exe -m scripts.review_page outputs/run14/export-01
```

打开交付目录的 `review.html`。首看时默认隐藏片名和模型评语。用独立版记录理解情况，切换到前置版或查看编辑信息后作出的判断会单独标记。页面只在内存保存记录，关闭前可导出 JSON。

### 剧情证据与首审

默认配置下，至少 3 集的批次在初选时提供原语对白、说话人和相对场景的时间。人物编号只在当前分析窗口内有效。程序核对铺垫、关键句和回应在原片的位置，关键句可与起因或回应重合。55 秒以内的单集短场景保留整场提名，后续剪辑保护已绑定对白。长场景仍可截取完整交锋。角色不清或没有可靠对白时，保留原有事件或画面提名方式。

候选不少于 6 个时，这一步最多交换一次试剪顺序。若先出现孤立的肯定或否定回答，同一集有另一条提名从紧邻的问句展开、保留相同结尾，优先尝试后者。引文只在相邻集出现时会提示复看，不自动拼入。启动前设 `$env:CLIPPER_GROUNDED_EVENTS = "0"` 可关闭这组提名和排序改动。关闭第十四轮的送审前检查也会停用这组改动。重试沿用有效剧情记录，比较分场提示时应新建批次。

`scripts.report_production` 区分足额交付、完整分析且足额交付，并统计模型判定无需前情的条数。以下命令离线核对原始试剪的对白覆盖、通过和入选情况。计时容差只用来核对剪点。首次观看能否理解仍需观众反馈。

```powershell
.venv/Scripts/python.exe -m scripts.audit_exchanges --run v1 outputs/run15/v1 --run v3 outputs/run15/v3 --run v14 outputs/run15/v14 --out outputs/run15/exchanges-01.json
```

同时导出前置版时，音频预检会分别检测回接整集和高光实际保留区间，采用较大的衰减值供两版共用。相同原片区间复用探测结果。预检无法保证编码后的真峰值，交付前仍应核对 `scripts.verify_outputs`。这项音频检查独立于剧情提名开关。

### 音频复剪、片尾画面和超时恢复

试剪复核会标注听到突断的位置、声源和具体内容。只有音频突断这一项被驳回，且位置明确时，连续片段可保留另一端。若复剪只改了无关的一端，或同一个跨集拼接没有变化，程序会保留驳回并继续考察其他提名。若延长的尾部会切进一句新台词，只有对白时间和两段不同长度的实际人声探测均确认风险时才跳过复剪。没有可靠证据时保留原有复核机会。调整剪点后仍须通过完整复核。

默认剧情读取上限为 180 秒。某一窗口发生读取超时后，同一窗口内重发完全相同的请求时上限降至 120 秒。它限制单次读取等待，实际耗时还包含媒体准备、上传和重试间隔。显式设置 `QWEN_ANALYSIS_TIMEOUT_SECONDS` 后使用指定值。其他阶段、单窗口请求预算和上传断连限速不变。新复核和旧复核分开缓存，原片、剧情窗口和候选兼容时仍可复用。

对于试剪恰好在白闪中结束的情况，程序会核对原片剪点后的画面。只有白闪后回到同一镜头、关键动作已结束且修订区间没有已知对白或字幕时，才尝试短暂保留白闪前一帧。音轨和片长不变。修订画面须再次通过片尾检查才能送审。

以下命令只在本地读取报告。排程工具在参考批次完整且足额时估算先启动耗时较长任务的效果。它不启动任务或修改排队顺序。音频诊断支持重复 `--pair` 比较多组，也可用 `--run` 查看单轮。

```powershell
.venv/Scripts/python.exe -m scripts.plan_runs outputs/run15/production.json --workers 2
.venv/Scripts/python.exe -m scripts.audit_audio --pair v3 outputs/run15/v3 outputs/run16/v3 --out outputs/run16/audio-v3-check.json
```

### 连续生产验收和首看反馈

按启动顺序传入每批的 `production.json`。默认每批 3 个剧组、30 集、目标 10 条。逐批核对素材是否重复、先后顺序、全片分析、足额、双版技术验收、首审至少 40% 和生产不超过 25 分钟。相同剧目的新集会标出。跨批重复文件不能计入连续通过。模型分数、技术提示和真人反馈分开统计。

```powershell
.venv/Scripts/python.exe -m scripts.assess_rollout outputs/run17/A/production.json outputs/run17/B/production.json --exclude outputs/run13/comparison.json --exclude outputs/run16/production.json --out outputs/run17/rollout-check.json
.venv/Scripts/python.exe -m scripts.package_production --comparison outputs/run17/A/production.json --labels outputs/run17/A/labels.json --out outputs/run17/A/review-copy --with-review
```

`--with-review` 将视频、清单和审片页一起校验后交付。清单中的起始集和终止集按当前批次从 1 计数。原片文件名与原片区间按实际保留顺序一一对应，多段以 ` / ` 分隔。区间以各文件开头为零点，单位为毫秒，含起点、不含终点。

使用 `review.html` 时，先完整播放独立版，开声观看，在显示编辑信息或切换前置版前回答四项问题。关闭前导出记录。同一个页面会话只保留最后一次导出。每个审片包单独汇总，可向下列命令传入多份不同会话的文件。

```powershell
.venv/Scripts/python.exe -m scripts.review_feedback outputs/run17/A/delivery "首看记录.json" --out outputs/run17/A/feedback-01.json
```

每题仅以符合首看条件的有效回答为分母。没有有效回答的比例为空。未播放完整、已看提示或前置版、旧版无播放标记和未填写分列。页面可以记录播放范围，无法确认观众身份、是否听到声音或是否曾在另一页面观看。

### 同源回归和新集验收

多集选片优先保留仅凭片内信息就能理解的冲突。只有片尾配乐或环境声突断时，才会在既有复剪范围内尝试更安静的结束点。改过的试剪仍须独立复审。

交付验收可用 `--workers 2` 并发检查两个文件，默认仍为 1。单次验收复用原片时间戳索引和相同参考帧，各文件独立完整解码。窗口审计只读取全新运行的记录，区分重试后恢复和最终缺口。两个命令都在本机运行，输出请指定新文件。

```powershell
.venv/Scripts/python.exe -m scripts.verify_outputs --report outputs/run18/A/v8/after.json --out outputs/run18/A/v8/qa-check.json --max-sample-mae 5 --workers 2
.venv/Scripts/python.exe -m scripts.audit_windows --run v2 outputs/run18/A/v2 --run v8 outputs/run18/A/v8 --run v9 outputs/run18/A/v9 --out outputs/run18/A/windows-check.json
```

真峰值超限时，可以用 `scripts.repair_peak` 在新目录从原片重导双版，核对画面码流并复验。仅支持没有其他技术提示的已验证片段。

### 处理速度与模型配置

每个批次默认并发处理 3 个剧情窗口，`CLIPPER_WINDOW_WORKERS` 可设为 1–4。与默认 2 个并行任务叠加时，最多同时分析 6 个窗口。资源紧张或频繁限流时可先调为 2 或 1。同一批次共享上传限速，每累计 3 次断连重试后降至此前的 80%，下限 1 MB/s，原速不高于下限时保持原状。限速期间每连续 5 分钟无断连重试恢复一档，调档或断连重试会重新计时，直至恢复任务原始限速。

双版任务先发布独立高光，再按批次最多同时导出 2 条前置版。设置 `CLIPPER_EXPORT_WORKERS=1` 可串行导出，除 `2` 外的其他值也会退回串行。每条仍单独完整解码、验证并保存检查点，失败后可单独补导。`timings.exports.prefixed.workers` 记录该阶段使用的并发上限。

默认全程使用 `QWEN_MODEL`。可用 `QWEN_REVIEW_MODEL` 为单集、单事件的首次试剪指定另一个支持音视频的模型。跨集、多事件和复剪仍用主模型，每个版本只送一个模型。更改复核模型时，已验证的剧情记录和候选名单仍可复用。

| 阶段 | 环境变量前缀 | 默认输出上限（token） | 默认读取超时（秒） |
|---|---|---:|---:|
| 剧情分析 | `QWEN_ANALYSIS` | 12288 | 180 |
| 排名和候补 | `QWEN_RANKING` | 8192 | 90 |
| 试剪复核 | `QWEN_REVIEW` | 1024 | 60 |

在前缀后加 `_MAX_TOKENS` 或 `_TIMEOUT_SECONDS` 可覆盖默认值。每阶段的请求与证据校验共享两次额外重试。各阶段检查点记录重试、超时和限流情况。并行窗口的耗时会重叠，比较实际处理速度请使用批次的 `timings.wall_seconds`，重试时该值只反映本次执行。

## 样片验收

先运行离线测试，再设置样片目录。真实测试会将该目录直接包含的所有 MP4 送至模型并产生费用。可指定独立的结果目录保留 MP4 和 JSON 报告，报告包含原片区间、分阶段耗时和模型用量。北京 qwen3.8-omni-flash 按每百万输入 token 0.8 元、每百万输出 token 2.7 元估算费用，以实际账单为准。

```powershell
.venv/Scripts/python.exe -m pytest -q
$env:CLIPPER_SAMPLE_DIR = "./samples/authorized"
$env:CLIPPER_LIVE_OUTPUT_DIR = "./samples/results"
.venv/Scripts/python.exe -m pytest -q -s tests/test_live_quality.py
```

人工验收可选快对白、无声反应、强配乐和依赖前情的剧集。请初看者复述冲突并说明是否想追看，再对照原片，记录改变原意、断句或声音衔接不自然的位置及时间码。

要按原上传顺序和原输出设置复测已有的全局排名批次，将下面的批次 ID 和新目录替换为实际值。此命令会复制输入、校验 SHA-256 并调用付费模型。输出目录下的 `before.json`、`after.json` 和独立的 `jobs` 保留对照数据，包含剧情及本地路径，注意隐私。仅在上一次进程已退出、需要恢复该独立回归时追加 `--resume`。

```powershell
.venv/Scripts/python.exe -m scripts.regress_batch --live --baseline jobs --batch BATCH_ID --output outputs/regression-01
.venv/Scripts/python.exe -m scripts.verify_outputs --report outputs/regression-01/after.json --out outputs/regression-01/after-qa.json --compare-source
```

新回归可加 `--variants highlight prefixed` 同时导出两个版本。全部独立高光会优先发布，再逐一拼接各高光起始集的完整原片。`events.jsonl` 按运行标识记录进度和累计检查点用量，恢复时沿用原版本。核算本次费用请使用 `timings.model_usage`。当全程使用百炼北京默认模型时，`timings.model_cost` 按已上报的普通输入、缓存命中和输出分别以每百万 Token 0.8、0.1 和 2.7 元估算。未报告的缓存按普通输入计，超时等缺失用量的请求可能漏计，未扣除免费额度与折扣。以[官方标价](https://help.aliyun.com/zh/model-studio/model-pricing)和账单为准。

离线验收逐条完整解码，检查音视频时长、起点、帧数、响度和首尾黑场。`--compare-source` 对照首、中、尾帧及内部剪点和回接原片处的双侧帧。可用 `--max-sample-mae 5` 强制验源，无法比对或任一抽样帧的 32×32 灰度平均绝对误差超过 5 时返回失败。该阈值适用于本项目样片，抽样无法判断情节是否完整。末尾 1–3 帧的明显画面突变或黑场后起画会标为 `possible_short_last_shot`，需复看片尾判断是否串场。转场和同场反应镜头也可能触发此提示。

本地压力测试使用带标记的短片、固定模型响应和真实转码。下列命令会在新目录中依次运行四个串行批次、四个双任务并发批次，再模拟复核中断和单文件丢失。结果写入 `stress.json`。测试不调用云端，吞吐量仅代表本地调度与导出。

```powershell
.venv/Scripts/python.exe -m scripts.stress_batches --output outputs/stress-01 --batches 4
```

如果独立版出现 `possible_short_last_shot`，可用下列命令离线制作片尾备选，原文件和复核结论保持不变。仅处理单集连续剪辑中经原片确认的硬切，最多 3 帧且不超过 120 毫秒。让前一镜头的末帧停留到原有结束点，保留音轨与回接时刻。程序校验输入哈希、音轨数据和输出抽帧，报告中的 `original_rank` 对应原片排名。新目录的 `drafts.json` 和 `qa.json` 只记录备选。备选仍需复看，不能沿用原版的云端复核结果。

```powershell
.venv/Scripts/python.exe -m scripts.hold_tails --report outputs/regression-01/after.json --audit outputs/regression-01/after-qa.json --output outputs/tails-01
```

要离线对照，选用节奏调整前的连续剪辑报告 `after.json`，保留剧情、候选和验收记录及原片路径。每次指定新目录。第一条命令对比串行和并行生成的分析视频。后两条分别导出连续版和节奏调整版，沿用同一组已选事件和历史复核分数，均校正片尾、重排、渲染并验收。按 `original_rank` 配对。脚本会核对输入哈希，并比较内部接缝两侧与原片的画面。`edits.json` 中的 `wall_seconds` 包含剪点探测、排序和渲染，不含输入校验和后续验收。这些命令不会调用模型，无法测量新的云端耗时或语义验收结果。

```powershell
.venv/Scripts/python.exe -m scripts.benchmark_windows --report outputs/regression-01/after.json --output outputs/windows-02
.venv/Scripts/python.exe -m scripts.replay_batch --report outputs/regression-01/after.json --output outputs/continuous-02 --no-pacing
.venv/Scripts/python.exe -m scripts.replay_batch --report outputs/regression-01/after.json --output outputs/replay-02
```

可另跑第三轮对照组，再比较两组画面码流和接缝附近的实际音量。比较要求输入、事件和剪辑区间相同。下例最后一行单独验算一处疑似异常的窗口，窗口起点和倍率应按实际记录调整。人声覆盖率只衡量时间重合程度，无法判断台词内容是否正确。新版本回放总耗时也包含开场检查。

```powershell
.venv/Scripts/python.exe -m scripts.replay_batch --report outputs/regression-01/after.json --output outputs/run3-control --round3
.venv/Scripts/python.exe -m scripts.compare_joins --before outputs/run3-control --after outputs/replay-02 --out outputs/joins.json
.venv/Scripts/python.exe -m scripts.audit_dialogue --report outputs/regression-01/after.json --offset-ms 1440000 --factor 10 --out outputs/dialogue.json
```

用 `--round4` 可重放上一版的剪辑和排序。默认启用标题检查和跨片去重。针对没有 `beats` 的历史复核，可另提供离线观察记录。键为原始选片名次字符串，值包含 `event_ids`、对应独立高光 MP4 的 `sha256` 和 `beats`（见 `clipper.selection.Beats`）。事件或文件不符时停止，避免将旧观察套用到新剪辑。观察记录与历史模型评分分开保存，不能代替新的云端复核。离线回放遇到重复事件时会跳过，不会调用模型补选。

```powershell
.venv/Scripts/python.exe -m scripts.replay_batch --report outputs/regression-01/after.json --output outputs/control-04 --round4
.venv/Scripts/python.exe -m scripts.replay_batch --report outputs/regression-01/after.json --output outputs/replay-05 --observations outputs/observations.json
```

离线评估弱片替换时，使用已由初选名单凑满目标的历史报告。额外复核文件按候选的第一个事件编号索引，每项含完整 `event_ids`、试剪 MP4 的 `sha256` 和 `review`（见 `clipper.selection.Screening`）。可先提供空对象 `{}` 生成预览，缺失或不匹配时脚本保留预览和 `incomplete.json` 并退出。核对预览并补齐记录后，选新目录复跑。两组共用原先的渲染，优化版耗时为基线加实测增审时间，不含验收、生成对照副本和云端耗时。

```powershell
.venv/Scripts/python.exe -m scripts.replay_contenders --report outputs/regression-01/after.json --observations outputs/observations.json --screenings outputs/screenings.json --output outputs/replay-06 --budget 2
```

### 核对候选顺序与跨剧交付

下面两条命令只读取本地报告。请用实际回归和验收文件替换示例路径，输出选新文件。历史顺序回放只统计每个候选的首次判定，未看过的候选保留为未知。跨剧核对使用不同的剧集标识并检查输入指纹、交付文件与验收记录。相同剧集重复回放不能增加剧目数。只有全新分析、足额交付且通过验收的剧目才计入 `fresh_verified_series`。

```powershell
.venv/Scripts/python.exe -m scripts.compare_priority --report outputs/run-a/after.json --out outputs/priority-a.json
.venv/Scripts/python.exe -m scripts.check_catalog --run series-a outputs/run-a/after.json outputs/run-a/qa.json --run series-b outputs/run-b/after.json outputs/run-b/qa.json --out outputs/catalog.json
```

### 同素材生产对照

每个目录应包含 `after.json`、`qa.json` 和原始 `events.jsonl`，源文件与导出文件应保留在原位置。每组按剧目标识、优化前目录、优化后目录传入。脚本核对素材指纹、集序、目标条数和版本，将同一事件及关键证据的首次试剪、修改后的复剪和请求重试分开统计。两侧都全新运行时，可比较并行墙钟时间和费用。分析缓存、断点续跑、补测和离线回放单独标明。

```powershell
.venv/Scripts/python.exe -m scripts.compare_production --pair series-a outputs/before-a outputs/after-a --pair series-b outputs/before-b outputs/after-b --out outputs/comparison.json
```

在同一台机器上使用相同并发，尽量将全量单测和解码验收安排在生产计时结束后。前情依赖比例以实际筛选入片数为分母。换片会改变均分，建议同时核对足额率、开场、结尾及实际成片。

### 开场精简与离线对照

正式任务开启节奏调整时，两项新规则默认生效。仅对单个事件、台词锚点明确的片段尝试，不增加独立的云端复核步骤。仍受原有删减预算和完整性复核约束。普通候选精简失败时可回退到连续剪辑，额外候选仍只试一个版本。

- `previous_scene` 处理误带入的上一场对白。要求相邻事件在同一分析窗口内，前后都有可匹配的台词引文，前一段的说话人不再参与当前片段，且原片有明确切镜、切点前后各至少 250 毫秒无人声。工作台会提示复听。对上下文有依赖时应保留连续版。
- `setup` 处理长片段的同镜头开场。至少 35 秒、包含至少 4 条台词，首句记录和人声检测相符，画面连续、可见、变化较小时才能缩短。按原片帧时间落点，在估计首句前保留至少 1.2 秒。画面变动和人声检测无法完全判断某个动作的叙事作用，发布前建议看开头。
- 选片记录的 `omissions` 标明实际删减区间，`timings.previous_scene_trims`、`timings.setup_trims` 统计入选数量。旧任务缺文件时仍按保存的区间恢复。

为便于复现，离线脚本 `replay_batch`、`replay_contenders` 默认沿用原开场规则，加 `--new-openings` 才使用新规则。改剪后的观察记录和增审记录需重新核对并绑定实际 MP4 的哈希。以下命令与上文第六轮回放配套。对照脚本只接受原片、事件、锚点、片内剪点及尾部一致的两组已验收结果，按相同台词所在的人声段比较到达时间。遇到前一场对白时，旧版最早的人声与本场首句可能不同。

```powershell
.venv/Scripts/python.exe -m scripts.replay_contenders --report outputs/regression-01/after.json --observations outputs/observations-07.json --screenings outputs/screenings-07.json --output outputs/replay-07 --budget 2 --new-openings
.venv/Scripts/python.exe -m scripts.compare_openings --before outputs/replay-06/optimized --after outputs/replay-07/optimized --output outputs/opening-comparison.json
```

### 复核预取与耗时对照

默认在当前试剪的请求体准备好后，用一个后台线程准备下一条初选预览。模型仍按原顺序复核。预取不触发补选或增审，最终入选前会重新检查重叠和重复事件。预取失败时按原流程重做。机器资源紧张时，启动前设置 `$env:CLIPPER_REVIEW_PREFETCH = "0"` 即可关闭。同一条试剪在重试时校验文件内容，复用已生成的送审视频数据。复核阶段遇到一次限流或累计两次超时，本批次会停止后续可选增审，保留已通过的成片和原有的必要复核。

预取默认也会生成下一条送审视频。发送前重新核对试剪文件路径、SHA-256 和视频预算。片尾修正、文件变更或提前转码失败时按需重新准备。只关闭提前转码可设 `CLIPPER_REVIEW_MEDIA_PREFETCH=0`。`timings.prefetch` 中的 `media_prepared`、`media_failures` 和 `media_seconds` 分别记录后台准备成功数、失败数和累计用时。前台准备及复用计入 `timings.model_usage.review`。

工作台的耗时和用量统计只计本次运行。接口中的 `timings.model_usage` 分剧情分析、排序、成片复核记录请求、重试、媒体准备、复用及服务端返回的 token 数。多窗口的请求时间会累加。预取重叠时长表示提前做了多少准备工作，实际提速要比较两次运行的总耗时。

下列离线对照使用上文生成的回放目录。固定剧情、初选切点和按视频哈希匹配的复核结果，重新试剪、转码送审视频、选片并发布。每条等待时长采用历史单次请求的复核中位数，也可用 `--delay-ms` 指定。两组均不调用云端。耗时不含前期剧情分析、原片校验或发布后的独立验收。每次运行请指定新的输出目录。

```powershell
.venv/Scripts/python.exe -m scripts.benchmark_reviews --report outputs/regression-01/after.json --reference outputs/replay-07 --output outputs/reviews-serial
.venv/Scripts/python.exe -m scripts.benchmark_reviews --report outputs/regression-01/after.json --reference outputs/replay-07 --output outputs/reviews-pipeline --prefetch
.venv/Scripts/python.exe -m scripts.compare_reviews --serial outputs/reviews-serial --pipeline outputs/reviews-pipeline --output outputs/reviews-comparison.json
```

对照脚本会校验原片、压缩前试剪的哈希及顺序、选片结果、最终 MP4 和验收摘要。压缩后的送审数据长度可能受编码器码率控制影响，单独记录各条的波动。要做多组对照，可在 `--serial` 和 `--pipeline` 后分别列出按组配对的目录，建议第二组调换执行顺序。降幅按两侧平均耗时计算。

### 补全开场对白与片尾验收

批量选片开启节奏调整时，如果首句从代词开始，或剧情分析窗口正好切在要求与反问之间，程序会核对相邻剧情、对白、人声间隔和原片镜头。仅同集、同一事件候选可向前补最多 3.8 秒，同时不超过原剪辑的六分之一。不会覆盖已经去掉的上一场尾句，遇到片段重叠或证据不足会保留原剪点。补句版仍须通过成片复核，若被拒绝，使用原有的一次修剪机会回退，并保留已有片内剪点。为避免补句改变 AAC 编码边界后产生过高峰值，补句版会检查保留音轨的真峰值，必要时给整条输出预留音量余量。

片尾校正保留自然淡出。仅在有持续黑场、后续镜头和对白安全间隔等证据时，才会裁掉落入黑场的最多 160 毫秒纯黑。工作台显示前三秒人声覆盖和画面变化累计时长，两者可以重叠。画面变化来自亮度差，无法单独说明剧情强弱。新标题核验会比对事件描述、完整保留的台词和成片动作，区分计划与已发生的结果。可展开查看改写依据。缺少证据时保留复看提示。

离线重现时，`--new-openings --quality` 同时开启第七轮开场规则和本轮质量检查。先用 `scripts.replay_batch` 生成试剪并核对实际视频，为变化的候选更新观察记录及 SHA-256。再用 `scripts.replay_contenders` 生成复核参考目录。后续基准按参考目录自动选择规则。对照要求相同素材、入选事件、排序、等待参数和片内剪点，两个目录均须为已通过验收的 `benchmark_reviews` 输出。以下示例关闭模拟等待，比较本地耗时。

```powershell
.venv/Scripts/python.exe -m scripts.replay_contenders --report outputs/regression-01/after.json --observations outputs/observations-09.json --screenings outputs/screenings-09.json --output outputs/replay-09 --budget 2 --new-openings --quality
.venv/Scripts/python.exe -m scripts.benchmark_reviews --report outputs/regression-01/after.json --reference outputs/replay-07 --output outputs/control-09 --delay-ms 0
.venv/Scripts/python.exe -m scripts.benchmark_reviews --report outputs/regression-01/after.json --reference outputs/replay-09 --output outputs/updated-09 --delay-ms 0
.venv/Scripts/python.exe -m scripts.compare_quality --before outputs/control-09 --after outputs/updated-09 --output outputs/quality-09.json
```
