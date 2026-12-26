const variants = {highlight:"独立高光", prefixed:"高光＋完整原片"};
const states = {queued:"等待处理", running:"处理中", completed:"已完成", partial:"部分完成", failed:"失败", ready:"可下载"};
const stages = {narrative:"分析剧情", decision:"选择高光", "export/highlight":"导出独立高光", "export/prefixed":"导出高光＋完整原片"};
const rankedStages = {
  merge:"检查素材", narrative:"分析剧情", candidates:"全局排序", reserves:"补选候选",
  review:"成片复核", decision:"确定选片", export:"导出高光"
};
function element(tag, text, cls) {
  const node = document.createElement(tag);
  node.textContent = text;
  if (cls) node.className = cls;
  return node;
}
function appendOpening(progress, ep) {
  const seconds = ms => (ms / 1000).toFixed(2) + " 秒";
  if (Number.isFinite(ep.restored_ms) && ep.restored_ms > 0) {
    const reason = ep.restored_reason === "same_turn" ? "开场前句" :
      ep.restored_reason === "previous_request" ? "前置要求" :
      ep.restored_reason === "question_answer" ? "回答前的问题" : null;
    if (reason) progress.append(element("small", "补回" + reason + " " + seconds(ep.restored_ms)));
  }
  const intro = ep.opening_check;
  if (!intro) return;
  const facts = [];
  const windowLabel = Number.isFinite(intro.window_ms) ? "开场 " + intro.window_ms / 1000 + " 秒" : "开场";
  if (Number.isFinite(intro.speech_wait_ms)) {
    const label = intro.speech_source === "vad" ? "首段人声" : "预计首句";
    facts.push(label + " " + seconds(intro.speech_wait_ms));
  } else if (intro.speech_source === "vad" && !Number.isFinite(intro.speech_ms)) {
    facts.push(windowLabel + "未检出人声");
  }
  if (intro.black_head_ms > 0) facts.push("片头黑场 " + intro.black_head_ms + " 毫秒");
  if (facts.length) progress.append(element("small", facts.join(" · ")));
  const cues = [];
  if (Number.isFinite(intro.speech_ms)) {
    cues.push(intro.speech_ms ? "人声覆盖 " + seconds(intro.speech_ms) : "未检出人声");
  }
  if (Number.isFinite(intro.motion_ms)) {
    const start = Number.isFinite(intro.first_motion_ms) && intro.first_motion_ms > 0
      ? "（首次在 " + seconds(intro.first_motion_ms) + "）" : "";
    cues.push(intro.motion_ms ? "画面变化累计 " + seconds(intro.motion_ms) + start : "未检出持续画面变化");
  }
  if (cues.length) progress.append(element("small", [windowLabel, ...cues].join(" · ")));
  if (Number.isFinite(intro.early_cut_ms) && intro.early_cut_ms > 0) {
    progress.append(element("small", "开场 " + intro.early_cut_ms + " 毫秒处画面突变，建议复看是否有闪帧。", "review"));
  }
  for (const risk of intro.risks || []) progress.append(element("small", risk, "review"));
}
function appendReview(progress, ep, running) {
  if (ep.tail_hold_ms) progress.append(element("small", "末帧延长 " + ep.tail_hold_ms + " 毫秒，保留原声时长"));
  if (ep.tail_fade_ms) progress.append(element("small", "高光尾音淡出 " + ep.tail_fade_ms + " 毫秒"));
  if (ep.attenuation_db) progress.append(element("small", "整段音量下调 " + ep.attenuation_db + " dB，预留峰值余量"));
  const check = ep.title_check;
  const beats = ep.review?.beats;
  if (check?.changed) progress.append(element("small", "已按片段证据修正标题"));
  if (check?.needs_review) {
    for (const reason of check.reasons || []) progress.append(element("small", reason, "review"));
  }
  if (running || (!beats && !check?.changed)) return;
  const details = element("details", "");
  details.append(element("summary", "查看复核依据"));
  if (check?.changed) {
    if (check.original) details.append(element("small", "原标题 · " + check.original));
    const legacy = {
      intent:"保留片中可见动作，去掉未经证实的动机或指控。",
      diagnosis:"用片中可见的身体动作代替未经证实的诊断。"
    };
    const reason = check.rewrite_reason || legacy[check.risk_codes?.[0]];
    if (reason) details.append(element("small", "改写依据 · " + reason));
  }
  if (beats?.conflict_evidence) details.append(element("small", "冲突 · " + beats.conflict_evidence));
  if (beats?.ending_evidence) details.append(element("small", "收尾 · " + beats.ending_evidence));
  if (beats?.ending === "cliffhanger" && beats.open_question) {
    details.append(element("small", "悬念 · " + beats.open_question));
  }
  progress.append(details);
}
function appendPacing(progress, ep) {
  if (!ep.pacing_removed_ms) {
    if (ep.pacing_fallback) progress.append(element("small", "已回退至连续剪辑"));
    return;
  }
  const reasons = {
    lead:"片头铺垫", hold:"停留画面", duplicate:"重复回放",
    previous_scene:"移除上一场尾句", setup:"精简同镜头开场"
  };
  const seconds = ms => (ms / 1000).toFixed(2) + " 秒";
  const omissions = ep.omissions || [];
  const edits = omissions.map(cut => {
    const label = reasons[cut.reason] || "间隙";
    const duration = cut.end_ms - cut.start_ms;
    return omissions.length > 1 && duration > 0 ? label + " " + seconds(duration) : label;
  });
  const parts = ["缩短 " + seconds(ep.pacing_removed_ms), edits.join("、")];
  progress.append(element("small", parts.filter(Boolean).join(" · ")));
  if (omissions.some(cut => cut.reason === "previous_scene")) {
    progress.append(element("small", "开头已裁去上一场对白，请复听首句是否完整、衔接是否自然。", "review"));
  }
}
function appendContenders(panel, entries, report) {
  if (!report) return;
  const {attempts, budget, replacements = [], warnings = []} = report;
  if (!attempts && !replacements.length && !warnings.length && !report.stop_reason) return;
  const summary = "额外复核 " + attempts + " 条（上限 " + budget + " 条） · 替换 " + replacements.length + " 条";
  if (!replacements.length && !warnings.length) {
    panel.append(element("p", summary));
    if (report.stop_reason) panel.append(element("small", report.stop_reason, "review"));
    return;
  }
  const details = element("details", "", "contenders");
  details.append(element("summary", summary + (warnings.length ? " · 部分复核未完成" : "")));
  for (const change of replacements) {
    const ids = change.event_ids?.join(",");
    const index = ids ? entries.findIndex(ep => ep.event_ids?.join(",") === ids) : -1;
    const rank = index >= 0 ? "第 " + (index + 1) + " 条 · " : "";
    details.append(element("small", rank + "《" + change.title + "》替换《" + change.removed_title +
      "》 · 排序分 " + change.previous_score + " → " + change.score));
  }
  if (replacements.length) details.append(element("small", "额外复核入选的片段不计初选顺序加分。"));
  if (warnings.length) details.append(element("small", "额外复核遇到异常，未通过复核的候选不会替换原片段。", "review"));
  if (report.stop_reason) details.append(element("small", report.stop_reason, "review"));
  panel.append(details);
}
function appendUsage(panel, timings) {
  if (!timings?.model_usage) return;
  const names = {analysis:"剧情分析", ranking:"全局排序", review:"成片复核"};
  const phases = Object.keys(names).map(key => timings.model_usage[key]).filter(Boolean);
  const sum = key => phases.reduce((total, stage) => total + (Number.isFinite(stage[key]) ? stage[key] : 0), 0);
  const tokens = n => n.toLocaleString("zh-CN") + " Token";
  const seconds = ms => (ms / 1000).toFixed(2) + " 秒";
  const details = element("details", "", "usage");
  const line = (...parts) => {
    const text = parts.filter(Boolean).join(" · ");
    if (text) details.append(element("small", text));
  };
  const summary = ["本次耗时与用量", sum("requests") + " 次模型请求"];
  if (sum("total_tokens")) summary.push("已上报 " + tokens(sum("total_tokens")));
  const cost = timings.model_cost;
  if (Number.isFinite(cost?.estimated_cny)) {
    summary.push("已上报用量约 ¥" + cost.estimated_cny.toFixed(4));
  }
  details.append(element("summary", summary.join(" · ")));
  const elapsed = (name, s) => Number.isFinite(s) && name + " " + s.toFixed(1) + " 秒";
  line(elapsed("剧情分析", timings.analysis_wall_seconds), elapsed("选片与复核", timings.selection_wall_seconds),
       elapsed("导出", timings.publish_wall_seconds));
  for (const [key, label] of Object.entries(variants)) {
    const stats = timings.exports?.[key];
    if (!stats) continue;
    line(label, "可用 " + stats.ready + " 份", stats.reused && "复用 " + stats.reused + " 份",
         stats.failed && "失败 " + stats.failed + " 份", elapsed("导出耗时", stats.seconds));
  }
  if (Number.isFinite(cost?.estimated_cny)) {
    line("完整用量 " + cost.metered_requests + " / " + cost.requests + " 次请求",
         sum("cached_tokens") && "缓存命中 " + tokens(sum("cached_tokens")),
         "按百炼北京标价估算，未上报的缓存按普通输入计，不含免费额度和优惠。实际以账单为准。");
  }
  for (const [key, label] of Object.entries(names)) {
    const stage = timings.model_usage[key];
    if (!stage?.requests) continue;
    line(label, stage.requests + " 次请求", stage.total_tokens && tokens(stage.total_tokens),
         Number.isFinite(stage.response_ms) && "累计响应 " + seconds(stage.response_ms),
         Number.isFinite(cost?.phase_cny?.[key]) && "约 ¥" + cost.phase_cny[key].toFixed(4),
         stage.retries && "重试 " + stage.retries + " 次",
         stage.invalid_json && "返回的 JSON 无效 " + stage.invalid_json + " 次",
         stage.invalid_schema && "字段校验失败 " + stage.invalid_schema + " 次",
         stage.rate_limits && "限流 " + stage.rate_limits + " 次",
         stage.timeouts && "超时 " + stage.timeouts + " 次",
         stage.analysis_read_timeouts && "其中剧情读取超时 " + stage.analysis_read_timeouts + " 次",
         stage.shortened_reads && "缩短重试等待上限 " + stage.shortened_reads + " 次");
  }
  line(sum("media_prepared") && "准备媒体 " + sum("media_prepared") + " 次",
       sum("media_prepare_ms") && "耗时 " + seconds(sum("media_prepare_ms")),
       sum("media_cache_hits") && "复用媒体 " + sum("media_cache_hits") + " 次");
  if (timings.review_cache_hits) line("复用复核结果 " + timings.review_cache_hits + " 次");
  if (timings.priority?.moved) {
    const rank = timings.priority;
    line("候选前 " + rank.chronological + " 条按时间排列", "已调整 " + rank.moved + " 条的试剪顺序",
         "长片段或跨集证据不足，后移 " + rank.deferred + " 条");
  }
  if (timings.screening_order?.moved) {
    line("保留前两条，按片段完整性调整其余 " + timings.screening_order.moved + " 条试剪顺序");
  }
  if (timings.audio_faults) {
    const describe = (values, labels) => Object.entries(labels)
      .filter(([key]) => values?.[key] > 0)
      .map(([key, label]) => label + " " + values[key] + " 次").join("、");
    const positions = describe(timings.audio_faults.positions,
      {start:"开头", join:"拼接处", end:"片尾", unknown:"位置不明"});
    const sources = describe(timings.audio_faults.sources,
      {speech:"讲话", music:"音乐", ambience:"环境声", effect:"音效", unknown:"声源不明"});
    if (positions || sources) line("音频突断定位", positions, sources);
  }
  if (timings.focused_repairs) line("只调整问题一端的复剪方案 " + timings.focused_repairs + " 次");
  if (timings.skipped_repairs) {
    const skipped = timings.skipped_repairs;
    line(skipped.unchanged_audio_tail && "结尾未变，跳过复剪 " + skipped.unchanged_audio_tail + " 次",
         skipped.unchanged_audio_start && "开头未变，跳过复剪 " + skipped.unchanged_audio_start + " 次",
         skipped.unchanged_audio_join && "拼接位置未变，跳过复剪 " + skipped.unchanged_audio_join + " 次",
         skipped.cut_into_next_line && "将截断下一句，跳过复剪 " + skipped.cut_into_next_line + " 次",
         skipped.incomplete_last_line && "尾句仍不完整，跳过复剪 " + skipped.incomplete_last_line + " 次");
  }
  line(timings.guarded_tails && "片尾保帧 " + timings.guarded_tails + " 条",
       timings.audio_fades && "尾音淡出 " + timings.audio_fades + " 条",
       timings.gain_reductions && "预留峰值余量 " + timings.gain_reductions + " 条");
  const qc = timings.preview_qc;
  if (timings.split_windows?.length) {
    line("按较短区间恢复超时窗口 " + timings.split_windows.length + " 个");
  }
  if (timings.contenders?.skipped_joins?.length) {
    line("已足额，跳过 " + timings.contenders.skipped_joins.length + " 个跨集增审候补");
  }
  if (qc) {
    line("送审前检查片尾 " + qc.checked + " 次",
         qc.fixed && "修正并复查 " + qc.fixed + " 次",
         qc.warnings && "片尾提示 " + qc.warnings + " 次",
         qc.unavailable && "未能检测 " + qc.unavailable + " 次");
  }
  if (timings.independent_order?.promotions?.length) {
    line("优先试剪 " + timings.independent_order.promotions.length + " 个有明确起因和回应的片段");
  }
  if (timings.bound_exchanges) {
    line("有 " + timings.bound_exchanges + " 个提名标明起因和回应的对白位置");
  }
  if (timings.grounded_order) {
    const swap = timings.grounded_order;
    line("有对白佐证的问答从候选第 " + swap.previous_rank + " 位提前到第 " + swap.rank + " 位");
  }
  if (timings.omitted_quotes?.length) {
    line("有 " + timings.omitted_quotes.length + " 次试剪的引文在相邻集，请核对成片");
  }
  if (timings.incomplete_exchanges) {
    line("放弃未保留完整问答的试剪 " + timings.incomplete_exchanges + " 次");
  }
  const reviews = timings.screenings;
  if (reviews) {
    line("本次新试剪通过 " + reviews.accepted + " 份", "未通过 " + reviews.rejected + " 份");
    const labels = {event_mismatch:"事件不符", missing_payoff:"缺少结果", broken_speech:"对白截断",
      misleading:"情节误导", missing_referent:"指代不清", abrupt_audio:"音频突断", empty_title:"标题为空"};
    const reasons = Object.entries(labels).filter(([key]) => reviews.reasons?.[key])
      .map(([key, label]) => label + " " + reviews.reasons[key] + " 份");
    if (reasons.length) line("每份可有多个原因", ...reasons);
  }
  if (timings.long_scene_evidence) {
    line("有 " + timings.long_scene_evidence + " 段场景描述过长。选片仅使用节选，相关窗口保留原对白时间。");
  }
  const p = timings.prefetch;
  if (p?.scheduled || p?.failures) {
    line("预取 " + (p.scheduled ?? 0) + " 条", "使用 " + (p.used ?? 0) + " 条", "丢弃 " + (p.discarded ?? 0) + " 条",
         "失败 " + (p.failures ?? 0) + " 条",
         Number.isFinite(p.overlap_seconds) && "重叠 " + p.overlap_seconds.toFixed(2) + " 秒");
  }
  if (p?.media_prepared || p?.media_failures) {
    line("提前准备送审视频 " + (p.media_prepared ?? 0) + " 条",
         p.media_failures && "准备失败 " + p.media_failures + " 条",
         Number.isFinite(p.media_seconds) && "累计 " + p.media_seconds.toFixed(2) + " 秒");
  }
  line("仅统计本次处理，不含历史调用。并行请求的响应时间会重叠。" +
       (p?.scheduled ? "预取重叠时长不能直接折算为节省时间。" : ""));
  panel.append(details);
}
const detail = location.pathname.match(/^\/batches\/([^/]+)\/view$/);
async function watch(id) {
  const results = document.querySelector("#results");
  const panel = element("article", "");
  const url = "/batches/" + encodeURIComponent(id);
  panel.append(element("p", "正在读取批次进度…"));
  results.hidden = false;
  results.append(panel);
  async function refresh() {
    try {
      const reply = await fetch(url, {cache:"no-store"});
      if (reply.status === 404) {
        panel.textContent = "未找到此批次，请从整剧记录重新打开。";
        return;
      }
      if (!reply.ok) throw Error();
      const data = await reply.json();
      const ranked = Array.isArray(data.highlights);
      const total = ranked ? data.sources.length : data.episodes.length;
      const first = data.first_index ?? 1;
      const heading = element("h3", (data.title || "批次 " + id.slice(0,8)) + " · " + episodeRange(first, total));
      const entries = ranked ? data.highlights : data.episodes;
      const rows = entries.map((ep, i) => {
        const row = element("div", "", "row");
        const progress = element("div", "");
        if (ranked) {
          const source = n => "第 " + (first + n - 1) + " 集 " + data.sources[n-1];
          const last = ep.first_episode === ep.last_episode ? "" : " 至 " + source(ep.last_episode);
          progress.append(element("small", source(ep.first_episode) + last));
          if (Number.isInteger(ep.quality_score)) {
            const duration = ((ep.duration_ms ?? (ep.end_ms - ep.start_ms)) / 1000).toFixed(1);
            const trimmed = ep.tail_trim_ms ? " · 片尾已收紧 " + ep.tail_trim_ms + " 毫秒" : "";
            progress.append(element("small", "排序分 " + ep.quality_score + " · " + duration + " 秒" + trimmed));
            const beats = ep.review?.beats;
            const grades = ep.ranking_detail;
            if (ep.overlap_notice?.duplicate_of) {
              const prior = entries.findIndex(x => x.event_ids?.join(",") === ep.overlap_notice.duplicate_of.join(","));
              if (prior >= 0) progress.append(element("small", "与第 " + (prior + 1) + " 条有 " +
                ep.overlap_notice.matched_lines + " 句相似对白", "review"));
            }
            if (beats && grades) {
              const conflicts = {announcement:"单方告知", opposition:"正面对立", escalation:"冲突升级"};
              const endings = {flat:"平收", reaction:"人物反应", payoff:"结果兑现", reversal:"情势反转", cliffhanger:"留下悬念"};
              progress.append(element("small", (conflicts[beats.conflict] || "冲突") + " " + grades.conflict +
                "/5 · " + (endings[beats.ending] || "收尾") + " " + grades.ending + "/5"));
            }
          }
          appendReview(progress, ep, data.counts.running);
          appendOpening(progress, ep);
          appendPacing(progress, ep);
        } else {
          row.dataset.episode = ep.id;
          progress.append(element("small", states[ep.state] || ep.state));
          if (stages[ep.stage]) progress.append(element("small", stages[ep.stage]));
          if (ep.error) progress.append(element("small", ep.error, "error"));
        }
        for (const label of ep.labels || []) {
          if (label === "标题待核对" && ep.title_check?.changed && ep.title_check.needs_review === false) continue;
          progress.append(element("small", label, "review"));
        }
        const outputs = element("div", "");
        row.append(element("strong", (i+1) + ". " + (ranked ? ep.title : ep.name)), progress, outputs);
        for (const [variant, output] of Object.entries(ep.outputs)) {
          if (output.download_path) {
            const link = element("a", "下载" + variants[variant]);
            link.href = output.download_path;
            link.download = output.filename || "";
            if (output.filename) link.title = output.filename;
            outputs.append(link);
          } else if (ranked || ep.state !== "failed") {
            outputs.append(element("small", variants[variant] + "：" + (output.error || states[output.state] || output.state)));
          }
        }
        return row;
      });
      const counts = Object.entries(data.counts).filter(([, n]) => n).map(([state, n]) => states[state] + " " + n);
      const focused = panel.contains(document.activeElement) ? document.activeElement.href : null;
      let status = counts.join("，");
      if (ranked) {
        const phase = rankedStages[(data.stage || "").split("/")[0]];
        const rated = entries.filter(ep => typeof ep.review?.requires_backstory === "boolean");
        const standalone = rated.filter(ep => !ep.review.requires_backstory).length;
        status = [states[data.state], phase, "已选 " + entries.length + " / " + data.highlight_count + " 条高光",
            rated.length ? "模型判断无需前情 " + standalone + " / " + rated.length + " 条" : "",
            data.output_count ? "可下载 " + data.ready_count + " / " + data.output_count + " 个文件" : "",
            data.timings?.dialogue_repairs?.length ? "已校正 " +
              data.timings.dialogue_repairs.reduce((sum, r) => sum + r.lines, 0) + " 句对白时间" : "",
            data.timings?.duplicate_events_skipped ? "跳过相似回放 " + data.timings.duplicate_events_skipped + " 条" : "",
            data.timings?.wall_seconds ? "本次处理 " + data.timings.wall_seconds.toFixed(1) + " 秒" : ""]
          .filter(Boolean).join(" · ");
      }
      panel.replaceChildren(heading, element("p", status));
      if (data.folder) panel.append(element("small", "本地导出 · 成片/" + data.folder + "/"));
      if (ranked) {
        appendUsage(panel, data.timings);
        appendContenders(panel, entries, data.timings?.contenders);
      }
      if (data.error) panel.append(element("p", data.error, "error"));
      if (data.cleanup_status) panel.append(element("small", cleanupNotice(data)));
      for (const issue of data.issues || []) {
        if (!data.error?.includes(issue)) panel.append(element("p", issue, "error"));
      }
      if (data.retryable) {
        const retry = element("button", "重试失败项", "retry");
        retry.type = "button";
        retry.addEventListener("click", async () => {
          retry.disabled = true;
          retry.textContent = "正在提交…";
          try {
            const response = await fetch(url + "/retry", {method: "POST"});
            if (!response.ok) throw Error();
            await refresh();
          } catch {
            retry.textContent = "提交失败，点击重试";
            retry.disabled = false;
          }
        });
        panel.append(retry);
      }
      panel.append(...rows);
      if (focused) Array.from(panel.querySelectorAll("a")).find(link => link.href === focused)?.focus({preventScroll:true});
      if (data.counts.queued || data.counts.running) setTimeout(refresh, 750);
      else if (data.cleanup_status === "pending") setTimeout(refresh, 15000);
    } catch {
      let issue = panel.querySelector(".issue");
      if (!issue) {
        const message = element("p", "进度连接中断，正在重试…", "issue");
        if (panel.querySelector("h3")) panel.append(message);
        else panel.replaceChildren(message);
      }
      setTimeout(refresh, 2000);
    }
  }
  await refresh();
}

