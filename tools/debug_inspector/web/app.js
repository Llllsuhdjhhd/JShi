"use strict";

const icons = {
  brand: '<path d="m5 6 5 6-5 6m7-1h7"/><path d="M3 4h18v16H3z" stroke-opacity=".45"/>',
  prompts: '<path d="M7 3h7l4 4v14H7a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2Z"/><path d="M14 3v5h4M8 12h7m-7 4h7"/>',
  "prompt-archive": '<rect x="3" y="4" width="18" height="4" rx="1"/><path d="M5 8v11h14V8m-9 4h4"/>',
  history: '<path d="M3 12a9 9 0 1 1 2.7 6.4M3 12V6m0 6h6m3-5v5l3 2"/>',
  scenes: '<path d="M5 4H3v4m16-4h2v4M5 20H3v-4m16 4h2v-4M3 15l5-4 4 4 4-5 5 5"/><circle cx="9" cy="8" r="1"/>',
  audio: '<path d="M3 11v2m4-5v8m5-12v16m5-13v10m4-5v2"/>',
  timings: '<path d="M10 2h4m-2 0v3m0 4v4l3 2"/><circle cx="12" cy="14" r="8"/>',
  database: '<ellipse cx="12" cy="5.5" rx="8" ry="3.5"/><path d="M4 5.5v13c0 1.9 3.6 3.5 8 3.5s8-1.6 8-3.5v-13M4 12c0 1.9 3.6 3.5 8 3.5s8-1.6 8-3.5"/>',
  search: '<circle cx="10.5" cy="10.5" r="6.5"/><path d="m16 16 4 4"/>',
  filter: '<path d="M4 7h16M7 12h10m-7 5h4"/>',
  copy: '<rect x="8" y="8" width="12" height="12" rx="2"/><path d="M16 8V6a2 2 0 0 0-2-2H6a2 2 0 0 0-2 2v8a2 2 0 0 0 2 2h2"/>',
};

const pages = {
  prompts: {title: "提示词库", list: "现用 · 按流程", search: "搜索编号、名称或正文", empty: "快照没有现用提示词"},
  "prompt-archive": {title: "归档提示词库", list: "归档 · 按流程", search: "搜索归档编号、名称或原因", empty: "快照没有归档提示词"},
  history: {title: "调用历史", list: "历史记录", search: "搜索提示词、模型、活动 ID", empty: "快照没有已保存的调用"},
  scenes: {title: "场景记录", list: "场景", search: "搜索场景、原文或活动 ID", empty: "快照没有场景记录"},
  audio: {title: "录音资料", list: "录音", search: "搜索录音、转写或输入 ID", empty: "快照没有录音记录"},
  timings: {title: "耗时分析", list: "耗时记录", search: "搜索模型、阶段或活动 ID", empty: "快照没有耗时记录"},
  database: {title: "测试与数据库", list: "数据记录", search: "搜索表名、报告或记录内容", empty: "快照没有测试或数据库记录"},
};

const $ = id => document.getElementById(id);
const manifest = window.inspectorData.manifest || {counts: {}, roots: [], tests: [], warnings: []};
const detail = $("detail");
const records = $("records");
const filterButton = $("filter-button");
const filters = $("filters");
const category = $("category");
const sourceSelect = $("source-select");
const search = $("search");
const batch = 60;
const loaded = new Map();
const termCache = new WeakMap();
const promptSelections = new Map();
const chinaDate = new Intl.DateTimeFormat("zh-CN", {
  timeZone: "Asia/Shanghai", year: "numeric", month: "2-digit", day: "2-digit",
  hour: "2-digit", minute: "2-digit", second: "2-digit", hourCycle: "h23",
});
let view = "";
let rows = [];
let filtered = [];
let selected = "";
let tab = "";
let page = 0;
let revision = 0;

function element(tag, className, value) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (value !== undefined && value !== null) node.textContent = value;
  return node;
}

function icon(name) {
  const wrap = element("span");
  wrap.setAttribute("aria-hidden", "true");
  wrap.innerHTML = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.65" stroke-linecap="round" stroke-linejoin="round">' + icons[name] + "</svg>";
  return wrap;
}

function button(title, callback, name) {
  const node = element("button", "button", title);
  node.type = "button";
  if (name) node.prepend(icon(name));
  node.addEventListener("click", callback);
  return node;
}

function link(title, href, className) {
  const node = element("a", className, title);
  node.href = href;
  return node;
}

function hash(viewName, id = "", query = "", activeTab = "") {
  const params = new URLSearchParams();
  if (query) params.set("q", query);
  if (activeTab) params.set("tab", activeTab);
  return "#" + viewName + (id ? "/" + encodeURIComponent(id) : "") + (params.size ? "?" + params : "");
}

function route() {
  const [path, options] = location.hash.slice(1).split("?");
  const [name, id = ""] = path.split("/");
  const params = new URLSearchParams(options);
  return {view: Object.hasOwn(pages, name) ? name : "prompts", id, query: params.get("q") || "", tab: params.get("tab") || ""};
}

function isPromptView(name) {
  return name === "prompts" || name === "prompt-archive";
}

