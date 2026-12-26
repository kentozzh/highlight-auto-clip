"use strict";

if (!document.querySelector("#workspace").hidden) {
  const form = document.querySelector("#batch");
  const files = document.querySelector("#files");
  const urls = document.querySelector("#episode-urls");
  const txt = document.querySelector("#url-file");
  const sheet = document.querySelector("#xlsx-file");
  const first = document.querySelector("#first-index");
  const count = document.querySelector("#highlight-count");
  const submit = document.querySelector("#submit-button");
  const list = document.querySelector("#selection");
  const feedback = document.querySelector("#feedback");
  const error = document.querySelector("#upload-error");
  const collator = new Intl.Collator("zh-CN", {numeric:true, sensitivity:"base"});
  let mode = "local";
  let local = [], links = [], series = [];
  let busy = false;

  function parseLink(url) {
    try {
      const parsed = new URL(url);
      if (/^https?:\/\//i.test(url) && !parsed.username && !parsed.password && !parsed.hash) {
        return {url, name:decodeURIComponent(parsed.pathname.split("/").pop()) || parsed.host};
      }
    } catch {}
    return {url, name:"地址无效", invalid:true};
  }
  function selected() {
    return mode === "local" ? local : mode === "url" ? links : series;
  }
  function versions() {
    return Array.from(form.querySelectorAll("[name=variants]:checked"), input => input.value);
  }
  function validate() {
    const items = selected();
    const excel = mode === "xlsx";
    const n = Number(count.value);
    const v = versions().length;
    const total = excel ? items.reduce((sum, item) => sum + item.count, 0) : items.length;
    const output = n * v * (excel ? items.length : 1);
    let message = "";
    if (!v) message = "请至少选择一个输出版本。";
    else if (!count.validity.valid || !Number.isSafeInteger(output)) message = "高光数量须为有效正整数。";
    else if (!excel && (!first.validity.valid || !Number.isSafeInteger(Number(first.value) + total - 1)))
      message = "请输入有效的起始集号。";
    else if (!excel && total > 200) message = "每部剧最多导入 200 集。";
    else if (mode === "local" && (local.some(f => !/\.(mp4|mov)$/i.test(f.name) || !f.size || f.size > 5e8)
        || local.reduce((sum, f) => sum + f.size, 0) > 5e10)) message = "请选择非空 MP4 或 MOV，并检查文件大小。";
    else if (mode === "url") {
      const seen = new Set();
      for (const [i, link] of links.entries()) {
        if (link.invalid || seen.has(link.url)) {
          message = "第 " + (i+1) + " 个地址" + (link.invalid ? "无效，请使用 HTTP 或 HTTPS 直链。" : "重复。");
          break;
        }
        seen.add(link.url);
      }
    }
    error.textContent = message;
    document.querySelector("#file-count").textContent = (excel ? items.length + " 部 · " : "已选 ") + total + " 集";
    document.querySelector("#output-count").textContent = total && !message
      ? "预计最多导出 " + output + " 份 MP4" : "选择素材后预览产出";
    document.querySelector("#output-breakdown").textContent = total && !message
      ? "每部剧 " + n + " 条高光 × " + v + " 个版本，实际数量以复核结果为准。"
      : "实际数量取决于通过复核的高光。";
    submit.disabled = busy || !total || !!message || (excel && items.some(item => item.batch_id));
  }
  function render() {
    list.replaceChildren();
    const items = selected();
    for (const [i, item] of items.entries()) {
      if (mode !== "xlsx" && i >= 200) break;
      const row = element("li", "");
      const line = element("div", "", "sequence");
      if (mode === "xlsx") {
        line.append(element("span", item.title + " · " + episodeRange(item.first_index, item.count) + " · " + item.count + " 集"));
        if (item.batch_id) line.append(pageLink("查看批次", "/batches/" + item.batch_id + "/view"));
        if (item.error) line.append(element("small", item.error, "error"));
      } else {
        line.append(element("small", "第 " + (Number(first.value) + i) + " 集"), element("span", item.name));
        for (const [label, delta] of [["上移", -1], ["下移", 1]]) {
          const move = element("button", label, "quiet");
          move.type = "button";
          const dest = i + delta;
          move.disabled = dest < 0 || dest >= items.length;
          move.onclick = () => {
            [items[i], items[dest]] = [items[dest], items[i]];
            if (mode === "url") urls.value = links.map(link => link.url).join("\n");
            render();
          };
          line.append(move);
        }
      }
      row.append(line);
      list.append(row);
    }
    validate();
  }
  function switchMode(button) {
    mode = button.id.split("-")[0];
    for (const control of form.querySelectorAll(".modes button")) {
      control.setAttribute("aria-pressed", String(control === button));
      document.getElementById(control.getAttribute("aria-controls")).hidden = control !== button;
    }
    feedback.textContent = "";
    first.disabled = document.querySelector("#index-field").hidden = mode === "xlsx";
    files.required = mode === "local";
    sheet.required = mode === "xlsx";
    urls.required = mode === "url";
    document.querySelector("#sequence-title").textContent = mode === "xlsx" ? "短剧预览" : "剧情顺序";
    document.querySelector("#order-help").textContent = {
      local:"文件名按数字排序，可用上下按钮调整集序。",
      url:"按行导入，跳过空行。上下移动会同步调整地址列表。",
      xlsx:"按剧名分组，按集号升序排列。每部剧的集号须连续。"
    }[mode];
    submit.querySelector("span").textContent = mode === "local" ? "开始剪辑" : "下载并提交剪辑";
    render();
  }
  for (const button of form.querySelectorAll(".modes button")) button.onclick = () => switchMode(button);
  files.onchange = () => {
    local = Array.from(files.files).sort((a,b) => collator.compare(a.name, b.name));
    render();
  };
  urls.oninput = () => {
    links = urls.value.split(/\r?\n/).map(s => s.trim()).filter(Boolean).map(parseLink);
    render();
  };
  txt.onchange = async () => {
    const file = txt.files[0];
    if (!file) return;
    txt.value = "";
    if (file.size > 2 * 1024 * 1024) {
      error.textContent = "地址列表不能超过 2 MiB。";
      return;
    }
    try {
      urls.value = new TextDecoder("utf-8", {fatal:true}).decode(await file.arrayBuffer());
      urls.oninput();
    } catch {
      error.textContent = "请选择 UTF-8 编码的 TXT 地址列表。";
    }
  };
  first.oninput = render;
  count.oninput = validate;
  form.querySelector("fieldset").onchange = validate;
  sheet.onchange = () => {
    series = [];
    render();
    if (sheet.files.length) send(true);
  };
  function request(preview) {
    const options = {highlight_count: Number(count.value), variants: versions(), force: document.querySelector("#force").checked};
    if (mode === "url") {
      return fetch("/batches/urls", {method:"POST", headers:{"Content-Type":"application/json"},
        body:JSON.stringify({...options, urls:links.map(link => link.url), first_index:Number(first.value)})});
    }
    const body = new FormData();
    if (mode === "xlsx") {
      body.append("file", sheet.files[0]);
      body.append("preview", String(preview));
    } else {
      body.append("first_index", first.value);
      for (const file of local) body.append("files", file);
    }
    if (!preview) {
      body.append("highlight_count", count.value);
      body.append("force", String(options.force));
      for (const version of options.variants) body.append("variants", version);
    }
    return fetch(mode === "xlsx" ? "/batches/xlsx" : "/batches", {method:"POST", body});
  }
  async function send(preview) {
    if (busy) return;
    if (mode === "xlsx" && (!/\.xlsx$/i.test(sheet.files[0]?.name) || sheet.files[0].size > 5 * 1024 * 1024)) {
      error.textContent = "请选择不超过 5 MiB 的 XLSX 文件。";
      return;
    }
    busy = true;
    const controls = Array.from(form.elements).filter(control => !control.disabled);
    controls.forEach(control => control.disabled = true);
    submit.setAttribute("aria-busy", "true");
    feedback.textContent = preview ? "正在检查表格…" : (mode === "local" ? "正在上传" : "正在下载") + "并提交，请保持页面打开…";
    let message = "";
    try {
      const response = await request(preview);
      const result = await response.json();
      if (!response.ok && !result.series) throw Error(typeof result.detail === "string" ? result.detail : "提交失败，请检查输入。");
      if (result.series) {
        series = result.series;
        render();
        const failed = series.filter(item => item.error).length;
        if (preview || series.length !== 1 || failed) {
          feedback.textContent = preview ? "已识别 " + series.length + " 部短剧，请核对集号后提交。"
            : "已提交 " + (series.length - failed) + " 部，共 " + series.length + " 部。";
          if (failed) message = "请查看各剧提示，修正后仅重传失败的短剧。";
          return;
        }
      }
      const id = result.series?.[0].batch_id || result.batch_id || result.id;
      location.assign("/batches/" + encodeURIComponent(id) + "/view");
    } catch (err) {
      feedback.textContent = "";
      message = err.message || "提交失败，请检查连接。";
    } finally {
      busy = false;
      controls.forEach(control => control.disabled = false);
      submit.removeAttribute("aria-busy");
      validate();
      if (message) error.textContent = message;
    }
  }
  form.onsubmit = event => {
    event.preventDefault();
    if (!submit.disabled) send(false);
  };
  validate();
}