function episodeRange(first, count) {
  return count === 1 ? "第 " + first + " 集" : "第 " + first + "–" + (first + count - 1) + " 集";
}
function pageLink(text, href) {
  const link = element("a", text);
  link.href = href;
  return link;
}
function cleanupNotice(data) {
  const text = data.cleanup_status === "cleaned" ? "原始素材副本已清理" : "正在清理素材，遇到文件占用会自动重试";
  return text + (data.state === "completed" ? "。" : "。如需重新剪辑，请重新提交素材。");
}
function historyRow(data, detailed) {
  const row = element("li", "", "record");
  const info = element("div", "");
  const submitted = data.created_at ? new Date(data.created_at).toLocaleString("zh-CN", {hour12:false}) : "提交时间未记录";
  const status = states[data.state] || Object.entries(data.counts).filter(([,n]) => n)
    .map(([key,n]) => states[key] + " " + n).join(" · ");
  info.append(element("strong", data.folder || data.title),
    element("small", [episodeRange(data.first_index, data.count), data.first_filename, submitted].join(" · ")));
  const outcome = element("div", "");
  outcome.append(element("strong", status));
  if (data.cleanup_status) outcome.append(element("small", cleanupNotice(data)));
  if (data.highlight_count) {
    outcome.append(element("small", "目标 " + data.highlight_count + " 条 · 已导出 " + data.ready_count + " 份"));
  }
  if (detailed) {
    const timings = data.timings || {};
    const phases = Object.values(timings.model_usage || {});
    const sum = key => phases.reduce((total, phase) => total + (phase[key] || 0), 0);
    const elapsed = Number.isFinite(timings.wall_seconds) ? "本次处理 " + timings.wall_seconds.toFixed(1) + " 秒" : "耗时未记录";
    const tokens = sum("total_tokens") ? "输入 " + sum("prompt_tokens").toLocaleString() +
      " · 输出 " + sum("completion_tokens").toLocaleString() + " Token" : "用量未记录";
    const cost = timings.model_cost?.estimated_cny;
    const fee = Number.isFinite(cost) ? " · 估算 ¥" + cost.toFixed(4) : "";
    info.append(element("small", elapsed + " · " + tokens + fee));
    if (data.error) info.append(element("small", data.error, "error"));
    appendUsage(info, timings);
    if (data.downloads.length) {
      const files = element("details", "");
      files.append(element("summary", "下载成片（" + data.downloads.length + "）"));
      for (const file of data.downloads) {
        const link = pageLink(file.filename || "第 " + file.rank + " 条 · " + variants[file.variant], file.url);
        link.download = file.filename || "";
        files.append(link);
      }
      outcome.append(files);
    }
  }
  row.append(info, outcome, pageLink(detailed ? "任务详情" : "查看结果", "/batches/" + data.batch_id + "/view"));
  return row;
}
async function showHistory() {
  const detailed = location.pathname === "/history";
  const view = document.querySelector("#history");
  const refresh = document.querySelector("#refresh");
  view.hidden = false;
  const title = detailed ? "剪辑记录" : "整剧记录";
  view.querySelector("h1").textContent = document.title = title;
  const summary = document.querySelector("#history-count");
  const size = 20;
  const requested = Number(new URLSearchParams(location.search).get("offset"));
  const offset = Number.isInteger(requested) && requested >= 0 && requested < 2**31 ? requested : 0;
  refresh.disabled = true;
  summary.textContent = "正在读取记录…";
  try {
    const response = await fetch("/api/batches?limit=" + size + "&offset=" + offset, {cache:"no-store"});
    if (!response.ok) throw Error();
    const data = await response.json();
    summary.textContent = data.total ? "共 " + data.total + " 次提交" : "暂无提交记录";
    document.querySelector("#records").replaceChildren(...data.batches.map(item => historyRow(item, detailed)));
    const pages = document.querySelector("#pages");
    pages.replaceChildren();
    if (offset) pages.append(pageLink("上一页", "?offset=" + Math.max(offset-size, 0)));
    if (offset + size < data.total) pages.append(pageLink("下一页", "?offset=" + (offset+size)));
  } catch {
    summary.textContent = "读取记录失败，请刷新重试。";
  } finally {
    refresh.disabled = false;
  }
}
if (detail || ["/history", "/batches"].includes(location.pathname)) {
  document.querySelector("#workspace").hidden = true;
  document.querySelector("#new-task").hidden = false;
  if (detail) {
    document.title = "剪辑结果 · 高光剪辑台";
    watch(detail[1]);
  } else {
    document.querySelector("#refresh").addEventListener("click", showHistory);
    showHistory();
  }
}