function load(name) {
  if (Object.hasOwn(window.inspectorData, name)) return Promise.resolve(window.inspectorData[name]);
  if (!loaded.has(name)) {
    loaded.set(name, new Promise((resolve, reject) => {
      const script = element("script");
      script.src = "data/" + name + ".js";
      script.onload = () => resolve(window.inspectorData[name]);
      script.onerror = () => {
        loaded.delete(name);
        script.remove();
        reject(new Error("无法读取快照文件"));
      };
      document.head.append(script);
    }));
  }
  return loaded.get(name);
}

function dateText(value, short = false) {
  if (!value || !Number.isFinite(Date.parse(value))) return "时间未记录";
  const full = chinaDate.format(new Date(value)).replaceAll("/", "-");
  return short ? full.slice(5, 16) : full;
}

function duration(value) {
  if (typeof value !== "number" || !Number.isFinite(value)) return "—";
  return value >= 1000 ? (value / 1000).toFixed(2) + " s" : Number(value.toFixed(2)) + " ms";
}

function pretty(value) {
  return typeof value === "string" ? value : JSON.stringify(value, null, 2);
}

async function copy(value, target) {
  try {
    await navigator.clipboard.writeText(value);
  } catch {
    const field = element("textarea", "visually-hidden", value);
    document.body.append(field);
    field.select();
    const success = document.execCommand("copy");
    field.remove();
    target.focus();
    if (!success) {
      $("announcement").textContent = "复制失败，可选择原文后复制";
      return;
    }
  }
  $("announcement").textContent = "已复制";
  const original = target.textContent;
  target.textContent = "已复制";
  setTimeout(() => { target.textContent = original; }, 1300);
}

function promptCount(text) {
  return [...text.replace(/\s+/gu, "")].length;
}

function countText(count) {
  return count.toLocaleString("zh-CN") + " 字";
}

function codeBox(title, data, count) {
  const value = pretty(data) ?? "";
  const box = element("section", "codebox");
  const bar = element("div", "codehead");
  const copyButton = element("button", "", "复制");
  copyButton.type = "button";
  copyButton.addEventListener("click", () => copy(value, copyButton));
  bar.append(element("span", "", title));
  if (count !== undefined) bar.append(element("span", "prompt-part-count", countText(count)));
  bar.append(copyButton);
  const pre = element("pre");
  pre.append(element("code", "", value));
  box.append(bar, pre);
  return box;
}

function notice(value) { return element("div", "notice", value); }

function empty(title, message, symbol = view) {
  const output = element("div", "empty");
  const image = element("div", "empty-icon");
  image.append(icon(icons[symbol] ? symbol : "search"));
  output.append(image, element("strong", "", title));
  if (message) output.append(element("p", "", message));
  return output;
}

function accordion(title, populate, open = false) {
  const outer = element("details", "fold");
  const inner = element("div", "fold-body");
  outer.open = open;
  outer.append(element("summary", "", title), inner);
  let done = false;
  function fill() {
    if (!outer.open || done) return;
    populate(inner);
    done = true;
  }
  fill();
  outer.addEventListener("toggle", fill);
  return outer;
}

function dataGrid(entries) {
  const grid = element("dl", "meta-grid");
  for (const [name, value] of entries) {
    if (value === undefined || value === null || value === "") continue;
    grid.append(element("dt", "", name), element("dd", "", value));
  }
  return grid;
}

function inline(parent, text) {
  const pattern = /!?\[([^\]]+)\]\(([^)\n]+)\)|\x60([^\x60]+)\x60|\*\*([^*]+)\*\*/g;
  let offset = 0;
  for (const match of text.matchAll(pattern)) {
    parent.append(text.slice(offset, match.index));
    if (match[3] !== undefined) parent.append(element("code", "", match[3]));
    else if (match[4] !== undefined) parent.append(element("strong", "", match[4]));
    else {
      const [whole, title, target] = match;
      const code = target.match(/P\d{2}-\d{2,3}(?:\.\d+)*\.0/)?.[0];
      if (/^https?:\/\//.test(target) && !whole.startsWith("!")) {
        const external = link(title, target);
        external.target = "_blank";
        external.rel = "noopener noreferrer";
        parent.append(external);
      } else if (/(?:实际例子|历史例子)\/[^/]+\.(?:json|md)(?:#.*)?$/.test(target) && !whole.startsWith("!")) {
        const filename = target.split("/").pop().replace(/\.(?:json|md)(?:#.*)?$/, "");
        parent.append(link(title, hash("history", "", filename)));
      } else if (code && !whole.startsWith("!")) {
        const targetRow = isPromptView(view) && rows.find(row => row.code === code);
        parent.append(link(title, targetRow ? hash(view, targetRow.id) : hash("prompts", "", code)));
      } else {
        const span = element("span", "", title);
        span.title = target;
        parent.append(span);
      }
    }
    offset = match.index + match[0].length;
  }
  parent.append(text.slice(offset));
}

function markdown(raw, outline = false) {
  const wrapper = element("div", "article-layout");
  const article = element("article", "article");
  const headings = [];
  const lines = raw.split(/\r?\n/);
  let paragraph = [];
  let list;
  let fence;
  function flush() {
    if (paragraph.length) {
      const para = element("p");
      inline(para, paragraph.join(" "));
      article.append(para);
      paragraph = [];
    }
    list = undefined;
  }
  for (let index = 0; index < lines.length; index++) {
    const line = lines[index];
    const delimiter = line.match(/^\s*(\x60{3,}|~{3,})(.*)$/);
    if (fence) {
      if (delimiter && delimiter[1][0] === fence.marker[0] && delimiter[1].length >= fence.marker.length && !delimiter[2].trim()) {
        article.append(codeBox(fence.lang || "原文", fence.lines.join("\n")));
        fence = undefined;
      } else fence.lines.push(line);
      continue;
    }
    if (delimiter) {
      flush();
      fence = {marker: delimiter[1], lang: delimiter[2].trim(), lines: []};
      continue;
    }
    if (/^\s*<a\s+(id|name)=/.test(line)) continue;
    const heading = line.match(/^(#{1,6})\s+(.+)$/);
    const item = line.match(/^\s*(?:([-*+])|(\d+)\.)\s+(.+)$/);
    if (heading) {
      flush();
      const node = element("h" + heading[1].length);
      inline(node, heading[2]);
      article.append(node);
      if (heading[1].length <= 3) headings.push(node);
    } else if (item) {
      const tag = item[2] ? "OL" : "UL";
      if (!list || list.tagName !== tag) {
        flush();
        list = element(tag);
        article.append(list);
      }
      const node = element("li");
      inline(node, item[3]);
      list.append(node);
    } else if (line.trim().startsWith("|") && /^\s*\|[\s:|-]+\|?\s*$/.test(lines[index + 1] || "")) {
      flush();
      const wrap = element("div", "table-wrap");
      const table = element("table");
      const addRow = (row, tag) => {
        const tr = table.insertRow();
        for (const part of row.trim().replace(/^\||\|$/g, "").split("|")) {
          const cell = element(tag);
          inline(cell, part.trim());
          tr.append(cell);
        }
      };
      addRow(line, "th");
      index += 2;
      while (index < lines.length && lines[index].trim().startsWith("|")) addRow(lines[index++], "td");
      index--;
      wrap.append(table);
      article.append(wrap);
    } else if (/^\s*([-*_])\1{2,}\s*$/.test(line)) {
      flush();
      article.append(element("hr"));
    } else if (!line.trim()) flush();
    else {
      list = undefined;
      paragraph.push(line);
    }
  }
  flush();
  if (fence) article.append(codeBox(fence.lang || "原文", fence.lines.join("\n")));
  wrapper.append(article);
  if (outline && headings.length > 1) {
    const aside = element("aside", "outline");
    aside.append(element("strong", "", "文档目录"));
    for (const node of headings) {
      const jump = element("button", "", node.textContent);
      jump.type = "button";
      jump.addEventListener("click", () => node.scrollIntoView({block: "start", behavior: "smooth"}));
      aside.append(jump);
    }
    wrapper.classList.add("has-outline");
    wrapper.append(aside);
  }
  return wrapper;
}

function renderCurrentPrompt(row, panel, otherModes = false) {
  const variants = (otherModes ? row.otherModes : row.current) || [];
  const selectionKey = otherModes ? row.id + "/other-modes" : row.id;
  if (!variants.length) {
    panel.append(notice(row.status === "已退役" ? "此请求已退役，原文收在「版本与修订」。"
      : row.overview || "本条只登记了用途与请求组成，当前正文待核对。"));
    return;
  }
  const options = element("div", "prompt-options");
  options.setAttribute("role", "group");
  options.setAttribute("aria-label", "当前请求的模式与分支");
  const stats = element("p", "prompt-stats");
  stats.setAttribute("role", "status");
  const total = element("strong");
  const countingRule = element("span");
  stats.append(total, countingRule);
  const body = element("div", "prompt-current");
  let selectedMode = promptSelections.get(selectionKey) || 0;
  function showMode() {
    const variant = variants[selectedMode];
    for (const [index, option] of [...options.children].entries()) {
      option.setAttribute("aria-pressed", String(index === selectedMode));
    }
    body.replaceChildren();
    if (variant.materialGuide) {
      body.append(element("h3", "section-title", "分步模式的材料与读法"), markdown(variant.materialGuide));
    }
    if (variant.condition) body.append(element("p", "prompt-condition", variant.condition));
    let mainCount = 0;
    let hasOptional = false;
    for (const {label, text, optional} of variant.parts) {
      const count = promptCount(text);
      if (optional) {
        hasOptional = true;
        body.append(accordion(label + " · " + countText(count), content => content.append(codeBox(label, text))));
      } else {
        mainCount += count;
        body.append(codeBox(label, text, count));
      }
    }
    total.textContent = "正文合计 " + countText(mainCount) + (row.updatedAt ? " · 最后更改 " + row.updatedAt : "");
    countingRule.textContent = "含标点和占位符，空白不计" + (hasOptional ? "，折叠段分别计数" : "");
    if (variant.links.length) {
      const related = element("div", "related");
      for (const [code, title] of variant.links) related.append(link(title, hash("prompts", "", code)));
      body.append(related);
    }
  }
  if (variants.length > 1) {
    for (const [index, variant] of variants.entries()) {
      options.append(button(variant.label, () => {
        selectedMode = index;
        promptSelections.set(selectionKey, index);
        showMode();
      }));
    }
    panel.append(options);
  } else if (row.otherModes?.length) {
    panel.append(element("h3", "section-title", variants[0].label));
  }
  showMode();
  panel.append(stats, body);
}

function promptContent(row, kind, panel) {
  if (row.usageNote && (row.archived || kind === "overview")) panel.append(notice(row.usageNote));
  if (kind === "overview") {
    panel.append(notice(row.overview || "使用位置待核对。"));
    for (const variant of (row.current || []).filter(item => item.condition)) {
      panel.append(dataGrid([[variant.label, variant.condition]]));
    }
  } else if (kind === "review") {
    panel.append(element("h3", "section-title", "判断依据"), element("p", "", row.review.basis),
      element("h3", "section-title", "修改建议"), element("p", "", row.review.advice));
  } else if (kind === "versions") {
    if (row.legacyParts) panel.append(accordion("旧协议 · entry-v2", body => {
      for (const {label, text} of row.legacyParts) body.append(codeBox(label, text, promptCount(text)));
    }));
    if (row.text) panel.append(accordion("来源文档与修订说明", body => {
      body.append(codeBox(row.source, row.text));
    }));
    if (row.archiveIndex) panel.append(accordion("提示词目录中的更新记录", body => {
      body.append(codeBox("doc/提示词/README.md", row.archiveIndex));
    }));
    const gitVersions = element("div", "prompt-versions");
    gitVersions.append(notice("正在读取 Git 版本…"));
    panel.append(gitVersions);
    load("revisions").then(source => {
      const versions = source?.[row.revisionKey] || [];
      gitVersions.replaceChildren();
      if (!versions.length) {
        gitVersions.append(notice("快照没有收录此文档的 Git 版本。"));
        return;
      }
      gitVersions.append(element("h3", "section-title", "Git 提交"));
      for (const version of versions) {
        const title = [dateText(version.date), version.sha.slice(0, 8), version.title,
                       version.current ? "与当前一致" : ""].filter(Boolean).join(" · ");
        gitVersions.append(accordion(title, body => {
          body.append(codeBox("提交中的 Markdown 原文", version.text));
        }));
      }
    }).catch(() => gitVersions.replaceChildren(notice("无法读取 Git 版本文件。")));
  } else {
    renderCurrentPrompt(row, panel, kind === "other-modes");
  }
}

function historyExamples(value) {
  const found = [];
  function walk(node, path) {
    if (!node || typeof node !== "object") return;
    if (Array.isArray(node)) {
      node.forEach((child, i) => walk(child, [...path, String(i + 1)]));
      return;
    }
    const request = [node.messages, node.request_messages, node["请求"]].find(items =>
      Array.isArray(items) && items.some(item => item && typeof item.role === "string" && "content" in item));
    const system = node.system;
    const user = node.user ?? node["user全文"];
    const response = node.raw_response ?? node["实际返回"] ?? node["原始返回"] ?? node["返回"] ?? node.response;
    if (request || typeof system === "string" || typeof user === "string") {
      found.push({path: path.join(" / ") || "请求", request, system, user, response});
    }
    for (const [key, child] of Object.entries(node)) {
      if (child !== request && child !== response) walk(child, [...path, key]);
    }
  }
  walk(value, []);
  return found;
}

function historyContent(row, kind, panel) {
  if (typeof row.text === "string") {
    panel.append(kind === "raw" ? codeBox("Markdown 原文", row.text) : markdown(row.text, true));
    return;
  }
  if (kind === "raw") {
    panel.append(codeBox(row.group === "原生决策实录" ? "原始请求记录" : "原始记录", row.data));
    if (row.response) panel.append(codeBox("原始结果记录", row.response));
    return;
  }
  if (row.group === "提示词实录") {
    panel.append(row.system !== null && row.system !== undefined
      ? codeBox("SYSTEM", row.system) : notice("这条记录没有可还原的 System 原文。"));
    panel.append(row.user !== null && row.user !== undefined
      ? codeBox("USER", row.user) : notice("这条记录没有保留 User 原文。"));
  } else if (row.group === "原生决策实录") {
    if (row.data?.body) panel.append(codeBox("原生请求体", row.data.body));
    else panel.append(notice("快照只收录到这次调用的结果。"));
    if (row.response || row.data?.kind === "result") panel.append(codeBox("原生结果", row.response || row.data));
    else panel.append(notice("快照未收录与这次请求对应的结果。"));
  } else {
    const examples = historyExamples(row.data);
    if (!examples.length) panel.append(codeBox("原始示例", row.data));
    for (const [index, sample] of examples.entries()) {
      panel.append(accordion(sample.path, body => {
        if (sample.request) {
          for (const message of sample.request) {
            if (message?.role && "content" in message) body.append(codeBox(message.role.toUpperCase(), message.content));
          }
        }
        if (sample.system !== undefined) body.append(codeBox("SYSTEM", sample.system));
        if (sample.user !== undefined) body.append(codeBox("USER", sample.user));
        if (sample.response !== undefined) body.append(codeBox("保存的响应", sample.response));
      }, index === 0));
    }
  }
}

const stageLabels = {
  total_ms: "记录总耗时",
  connect_ms: "连接",
  headers_ms: "收到响应头",
  body_ready_ms: "响应正文就绪",
  local_queue_ms: "本地排队",
  prompt_ms: "提示词处理",
  decode_ms: "模型生成",
  input_prepare_ms: "输入准备",
  ready_queue_wait_ms: "入口排队",
  entry_total_ms: "入口总耗时",
  jev_ms: "快思考",
  reply_ready_ms: "答复就绪",
  complete_ms: "流程完成",
  main_process_ms: "主认知流程",
  main_cognition_ms: "主认知模型",
  audio_end_received_to_result_ready_ms: "收音结束至转写结果",
  audio_end_received_to_text_sent_ms: "收音结束至发送文字",
  audio_end_received_to_display_ack_upper_ms: "收音结束至显示回执（上界）",
  elapsed_ms: "阶段耗时",
};

function phaseChart(title, metrics) {
  const layer = element("section");
  layer.append(element("h3", "section-title", title));
  const chart = element("div", "chart");
  const max = Math.max(...metrics.map(([, value]) => value), 1);
  for (const [field, value] of metrics) {
    const line = element("div", "bar-row");
    const name = stageLabels[field] || field;
    const bar = element("progress");
    bar.max = max;
    bar.value = value;
    bar.setAttribute("aria-label", name + " " + duration(value));
    line.append(element("span", "", name), bar, element("span", "mono", duration(value)));
    chart.append(line);
  }
  layer.append(chart);
  return layer;
}

function percentile(sorted, fraction) {
  return sorted.length ? sorted[Math.max(0, Math.ceil(sorted.length * fraction) - 1)] : undefined;
}

function timingContent(row, kind, panel) {
  if (kind === "raw") {
    panel.append(codeBox("原始耗时记录", row.data));
    return;
  }
  if (row.group === "模型响应") {
    const subset = filtered.filter(item => item.group === row.group && item.status === "ok" && Number.isFinite(item.duration));
    const values = subset.map(item => item.duration).sort((a, b) => a - b);
    const metrics = element("div", "stats");
    for (const [name, value] of [["筛选内成功且有耗时", values.length], ["P50 · 模型总耗时", duration(percentile(values, .5))],
                                 ["P95 · 模型总耗时", duration(percentile(values, .95))]]) {
      const stat = element("div", "stat");
      stat.append(element("span", "", name), element("strong", "", value));
      metrics.append(stat);
    }
    panel.append(metrics);
  }
  panel.append(dataGrid([
    ["本条耗时", duration(row.duration)], ["取值字段", row.basis],
    ["用途", row.purpose], ["模型", row.model], ["状态", row.status],
  ]));
  const phases = row.group === "流程耗时"
    ? Object.entries(row.data?.end_to_end || {}).filter(([field, value]) => field in stageLabels && Number.isFinite(value))
    : Object.entries(row.data || {}).filter(([field, value]) => field in stageLabels && Number.isFinite(value));
  if (phases.length) panel.append(phaseChart("本条计时指标", phases),
    notice("各字段沿用记录中的计时起点，可能重叠，不能直接相加。"));
  if (row.group === "流程耗时") {
    for (const [title, list] of [["处理步骤", row.data?.steps], ["子步骤", row.data?.substeps]]) {
      const pairs = Array.isArray(list) ? list.filter(item => Array.isArray(item) && typeof item[0] === "string"
        && Number.isFinite(item[1])).map(item => [item[0], item[1]]) : [];
      if (pairs.length) panel.append(phaseChart(title, pairs));
    }
    for (const [name, value] of [["统计范围", row.data?.end_to_end?.scope],
                                 ["计入后台写入", row.data?.end_to_end?.background_write_included],
                                 ["计入浏览器显示", row.data?.end_to_end?.browser_display_included]]) {
      if (value !== undefined && value !== null) panel.append(dataGrid([[name, value === true ? "是" : value === false ? "否" : value]]));
    }
  }
}

function otherContent(row, kind, panel) {
  if (kind === "raw") {
    panel.append(row.data !== undefined ? codeBox("原始记录", row.data) : notice("这条记录只有媒体文件。"));
    return;
  }
  if (row.media) {
    const audio = element("audio");
    audio.controls = true;
    audio.preload = "metadata";
    audio.src = row.media;
    audio.addEventListener("error", () => {
      audio.after(notice("快照中的音频文件无法加载。"));
    }, {once: true});
    panel.append(audio);
  } else if (view === "audio") {
    panel.append(notice("保留了转写和录音索引，原始音频片段缺失或超过本次导出的长度上限。"));
  }
  if (row.image) {
    const image = element("img", "scene-image");
    image.src = row.image;
    image.alt = "本条视觉观察关联的采样画面";
    image.loading = "lazy";
    panel.append(image);
  }
  if (view === "audio") {
    const metadata = row.data?.metadata;
    panel.append(dataGrid([
      ["片段时长", row.duration === undefined ? "" : duration(row.duration)],
      ["录音内起点", row.data?.start_ms === undefined ? "" : duration(row.data.start_ms)],
      ["录音内终点", row.data?.end_ms === undefined ? "" : duration(row.data.end_ms)],
      ["输入 ID", row.data?.id], ["采集 ID", row.data?.capture],
    ]));
    if (metadata?.transcript) panel.append(codeBox("保存的转写", metadata.transcript));
    return;
  }
  if (row.data !== undefined) panel.append(codeBox(view === "database" ? row.table || "测试报告" : "场景内容", row.data));
  for (const section of row.sections || []) {
    panel.append(accordion(section.title, body => {
      body.append(codeBox(section.source, section.data));
    }));
  }
}

function tabOptions(row) {
  if (isPromptView(view)) {
    const options = [["overview", "用途与位置"], ["versions", "版本与修订"]];
    if (row.review) options.splice(1, 0, ["review", "评审意见"]);
    if (row.archived && !row.current?.length) return options.reverse();
    if (row.otherModes?.length) options.push(["other-modes", "其他模式"]);
    return [["document", row.archived ? "留档提示词" : "当前提示词"], ...options];
  }
  if (view === "history") return [["document", "请求与响应"], ["raw", "原始记录"]];
  if (view === "timings") return [["document", "计时拆解"], ["raw", "原始记录"]];
  return row.data === undefined ? [["document", "详情"]] : [["document", "详情"], ["raw", "原始记录"]];
}

function addRelated(row, panel) {
  const container = element("div", "related");
  const choices = [];
  if (row.code) {
    choices.push(isPromptView(view) ? ["相关调用", hash("history", "", row.code)] : ["查看提示词", hash("prompts", "", row.code)]);
    if (isPromptView(view)) choices.push(["相关耗时", hash("timings", "", row.code)]);
  }
  for (const ref of (row.refs || []).slice(0, 4)) {
    for (const name of ["history", "timings", "audio", "scenes"]) {
      if (name === view) continue;
      choices.push([pages[name].title + " · " + ref.slice(0, 8), hash(name, "", ref)]);
    }
  }
  if (!choices.length) return;
  container.append(element("h3", "section-title", "按关联标识查找"));
  for (const [name, href] of choices) container.append(link(name, href));
  panel.append(container);
}

function detailValue(row) {
  if (isPromptView(view)) {
    const variant = row.current?.[promptSelections.get(row.id) || 0];
    return variant?.parts.filter(part => !part.optional).map(part => part.label + "\n" + part.text).join("\n\n");
  }
  if (typeof row.text === "string") return row.text;
  if (view === "history" && row.group === "提示词实录") {
    return pretty({system: row.system ?? null, user: row.user ?? null});
  }
  return pretty(row.response && row.data ? {request: row.data, result: row.response} : row.data);
}

function renderDetail(row, resetScroll) {
  if (!row) {
    const message = rows.length ? "调整筛选条件或换一个关键词。" : "重新生成快照后即可查看对应的数据。";
    detail.replaceChildren(empty(rows.length ? "没有匹配记录" : pages[view].empty, message));
    return;
  }
  const previousScroll = detail.scrollTop;
  const prompt = isPromptView(view);
  const heading = element("header", "detail-top");
  const back = button("返回列表", () => $("workspace").classList.remove("mobile-detail"));
  back.classList.add("mobile-back");
  heading.append(back);
  const tags = element("div", "detail-pretitle");
  if (row.code) tags.append(element("span", "badge accent mono", row.code));
  if (row.format || !prompt) tags.append(element("span", "badge", row.format || row.group));
  if (row.status) tags.append(element("span", "badge", row.status));
  heading.append(tags);
  const title = element("div", "detail-title");
  title.append(element("h2", "", row.title));
  const actionArea = element("div", "detail-actions");
  const value = detailValue(row);
  if (value && (!prompt || !tab || tab === "document")) {
    const copyButton = button(prompt && !row.archived ? "复制当前模板" : "复制原文",
      () => copy(detailValue(row), copyButton), "copy");
    actionArea.append(copyButton);
  }
  title.append(actionArea);
  heading.append(title);
  const meta = element("div", "detail-meta");
  if (row.date) meta.append(element("span", "", dateText(row.date) + " 北京时间"));
  else if (row.day) meta.append(element("span", "", row.day + " · 文件标注日期"));
  else if (view === "timings" || view === "history") meta.append(element("span", "", "时间未记录"));
  if (row.model) meta.append(element("span", "mono", row.model));
  if (row.version !== undefined) meta.append(element("span", "", "修订 " + row.version));
  const where = element("span", "mono", row.source + (row.table ? " / " + row.table : ""));
  where.title = row.source;
  meta.append(where);
  heading.append(meta);
  const tabs = element("nav", "tabs");
  tabs.setAttribute("aria-label", "详情视图");
  const options = tabOptions(row);
  const activeTab = prompt && tab === "raw" ? "versions" : tab;
  const current = options.some(([name]) => name === activeTab) ? activeTab : options[0][0];
  for (const [name, title] of options) {
    const option = element("button", "tab", title);
    option.type = "button";
    option.setAttribute("aria-pressed", String(name === current));
    option.addEventListener("click", () => {
      tab = name;
      history.replaceState(null, "", hash(view, selected, search.value, tab));
      renderDetail(row, true);
      detail.querySelector('.tab[aria-pressed="true"]')?.focus({preventScroll: true});
    });
    tabs.append(option);
  }
  if (prompt) tabs.append(link("相关实录", hash("history", "", row.code), "tab tab-link"));
  const panel = element("div", "content");
  if (prompt) promptContent(row, current, panel);
  else if (view === "history") historyContent(row, current, panel);
  else if (view === "timings") timingContent(row, current, panel);
  else otherContent(row, current, panel);
  if (!prompt || current === "overview") addRelated(row, panel);
  detail.replaceChildren(heading, tabs, panel);
  detail.scrollTop = resetScroll ? 0 : previousScroll;
}

function navigation() {
  const groups = [["提示词", ["prompts", "prompt-archive", "history"]], ["调试资料", ["scenes", "audio", "timings", "database"]]];
  const nav = $("navigation");
  nav.replaceChildren();
  for (const [title, items] of groups) {
    const section = element("section", "nav-group");
    section.append(element("h2", "", title));
    for (const item of items) {
      const anchor = link(pages[item].title, hash(item), "nav-link");
      anchor.prepend(icon(item));
      const count = manifest.counts[item];
      if (count > 0) anchor.append(element("span", "nav-count", count.toLocaleString("zh-CN")));
      if (item === view) anchor.setAttribute("aria-current", "page");
      section.append(anchor);
    }
    nav.append(section);
  }
}

function setOptions(select, all, values) {
  select.replaceChildren(new Option(all, ""));
  for (const value of [...new Set(values.filter(Boolean))]) select.append(new Option(value, value));
}

function setFiltersOpen(open) {
  filters.hidden = !open;
  filterButton.setAttribute("aria-expanded", String(open));
}

function prepareFilters() {
  setOptions(category, "全部分类", rows.map(row => row.group));
  const hidden = isPromptView(view);
  $("source-filter").hidden = hidden;
  $("from-filter").hidden = hidden;
  $("to-filter").hidden = hidden;
  setOptions(sourceSelect, "全部来源", rows.map(row => row.source).sort());
  $("from").value = "";
  $("to").value = "";
}

function searchText(row) {
  if (!termCache.has(row)) {
    const content = [row.title, row.code, row.model, row.purpose, row.source, row.table, row.group,
      row.basis, ...(row.refs || []), row.current?.length ? pretty(row.current) : row.text, pretty(row.otherModes), row.overview, row.usageNote,
      row.status, row.review?.basis, row.review?.advice, row.system, row.user,
      pretty(row.data), pretty(row.response)].filter(Boolean).join(" ").toLowerCase();
    termCache.set(row, content);
  }
  return termCache.get(row);
}

function renderList() {
  $("list-count").textContent = filtered.length.toLocaleString("zh-CN") + " 条";
  const list = document.createDocumentFragment();
  const start = page * batch;
  const compact = isPromptView(view);
  let previousGroup = "";
  for (const row of filtered.slice(start, start + batch)) {
    if (compact && row.group !== previousGroup) {
      list.append(element("h3", "record-group", row.group));
      previousGroup = row.group;
    }
    const anchor = link("", hash(view, row.id, search.value), "record" + (compact ? " compact" : ""));
    anchor.dataset.id = row.id;
    if (row.id === selected) anchor.setAttribute("aria-current", "true");
    if (compact && row.code) anchor.append(element("span", "mono", row.code));
    const title = element("span", "record-title", row.title);
    title.title = row.title;
    anchor.append(title);
    if (row.archived) anchor.append(element("span", "record-status", row.status));
    if (!compact) {
      const meta = element("span", "record-meta");
      if (row.code) meta.append(element("span", "mono", row.code));
      meta.append(element("span", "", row.group));
      if (row.date) meta.append(element("span", "", dateText(row.date, true)));
      else if (row.day) meta.append(element("span", "", row.day));
      if (row.duration !== undefined && row.duration !== null) meta.append(element("span", "mono", duration(row.duration)));
      anchor.append(meta);
    }
    anchor.addEventListener("click", event => {
      if (event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
      $("workspace").classList.add("mobile-detail");
    });
    list.append(anchor);
  }
  if (!filtered.length) {
    list.append(element("div", "empty", rows.length ? "没有匹配记录" : "暂无记录"));
  } else if (filtered.length > batch) {
    const last = Math.ceil(filtered.length / batch);
    const pager = element("div", "pager");
    const go = index => {
      page = index;
      renderList();
      records.scrollTop = 0;
      records.querySelector(".record")?.focus({preventScroll: true});
    };
    const prev = button("上一页", () => go(page - 1));
    const next = button("下一页", () => go(page + 1));
    prev.disabled = page === 0;
    next.disabled = page === last - 1;
    pager.append(prev, element("span", "mono", (page + 1) + " / " + last), next);
    list.append(pager);
  }
  records.replaceChildren(list);
}

function choose({preferred = "", newPage = false, resetScroll = true} = {}) {
  const terms = search.value.toLowerCase().trim().split(/\s+/).filter(Boolean);
  const from = $("from").value;
  const to = $("to").value;
  filtered = rows.filter(row => {
    if (row.otherModeOnly && !terms.length && row.id !== preferred) return false;
    if (category.value && row.group !== category.value) return false;
    if (sourceSelect.value && row.source !== sourceSelect.value) return false;
    const day = row.date?.slice(0, 10) || row.day;
    if ((from || to) && (!day || (from && day < from) || (to && day > to))) return false;
    return terms.every(term => searchText(row).includes(term));
  });
  const picked = filtered.find(row => row.id === preferred)
    || (isPromptView(view) && filtered.find(row => row.code.toLowerCase() === search.value.trim().toLowerCase()))
    || (newPage && view === "prompts" && !terms.length && filtered.find(row => row.code === "P10-30.0"))
    || filtered[0];
  selected = picked?.id || "";
  const index = picked ? filtered.indexOf(picked) : 0;
  page = Math.floor(index / batch);
  renderList();
  const current = records.querySelector('[aria-current="true"]');
  if (current && records.clientHeight) {
    const viewport = records.getBoundingClientRect();
    const item = current.getBoundingClientRect();
    if (item.top < viewport.top) records.scrollTop += item.top - viewport.top - 4;
    else if (item.bottom > viewport.bottom) records.scrollTop += item.bottom - viewport.bottom + 4;
  }
  renderDetail(picked, resetScroll);
}

async function show(initializing = view === "") {
  const token = ++revision;
  const target = route();
  const changing = view !== target.view;
  view = target.view;
  tab = target.tab;
  if (changing) {
    rows = [];
    setFiltersOpen(false);
    $("workspace").classList.toggle("mobile-detail", Boolean(target.id) && initializing);
    search.value = target.query;
    $("heading").textContent = pages[view].title;
    search.placeholder = pages[view].search;
    $("list-label").textContent = pages[view].list;
    $("list-count").textContent = "";
    navigation();
    records.replaceChildren(element("div", "empty", "正在读取…"));
    detail.replaceChildren(empty("正在读取快照"));
  } else if (search.value !== target.query) {
    search.value = target.query;
    prepareFilters();
    $("workspace").classList.toggle("mobile-detail", Boolean(target.id));
  }
  try {
    const prompt = isPromptView(view);
    const values = await load(prompt ? "prompts" : view);
    if (revision !== token) return;
    if (prompt) {
      const direct = target.id ? values.find(row => row.id === target.id)
        : view === "prompts" ? values.find(row => row.code.toLowerCase() === target.query.trim().toLowerCase()) : undefined;
      if (direct && Boolean(direct.archived) !== (view === "prompt-archive")) {
        const library = direct.archived ? "prompt-archive" : "prompts";
        history.replaceState(null, "", hash(library, direct.id, target.query, target.tab));
        return show(initializing);
      }
    }
    rows = prompt ? values.filter(row => Boolean(row.archived) === (view === "prompt-archive")) : values;
    if (changing) prepareFilters();
    choose({preferred: target.id, newPage: changing});
  } catch {
    if (revision !== token) return;
    records.replaceChildren(element("div", "empty", "读取失败"));
    detail.replaceChildren(empty("无法读取快照文件", "请从生成目录打开 index.html，再试一次。"));
  }
}

function showSnapshot() {
  const dialog = $("snapshot-dialog");
  const body = $("snapshot-details");
  body.replaceChildren(dataGrid([
    ["生成时间", manifest.built ? dateText(manifest.built) + " 北京时间" : "未知"],
    ["提示词更新时间", dateText(manifest.promptsBuilt || manifest.built)],
    ["运行数据", manifest.roots.join("、") || "未导入"],
    ["测试数据", manifest.tests.join("、") || "未导入"],
    ["每份来源上限", manifest.limit ? manifest.limit + " 条" : ""],
    ["每个录音索引", manifest.audioLimit ? manifest.audioLimit + " 个片段" : ""],
    ["每份文档 Git 版本", manifest.versions],
  ]), notice("快照保留生成时读到的内容。重新生成后刷新页面可查看最新记录。"));
  if (manifest.warnings.length) {
    const warnings = element("ul");
    for (const warning of manifest.warnings) warnings.append(element("li", "", warning));
    body.append(element("h3", "section-title", "读取情况"), warnings);
  }
  dialog.showModal();
}

$("brand-icon").append(icon("brand"));
$("search-icon").append(icon("search"));
filterButton.prepend(icon("filter"));
filterButton.addEventListener("click", () => setFiltersOpen(filters.hidden));
document.addEventListener("click", event => {
  if (!filters.hidden && !filters.contains(event.target) && !filterButton.contains(event.target)) {
    setFiltersOpen(false);
  }
});
$("help").addEventListener("click", showSnapshot);
$("snapshot").addEventListener("click", showSnapshot);
$("snapshot-date").textContent = manifest.promptsBuilt && manifest.promptsBuilt !== manifest.built
  ? "提示词 " + dateText(manifest.promptsBuilt, true) + " 更新"
  : (manifest.built ? dateText(manifest.built, true) + " 更新" : "快照时间未知");

let searchTimer;
search.addEventListener("input", () => {
  clearTimeout(searchTimer);
  const expectedView = view;
  searchTimer = setTimeout(() => {
    if (view !== expectedView) return;
    choose({preferred: selected});
    history.replaceState(null, "", hash(view, selected, search.value, tab));
  }, 110);
});
for (const filter of [category, sourceSelect, $("from"), $("to")]) {
  filter.addEventListener("change", () => {
    choose({preferred: selected});
    history.replaceState(null, "", hash(view, selected, search.value, tab));
  });
}
$("reset").addEventListener("click", () => {
  prepareFilters();
  search.value = "";
  choose({preferred: selected});
  history.replaceState(null, "", hash(view, selected, "", tab));
});
document.addEventListener("keydown", event => {
  if (event.key === "Escape" && !filters.hidden) {
    setFiltersOpen(false);
    filterButton.focus();
    return;
  }
  if (event.key === "/" && !event.metaKey && !event.ctrlKey && !event.altKey &&
      !event.target.closest("input, select, textarea, [contenteditable]") && !$("snapshot-dialog").open) {
    event.preventDefault();
    setFiltersOpen(false);
    $("workspace").classList.remove("mobile-detail");
    search.focus();
  }
});
window.addEventListener("hashchange", () => show());
show();
