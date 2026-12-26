"use strict";

const $ = id => document.getElementById(id);
const player = $("audio-player");
const cueList = $("cues");
const sources = Array.from(document.querySelectorAll('input[name="voice-source"]'));
const statuses = {
  draft: "草稿", audio_ready: "待试听", audio_locked: "声音已锁定",
  completed: "已完成", published: "已发布", archived: "已归档"
};
const settingsFields = ["title", "aspect", "style", "mode"];
const MAX_LINES = 160;
const themeStorage = "production-workbench-theme";
const systemTheme = window.matchMedia("(prefers-color-scheme: dark)");

let project = null;
let draft = null;
let busy = false;
let dirty = false;
let audioDirty = false;
let routeVersion = 0;
let cueButtons = [];
let activeCue = -1;
let openingEnd = 0;
let playbackFrame = 0;
let renderBusy = false;
let renderEpoch = 0;
let renderTimer = 0;
let renderData = null;
let stillSignature = "";
let monitorChoice = "";
let pendingRenderChoice = null;
let rebuiltAudio = null;
let linePlayer = null;
let lobbyItems = [];
let lobbyFilter = "all";
let highlightedProject = null;
let projectDialog = null;
let splitPreview = null;
let splitVersion = 0;
let quickProgress = null;
const monitorControls = $("monitor-switch").querySelectorAll("[data-monitor]");
const aspectControls = $("aspect-picker").querySelectorAll("button");
const createStyle = $("create-style");
const renderStyle = $("render-style");
let skinCatalog = [...createStyle.options].map(option => ({
  name: option.value,
  tagline: option.dataset.tagline,
  best_for: option.dataset.bestFor,
  preview_url: `/api/styles/${encodeURIComponent(option.value)}/preview`,
  aspects: option.hasAttribute("data-portrait-only") ? ["9x16"] : ["9x16", "16x9"]
}));

function node(tag, className, text) {
  const element = document.createElement(tag);
  if (className) element.className = className;
  if (text !== undefined) element.textContent = text;
  return element;
}

function button(text, className, action) {
  const element = node("button", className, text);
  element.type = "button";
  element.addEventListener("click", action);
  return element;
}

function icon(name) {
  const namespace = "http://www.w3.org/2000/svg";
  const svg = document.createElementNS(namespace, "svg");
  for (const [key, value] of Object.entries({
    width: "16", height: "16", viewBox: "0 0 16 16", fill: "none",
    stroke: "currentColor", "stroke-width": "1.3", "stroke-linecap": "round",
    "stroke-linejoin": "round", "aria-hidden": "true", focusable: "false"
  })) svg.setAttribute(key, value);
  const shape = document.createElementNS(namespace, "use");
  shape.setAttribute("href", `#icon-${name}`);
  svg.append(shape);
  return svg;
}

function iconButton(text, className, glyph, action, textVisible = true) {
  const control = button(textVisible ? text : "", className, action);
  control.prepend(icon(glyph));
  if (!textVisible) {
    control.title = text;
    control.setAttribute("aria-label", text);
  }
  return control;
}

function audioStatus(item = project) {
  return item?.audio_status ?? item?.status;
}

function installTheme() {
  const root = document.documentElement;
  const toggle = $("theme-toggle");
  const url = new URL(window.location.href);
  const valid = value => value === "light" || value === "dark";
  let preference = url.searchParams.get("theme");
  if (!valid(preference)) {
    try { preference = localStorage.getItem(themeStorage); } catch { preference = null; }
  }

  const paint = () => {
    if (valid(preference)) root.dataset.theme = preference;
    else delete root.dataset.theme;
    const dark = valid(preference) ? preference === "dark" : systemTheme.matches;
    const label = dark ? "切换至浅色外观" : "切换至深色外观";
    toggle.classList.toggle("is-dark", dark);
    toggle.setAttribute("aria-label", label);
    toggle.title = label;
    return dark;
  };
  paint();
  systemTheme.addEventListener("change", paint);
  toggle.addEventListener("click", () => {
    preference = (root.dataset.theme || (systemTheme.matches ? "dark" : "light")) === "dark" ? "light" : "dark";
    paint();
    try { localStorage.setItem(themeStorage, preference); } catch { /* Still apply the theme for this page. */ }
    if (url.searchParams.has("theme")) {
      url.searchParams.set("theme", preference);
      window.history.replaceState(window.history.state, "", url);
    }
  });
}

async function request(path, method = "GET", data) {
  const options = { method };
  if (data instanceof File) {
    options.headers = { "Content-Type": "application/octet-stream", "X-Filename": encodeURIComponent(data.name) };
    options.body = data;
  } else if (data !== undefined) {
    options.headers = { "Content-Type": "application/json" };
    options.body = JSON.stringify(data);
  }
  const response = await fetch(path, options);
  const result = await response.json();
  if (!response.ok) throw new Error(result.error || `请求失败（${response.status}）`);
  return result;
}

function message(id, text = "", error = false) {
  const element = $(id);
  element.textContent = text;
  element.classList.toggle("is-error", error);
  element.hidden = !text;
}

function stamp(seconds, decimals = 0) {
  if (seconds === null || seconds === undefined) return "—";
  const scale = 10 ** decimals;
  const ticks = Math.round(seconds * scale);
  const minutes = Math.floor(ticks / (60 * scale));
  const remainder = (ticks % (60 * scale)) / scale;
  return `${String(minutes).padStart(2, "0")}:${remainder.toFixed(decimals).padStart(decimals ? 3 + decimals : 2, "0")}`;
}

const dateFormat = new Intl.DateTimeFormat("zh-CN", {
  year: "numeric", month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit"
});

function statusBadge(element, status) {
  element.className = `status ${status}`;
  element.textContent = statuses[status] || status;
}

function aspectText(aspect) {
  return ({ "9x16": "9:16 竖屏", "16x9": "16:9 横屏", "1x1": "1:1 方形" })[aspect] || aspect.replace("x", ":");
}

function projectMeta(item) {
  const mode = ({ daily: "日常模式", suibian: "随变启航" })[item.mode] || item.mode;
  return [aspectText(item.aspect), item.style, item.duration == null ? null : `${item.duration.toFixed(1)} 秒`, mode]
    .filter(Boolean).join(" · ");
}

function setView(view) {
  for (const id of ["lobby", "workbench", "completed", "stage-two", "stage-three", "stage-four"]) {
    $(id).hidden = id !== view;
  }
  message("navigation-message");
  updateStageNav();
  highlightNavigation();
  if (view !== "workbench") {
    player.pause();
    linePlayer?.pause();
  }
  if (view !== "completed") $("completed-video").pause();
  if (view !== "stage-two") {
    ++renderEpoch;
    clearTimeout(renderTimer);
    $("opening-video").pause();
    $("full-video").pause();
  }
  if (view !== "stage-three") stopReview();
  if (view !== "stage-four") $("publish-video").pause();
  if (!$("production-workspace").hidden) window.scrollTo(0, 0);
}

function showVideo(sample) {
  const video = $("sample-video");
  $("video-title").textContent = sample.title;
  video.poster = sample.poster_url || "";
  video.src = sample.video_url;
  $("video-dialog").showModal();
  video.play().catch(() => {});
}

function projectCard(item) {
  const open = () => openProject(item.id);
  const card = node("article", "project-card");
  card.dataset.projectId = item.id;
  card.classList.toggle("is-highlighted", item.id === highlightedProject);
  card.addEventListener("click", event => {
    if (!event.target.closest("button")) open();
  });
  const cover = node("div", "project-cover");
  cover.dataset.aspect = item.aspect;
  cover.append(icon("image"));
  const artwork = item.poster_url || skinCatalog.find(skin => skin.name === item.style)?.preview_url;
  if (artwork) {
    const image = node("img", item.poster_url ? "" : "is-style-preview");
    image.alt = "";
    image.src = artwork;
    image.loading = "lazy";
    image.addEventListener("error", () => image.remove());
    cover.append(image);
  }
  const summary = node("div", "project-summary");
  const badge = node("span");
  statusBadge(badge, item.status);
  const heading = node("h2");
  heading.append(button(item.title, "", open));
  const footer = node("div", "card-footer");
  const time = node("time", "", dateFormat.format(new Date(item.updated_at)));
  time.dateTime = item.updated_at;
  time.title = "更新时间";
  footer.append(time);
  if (item.video_url) {
    const preview = button("预览成片", "link-button", () => showVideo(item));
    preview.prepend(icon("play"));
    footer.append(preview);
  }
  const actions = node("div", "project-actions");
  actions.setAttribute("role", "group");
  actions.setAttribute("aria-label", `${item.title}的项目操作`);
  const copy = iconButton("复制并换画风", "link-button", "copy", () => showProjectDialog(item, "duplicate"));
  if (!item.sample) {
    const rename = iconButton("重命名", "link-button", "pencil", () => showProjectDialog(item, "rename"));
    const status = item.status === "published" ? "draft" : "published";
    const toggle = iconButton(status === "draft" ? "撤回草稿" : "标为已发布", "link-button",
      status === "draft" ? "back" : "check", () => changeLobbyStatus(item, status, toggle));
    const remove = iconButton("删除", "link-button delete-project", "trash", () => showProjectDialog(item, "delete"));
    actions.append(rename, copy, toggle, remove);
  } else {
    actions.append(copy);
  }
  summary.append(heading, node("p", "project-meta", projectMeta(item)), badge, footer, actions);
  card.append(cover, summary);
  return card;
}

async function changeLobbyStatus(item, status, control) {
  const version = routeVersion;
  control.disabled = true;
  try {
    const updated = await request(`/api/projects/${item.id}`, "PATCH", { status });
    if (version !== routeVersion || $("lobby").hidden) return;
    lobbyItems = lobbyItems.map(row => row.id === updated.id ? updated : row);
    paintLobby();
    message("global-message", status === "published" ? "已标为发布。" : "已撤回草稿。");
  } catch (error) {
    message("global-message", error.message, true);
  } finally {
    control.disabled = false;
  }
}

function paintLobby() {
  const recent = [...lobbyItems].sort((a, b) => b.updated_at.localeCompare(a.updated_at)).slice(0, 5);
  $("recent-project-list").replaceChildren(...recent.map(item => {
    const shortcut = button("", "", () => {
      showWorkspace(false);
      openProject(item.id);
    });
    shortcut.title = item.title;
    shortcut.append(icon("document"), node("span", "", item.title));
    return shortcut;
  }));
  $("recent-projects").hidden = !!project || !recent.length;
  for (const control of $("project-filter").children) {
    control.setAttribute("aria-pressed", String(control.dataset.filter === lobbyFilter));
  }
  const items = lobbyItems.filter(item => lobbyFilter === "all" || (lobbyFilter === "published"
    ? item.status === "published"
    : !item.sample && !["published", "archived"].includes(item.status)));
  $("project-count").textContent = items.length ? `${items.length} 个视频项目` : "当前筛选下没有项目";
  $("project-grid").replaceChildren(...items.map(projectCard));
}

function showProjectDialog(item, action, openCopyInPublish = false) {
  projectDialog = { item, action, openCopyInPublish };
  const labels = { rename: ["重命名项目", "保存名称"], duplicate: ["复制并换画风", "复制项目"], delete: ["删除项目", "确认删除"] };
  $("project-dialog-title").textContent = labels[action][0];
  $("project-dialog-submit").querySelector("span").textContent = labels[action][1];
  const copying = action === "duplicate";
  const deleting = action === "delete";
  const name = $("project-name");
  name.value = copying ? `${item.title.slice(0, 115)}（副本）` : item.title;
  name.disabled = deleting;
  $("project-name-row").hidden = deleting;
  $("project-copy-fields").hidden = !copying;
  const select = $("project-copy-style");
  select.replaceChildren(...skinCatalog.map(skin => new Option(skin.name, skin.name)));
  select.value = (item.sample && !$("stage-two").hidden && pendingRenderChoice?.style) || item.style;
  if (!select.value) select.selectedIndex = 0;
  const keep = $("project-keep-audio");
  keep.disabled = !item.preview_url && !item.uploaded_voice;
  keep.checked = !keep.disabled;
  $("project-copy-note").hidden = !item.sample;
  $("project-delete-note").hidden = !deleting;
  $("project-delete-note").textContent = deleting ? `将永久删除「${item.title}」及其声音、静帧和成片。确认删除？` : "";
  message("project-dialog-message");
  $("project-dialog").showModal();
  (deleting ? $("project-form").querySelector("[data-close]") : name).focus();
  if (!deleting) name.select();
}

$("project-form").addEventListener("submit", async event => {
  event.preventDefault();
  const { item, action, openCopyInPublish } = projectDialog;
  const control = $("project-dialog-submit");
  if (control.disabled) return;
  const route = `/api/projects/${item.id}`;
  const title = $("project-name").value.trim();
  control.disabled = true;
  for (const close of $("project-form").querySelectorAll("[data-close]")) close.disabled = true;
  message("project-dialog-message");
  try {
    if (action === "duplicate" && dirty) await saveDraft();
    let created = null;
    if (action === "delete") {
      await request(route, "DELETE");
    } else if (action === "duplicate") {
      created = await request(`${route}/duplicate`, "POST", {
        title, style: $("project-copy-style").value, keep_audio: $("project-keep-audio").checked
      });
    } else {
      await request(route, "PATCH", { title });
    }
    $("project-dialog").close();
    if (created && openCopyInPublish) {
      await openProject(created.id, created);
      if (project?.id === created.id) await openPublish();
      return;
    }
    if (created) {
      highlightedProject = created.id;
      if (lobbyFilter === "published") lobbyFilter = "all";
    }
    showWorkspace(false);
    await loadLobby(created);
    if (created && !$("lobby").hidden) {
      const heading = $("project-grid").querySelector(".is-highlighted h2 button");
      heading?.focus({ preventScroll: true });
      heading?.scrollIntoView({ block: "nearest" });
      if (heading) message("global-message", `已复制「${created.title}」。`);
    }
  } catch (error) {
    message("project-dialog-message", error.message, true);
  } finally {
    control.disabled = false;
    for (const close of $("project-form").querySelectorAll("[data-close]")) close.disabled = false;
  }
});
$("project-dialog").addEventListener("cancel", event => {
  if ($("project-dialog-submit").disabled) event.preventDefault();
});

$("project-filter").addEventListener("click", event => {
  const filter = event.target.closest("[data-filter]");
  if (!filter) return;
  lobbyFilter = filter.dataset.filter;
  paintLobby();
});

async function loadLobby(created = null) {
  const version = ++routeVersion;
  project = null;
  draft = null;
  dirty = false;
  audioDirty = false;
  renderData = null;
  pendingRenderChoice = null;
  quickProgress = null;
  paintQuickProgress();
  lobbyItems = created ? [created] : [];
  paintLobby();
  clearPlayer();
  clearMedia($("completed-video"));
  for (const id of ["opening-video", "full-video", "review-video", "review-compare-video", "publish-video"]) clearMedia($(id));
  setView("lobby");
  loadVault();
  message("global-message");
  $("project-count").textContent = "正在读取项目…";
  try {
    const items = await request("/api/projects");
    if (version !== routeVersion) return;
    lobbyItems = items;
    paintLobby();
  } catch (error) {
    if (version === routeVersion) {
      $("project-count").textContent = "无法读取项目";
      message("global-message", error.message, true);
    }
  }
}

function goLobby() {
  if (busy || renderBusy || !$("lobby").hidden) return;
  if (dirty) runTask("正在保存项目", async () => { await saveDraft(); await loadLobby(); });
  else loadLobby();
}

async function openProject(id, loaded = null) {
  if (busy || renderBusy) return;
  const version = ++routeVersion;
  message("global-message");
  try {
    const item = loaded ?? await request(`/api/projects/${id}`);
    if (version !== routeVersion) return;
    reviewedProject = null;
    try {
      const packaged = localStorage.getItem(`packaged-version-${id}`);
      if (packaged) packagedVersions.set(id, packaged);
    } catch { /* Keep the in-memory receipt when storage is unavailable. */ }
    renderData = null;
    quickProgress = null;
    paintQuickProgress();
    if (item.sample) {
      project = item;
      $("completed-title").textContent = item.title;
      $("completed-meta").textContent = projectMeta(item);
      const video = $("completed-video");
      video.poster = item.poster_url || "";
      video.src = item.video_url;
      setView("completed");
    } else {
      adopt(item);
      message("work-message");
      setView("workbench");
    }
    if (hasDelivery()) {
      const previousReview = reviewStateVersion;
      request(`/api/projects/${id}/reviews`).then(({ notes }) => {
        if (version === routeVersion && previousReview === reviewStateVersion) recordReviewState(notes);
      }).catch(() => {}); // An unavailable review record leaves the indicator blank.
    }
  } catch (error) {
    if (version === routeVersion) message("global-message", error.message, true);
  }
}

const newLine = text => ({ text, mode: "动画", visual: "", keywords: "", sfx_hint: "" });
const splitLines = value => value.split(/\r\n|\n|\r/).map(text => text.trim()).filter(Boolean).map(newLine);

function adopt(item) {
  if (["id", "build_id", "style", "aspect"].some(key => item[key] !== project?.[key])) renderData = null;
  if (rebuiltAudio?.projectId !== item.id || rebuiltAudio?.buildId !== item.build_id) rebuiltAudio = null;
  project = item;
  draft = {
    ...Object.fromEntries(settingsFields.map(key => [key, item[key]])),
    lines: item.lines.map(line => ({ ...line })),
    voice_source: item.voice_source,
    bgm: item.bgm
  };
  dirty = false;
  audioDirty = false;
  for (const key of settingsFields) $(`edit-${key}`).value = draft[key];
  renderLines();
  renderOptions();
  renderPreview();
  updateControls();
}

function changed(affectsAudio = true) {
  dirty = true;
  if (affectsAudio && !audioDirty) {
    audioDirty = true;
    renderPreview();
  }
  updateControls();
}

function labeled(text, control) {
  const label = node("label", "", text);
  label.append(control);
  return label;
}

function renderLines() {
  const locked = audioStatus() === "audio_locked";
  const rows = draft.lines.map((line, index) => {
    const row = node("div", "line-row");
    const top = node("div", "line-top");
    const text = node("textarea", "line-text");
    const inputArea = node("div", "line-input");
    text.value = line.text;
    text.rows = 1;
    inputArea.dataset.value = line.text;
    text.maxLength = 500;
    text.disabled = locked;
    text.placeholder = "输入这句口播台词";
    text.setAttribute("aria-label", `第 ${index + 1} 行台词`);
    text.addEventListener("input", () => {
      line.text = text.value;
      inputArea.dataset.value = text.value;
      changed();
    });
    inputArea.append(text);

    const tools = node("div", "line-tools");
    const move = offset => {
      const other = index + offset;
      [draft.lines[index], draft.lines[other]] = [draft.lines[other], draft.lines[index]];
      changed();
      renderLines();
      $("line-editor").children[other].querySelector("textarea").focus();
    };
    const up = button("", "button icon", () => move(-1));
    const down = button("", "button icon", () => move(1));
    const remove = button("", "button icon remove", () => {
      draft.lines.splice(index, 1);
      changed();
      renderLines();
      const next = $("line-editor").querySelectorAll("textarea")[Math.min(index, draft.lines.length - 1)];
      (next || $("add-line")).focus();
    });
    up.disabled = locked || index === 0;
    down.disabled = locked || index === draft.lines.length - 1;
    remove.disabled = locked;
    up.setAttribute("aria-label", `上移第 ${index + 1} 行`);
    down.setAttribute("aria-label", `下移第 ${index + 1} 行`);
    remove.setAttribute("aria-label", `删除第 ${index + 1} 行`);
    up.append(icon("up"));
    down.append(icon("down"));
    remove.append(icon("close"));
    tools.append(up, down, remove);
    const rebuild = iconButton("重配本句", "button icon rebuild-line", "refresh", () => rebuildLine(index), false);
    tools.append(rebuild);
    const lineUrl = rebuiltAudio?.urls.get(index);
    if (lineUrl) {
      tools.append(iconButton("试听本句", "button icon listen-line", "speaker", () => {
        player.pause();
        linePlayer?.pause();
        linePlayer = new Audio(lineUrl);
        linePlayer.play().catch(() => message("work-message", "单句音频暂时无法播放。", true));
      }, false));
    }
    top.append(node("span", "line-number mono", String(index + 1).padStart(2, "0")));
    if (line.speaker) top.append(node("span", "speaker-chip", line.speaker));
    top.append(inputArea, tools);

    const meta = node("div", "line-meta");
    const mode = node("select");
    mode.disabled = locked;
    for (const name of ["动画", "真人", "画中画"]) mode.add(new Option(name, name));
    mode.value = line.mode;
    mode.addEventListener("change", () => { line.mode = mode.value; changed(); });
    meta.append(labeled("镜头模式", mode));
    for (const [label, key, limit] of [["重点词", "keywords", 120], ["音效提示", "sfx_hint", 160]]) {
      const input = node("input");
      input.disabled = locked;
      input.value = line[key];
      input.maxLength = limit;
      input.addEventListener("input", () => { line[key] = input.value; changed(); });
      meta.append(labeled(label, input));
    }
    const imgWrap = node("div", "");
    imgWrap.style.cssText = "display:flex;align-items:center;gap:10px;flex-wrap:wrap;grid-column:1/-1;margin-top:4px;";
    const fileInput = node("input");
    fileInput.type = "file";
    fileInput.accept = "image/png,image/jpeg,image/webp";
    fileInput.hidden = true;
    const pickBtn = button(line.image ? "更换配图" : "上传分镜配图", "button secondary small", () => fileInput.click());
    fileInput.addEventListener("change", async () => {
      const file = fileInput.files?.[0];
      fileInput.value = "";
      if (!file || !project) return;
      await runTask(`正在上传第 ${index + 1} 句配图`, async () => {
        if (!locked) await saveDraft();
        const res = await fetch(`/api/projects/${project.id}/lines/${index}/upload-image`, {
          method: "POST",
          headers: { "Content-Type": file.type || "image/jpeg" },
          body: file,
        });
        const data = await res.json();
        if (!res.ok) throw new Error(data.error || "配图上传失败。");
        adopt(data.project);
        message("work-message", `第 ${index + 1} 句配图已上传，去「画风与渲染」重出样片即可看到融合画面。`);
      });
    });
    imgWrap.append(fileInput, pickBtn);
    if (line.image) {
      const thumb = node("img");
      thumb.src = `/media/projects/${project.id}/${encodeURI(line.image)}`;
      thumb.alt = `第 ${index + 1} 句配图`;
      thumb.style.cssText = "height:44px;width:78px;object-fit:cover;border-radius:6px;border:1px solid var(--line);";
      const clearBtn = button("清除配图", "link-button", () => {
        delete line.image;
        changed(false);
        renderLines();
      });
      imgWrap.append(thumb, clearBtn);
    }
    meta.append(imgWrap);

    const details = node("details", "line-details");
    details.append(node("summary", "", line.image ? "镜头、重点词、音效与配图（已配图）" : "镜头、重点词、音效与配图"), meta);
    row.append(top, details);
    return row;
  });
  $("line-editor").replaceChildren(...rows);
  $("line-count").textContent = `${rows.length} 行`;
  updateLineAudioControls();
}

function updateLineAudioControls() {
  const controls = $("line-editor").querySelectorAll(".rebuild-line");
  const compatible = !!project.preview_url && !audioDirty && !renderBusy;
  for (const control of controls) {
    control.disabled = !compatible;
    control.title = compatible ? "重配本句" : "请先生成与当前台词一致的声音小样";
  }
  for (const control of $("line-editor").querySelectorAll(".listen-line")) control.disabled = audioDirty;
}

function rebuildLine(index) {
  return runTask(`正在重配第 ${index + 1} 句`, async () => {
    await saveDraft();
    const { project: updated, line_audio_url: url } = await request(
      `/api/projects/${project.id}/lines/${index}/rebuild-audio`, "POST", {});
    const urls = new Map(rebuiltAudio?.urls);
    urls.set(index, url);
    for (const [line, source] of urls) urls.set(line, `${source.split("?")[0]}?v=${updated.build_id}`);
    rebuiltAudio = { projectId: updated.id, buildId: updated.build_id, urls };
    renderData = null;
    adopt(updated);
    message("work-message", "本句已重配，声音小样和总时长已更新。可试听后重新锁定声音。");
  });
}

function renderOptions() {
  for (const source of sources) {
    source.checked = source.value === draft.voice_source;
    source.closest("label").classList.toggle("is-selected", source.checked);
  }
  $("upload-slot").hidden = draft.voice_source !== "uploaded";
  const report = project.auto_cut_report;
  message("trim-report", report
    ? `${report.original_duration.toFixed(1)}s → ${report.trimmed_duration.toFixed(1)}s · 剪掉 ${report.saved_seconds.toFixed(1)}s 停顿（缩短 ${Math.round(report.saved_percent)}%）`
    : "");
  $("recording-name").textContent = project.uploaded_voice
    ? `${project.uploaded_voice.name} · ${stamp(project.uploaded_voice.duration, 1)}`
    : "尚未上传";
  const select = $("bgm");
  select.querySelector('option[data-missing]')?.remove();
  if (draft.bgm && !Array.from(select.options).some(option => option.value === draft.bgm)) {
    const missing = new Option(draft.bgm.split("/").pop(), draft.bgm);
    missing.dataset.missing = "true";
    select.add(missing);
  }
  select.value = draft.bgm || "";
}

async function loadTracks() {
  try {
    const tracks = await request("/api/bgm-list");
    $("bgm").replaceChildren(new Option("无配乐", ""),
      ...tracks.map(track => new Option(`${track.name} · ${stamp(track.duration)}`, track.path)));
    if (draft) renderOptions();
  } catch (error) {
    $("bgm").options[0].textContent = "无配乐 · 配乐库读取失败";
  }
}

function updateControls() {
  if (!draft) return;
  const status = audioStatus();
  const locked = status === "audio_locked";
  $("script-fields").disabled = busy;
  for (const key of settingsFields) $(`edit-${key}`).disabled = locked;
  $("audio-fields").disabled = busy || locked;
  $("voice-trim").disabled = busy || locked || !(project.uploaded_voice || project.preview_url);
  $("paste-script").disabled = busy || locked || draft.lines.length >= MAX_LINES;
  $("add-line").disabled = locked || draft.lines.length >= MAX_LINES;
  $("save-project").disabled = busy || locked || !dirty;
  $("build-audio").disabled = busy || locked || !draft.lines.some(line => line.text.trim())
    || (draft.voice_source === "uploaded" && !project.uploaded_voice);
  $("lock-audio").disabled = busy || audioDirty || status !== "audio_ready";
  $("lock-audio").hidden = locked;
  $("quick-preview-audio").disabled = !canQuickPreview();
  $("saved-state").textContent = locked ? "时间轴已锁定" : dirty ? "有未保存修改" : "已保存";
  $("busy-indicator").hidden = !busy;
  const canLock = !locked && !audioDirty && status === "audio_ready" && !$("preview").hidden;
  $("build-audio").classList.toggle("primary", !canLock && !locked);
  $("lock-audio").classList.toggle("primary", canLock);
  $("quick-preview-audio").classList.toggle("primary", locked);
  updateLineAudioControls();
  updateStageNav();
}

async function saveDraft() {
  if (!dirty) return;
  const blank = draft.lines.findIndex(line => !line.text.trim());
  if (blank !== -1) throw new Error(`第 ${blank + 1} 行台词为空，请填写或删除。`);
  const item = await request(`/api/projects/${project.id}`, "PUT", draft);
  adopt(item);
}

async function runTask(label, action) {
  if (busy) return;
  busy = true;
  const started = performance.now();
  const updateElapsed = () => { $("elapsed").textContent = stamp((performance.now() - started) / 1000, 1); };
  $("busy-text").textContent = label;
  updateElapsed();
  const timer = setInterval(updateElapsed, 100);
  message("work-message");
  updateControls();
  if (!$("stage-two").hidden) paintRender();
  try {
    await action();
    return true;
  } catch (error) {
    message($("workbench").hidden ? "global-message" : "work-message", error.message, true);
    return false;
  } finally {
    busy = false;
    clearInterval(timer);
    $("busy-indicator").hidden = true;
    updateControls();
  }
}

function clearMedia(media) {
  media.pause();
  if (media.hasAttribute("src")) {
    media.removeAttribute("src");
    media.load();
  }
}

function clearPlayer() {
  openingEnd = 0;
  linePlayer?.pause();
  linePlayer = null;
  clearMedia(player);
  cancelAnimationFrame(playbackFrame);
}

function renderPreview() {
  const visible = !!project.preview_url && !audioDirty;
  $("preview").hidden = !visible;
  if (!visible) {
    clearPlayer();
    return;
  }
  $("preview-duration").textContent = stamp(project.duration, 3);
  $("alignment-method").textContent = ({
    energy_dp: "按语音能量对轴", whisper: "按语音识别对轴",
    segments: "按分句采样对轴", minimax: "按分句采样对轴"
  })[project.alignment] || "";
  const progress = $("playback-progress");
  progress.max = project.duration;
  $("sfx-warning").hidden = !project.unmatched_sfx?.length;
  $("sfx-warning").textContent = project.unmatched_sfx?.length
    ? `素材库未匹配：${project.unmatched_sfx.join("、")}` : "";
  if (player.getAttribute("src") === project.preview_url) return;
  openingEnd = 0;
  player.src = project.preview_url;
  activeCue = -1;
  cueButtons = project.cues.map(cue => {
    const jump = button("", "cue", () => {
      openingEnd = 0;
      player.currentTime = cue.start;
      synchronize();
    });
    jump.append(node("time", "", `${stamp(cue.start, 2)}–${stamp(cue.end, 2)}`), node("span", "", cue.text));
    return jump;
  });
  cueList.replaceChildren(...cueButtons);
  cueList.scrollTop = 0;
  synchronize();
}

function synchronize() {
  if (!project || $("preview").hidden) return;
  if (openingEnd && player.currentTime >= openingEnd) {
    const limit = openingEnd;
    openingEnd = 0;
    player.pause();
    player.currentTime = limit;
  }
  const time = player.currentTime;
  $("playback-progress").value = time;
  const index = project.cues.findIndex(cue => time >= cue.start && time < cue.end);
  if (index === activeCue) return;
  if (activeCue >= 0) {
    cueButtons[activeCue]?.classList.remove("is-active");
    cueButtons[activeCue]?.removeAttribute("aria-current");
  }
  activeCue = index;
  if (index >= 0) {
    const item = cueButtons[index];
    item.classList.add("is-active");
    item.setAttribute("aria-current", "true");
    const frame = cueList.getBoundingClientRect();
    const row = item.getBoundingClientRect();
    if (row.bottom > frame.bottom) cueList.scrollTop += row.bottom - frame.bottom;
    else if (row.top < frame.top) cueList.scrollTop -= frame.top - row.top;
  }
}

function followPlayback() {
  synchronize();
  if (!player.paused && !player.ended) playbackFrame = requestAnimationFrame(followPlayback);
}

function canRender() {
  return !!draft && !project.sample && !audioDirty && audioStatus() === "audio_locked";
}

function showSkinPreview(id, name) {
  const box = $(id);
  const skin = skinCatalog.find(item => item.name === name);
  box.hidden = !skin;
  if (!skin) return;
  const image = box.querySelector("img");
  if (image.getAttribute("src") !== skin.preview_url) image.src = skin.preview_url;
  image.alt = `${name} 9:16 预览`;
  const copy = box.querySelector("p");
  const caption = `${skin.tagline}。适合${skin.best_for}。`;
  if (copy && copy.textContent !== caption) copy.textContent = caption;
}

function paintCreateStyle() {
  const aspect = $("create-aspect");
  const skin = skinCatalog.find(item => item.name === createStyle.value);
  const portraitOnly = !skin?.aspects.includes("16x9");
  if (portraitOnly && aspect.value !== "9x16") aspect.value = "9x16";
  for (const option of aspect.options) option.disabled = portraitOnly && option.value !== "9x16";
  showSkinPreview("create-skin-preview", createStyle.value);
}

async function loadSkinCatalog() {
  try {
    const { styles } = await request("/api/styles");
    if (!Array.isArray(styles) || !styles.length) return;
    skinCatalog = styles;
    for (const select of [createStyle, renderStyle]) {
      const selected = select.value;
      select.replaceChildren(...styles.map((skin, index) => new Option(skin.name, skin.name, index === 0)));
      select.value = selected;
    }
    paintCreateStyle();
    skinCards();
    if (project && !$("stage-two").hidden) paintRender();
  } catch {
    // Both selectors can still use the bundled list and local previews.
  }
}

function skinCards() {
  const cards = skinCatalog.map(style => {
    const card = button("", "skin-card", () => pickRenderSkin(style.name));
    card.dataset.style = style.name;
    const image = node("img");
    image.src = style.preview_url;
    image.alt = "";
    image.loading = "lazy";
    const caption = node("span", "skin-copy");
    caption.append(node("strong", "", style.name));
    card.append(image, caption);
    return card;
  });
  $("skin-grid").replaceChildren(...cards);
}

function showStills(frames) {
  const signature = frames.map(frame => frame.url).join("|");
  if (signature === stillSignature) return;
  stillSignature = signature;
  const grid = $("still-grid");
  grid.hidden = !frames.length;
  grid.replaceChildren(...frames.map((frame, index) => {
    const label = ["开头", "中段", "结尾"][index];
    const title = `${label} · ${stamp(frame.time, 2)}`;
    const expand = button("", "still-card", () => {
      $("still-title").textContent = title;
      $("still-expanded").src = frame.url;
      $("still-expanded").alt = `${label}关键静帧`;
      $("still-dialog").showModal();
    });
    const image = node("img");
    image.src = frame.url;
    image.alt = `${label}关键静帧`;
    expand.setAttribute("aria-label", `放大${title}静帧`);
    expand.append(image, node("span", "mono", title));
    return expand;
  }));
}

function setVideo(id, url) {
  const video = $(id);
  if (url && video.getAttribute("src") !== url) video.src = url;
  if (!url) clearMedia(video);
}

function versionPicker(prefix, versions, selected) {
  const list = $(`${prefix}-versions`);
  const latest = versions[versions.length - 1];
  if (list.dataset.latest !== (latest?.url || "")) {
    list.dataset.latest = latest?.url || "";
    list.replaceChildren(...versions.slice().reverse().map(entry =>
      new Option(`${entry.version} · ${entry.style} · ${entry.aspect.replace("x", ":")}`, entry.url)));
    selected ||= latest?.url;
  }
  if (selected) list.value = selected;
  setVideo(`${prefix}-video`, list.value || null);
}

function hasRenderSelection() {
  return skinCatalog.some(style => style.name === project.style && style.aspects.includes(project.aspect));
}

function paintMonitor() {
  const style = pendingRenderChoice?.style || project.style;
  const preview = !pendingRenderChoice && renderData?.preview15_url;
  const versions = renderData?.versions || [];
  const full = versions.length > 0;
  const selection = monitorChoice === "skin" ? "skin"
    : full && (monitorChoice !== "opening" || !preview) ? "full" : preview ? "opening" : "skin";
  const poster = selection === "skin" && skinCatalog.some(item => item.name === style);
  $("monitor-switch").hidden = !preview && !full;
  for (const control of monitorControls) {
    const active = selection === control.dataset.monitor;
    control.setAttribute("aria-pressed", String(active));
    control.hidden = (control.dataset.monitor === "opening" && !preview) || (control.dataset.monitor === "full" && !full);
    const result = $(control.getAttribute("aria-controls"));
    if (!active && !result.hidden) result.querySelector("video")?.pause();
    result.hidden = control.dataset.monitor === "skin" ? !poster : !active;
  }
  $("full-version-bar").hidden = selection !== "full";
  $("opening-meta").hidden = selection !== "opening";
  const activeVersion = versions.find(item => item.url === $("full-versions").value);
  $("monitor-empty").hidden = selection !== "skin" || poster;
  $("render-monitor").dataset.aspect = selection !== "skin"
    ? (selection === "full" ? activeVersion?.aspect || project.aspect : project.aspect)
    : "9x16";
}

function paintRender() {
  const running = renderData?.state === "running";
  const unavailable = busy || renderBusy || running;
  const valid = hasRenderSelection();
  const locked = canRender();
  const style = pendingRenderChoice?.style || project.style;
  const aspect = pendingRenderChoice?.aspect || project.aspect;
  const skin = skinCatalog.find(item => item.name === style);
  renderStyle.value = skin?.name || "";
  renderStyle.disabled = unavailable;
  showSkinPreview("render-skin-preview", renderStyle.value);
  for (const control of $("skin-grid").children) {
    control.setAttribute("aria-pressed", String(control.dataset.style === style));
    control.disabled = unavailable;
  }
  if ($("render-pace")) $("render-pace").value = project?.pace || "fast";
  for (const control of aspectControls) {
    const unsupported = skin && !skin.aspects.includes(control.dataset.aspect);
    control.setAttribute("aria-pressed", String(control.dataset.aspect === aspect));
    control.disabled = unavailable || project.sample || !!unsupported;
    control.title = unsupported ? `${skin.name}暂无这个比例的母版` : "";
  }
  const frames = renderData?.stills || [];
  const preview = renderData?.preview15_url;
  const versions = renderData?.versions || [];
  const canPublish = hasDelivery() || hasOpening();
  $("render-next").hidden = !canPublish;
  $("render-publish").disabled = busy || renderBusy;
  $("render-publish").classList.toggle("primary", canPublish && $("render-unlocked").hidden);
  $("open-review").disabled = busy || renderBusy || !hasDelivery();
  $("open-review").title = hasDelivery() ? "" : "完整成片生成后可以审片";
  $("render-controls").hidden = !!project.sample;
  $("render-copy-sample").hidden = !project.sample;
  $("render-stills").disabled = unavailable || (locked && (!valid || !renderData));
  $("render-preview15").disabled = unavailable || (locked && (!valid || !frames.length));
  $("render-full").disabled = unavailable || (locked && (!valid || !preview));
  $("quick-preview-render").disabled = !canQuickPreview();
  if (locked || project.sample) $("render-unlocked").hidden = true;
  const primary = preview ? "render-full" : frames.length ? "render-preview15" : "render-stills";
  for (const control of $("render-stills").parentElement.querySelectorAll("button")) {
    control.classList.toggle("primary", !canPublish && control.id === primary && $("render-unlocked").hidden);
  }
  updateStageNav();
  $("preview15-note").hidden = !locked || !!frames.length || !!preview;
  $("full-note").hidden = !locked || !frames.length || !!preview;
  const stillGrid = $("still-grid");
  stillGrid.dataset.aspect = aspect;
  showStills(frames);
  $("opening-meta").textContent = preview ? stamp(renderData.preview15_duration, 2) : "";
  setVideo("opening-video", preview);
  versionPicker("full", versions);
  paintMonitor();
  for (const scope of ["preview15", "full"]) {
    const isQuick = scope === "preview15" && quickProgress?.jobId && !quickProgress.error &&
      quickProgress.jobId === renderData?.job_id;
    const show = !isQuick && renderData?.scope === scope && (running ||
      (renderData.job_style === project.style && renderData.job_aspect === project.aspect));
    $(`${scope}-progress`).hidden = !show;
    if (show) {
      const meter = $(`${scope}-meter`);
      meter.value = renderData.progress_pct;
      const detail = renderData.error || renderData.message;
      message(`${scope}-message`, `${detail} · ${renderData.progress_pct}%`, !!renderData.error);
    }
  }
  if (draft) updateControls();
}

async function pollRender(epoch = renderEpoch) {
  const id = project.id;
  try {
    const result = await request(`/api/projects/${id}/render-status`);
    if (epoch !== renderEpoch) return;
    renderData = result;
    paintRender();
    message("render-settings-message", !canRender() || hasRenderSelection() ? "" : "请选择可渲染的画风和比例。");
    if (result.state === "running") renderTimer = setTimeout(() => pollRender(epoch), 700);
  } catch (error) {
    if (epoch !== renderEpoch) return;
    message("render-settings-message", error.message, true);
    renderTimer = setTimeout(() => pollRender(epoch), 2000);
  }
}

async function showRendering(quickResult = null) {
  if (busy || renderBusy || !project || (!quickResult && !$("stage-two").hidden)) return;
  if (dirty && !await runTask("正在保存项目", saveDraft)) return;
  const epoch = ++renderEpoch;
  clearTimeout(renderTimer);
  pendingRenderChoice = null;
  renderData = quickResult ? {
    preview15_url: quickResult.preview_url,
    preview15_duration: quickResult.project.preview15?.duration
  } : null;
  monitorChoice = quickResult ? "opening" : "";
  $("back-audio").hidden = !!project.sample;
  $("render-unlocked").hidden = true;
  message("stills-message");
  message("render-settings-message");
  setView("stage-two");
  paintRender();
  if (!project.sample) await pollRender(epoch);
}

async function renderAction(messageId, action) {
  if (busy || renderBusy || renderData?.state === "running") return;
  renderBusy = true;
  ++renderEpoch;
  clearTimeout(renderTimer);
  message(messageId);
  paintRender();
  try {
    await action(`/api/projects/${project.id}`);
  } catch (error) {
    message(messageId, error.message, true);
  } finally {
    renderBusy = false;
    paintRender();
  }
}

function saveRenderChoice(choice) {
  if (Object.entries(choice).every(([key, value]) => project[key] === value)) return;
  return renderAction("render-settings-message", async route => {
    // The lobby PATCH chooses a compatible aspect when changing the style.
    const changingStyle = "style" in choice;
    const item = await request(route, changingStyle ? "PATCH" : "PUT", changingStyle ? { style: choice.style } : choice);
    project = item;
    for (const key of ["style", "aspect"]) {
      draft[key] = item[key];
      $(`edit-${key}`).value = item[key];
    }
    renderData = null;
    pendingRenderChoice = null;
    message("stills-message");
    await pollRender();
  });
}

function pickRenderSkin(name) {
  const skin = skinCatalog.find(item => item.name === name);
  if (!skin || busy || renderBusy || renderData?.state === "running") return;
  const aspect = skin.aspects.includes(project.aspect) ? project.aspect : "9x16";
  monitorChoice = "skin";
  if (project.sample) {
    pendingRenderChoice = { style: name, aspect };
    paintRender();
    return;
  }
  if (project.style === name) {
    paintRender();
    return;
  }
  pendingRenderChoice = { style: name, aspect };
  return saveRenderChoice({ style: name }).finally(() => {
    pendingRenderChoice = null;
    paintRender();
  });
}

function requireLockedAudio() {
  if (canRender()) return true;
  $("render-unlocked").hidden = false;
  paintRender();
  return false;
}

function canQuickPreview() {
  return !!draft && !busy && !renderBusy && !project.sample &&
    ($("stage-two").hidden || renderData?.state !== "running") &&
    draft.lines.some(line => line.text.trim()) &&
    (draft.voice_source !== "uploaded" || !!project.uploaded_voice);
}

function paintQuickProgress() {
  const stage = quickProgress?.stage;
  const stages = ["audio", "lock", "render", "done"];
  for (const prefix of ["audio", "render"]) {
    $(`${prefix}-quick-progress`).hidden = !quickProgress;
    if (!quickProgress) continue;
    const current = stages.indexOf(stage);
    for (const [index, step] of [...$(`${prefix}-quick-stages`).children].entries()) {
      step.classList.toggle("is-complete", index < current);
      if (index === current) step.setAttribute("aria-current", "step");
      else step.removeAttribute("aria-current");
    }
    $(`${prefix}-quick-meter`).value = quickProgress.percent;
    const label = { audio: "正在生成声音小样", lock: "正在锁定声音时间轴", render: "正在渲染前 15 秒", done: "样片已生成" };
    message(`${prefix}-quick-message`, quickProgress.error || quickProgress.notice ||
      `${label[stage]} · ${quickProgress.percent}%`, !!quickProgress.error);
  }
}

async function startQuickPreview() {
  if (!canQuickPreview()) return;
  ++renderEpoch;
  clearTimeout(renderTimer);
  quickProgress = { stage: "audio", percent: 0, notice: "正在准备样片任务…" };
  paintQuickProgress();
  let result;
  const success = await runTask("正在生成 15 秒样片", async () => {
    try {
      await saveDraft();
      const route = `/api/projects/${project.id}`;
      const { job_id: jobId } = await request(`${route}/quick-preview`, "POST", {});
      quickProgress.jobId = jobId;
      let failures = 0;
      while (true) {
        let job;
        try {
          job = await request(`/api/jobs/${jobId}`);
          failures = 0;
        } catch (error) {
          if (++failures >= 4) throw error;
          quickProgress.notice = "正在重新连接样片任务…";
          paintQuickProgress();
          await new Promise(resolve => setTimeout(resolve, 1400));
          continue;
        }
        if (job.state === "error") throw new Error(job.error || job.message);
        const stage = job.state === "done" ? "done" : job.stage === "queued" ? "audio" : job.stage;
        Object.assign(quickProgress, { stage, percent: job.progress_pct, notice: "" });
        paintQuickProgress();
        if (job.state === "done") {
          result = job.result;
          renderData = null;
          adopt(result.project);
          break;
        }
        await new Promise(resolve => setTimeout(resolve, 650));
      }
    } catch (error) {
      quickProgress.error = error.message;
      if (quickProgress.jobId) {
        try {
          adopt(await request(`/api/projects/${project.id}`));
        } catch { /* A later visit can read the project again. */ }
      }
      paintQuickProgress();
      // The progress area is visible in both entry points.
      result = null;
    }
  });
  if (success && result) {
    showWorkspace(false);
    await showRendering(result);
  } else if (!$("stage-two").hidden) {
    statusBadge($("render-audio-status"), audioStatus());
    paintRender();
    await pollRender();
  }
}

function makeStills() {
  if (!requireLockedAudio()) return;
  return renderAction("stills-message", async route => {
    message("stills-message", "正在生成关键静帧…");
    const result = await request(`${route}/render-stills`, "POST", {});
    renderData = { ...renderData, stills: result.stills };
    message("stills-message");
  });
}

function makeVideo(scope) {
  if (!requireLockedAudio()) return;
  return renderAction("render-settings-message", async route => {
    const no_subtitle = !!$("render-nosub")?.checked;
    const pace = $("render-pace")?.value || "fast";
    const result = await request(`${route}/render-video`, "POST", { scope, no_subtitle, pace });
    monitorChoice = scope === "full" ? "full" : "opening";
    renderData = { ...renderData, ...result, progress_pct: 0, message: "已提交渲染任务", error: null };
    await pollRender();
  });
}

function uploadRecording(file) {
  if (!file || busy || !draft || audioStatus() === "audio_locked") return;
  runTask("正在上传口播", async () => {
    await saveDraft();
    const query = $("upload-auto-cut").checked ? "?auto_cut=1" : "";
    adopt(await request(`/api/projects/${project.id}/upload-voice${query}`, "POST", file));
    message("work-message", "口播已上传，可以生成声音小样。");
  });
}

$("voice-trim").addEventListener("click", () => runTask("正在精剪口播", async () => {
  await saveDraft();
  const result = await request(`/api/projects/${project.id}/auto-cut`, "POST", {});
  adopt(result.project);
}));

function openCreateDialog() {
  $("create-form").reset();
  if (preferences) createStyle.value = preferences.default_style;
  message("create-error");
  paintCreateStyle();
  $("create-dialog").showModal();
}
$("new-project").addEventListener("click", openCreateDialog);
$("lobby-create").addEventListener("click", openCreateDialog);
$("lobby-trends").addEventListener("click", () => {
  featuredTrends = true;
  trendKeyword = "";
  $("trend-source").value = $("trend-emotion").value = "";
  renderTrends();
  showWorkspace(true, "radar");
});
$("lobby-scripts").addEventListener("click", () => {
  showWorkspace(true, "studio");
  $("studio-vault-open").click();
});
$("create-form").addEventListener("submit", async event => {
  event.preventDefault();
  const form = new FormData(event.currentTarget);
  const fields = Object.fromEntries(form);
  fields.lines = splitLines(fields.lines);
  const submit = $("submit-create");
  if (submit.disabled) return;
  submit.disabled = true;
  message("create-error");
  try {
    if (busy || renderBusy) throw new Error("正在处理当前项目，请稍后再新建。");
    if (dirty) await saveDraft();
    const item = await request("/api/projects", "POST", fields);
    ++routeVersion;
    renderData = null;
    quickProgress = null;
    paintQuickProgress();
    $("create-dialog").close();
    adopt(item);
    message("work-message");
    setView("workbench");
    showWorkspace(false);
  } catch (error) {
    message("create-error", error.message, true);
  } finally {
    submit.disabled = false;
  }
});
for (const control of document.querySelectorAll("[data-close]")) {
  control.addEventListener("click", () => $(control.dataset.close).close());
}
$("video-dialog").addEventListener("close", () => clearMedia($("sample-video")));

for (const control of document.querySelectorAll(".back-lobby")) {
  control.addEventListener("click", goLobby);
}
$("back-audio").addEventListener("click", () => { if (!busy && !renderBusy && draft) setView("workbench"); });
$("render-go-audio").addEventListener("click", () => { if (!busy && draft) setView("workbench"); });
$("render-copy-sample").addEventListener("click", () => showProjectDialog(project, "duplicate"));
$("sample-kit-copy").addEventListener("click", () => showProjectDialog(project, "duplicate", true));
for (const id of ["quick-preview-audio", "quick-preview-render"]) $(id).addEventListener("click", startQuickPreview);
$("back-render").addEventListener("click", () => project?.sample ? setView("completed") : showRendering());
for (const id of ["open-review", "sample-review"]) {
  $(id).addEventListener("click", openReview);
}
for (const id of ["open-publish", "sample-publish", "render-publish"]) $(id).addEventListener("click", openPublish);
$("publish-back").addEventListener("click", () => {
  if ($("publish-back").dataset.source === "review" && hasDelivery()) openReview();
  else showRendering();
});
for (const control of aspectControls) {
  control.addEventListener("click", () => saveRenderChoice({ aspect: control.dataset.aspect }));
}
createStyle.addEventListener("change", paintCreateStyle);
renderStyle.addEventListener("change", () => pickRenderSkin(renderStyle.value));
$("render-stills").addEventListener("click", makeStills);
for (const scope of ["preview15", "full"]) {
  $(`render-${scope}`).addEventListener("click", () => makeVideo(scope));
}
function currentRenderTime() {
  const active = !$("full-result").hidden ? $("full-video") : (!$("opening-result").hidden ? $("opening-video") : null);
  const sec = active && Number.isFinite(active.currentTime) ? active.currentTime : 0;
  return { sec, frame: Math.max(0, Math.round(sec * REVIEW_FPS)) };
}
$("render-save-feedback")?.addEventListener("click", async () => {
  const input = $("render-quick-feedback");
  const text = input?.value.trim();
  if (!text || !project) {
    message("render-feedback-message", "请先写下想修改的地方。", true);
    return;
  }
  const { sec, frame } = currentRenderTime();
  const timecode = reviewTimecode(frame);
  const id = typeof crypto.randomUUID === "function" ? crypto.randomUUID() : String(Date.now());
  const next = [...reviewNotes, {
    id, frame, boxes: [], version_label: !$("full-result").hidden ? ($("full-versions").value || "成片") : "15秒样片",
    thumbnail: "", region_text: "画风与渲染监看器", time_sec: sec, timecode, text,
    tags: ["节奏/动效"], status: "待修改", is_global: true,
  }];
  await persistReviewNotes(next, () => {
    input.value = "";
    message("render-feedback-message", `已记入审片批注（${timecode}），可去「审片返修」查看或点「复制给 AI 改」。`);
  });
});
$("render-copy-feedback")?.addEventListener("click", async () => {
  const text = $("render-quick-feedback")?.value.trim();
  if (!text || !project) {
    message("render-feedback-message", "请先写下想修改的地方。", true);
    return;
  }
  const { frame } = currentRenderTime();
  const summary = `【画风返修意见】项目：${project.title}｜画风：${project.style}（${project.aspect}）｜时间点：${reviewTimecode(frame)}｜修改要求：${text}`;
  try {
    await navigator.clipboard.writeText(summary);
    message("render-feedback-message", "已复制带时间点的修改意见，直接粘贴发给我即可修改。");
  } catch {
    message("render-feedback-message", summary);
  }
});
$("full-versions").addEventListener("change", event => {
  setVideo("full-video", event.target.value);
  paintMonitor();
});
for (const control of monitorControls) {
  control.addEventListener("click", () => {
    monitorChoice = control.dataset.monitor;
    paintMonitor();
  });
}

for (const key of settingsFields) {
  $(`edit-${key}`).addEventListener("input", event => {
    draft[key] = event.target.value;
    changed(false);
  });
}
$("add-line").addEventListener("click", () => {
  if (draft.lines.length >= MAX_LINES) return;
  draft.lines.push(newLine(""));
  changed();
  renderLines();
  $("line-editor").lastElementChild.querySelector("textarea").focus();
});
$("paste-script").addEventListener("click", () => {
  $("paste-text").value = "";
  resetSplitPreview();
  $("paste-dialog").showModal();
});

function resetSplitPreview() {
  ++splitVersion;
  splitPreview = null;
  $("split-preview").hidden = false;
  $("split-preview").disabled = false;
  $("split-apply").hidden = true;
  $("split-result").hidden = true;
  $("split-lines").replaceChildren();
  message("split-message");
}

$("paste-text").addEventListener("input", resetSplitPreview);
$("paste-dialog").addEventListener("close", () => { ++splitVersion; });
$("paste-dialog").addEventListener("cancel", event => {
  if ($("split-apply").disabled) event.preventDefault();
});
$("paste-form").addEventListener("submit", async event => {
  event.preventDefault();
  if (busy || $("split-preview").disabled || splitPreview) return;
  const version = ++splitVersion;
  $("split-preview").disabled = true;
  message("split-message", "正在智能拆句…");
  try {
    const result = await request(`/api/projects/${project.id}/smart-split`, "POST", {
      text: $("paste-text").value, max_chars: 18
    });
    if (version !== splitVersion) return;
    const total = draft.lines.length + result.lines.length;
    $("split-summary").textContent = `${result.lines.length} 句 · 预计 ${result.est_duration_sec} 秒`;
    $("split-lines").replaceChildren(...result.lines.map(line => {
      const item = node("li", "", line.text);
      if (line.emphasis.length) item.append(node("small", "muted", `重点词 ${line.emphasis.join("、")}`));
      return item;
    }));
    $("split-result").hidden = false;
    if (total > MAX_LINES) {
      message("split-message", `共 ${total} 句，分镜最多 ${MAX_LINES} 句。请缩短稿件或先减少现有分镜。`, true);
      return;
    }
    splitPreview = result.lines;
    $("split-preview").hidden = true;
    $("split-apply").hidden = false;
    $("split-apply").focus();
    message("split-message");
  } catch (error) {
    if (version === splitVersion) message("split-message", error.message, true);
  } finally {
    if (version === splitVersion) $("split-preview").disabled = false;
  }
});

$("split-apply").addEventListener("click", async () => {
  if (!splitPreview || busy) return;
  const start = draft.lines.length;
  const imported = splitPreview.map(line => ({
    ...newLine(line.text), keywords: line.emphasis.join("、"), sfx_hint: line.sfx === "无" ? "" : line.sfx
  }));
  const lines = [...draft.lines, ...imported];
  const blank = lines.findIndex(line => !line.text.trim());
  if (blank !== -1) {
    message("split-message", `请先填写或移除现有第 ${blank + 1} 句空白台词。`, true);
    return;
  }
  busy = true;
  updateControls();
  $("split-apply").disabled = true;
  $("paste-text").disabled = true;
  $("paste-form").querySelector("[data-close]").disabled = true;
  message("split-message", "正在写入分镜…");
  try {
    const updated = await request(`/api/projects/${project.id}`, "PUT", { ...draft, lines });
    renderData = null;
    adopt(updated);
    $("paste-dialog").close();
    message("work-message", `已写入 ${imported.length} 句分镜。`);
    $("line-editor").children[start].querySelector("textarea").focus();
  } catch (error) {
    message("split-message", error.message, true);
  } finally {
    busy = false;
    $("paste-text").disabled = false;
    $("split-apply").disabled = false;
    $("paste-form").querySelector("[data-close]").disabled = false;
    updateControls();
  }
});
for (const source of sources) {
  source.addEventListener("change", () => {
    draft.voice_source = source.value;
    renderOptions();
    changed();
  });
}
$("bgm").addEventListener("change", event => { draft.bgm = event.target.value || null; changed(); });
$("voice-file").addEventListener("change", event => {
  uploadRecording(event.target.files[0]);
  event.target.value = "";
});
const uploadCard = sources.find(source => source.value === "uploaded").closest("label");
for (const drop of [$("drop-zone"), uploadCard]) {
  for (const type of ["dragenter", "dragover"]) {
    drop.addEventListener(type, event => {
      event.preventDefault();
      if (!busy && audioStatus() !== "audio_locked") drop.classList.add("is-over");
    });
  }
  drop.addEventListener("dragleave", () => drop.classList.remove("is-over"));
  drop.addEventListener("drop", event => {
    event.preventDefault();
    drop.classList.remove("is-over");
    uploadRecording(event.dataTransfer.files[0]);
  });
}
$("save-project").addEventListener("click", () => runTask("正在保存项目", saveDraft));
$("build-audio").addEventListener("click", () => runTask("正在生成声音小样", async () => {
  await saveDraft();
  adopt(await request(`/api/projects/${project.id}/build-audio`, "POST", {
    voice_source: project.voice_source, bgm: project.bgm
  }));
}));
$("lock-audio").addEventListener("click", async () => {
  await runTask("正在锁定声音时间轴", async () => {
    await saveDraft();
    adopt(await request(`/api/projects/${project.id}/lock-audio`, "POST", {}));
  });
  if (audioStatus() === "audio_locked") showRendering();
});
$("play-opening").addEventListener("click", () => {
  if (player.readyState === 0) return;
  openingEnd = Math.min(3, project.duration);
  player.currentTime = 0;
  player.play().catch(error => message("work-message", error.message, true));
});
player.addEventListener("play", () => linePlayer?.pause());
for (const name of ["timeupdate", "seeked", "loadedmetadata", "ended"]) player.addEventListener(name, synchronize);
player.addEventListener("play", () => {
  cancelAnimationFrame(playbackFrame);
  playbackFrame = requestAnimationFrame(followPlayback);
});
player.addEventListener("pause", () => cancelAnimationFrame(playbackFrame));
player.addEventListener("error", () => {
  if (player.hasAttribute("src") && !$("preview").hidden) message("work-message", "声音小样无法播放，请重新生成。", true);
});
window.addEventListener("beforeunload", event => {
  if (dirty || busy || renderBusy) { event.preventDefault(); event.returnValue = ""; }
});


const REVIEW_FPS = 30;
const REVIEW_TAGS = ["画面动效", "花字字幕", "节奏气口", "配乐音效", "调色/小窗", "全局问题"];
const REVIEW_RUNNING = new Set(["dispatching_codex", "rerendering"]);
const reviewSlots = [
  { video: $("review-video"), overlay: $("review-boxes"), select: $("review-versions") },
  { video: $("review-compare-video"), overlay: $("review-compare-boxes"), select: $("review-compare-versions") }
];
const reviewVideo = reviewSlots[0].video;
let reviewEpoch = 0;
let reviewTimer = 0;
let reviewNotes = [];
let reviewVersions = [];
let reviewDraft = null;
let reviewDrag = null;
let reviewLoaded = false;
let reviewSaving = false;
let revisionSending = false;
let revisionJob = null;
let publishBusy = false;
let publishProjectId = null;
let coverLayouts = null;
const renderingCovers = new Set();
const generatingKits = new Set();

function hasOpening() {
  if (renderData) return !!renderData.preview15_url;
  const opening = project?.preview15;
  return !!opening?.revision && ["build_id", "style", "aspect"].every(key => opening[key] === project[key]);
}

function hasDelivery() {
  return !!(project?.sample || project?.versions?.length || renderData?.versions?.length);
}

function stopReview() {
  ++reviewEpoch;
  clearTimeout(reviewTimer);
  for (const { video } of reviewSlots) video.pause();
  reviewDrag = null;
}

function reviewTimecode(frame) {
  return `${stamp(Math.floor(frame / REVIEW_FPS))}.${String(frame % REVIEW_FPS).padStart(2, "0")}`;
}

function reviewFrame(seconds) {
  return Math.max(0, Math.floor(seconds * REVIEW_FPS + 0.001));
}

function getReviewDuration() {
  return Number.isFinite(reviewVideo.duration) ? reviewVideo.duration : 0;
}

function compareEnabled() {
  return $("review-compare").checked && reviewVersions.length > 1;
}

function fillReviewVersions(versions, main = null, other = null) {
  reviewVersions = versions;
  const latest = versions[versions.length - 1];
  const previous = versions[versions.length - 2];
  for (const [index, slot] of reviewSlots.entries()) {
    const preferred = (index ? other : main) || slot.select.value || (index ? previous?.version : latest?.version);
    slot.select.replaceChildren(...versions.slice().reverse().map(entry =>
      new Option(`${entry.version} · ${entry.style} · ${entry.aspect.replace("x", ":")}`, entry.version)));
    if (versions.some(entry => entry.version === preferred)) slot.select.value = preferred;
  }
  $("review-compare").disabled = versions.length < 2;
  $("review-compare").checked = !!other || compareEnabled();
  paintReviewSources();
}

function paintReviewSources() {
  const compare = compareEnabled();
  $("review-secondary").hidden = !compare;
  $("review-compare-picker").hidden = !compare;
  for (const [index, slot] of reviewSlots.entries()) {
    const entry = reviewVersions.find(item => item.version === slot.select.value);
    const active = !index || compare;
    if (entry && active) {
      if (slot.video.getAttribute("src") !== entry.url) {
        slot.video.pause();
        slot.video.src = entry.url;
      }
      slot.video.playbackRate = Number($("review-speed").value);
    } else {
      clearMedia(slot.video);
    }
  }
  paintReviewMarks();
  paintReviewTime();
}

function setReviewPosition(seconds) {
  const duration = getReviewDuration();
  if (!duration) return;
  reviewVideo.currentTime = Math.max(0, Math.min(seconds, duration - 0.001));
  syncCompare(true);
  paintReviewTime();
}

function syncCompare(force = false) {
  const other = reviewSlots[1].video;
  if (!compareEnabled() || !Number.isFinite(other.duration)) return;
  const target = Math.max(0, Math.min(reviewVideo.currentTime, other.duration - 0.001));
  other.playbackRate = reviewVideo.playbackRate;
  if (force || (!other.seeking && Math.abs(other.currentTime - target) > 2 / REVIEW_FPS)) {
    other.currentTime = target;
  }
  if (reviewVideo.paused || reviewVideo.ended || reviewVideo.currentTime >= other.duration) other.pause();
  else if (other.paused) other.play().catch(() => {});
}

function playReview() {
  if (!getReviewDuration()) return;
  if (reviewVideo.paused) {
    if (reviewVideo.ended) setReviewPosition(0);
    reviewVideo.play().catch(error => message("review-message", error.message, true));
  } else reviewVideo.pause();
}

function drawReviewBox(overlay, box) {
  const rect = node("span", "review-box");
  Object.assign(rect.style, { left: `${box.x * 100}%`, top: `${box.y * 100}%`,
    width: `${box.w * 100}%`, height: `${box.h * 100}%` });
  overlay.append(rect);
}

function paintReviewBoxes(slot) {
  const frame = reviewFrame(slot.video.currentTime);
  slot.overlay.replaceChildren();
  const matching = reviewNotes.filter(note => note.version_label === slot.select.value && note.frame === frame);
  for (const note of matching) for (const box of note.boxes) drawReviewBox(slot.overlay, box);
  if (reviewDraft?.slot === slot && reviewDraft.frame === frame) {
    for (const box of reviewDraft.boxes) drawReviewBox(slot.overlay, box);
  }
  if (reviewDrag?.slot === slot && reviewDrag.box) drawReviewBox(slot.overlay, reviewDrag.box);
}

function paintReviewTime() {
  const duration = getReviewDuration();
  const position = reviewVideo.currentTime;
  $("review-seek").max = duration || 1;
  $("review-seek").value = position;
  $("review-timecode").textContent = `${reviewTimecode(reviewFrame(position))} / ${stamp(duration, 1)}`;
  const play = $("review-play");
  const iconHref = reviewVideo.paused ? "#icon-play" : "#icon-pause";
  if (play.querySelector("use").getAttribute("href") !== iconHref) {
    play.querySelector("use").setAttribute("href", iconHref);
    play.querySelector("span").textContent = reviewVideo.paused ? "播放" : "暂停";
  }
  $("review-global").disabled = !duration || !reviewLoaded || reviewSaving;
  for (const slot of reviewSlots) paintReviewBoxes(slot);
}

function jumpToReview(note) {
  reviewVideo.pause();
  const shown = reviewSlots.find((slot, index) => (!index || compareEnabled()) && slot.select.value === note.version_label);
  if (!shown) {
    if (!reviewVersions.some(entry => entry.version === note.version_label)) {
      message("review-message", "这条批注对应的成片版本已缺失。", true);
      return;
    }
    reviewSlots[0].select.value = note.version_label;
    paintReviewSources();
  }
  if (shown && getReviewDuration()) setReviewPosition(note.time_sec + 0.001);
  else {
    const epoch = reviewEpoch;
    reviewVideo.addEventListener("loadedmetadata", () => {
      if (epoch === reviewEpoch) setReviewPosition(note.time_sec + 0.001);
    }, { once: true });
  }
}

function paintReviewMarks() {
  const active = new Set(reviewSlots.slice(0, compareEnabled() ? 2 : 1).map(slot => slot.select.value));
  const duration = getReviewDuration();
  const marks = duration ? reviewNotes.filter(note => active.has(note.version_label) && !note.is_global) : [];
  $("review-marks").replaceChildren(...marks.map(note => {
    const marker = button("", "review-mark", () => jumpToReview(note));
    marker.style.left = `${Math.min(100, note.time_sec / duration * 100)}%`;
    marker.classList.toggle("is-confirmed", note.status === "已确认");
    marker.title = `${note.version_label} · ${note.timecode} · ${note.text}`;
    marker.setAttribute("aria-label", marker.title);
    return marker;
  }));
}

function paintReviewActions() {
  const running = REVIEW_RUNNING.has(revisionJob?.state);
  const pending = reviewNotes.some(note => note.status === "待修改");
  $("revision-copy").disabled = !reviewLoaded || revisionSending || reviewSaving || running;
  $("revision-auto").disabled = $("revision-copy").disabled || !pending || !reviewVersions.length;
  $("revision-auto").hidden = !!project?.sample;
  $("review-save").disabled = reviewSaving || running;
  const editing = !$("review-form").hidden;
  const offerAuto = !project?.sample && pending;
  $("revision-auto").classList.toggle("primary", !editing && offerAuto);
  $("revision-copy").classList.toggle("primary", !editing && !offerAuto);
}

function paintReviewNotes() {
  const pending = reviewNotes.filter(note => note.status === "待修改").length;
  $("review-count").textContent = reviewLoaded ? `${reviewNotes.length} 条 · ${pending} 待修改` : "";
  const cards = reviewNotes.slice().sort((a, b) => a.time_sec - b.time_sec).map(note => {
    const card = node("article", "review-note");
    const heading = button(`${note.version_label} · ${note.is_global ? "全局" : note.timecode}`, "link-button mono",
      () => jumpToReview(note));
    const state = button(note.status, "button secondary small", () => {
      if (!reviewSaving && !REVIEW_RUNNING.has(revisionJob?.state)) {
        persistReviewNotes(reviewNotes.map(item => item.id === note.id ?
          { ...item, status: item.status === "待修改" ? "已确认" : "待修改" } : item));
      }
    });
    state.title = "点击切换待修改和已确认";
    state.disabled = reviewSaving || REVIEW_RUNNING.has(revisionJob?.state);
    const top = node("div", "review-note-top");
    top.append(heading, state);
    card.append(top);
    if (note.thumbnail) {
      const image = node("img", "review-note-thumb");
      image.src = note.thumbnail;
      image.alt = "批注截图";
      image.loading = "lazy";
      card.append(image);
    }
    card.append(node("p", "", note.text));
    if (note.tags.length) card.append(node("small", "muted", note.tags.join(" · ")));
    return card;
  });
  if (!cards.length && reviewLoaded) cards.push(node("p", "muted", "暂无批注。在画面上拖出红框即可标记。"));
  $("review-notes").replaceChildren(...cards);
  paintReviewMarks();
  paintReviewTime();
  paintReviewActions();
}

async function persistReviewNotes(notes, afterSave) {
  if (reviewSaving || !reviewLoaded) return;
  const epoch = reviewEpoch;
  reviewSaving = true;
  paintReviewActions();
  try {
    const result = await request(`/api/projects/${project.id}/reviews`, "PUT", { notes });
    if (epoch !== reviewEpoch) return;
    reviewNotes = result.notes;
    recordReviewState(reviewNotes);
    if (afterSave) afterSave();
    message("review-message", "批注已保存。");
  } catch (error) {
    if (epoch === reviewEpoch) message("review-message", error.message, true);
  } finally {
    reviewSaving = false;
    if (epoch === reviewEpoch) {
      paintReviewNotes();
    }
  }
}

function captureReview(slot, boxes) {
  const video = slot.video;
  if (video.readyState < 2 || !video.videoWidth) return "";
  const scale = Math.min(1, 480 / Math.max(video.videoWidth, video.videoHeight));
  const canvas = node("canvas");
  canvas.width = Math.round(video.videoWidth * scale);
  canvas.height = Math.round(video.videoHeight * scale);
  const context = canvas.getContext("2d");
  if (!context) return "";
  context.drawImage(video, 0, 0, canvas.width, canvas.height);
  context.strokeStyle = "#ff3d39";
  context.lineWidth = 3;
  for (const { x, y, w, h } of boxes) context.strokeRect(x * canvas.width, y * canvas.height,
    w * canvas.width, h * canvas.height);
  return canvas.toDataURL("image/jpeg", 0.78);
}

function regionDescription(box) {
  const col = Math.min(2, Math.floor((box.x + box.w / 2) * 3));
  const row = Math.min(2, Math.floor((box.y + box.h / 2) * 3));
  const region = ["左上", "上中", "右上", "左中", "正中", "右中", "左下", "下中", "右下"][row * 3 + col];
  return `${region} · ${["x", "y", "w", "h"].map(key => `${key} ${(box[key] * 100).toFixed(1)}%`).join(" · ")}`;
}

function beginReviewDraft(slot, boxes, isGlobal = false) {
  reviewVideo.pause();
  const frame = reviewFrame(slot.video.currentTime);
  let thumbnail = "";
  try { thumbnail = captureReview(slot, boxes); } catch { /* The text and coordinates remain usable. */ }
  reviewDraft = { slot, boxes, frame, thumbnail, region_text: boxes.length ? regionDescription(boxes[0]) : "全局问题",
    tags: new Set(isGlobal ? ["全局问题"] : []), version_label: slot.select.value };
  $("review-form").hidden = false;
  $("review-region").textContent = `${reviewDraft.version_label} · ${reviewTimecode(frame)} · ${reviewDraft.region_text}`;
  $("review-thumbnail").hidden = !thumbnail;
  if (thumbnail) $("review-thumbnail").src = thumbnail;
  $("review-tags").replaceChildren(...REVIEW_TAGS.map(tag => {
    const capsule = button(tag, "review-tag", () => {
      if (reviewDraft.tags.has(tag)) reviewDraft.tags.delete(tag);
      else reviewDraft.tags.add(tag);
      capsule.setAttribute("aria-pressed", String(reviewDraft.tags.has(tag)));
    });
    capsule.setAttribute("aria-pressed", String(reviewDraft.tags.has(tag)));
    return capsule;
  }));
  $("review-feedback").value = "";
  paintReviewActions();
  $("review-feedback").focus({ preventScroll: true });
  paintReviewTime();
}

function closeReviewDraft() {
  reviewDraft = null;
  $("review-form").hidden = true;
  paintReviewActions();
  $("review-thumbnail").removeAttribute("src");
  paintReviewTime();
}

function reviewPoint(event, overlay) {
  const rect = overlay.getBoundingClientRect();
  const clamp = value => Math.min(1, Math.max(0, value));
  return { x: clamp((event.clientX - rect.left) / rect.width), y: clamp((event.clientY - rect.top) / rect.height) };
}

for (const slot of reviewSlots) {
  slot.select.addEventListener("change", () => {
    const other = reviewSlots.find(candidate => candidate !== slot);
    if (compareEnabled() && other.select.value === slot.select.value) {
      other.select.value = reviewVersions.slice().reverse().find(entry => entry.version !== slot.select.value).version;
    }
    paintReviewSources();
  });
  slot.video.addEventListener("loadedmetadata", () => {
    slot.video.parentElement.style.setProperty("--video-ratio", slot.video.videoWidth / slot.video.videoHeight);
    syncCompare(true);
    paintReviewMarks();
    paintReviewTime();
  });
  slot.video.addEventListener("error", () => {
    if (!$("stage-three").hidden && slot.video.hasAttribute("src")) {
      message("review-message", "该成片版本无法播放。", true);
    }
  });
  slot.overlay.addEventListener("pointerdown", event => {
    if (event.button !== 0 || reviewDrag || !reviewLoaded || reviewSaving || slot.video.readyState < 2 ||
        REVIEW_RUNNING.has(revisionJob?.state)) return;
    event.preventDefault();
    reviewVideo.pause();
    reviewDrag = { slot, pointerId: event.pointerId, origin: reviewPoint(event, slot.overlay), box: null };
    slot.overlay.setPointerCapture(event.pointerId);
  });
  slot.overlay.addEventListener("pointermove", event => {
    if (reviewDrag?.slot !== slot || reviewDrag.pointerId !== event.pointerId) return;
    const end = reviewPoint(event, slot.overlay);
    const { x, y } = reviewDrag.origin;
    reviewDrag.box = { x: Math.min(x, end.x), y: Math.min(y, end.y), w: Math.abs(x - end.x), h: Math.abs(y - end.y) };
    paintReviewBoxes(slot);
  });
  for (const type of ["pointerup", "pointercancel", "lostpointercapture"]) {
    slot.overlay.addEventListener(type, event => {
      if (reviewDrag?.slot !== slot || reviewDrag.pointerId !== event.pointerId) return;
      const { box } = reviewDrag;
      reviewDrag = null;
      if (type === "pointerup" && box && box.w > 0.01 && box.h > 0.01) beginReviewDraft(slot, [box]);
      else paintReviewBoxes(slot);
    });
  }
}

for (const event of ["timeupdate", "play", "pause", "seeked", "ended"]) {
  reviewVideo.addEventListener(event, () => { syncCompare(event === "seeked"); paintReviewTime(); });
}
$("review-compare").addEventListener("change", () => {
  if (compareEnabled() && reviewSlots[0].select.value === reviewSlots[1].select.value) {
    const alternative = reviewVersions.slice().reverse().find(entry => entry.version !== reviewSlots[0].select.value);
    reviewSlots[1].select.value = alternative.version;
  }
  paintReviewSources();
});
$("review-play").addEventListener("click", playReview);
$("review-seek").addEventListener("input", event => setReviewPosition(Number(event.target.value)));
$("review-speed").addEventListener("change", event => {
  for (const slot of reviewSlots) slot.video.playbackRate = Number(event.target.value);
});
$("review-global").addEventListener("click", () => {
  if (!REVIEW_RUNNING.has(revisionJob?.state)) beginReviewDraft(reviewSlots[0], [], true);
});
$("review-cancel").addEventListener("click", closeReviewDraft);
$("review-form").addEventListener("submit", event => {
  event.preventDefault();
  const feedback = $("review-feedback").value.trim();
  if (!feedback || !reviewDraft || REVIEW_RUNNING.has(revisionJob?.state)) return;
  const { frame, boxes, version_label, thumbnail, region_text, tags } = reviewDraft;
  const id = typeof crypto.randomUUID === "function" ? crypto.randomUUID() :
    Array.from(crypto.getRandomValues(new Uint8Array(16)), value => value.toString(16).padStart(2, "0")).join("");
  persistReviewNotes([...reviewNotes, { id, frame, boxes, version_label, thumbnail, region_text,
    time_sec: frame / REVIEW_FPS, timecode: reviewTimecode(frame), text: feedback, tags: [...tags],
    status: "待修改", is_global: !boxes.length || tags.has("全局问题") }], closeReviewDraft);
});
document.addEventListener("keydown", event => {
  if ($("production-workspace").hidden || $("stage-three").hidden || document.querySelector("dialog[open]") || event.metaKey ||
      event.ctrlKey || event.altKey || event.target.closest?.("input:not([type=range]), textarea, select, [contenteditable]") ||
      (event.key === " " && event.target.closest?.("button, a"))) return;
  if (![" ", "ArrowLeft", "ArrowRight", "[", "]"].includes(event.key)) return;
  event.preventDefault();
  if (event.key === " ") playReview();
  else if (event.key.startsWith("Arrow")) {
    reviewVideo.pause();
    const next = reviewFrame(reviewVideo.currentTime) + (event.key === "ArrowLeft" ? -1 : 1);
    setReviewPosition(next / REVIEW_FPS + 0.001);
  } else {
    const selector = $("review-speed");
    selector.selectedIndex = Math.max(0, Math.min(selector.options.length - 1,
      selector.selectedIndex + (event.key === "[" ? -1 : 1)));
    selector.dispatchEvent(new Event("change"));
  }
});

function paintRevisionJob(result) {
  const previousJob = revisionJob;
  revisionJob = result;
  const show = result.state !== "idle";
  $("revision-progress").hidden = !show;
  if (show) {
    $("revision-meter").value = result.progress_pct;
    const labels = { dispatching_codex: "Codex 修改中", rerendering: "新版渲染中", done: "返修已完成", error: "返修失败" };
    message("revision-message", `${labels[result.state]} · ${result.error || result.message}`, result.state === "error");
  }
  if (result.state === "done" && result.result_version === result.latest_version &&
      result.base_version && result.versions.length > 1) {
    if (previousJob?.state !== "done" || previousJob.job_id !== result.job_id) {
      fillReviewVersions(result.versions, result.base_version, result.result_version);
    }
  } else if (result.latest_version !== reviewVersions[reviewVersions.length - 1]?.version) {
    fillReviewVersions(result.versions, result.latest_version);
  }
  if (!project.sample) project = { ...project, versions: result.versions };
  updateStageNav();
  paintReviewNotes();
}

async function pollRevision(epoch = reviewEpoch) {
  try {
    const result = await request(`/api/projects/${project.id}/revision-status`);
    if (epoch !== reviewEpoch) return;
    paintRevisionJob(result);
    if (REVIEW_RUNNING.has(result.state)) reviewTimer = setTimeout(() => pollRevision(epoch), 800);
  } catch (error) {
    if (epoch !== reviewEpoch) return;
    message("review-message", error.message, true);
    if (REVIEW_RUNNING.has(revisionJob?.state)) reviewTimer = setTimeout(() => pollRevision(epoch), 2000);
  }
}

async function openReview() {
  if (busy || renderBusy || reviewSaving || revisionSending || !hasDelivery()) return;
  if (dirty) await runTask("正在保存项目", saveDraft);
  if (dirty || !hasDelivery()) return;
  stopReview();
  const epoch = reviewEpoch;
  const id = project.id;
  reviewLoaded = false;
  reviewNotes = [];
  revisionJob = null;
  $("review-compare").checked = false;
  $("revision-download").hidden = true;
  $("revision-text").hidden = true;
  $("revision-progress").hidden = true;
  $("back-render").querySelector("span").textContent = project.sample ? "样例成片" : "画风与渲染";
  closeReviewDraft();
  fillReviewVersions([]);
  message("review-message", "正在读取成片和批注…");
  setView("stage-three");
  paintReviewNotes();
  try {
    const [data, status] = await Promise.all([
      request(`/api/projects/${id}/reviews`),
      request(`/api/projects/${id}/revision-status`)
    ]);
    if (epoch !== reviewEpoch) return;
    reviewNotes = data.notes;
    recordReviewState(reviewNotes);
    reviewLoaded = true;
    paintRevisionJob(status);
    message("review-message", status.versions.length ? "" : "还没有可审的完整成片。");
    if (REVIEW_RUNNING.has(status.state)) reviewTimer = setTimeout(() => pollRevision(epoch), 800);
  } catch (error) {
    if (epoch === reviewEpoch) message("review-message", error.message, true);
  }
}

async function copyDelivery(textarea) {
  if (navigator.clipboard?.writeText) {
    try { await navigator.clipboard.writeText(textarea.value); return true; } catch { /* Select text as a fallback. */ }
  }
  textarea.hidden = false;
  textarea.focus();
  textarea.select();
  return document.execCommand("copy");
}

async function submitRevision(autoRun) {
  if ($("revision-copy").disabled) return;
  const epoch = reviewEpoch;
  revisionSending = true;
  paintReviewActions();
  message("review-message", "正在生成返修单…");
  try {
    const result = await request(`/api/projects/${project.id}/revision`, "POST", { auto_run: autoRun });
    if (epoch !== reviewEpoch) return;
    $("revision-download").href = result.url;
    $("revision-download").hidden = false;
    if (result.auto_run) {
      revisionJob = { state: result.state, job_id: result.job_id };
      $("revision-progress").hidden = false;
      $("revision-meter").value = 0;
      message("review-message", "返修单已保存，已提交自动返修。");
      await pollRevision(epoch);
    } else {
      const content = $("revision-text");
      content.value = result.markdown;
      const copied = await copyDelivery(content);
      if (epoch === reviewEpoch) message("review-message", copied ? "返修单已保存并复制。" : "返修单已保存，可选中文字复制。");
    }
  } catch (error) {
    if (epoch === reviewEpoch) message("review-message", error.message, true);
  } finally {
    revisionSending = false;
    if (epoch === reviewEpoch) paintReviewActions();
  }
}

$("revision-copy").addEventListener("click", () => submitRevision(false));
$("revision-auto").addEventListener("click", () => submitRevision(true));

async function openPublish() {
  if (busy || renderBusy || !project) return;
  if (dirty) await runTask("正在保存项目", saveDraft);
  if (dirty || !project) return;
  if (publishProjectId !== project.id) {
    publishProjectId = project.id;
    $("publish-form").reset();
    $("publish-receipt").hidden = true;
    clearMedia($("publish-video"));
    message("publish-message");
    delete $("publish-form").dataset.projectMode;
    selectPlatform("xiaohongshu");
    selectSubtitleStyle(project.subtitles?.style_preset || "viral_gold");
    message("repurpose-message");
    message("subtitle-message");
    $("repurpose-clipboard").hidden = true;
  }
  const mode = project.mode || "daily";
  if ($("publish-form").dataset.projectMode !== mode) {
    $("publish-form").dataset.projectMode = mode;
    $("publish-form").elements["publish-mode"].value = mode;
    $("publish-pad-row").hidden = mode !== "suibian";
  }
  const fromReview = !$("stage-three").hidden;
  $("publish-back").dataset.source = fromReview ? "review" : "render";
  $("publish-back").querySelector("span").textContent = fromReview ? "审片返修" : "画风与渲染";
  $("publish-build").disabled = publishBusy || !hasDelivery();
  if (!hasDelivery()) message("publish-message", "在「画风与渲染」生成完整成片后，即可打包。");
  else if (!publishBusy && $("publish-receipt").hidden) message("publish-message");
  $("cover-workshop").hidden = !!project.sample;
  $("publish-kit").hidden = !!project.sample;
  $("sample-kit-entry").hidden = !project.sample;
  $("kit-clipboard").hidden = true;
  message("kit-message", generatingKits.has(project.id) ? "正在生成发布运营包…" : "");
  setView("stage-four");
  paintPublishKit();
  paintWorkshops();
  prefillOpencliPublish();
  if (!project.sample) prepareCover(project);
}

const pendingWorkshops = new Set();

function selectPlatform(platform) {
  for (const tab of $("repurpose-tabs").querySelectorAll("button")) {
    const selected = tab.dataset.platform === platform;
    tab.setAttribute("aria-pressed", String(selected));
    $(tab.getAttribute("aria-controls")).hidden = !selected;
  }
}

function selectSubtitleStyle(preset) {
  for (const tab of $("subtitle-styles").querySelectorAll("button")) {
    tab.setAttribute("aria-pressed", String(tab.dataset.preset === preset));
  }
  $("subtitle-links").hidden = project?.subtitles?.style_preset !== preset;
}

async function copyPlatformText(text, rich = false) {
  const id = project.id;
  const buffer = $("repurpose-clipboard");
  let copied = false;
  if (rich && navigator.clipboard?.write && window.ClipboardItem) {
    try {
      await navigator.clipboard.write([new ClipboardItem({
        "text/html": new Blob([text], { type: "text/html" }),
        "text/plain": new Blob([text], { type: "text/plain" })
      })]);
      copied = true;
    } catch { /* Fall back to copying the inline HTML source. */ }
  }
  if (project?.id !== id) return;
  if (!copied) {
    buffer.value = text;
    copied = await copyDelivery(buffer);
  }
  if (project?.id === id) {
    buffer.hidden = copied;
    message("repurpose-message", copied ? "已复制。" : "已选中内容，可手动复制。");
  }
}

function copyField(label, text) {
  const row = node("div", "kit-row");
  const content = node("div", "kit-line");
  content.append(node("span", "", text),
    iconButton("复制" + label, "button icon", "copy", () => copyPlatformText(text), false));
  row.append(node("h3", "", label), content);
  return row;
}

function downloadLink(label, url, file) {
  const link = node("a", "link-button", label);
  link.href = url;
  link.setAttribute("download", file);
  return link;
}

function paintWorkshops() {
  $("repurpose-workshop").hidden = $("subtitle-workshop").hidden = !!project.sample;
  if (project.sample) return;
  const pack = project.repurpose_pack;
  const pending = pendingWorkshops.has(project.id);
  $("repurpose-generate").disabled = $("slides-generate").disabled = $("subtitle-export").disabled = pending;
  $("repurpose-result").hidden = !pack;
  if (pack) {
    const xhs = pack.xiaohongshu;
    $("xhs-copy").replaceChildren(copyField("标题", xhs.title), copyField("正文", xhs.body),
      copyField("话题", xhs.hashtags.join(" ")));
    const html = pack.wechat_article.inline_html;
    if ($("article-preview").srcdoc !== html) $("article-preview").srcdoc = html;
    const social = pack.social_thread;
    $("social-copy").replaceChildren(copyField("精华单帖", social.single_post),
      copyField("连发线程", social.thread_posts.join("\n\n")));
    $("slide-gallery").replaceChildren(...(project.repurpose_slides || []).map(card => {
      const caption = "第 " + card.index + " 张";
      const image = node("img");
      image.alt = caption + " · " + (xhs.slides[card.index - 1]?.heading || "轮播卡片");
      image.width = 1080;
      image.height = 1440;
      image.src = card.url;
      const item = node("figure");
      const foot = node("figcaption");
      foot.append(downloadLink("下载" + caption, card.url, card.filename));
      item.append(image, foot);
      return item;
    }));
  }
  const subtitles = project.subtitles;
  $("subtitle-links").replaceChildren(...(subtitles ? [
    downloadLink("下载 SRT", subtitles.srt_url, "subtitles.srt"),
    downloadLink("下载 ASS", subtitles.ass_url, "subtitles_styled.ass")
  ] : []));
  selectSubtitleStyle($("subtitle-styles").querySelector('[aria-pressed="true"]').dataset.preset);
}

async function generateWorkshop(action, payload, statusId, progress, done) {
  const id = project?.id;
  if (!id || pendingWorkshops.has(id)) return;
  pendingWorkshops.add(id);
  paintWorkshops();
  message(statusId, progress);
  try {
    const { project: updated } = await request(`/api/projects/${id}/${action}`, "POST", payload);
    if (project?.id !== id) return;
    for (const key of ["repurpose_pack", "repurpose_slides", "subtitles"]) project[key] = updated[key];
    message(statusId, done);
  } catch (error) {
    if (project?.id === id) message(statusId, error.message, true);
  } finally {
    pendingWorkshops.delete(id);
    if (project?.id === id) paintWorkshops();
  }
}

for (const tab of $("repurpose-tabs").querySelectorAll("button")) {
  tab.addEventListener("click", () => selectPlatform(tab.dataset.platform));
}
for (const tab of $("subtitle-styles").querySelectorAll("button")) {
  tab.addEventListener("click", () => selectSubtitleStyle(tab.dataset.preset));
}
$("article-copy").addEventListener("click", () => copyPlatformText(project.repurpose_pack.wechat_article.inline_html, true));
$("xhs-copy-all").addEventListener("click", () => {
  const { title, body, hashtags } = project.repurpose_pack.xiaohongshu;
  copyPlatformText([title, body, hashtags.join(" ")].join("\n\n"));
});
$("repurpose-generate").addEventListener("click", () => generateWorkshop("repurpose", {},
  "repurpose-message", "正在生成多平台成品…", "多平台成品已保存。"));
$("slides-generate").addEventListener("click", () => generateWorkshop("repurpose/slides", {},
  "repurpose-message", "正在渲染轮播卡片…", "轮播卡片已生成。"));
$("subtitle-export").addEventListener("click", () => generateWorkshop("subtitles",
  { style_preset: $("subtitle-styles").querySelector('[aria-pressed="true"]').dataset.preset },
  "subtitle-message", "正在导出字幕…", "字幕文件已生成。"));

let clipVersion = 0;
$("clip-source").addEventListener("input", () => {
  clipVersion++;
  $("clip-suggest").disabled = false;
  $("clip-results").replaceChildren();
  message("clip-message");
});

$("clip-form").addEventListener("submit", async event => {
  event.preventDefault();
  if ($("clip-suggest").disabled) return;
  const version = ++clipVersion;
  const media_path = $("clip-source").value.trim();
  $("clip-suggest").disabled = true;
  $("clip-results").replaceChildren();
  message("clip-message", "正在识别切片…");
  try {
    const { clips } = await request("/api/director/clips/suggest", "POST",
      { media_path, target_min_sec: 30, target_max_sec: 50 });
    if (version !== clipVersion) return;
    message("clip-message", clips.length ? "" : "这段素材没有符合时长的口播片段。");
    for (const clip of clips) {
      const row = node("li", "clip-result");
      const meta = node("span", "", `${stamp(clip.start_sec, 1)} – ${stamp(clip.end_sec, 1)} · ${clip.duration_sec.toFixed(1)}s · 语音密度 ${Math.round(clip.speech_density * 100)}%`);
      const path = node("p", "notice");
      path.setAttribute("role", "status");
      const save = button("导出该片段", "button secondary small", async () => {
        save.disabled = true;
        path.textContent = "正在导出…";
        try {
          const result = await request("/api/director/clips/extract", "POST", {
            media_path, start_sec: clip.start_sec, end_sec: clip.end_sec, label: clip.label
          });
          path.textContent = result.output_path;
        } catch (error) {
          path.textContent = error.message;
        } finally { save.disabled = false; }
      });
      row.append(meta, save, path);
      $("clip-results").append(row);
    }
  } catch (error) {
    if (version === clipVersion) message("clip-message", error.message, true);
  } finally {
    if (version === clipVersion) $("clip-suggest").disabled = false;
  }
});

function updateKitControls() {
  const kit = project?.publish_kit;
  const cover = project?.cover;
  const pending = generatingKits.has(project?.id);
  $("kit-generate").disabled = pending;
  $("kit-generate").classList.toggle("primary", !kit);
  $("kit-cover").disabled = !kit || pending || $("cover-generate").disabled || renderingCovers.has(project?.id);
  $("kit-cover").classList.toggle("primary", !!kit && !cover);
  $("kit-copy-all").classList.toggle("primary", !!kit && !!cover && !hasDelivery());
  $("publish-build").classList.toggle("primary", !!project?.sample || (!!kit && !!cover && hasDelivery()));
}

async function copyKitText(text) {
  const id = project.id;
  const buffer = $("kit-clipboard");
  buffer.value = text;
  const copied = await copyDelivery(buffer);
  if (project?.id !== id) return;
  buffer.hidden = copied;
  message("kit-message", copied ? "文案已复制。" : "已选中文案，可手动复制。");
}

function kitCopyLine(text, label) {
  return [node("span", "", text), iconButton(label, "button icon", "copy", () => copyKitText(text), false)];
}

function paintPublishKit() {
  const kit = project?.publish_kit;
  $("kit-result").hidden = !kit;
  updateKitControls();
  if (!kit) return;
  $("kit-headline").textContent = kit.cover_headline;
  $("kit-subtitle").textContent = kit.cover_subtitle;
  $("kit-badge").textContent = kit.cover_badge;
  for (const [id, entries, label] of [
    ["kit-titles", kit.publish_titles, "发布标题"], ["kit-comments", kit.pinned_comments, "置顶评论"]
  ]) {
    $(id).replaceChildren(...entries.map((text, index) => {
      const row = node("li", "kit-line");
      row.append(...kitCopyLine(text, `复制第 ${index + 1} 条${label}`));
      return row;
    }));
  }
  $("kit-tags").replaceChildren(...kitCopyLine(kit.hashtags.join(" "), "复制全部话题"));
  $("kit-copy").replaceChildren(...kitCopyLine(kit.copy_ready_text, "复制成品发布文案"));
}

$("kit-generate").addEventListener("click", async () => {
  const id = project?.id;
  if (!id || project.sample || generatingKits.has(id)) return;
  generatingKits.add(id);
  updateKitControls();
  $("kit-clipboard").hidden = true;
  message("kit-message", "正在生成发布运营包…");
  try {
    const result = await request(`/api/projects/${id}/publish-kit`, "POST", {});
    if (project?.id !== id) return;
    project.publish_kit = result.publish_kit;
    paintPublishKit();
    prefillOpencliPublish(true);
    updateStageNav();
    message("kit-message", `已保存 · ${studioEngineLabels[result.publish_kit.engine_used]}`);
  } catch (error) {
    if (project?.id === id) message("kit-message", error.message, true);
  } finally {
    generatingKits.delete(id);
    if (project?.id === id) updateKitControls();
  }
});

$("kit-copy-all").addEventListener("click", () => {
  const kit = project?.publish_kit;
  if (!kit) return;
  const groups = [kit.copy_ready_text, ["封面", kit.cover_badge, kit.cover_headline, kit.cover_subtitle].join("\n"),
    ["备选发布标题", ...kit.publish_titles.slice(1)].join("\n"), ["置顶评论", ...kit.pinned_comments].join("\n")];
  copyKitText(groups.join("\n\n"));
});

$("kit-cover").addEventListener("click", () => {
  const kit = project?.publish_kit;
  if (!kit || $("kit-cover").disabled) return;
  $("cover-title").value = kit.cover_headline;
  $("cover-subtitle").value = kit.cover_subtitle;
  $("cover-badge").value = kit.cover_badge;
  $("cover-workshop").scrollIntoView({ block: "start" });
  $("cover-form").requestSubmit($("cover-generate"));
});

function showCoverPreview(url) {
  const preview = $("cover-preview");
  const download = $("cover-download");
  preview.hidden = download.hidden = !url;
  $("cover-empty").hidden = !!url;
  if (url) {
    preview.src = download.href = url;
  } else {
    preview.removeAttribute("src");
    download.removeAttribute("href");
  }
}

async function prepareCover(item) {
  const cover = item.cover || {};
  $("cover-title").value = cover.title ?? item.title;
  $("cover-subtitle").value = cover.subtitle || "";
  $("cover-badge").value = cover.badge || "";
  $("cover-style").replaceChildren(...skinCatalog.map(skin => new Option(skin.name, skin.name)));
  $("cover-style").value = cover.style || item.style;
  showCoverPreview(cover.preview_url);
  const pending = renderingCovers.has(item.id);
  $("cover-fields").disabled = pending;
  $("cover-generate").disabled = true;
  updateKitControls();
  message("cover-message", pending ? "正在生成封面…" : "");
  if (!coverLayouts) {
    try {
      const result = await request("/api/cover/layouts");
      coverLayouts = result.layouts;
    } catch (error) {
      if (project?.id === item.id) {
        message("cover-message", error.message, true);
        const retry = button("重新读取版式", "link-button", () => prepareCover(project));
        $("cover-message").append(" ", retry);
      }
      return;
    }
  }
  if (project?.id !== item.id) return;
  $("cover-layouts").replaceChildren(...coverLayouts.map((layout, index) => {
    const label = node("label");
    const choice = node("input");
    choice.type = "radio";
    choice.name = "layout";
    choice.value = layout.id;
    choice.checked = cover.layout ? layout.id === cover.layout : index === 0;
    label.title = layout.description;
    label.append(choice, node("span", "", layout.name));
    return label;
  }));
  $("cover-generate").disabled = !coverLayouts.length;
  updateKitControls();
}

$("cover-form").addEventListener("submit", async event => {
  event.preventDefault();
  const id = project?.id;
  if (!id || project.sample || renderingCovers.has(id)) return;
  const payload = Object.fromEntries(new FormData(event.currentTarget));
  renderingCovers.add(id);
  $("cover-fields").disabled = true;
  updateKitControls();
  message("cover-message", "正在生成封面…");
  try {
    const { cover, preview_url } = await request(`/api/projects/${id}/cover`, "POST", payload);
    if (project?.id !== id) return;
    project.cover = { ...cover, preview_url };
    showCoverPreview(preview_url);
    updateStageNav();
    message("cover-message", "封面已生成。");
  } catch (error) {
    if (project?.id === id) message("cover-message", error.message, true);
  } finally {
    renderingCovers.delete(id);
    if (project?.id === id) {
      $("cover-fields").disabled = false;
      updateKitControls();
    }
  }
});

function paintPublishReceipt(result) {
  $("publish-version").textContent = `${result.version} · ${result.duration.toFixed(2)} 秒${result.padded ? " · 已定格补足" : ""}`;
  $("publish-checks").replaceChildren(...Object.values(result.checks).map(check => {
    const item = node("li", check.passed ? "passed" : "failed");
    item.append(node("strong", "", `${check.label} · ${check.passed ? "通过" : "待处理"}`),
      node("span", "muted", check.detail));
    return item;
  }));
  $("publish-checks").hidden = !Object.keys(result.checks).length;
  $("publish-copy-text").value = result.copy_text;
  $("publish-jianying").textContent = result.jianying.message;
  $("publish-draft-path").textContent = result.jianying.path || result.files.draft;
  $("publish-commands-row").hidden = !result.jianying.commands;
  $("publish-commands").value = (result.jianying.commands || []).join("\n");
  $("publish-links").replaceChildren(...[
    ["video", "下载成片"], ["checklist", "下载发布清单"], ["fcpxml", "下载 FCPXML"],
    ["manual_guide", "下载分轨摆放说明"]
  ].map(([key, label]) => {
    const link = node("a", "button secondary small", label);
    link.href = result.urls[key];
    link.download = "";
    return link;
  }));
  setVideo("publish-video", result.urls.video + "?v=" + encodeURIComponent(result.files.draft));
  $("publish-receipt").hidden = false;
}

$("publish-form").addEventListener("change", () => {
  $("publish-pad-row").hidden = $("publish-form").elements["publish-mode"].value !== "suibian";
});
$("publish-form").addEventListener("submit", async event => {
  event.preventDefault();
  if (publishBusy || !hasDelivery()) return;
  const id = project.id;
  const version = routeVersion;
  publishBusy = true;
  $("publish-build").disabled = true;
  $("publish-receipt").hidden = true;
  $("publish-video").pause();
  message("publish-message", "正在生成成片和剪映工程…");
  try {
    const result = await request(`/api/projects/${id}/publish`, "POST", {
      mode: $("publish-form").elements["publish-mode"].value,
      install_to_jianying: $("publish-install").checked, pad_short: $("publish-pad").checked
    });
    packagedVersions.set(id, result.version);
    try { localStorage.setItem(`packaged-version-${id}`, result.version); } catch { /* Session state still works. */ }
    if (version !== routeVersion || project?.id !== id) return;
    updateStageNav();
    paintPublishReceipt(result);
    message("publish-message", result.passed === false ? "发布包已生成，合规清单有待处理项。" : "发布包已生成。");
  } catch (error) {
    if (version === routeVersion && project?.id === id) message("publish-message", error.message, true);
  } finally {
    publishBusy = false;
    $("publish-build").disabled = !hasDelivery();
  }
});
$("publish-copy").addEventListener("click", async () => {
  const copied = await copyDelivery($("publish-copy-text"));
  message("publish-message", copied ? "发布文案已复制。" : "已选中文案，可手动复制。");
});

const directorPath = "/api/director";
const studioPath = `${directorPath}/studio`;
const directorTabs = document.querySelectorAll("[data-director-panel]");
const productionRoutes = [
  [$("nav-lobby"), goLobby],
  [$("nav-audio"), () => setView("workbench")],
  [$("nav-render"), showRendering],
  [$("nav-review"), openReview],
  [$("nav-publish"), openPublish]
];
const packagedVersions = new Map();
let reviewedProject = null;
let reviewStateVersion = 0;

function recordReviewState(notes) {
  ++reviewStateVersion;
  reviewedProject = notes.length && notes.every(note => note.status === "已确认") ? project.id : null;
  updateStageNav();
}

function hasPublishReceipt() {
  const versions = renderData?.versions ?? project.versions;
  const latest = project.sample ? "v1" : versions?.at(-1)?.version;
  return !!latest && latest === packagedVersions.get(project.id);
}
let directorPanel = "radar";
let trendsLoaded = false;
let trendItems = [];
let trendUpdated = "";
let featuredTrends = true;
let trendKeyword = "";
let selectedTrend = null;
const trendCards = new WeakMap();
const trendSources = { ithome: "IT之家", v2ex: "V2EX", zhihu: "知乎", weibo: "微博",
  bilibili: "B站", "36kr": "36Kr", sspai: "少数派" };
let inspirationListVersion = 0;
let inspirationTimer = 0;
let inspirationDraft = { id: null, saved: "", pending: Promise.resolve(true) };
let breakdownListVersion = 0;
let breakdownRunVersion = 0;
let shownBreakdown = null;
let healthTimer = 0;
let healthVersion = 0;
let cleanedScript = "";

function stageGuide(control) {
  if (["nav-lobby", "nav-settings"].includes(control.id)) return "";
  if (!project) return "请先在项目大厅打开或新建一个视频项目。";
  if (control.id === "nav-audio" && project.sample) return "当前为已完成的样例，可直接审片或打包发布。";
  if (control.id === "nav-review" && !hasDelivery()) return "请先在「画风与渲染」生成完整成片。";
  return "";
}

function updateStageNav() {
  $("project-steps").hidden = !project;
  $("recent-projects").hidden = !!project || !lobbyItems.length;
  const heading = $("sidebar-project-title");
  heading.textContent = heading.title = project?.title || "";
  if (project) {
    const work = [
      project.lines?.length ? `${project.lines.length} 句` : "",
      hasDelivery() ? "已有成片" : hasOpening() ? "已有样片" : "",
      project.cover && "已有封面", project.publish_kit && "运营包已就绪"
    ].filter(Boolean);
    const meta = [projectMeta(project), ...work].join(" · ");
    $("workbench-title").textContent = project.title;
    $("project-meta").textContent = $("completed-meta").textContent = meta;
    for (const id of ["render-project", "review-project", "publish-project"]) {
      $(id).textContent = [project.title, meta].join(" · ");
    }
    statusBadge($("workbench-status"), project.status);
    statusBadge($("render-audio-status"), audioStatus());
  }
  const complete = {
    "nav-audio": project?.sample || ["audio_ready", "audio_locked"].includes(audioStatus()),
    "nav-render": hasDelivery() || hasOpening(),
    "nav-review": !!project && hasDelivery() && reviewedProject === project.id,
    "nav-publish": project && (project.status === "published" || hasPublishReceipt() || (project.cover && project.publish_kit))
  };
  for (const [control] of productionRoutes) {
    const guide = stageGuide(control);
    control.toggleAttribute("data-unavailable", !!guide);
    control.toggleAttribute("data-complete", !!complete[control.id]);
    control.title = [guide, complete[control.id] && "已完成"].filter(Boolean).join(" ");
    if (complete[control.id]) control.setAttribute("aria-description", "已完成");
    else control.removeAttribute("aria-description");
  }
}

function highlightNavigation() {
  const director = $("nav-director").getAttribute("aria-pressed") === "true";
  $("director-nav").hidden = !director;
  $("production-steps").hidden = director;
  const current = !$("preferences").hidden ? $("nav-settings") : director
    ? [...directorTabs].find(tab => tab.dataset.directorPanel === directorPanel)
    : productionRoutes.find(([control]) => !$(control.getAttribute("aria-controls")).hidden)?.[0]
      || $("nav-render");
  document.querySelector('.sidebar [aria-current="page"]')?.removeAttribute("aria-current");
  current.setAttribute("aria-current", "page");
}

function showWorkspace(director, panel = directorPanel) {
  if ($("preferences").hidden && $("production-workspace").hidden === director) {
    if (director && panel !== directorPanel) showDirectorPanel(panel);
    return;
  }
  $("preferences").hidden = true;
  message("navigation-message");
  $("production-workspace").hidden = director;
  $("director-workspace").hidden = !director;
  $("nav-director").setAttribute("aria-pressed", String(director));
  $("nav-production").setAttribute("aria-pressed", String(!director));
  if (director) {
    linePlayer?.pause();
    for (const media of $("production-workspace").querySelectorAll("audio, video")) media.pause();
    showDirectorPanel(panel);
  } else highlightNavigation();
  window.scrollTo(0, 0);
}

const preferencePath = "/api/settings";
const preferenceText = ["minimax_voice_id", "writing_engine", "llm_base_url", "llm_model",
  "default_style", "jianying_drafts_dir", "tikhub_base_url", "douyin_cli_path"];
const preferenceTests = {
  minimax: ["minimax_api_key", "clear_minimax_key", "minimax_voice_id"],
  codex: [],
  llm: ["llm_api_key", "llm_base_url", "llm_model"],
  jianying: ["jianying_drafts_dir"],
  douyin_cli: ["douyin_cli_path"],
  tikhub: ["tikhub_api_key", "clear_tikhub_key", "tikhub_base_url"]
};
let preferences = null;
let preferencesPending = null;
let preferencesBusy = false;
let clearMiniMax = false;
let clearTikHub = false;
let bgmPaths = [];
let studioEngineOverride = false;

function wordList(value) {
  return value.split(/[\s,，、]+/).filter(Boolean);
}

function readPreferences() {
  if (!preferencesPending) {
    preferencesPending = request(preferencePath).finally(() => { preferencesPending = null; });
  }
  return preferencesPending;
}

function applyDefaults(config) {
  if (!studioEngineOverride) $("studio-engine").value = config.writing_engine;
}

function paintKeyState() {
  $("pref-minimax-state").textContent = clearMiniMax ? "保存后清空" : preferences.has_minimax_key
    ? `已配置 ${preferences.minimax_key_masked}` : "未配置";
  $("pref-minimax-clear").disabled = clearMiniMax || (!preferences.has_minimax_key && !$("pref-minimax-key").value);
  $("pref-llm-state").textContent = preferences.has_llm_key ? `已配置 ${preferences.llm_key_masked}` : "未配置";
  if ($("pref-tikhub-state")) {
    $("pref-tikhub-state").textContent = clearTikHub ? "保存后清空" : preferences.has_tikhub_key
      ? `已配置 ${preferences.tikhub_key_masked}` : "未配置";
    $("pref-tikhub-clear").disabled = clearTikHub || (!preferences.has_tikhub_key && !$("pref-tikhub-key").value);
  }
}

function paintDirectoryState(exists, detail = null) {
  const state = $("pref-jianying-state");
  state.toggleAttribute("data-available", exists);
  state.textContent = detail ?? (exists ? "已找到目录" : "未找到目录");
}

function paintBgmPaths() {
  const list = $("pref-bgm-list");
  list.hidden = !bgmPaths.length;
  list.replaceChildren(...bgmPaths.map((path, index) => {
    const row = node("li");
    const remove = iconButton("移除", "button secondary small", "close", () => {
      bgmPaths.splice(index, 1);
      paintBgmPaths();
      ($("pref-bgm-list").children[index]?.querySelector("button") || $("pref-bgm-path")).focus();
      message("settings-message");
    });
    remove.setAttribute("aria-label", `移除 ${path}`);
    row.append(node("span", "muted", path), remove);
    return row;
  }));
}

function paintPreferences(config) {
  preferences = config;
  const fields = $("settings-form").elements;
  $("pref-style").replaceChildren(...skinCatalog.map(skin => new Option(skin.name, skin.name)));
  for (const key of preferenceText) fields.namedItem(key).value = config[key];
  fields.namedItem("trend_keywords").value = config.trend_keywords.join("、");
  $("pref-minimax-key").value = "";
  $("pref-llm-key").value = "";
  if ($("pref-tikhub-key")) $("pref-tikhub-key").value = "";
  clearMiniMax = false;
  clearTikHub = false;
  bgmPaths = [...config.custom_bgm_list];
  paintKeyState();
  paintDirectoryState(config.jianying_dir_exists);
  paintBgmPaths();
  applyDefaults(config);
  $("settings-form").hidden = false;
  $("settings-retry").hidden = true;
  refreshDouyinCliStatus();
}

function preferencePatch() {
  const fields = $("settings-form").elements;
  const updates = {};
  for (const key of preferenceText) {
    const field = fields.namedItem(key);
    if (!field) continue;
    const value = field.value.trim();
    if (value !== (preferences[key] ?? "")) updates[key] = value;
  }
  for (const key of ["minimax_api_key", "llm_api_key", "tikhub_api_key"]) {
    const field = fields.namedItem(key);
    if (!field) continue;
    const value = field.value.trim();
    if (value) updates[key] = value;
  }
  if (clearMiniMax) updates.clear_minimax_key = true;
  if (clearTikHub) updates.clear_tikhub_key = true;
  const keywords = $("pref-keywords").value === preferences.trend_keywords.join("、")
    ? preferences.trend_keywords : wordList($("pref-keywords").value);
  if (JSON.stringify(keywords) !== JSON.stringify(preferences.trend_keywords)) updates.trend_keywords = keywords;
  if (JSON.stringify(bgmPaths) !== JSON.stringify(preferences.custom_bgm_list)) updates.custom_bgm_list = bgmPaths;
  return updates;
}

async function openPreferences() {
  $("director-workspace").hidden = $("production-workspace").hidden = true;
  $("preferences").hidden = false;
  linePlayer?.pause();
  for (const media of $("production-workspace").querySelectorAll("audio, video")) media.pause();
  message("navigation-message");
  highlightNavigation();
  window.scrollTo(0, 0);
  if (preferencesBusy || (!$("settings-form").hidden &&
      (Object.keys(preferencePatch()).length || $("pref-bgm-path").value.trim()))) return;
  message("settings-message", "正在读取设置…");
  $("settings-retry").hidden = true;
  $("settings-fields").disabled = true;
  preferencesBusy = true;
  try {
    paintPreferences(await readPreferences());
    for (const target of Object.keys(preferenceTests)) message(`test-${target}-message`);
    message("settings-message");
  } catch (error) {
    message("settings-message", error.message, true);
    $("settings-retry").hidden = false;
  } finally {
    preferencesBusy = false;
    $("settings-fields").disabled = false;
  }
}

function addBgmPath() {
  const input = $("pref-bgm-path");
  const path = input.value.trim();
  if (!path || bgmPaths.includes(path)) {
    message("pref-bgm-message", path ? "这个路径已在曲库中。" : "请先输入音频文件路径。", true);
    return;
  }
  bgmPaths.push(path);
  input.value = "";
  paintBgmPaths();
  input.focus();
  message("pref-bgm-message");
}

$("settings-retry").addEventListener("click", openPreferences);
$("studio-engine").addEventListener("change", () => { studioEngineOverride = true; });
$("pref-minimax-clear").addEventListener("click", () => {
  $("pref-minimax-key").value = "";
  clearMiniMax = preferences.has_minimax_key;
  paintKeyState();
  message("test-minimax-message");
  message("settings-message");
});
$("pref-bgm-add").addEventListener("click", addBgmPath);
$("pref-bgm-path").addEventListener("keydown", event => {
  if (event.key !== "Enter" || event.isComposing) return;
  event.preventDefault();
  addBgmPath();
});
$("settings-form").addEventListener("input", event => {
  const { name, value } = event.target;
  if (name === "minimax_api_key") {
    if (value) clearMiniMax = false;
    paintKeyState();
  }
  if (name === "tikhub_api_key") {
    if (value) clearTikHub = false;
    paintKeyState();
  }
  if (name === "jianying_drafts_dir") {
    const same = value.trim() === preferences.jianying_drafts_dir;
    paintDirectoryState(same && preferences.jianying_dir_exists, same ? null : "保存后可测试");
  }
  for (const [target, fields] of Object.entries(preferenceTests)) {
    if (fields.includes(name)) message(`test-${target}-message`);
  }
  if (event.target.id === "pref-bgm-path") message("pref-bgm-message");
  message("settings-message");
});
$("settings-form").addEventListener("submit", async event => {
  event.preventDefault();
  if (preferencesBusy) return;
  const updates = preferencePatch();
  const pendingPath = $("pref-bgm-path").value.trim();
  if (pendingPath && !bgmPaths.includes(pendingPath)) updates.custom_bgm_list = [...bgmPaths, pendingPath];
  preferencesBusy = true;
  $("settings-fields").disabled = true;
  message("settings-message", "正在保存设置…");
  try {
    paintPreferences(await request(preferencePath, "PATCH", updates));
    $("pref-bgm-path").value = "";
    message("pref-bgm-message");
    for (const [target, fields] of Object.entries(preferenceTests)) {
      if (fields.some(key => key in updates)) message(`test-${target}-message`);
    }
    if ("trend_keywords" in updates) trendsLoaded = false;
    if ("custom_bgm_list" in updates) loadTracks();
    message("settings-message", "设置已保存。");
  } catch (error) {
    message("settings-message", error.message, true);
  } finally {
    preferencesBusy = false;
    $("settings-fields").disabled = false;
  }
});

for (const control of $("settings-form").querySelectorAll("[data-test]")) {
  control.addEventListener("click", async () => {
    if (preferencesBusy) return;
    const target = control.dataset.test;
    const id = `test-${target}-message`;
    const patch = preferencePatch();
    if (preferenceTests[target].some(field => field in patch)) {
      message(id, "请先保存修改，再测试当前配置。");
      return;
    }
    preferencesBusy = true;
    $("settings-fields").disabled = true;
    message(id, "正在测试…");
    try {
      const result = await request(`${preferencePath}/test-connection`, "POST", { target, check_live: target === "llm" || target === "tikhub" });
      message(id, result.message, !result.ok);
      if (target === "jianying") paintDirectoryState(result.ok, result.ok ? "目录可写" : "目录不可用");
      if (target === "douyin_cli") refreshDouyinCliStatus();
    } catch (error) {
      message(id, error.message, true);
    } finally {
      preferencesBusy = false;
      $("settings-fields").disabled = false;
    }
  });
}

function showDirectorPanel(panel) {
  if (panel !== directorPanel) window.scrollTo(0, 0);
  directorPanel = panel;
  for (const tab of directorTabs) {
    const active = tab.dataset.directorPanel === panel;
    $(tab.getAttribute("aria-controls")).hidden = !active;
  }
  highlightNavigation();
  if (panel === "radar" && !trendsLoaded) loadTrends();
  if (panel === "inspiration" || panel === "radar") loadInspirations();
  if (panel === "breakdown") loadBreakdowns();
  if (panel === "studio") {
    loadStudioModes();
    if (!$("studio-vault-count").textContent) loadVault();
  }
}

function directorLink(url, label) {
  if (!/^https?:\/\//i.test(url || "")) return node("span", "muted", label);
  const link = node("a", "director-link", label);
  link.href = url;
  link.target = "_blank";
  link.rel = "noopener noreferrer";
  return link;
}

function directorList(id, items, render, empty) {
  $(id).replaceChildren(...(items.length ? items.map(render) : [node("li", "muted", empty)]));
}

function trendSourceIds(item) {
  return item.sources?.length ? item.sources : [item.source || item.source_name];
}

function trendSourceName(id, item) {
  return (id === item.source && item.source_name) || trendSources[id] || id;
}

function selectTrend(item) {
  for (const [entry, active] of [[selectedTrend, false], [item, true]]) {
    const card = trendCards.get(entry);
    if (card) {
      card.classList.toggle("is-selected", active);
      card.querySelector(".trend-select").setAttribute("aria-pressed", String(active));
    }
  }
  selectedTrend = item;
  const detail = $("trend-detail");
  if (!item) {
    detail.replaceChildren(node("p", "muted", "当前没有可速览的热点。"));
    return;
  }
  const summary = node("div", "radar-summary");
  const preview = node("img", "radar-preview");
  const skin = item.recommended_skin;
  preview.alt = "";
  if (skin) preview.src = `/api/styles/${encodeURIComponent(skin)}/preview`;
  const info = node("div");
  info.append(node("h3", "", item.title), node("p", "", skin || "暂无推荐画风"),
    node("p", "", "命中关注词 · " + (item.matched_keywords?.join("、") || "无")));
  summary.append(preview, info);
  detail.replaceChildren(summary, node("p", "radar-caption", "切入角度"),
    node("p", "radar-angle", item.suggested_angle || "暂无切入角度。"),
    iconButton("拿去开写", "button primary", "pencil", () =>
      startStudio(item.title, item.suggested_angle, item.emotion_tag === "干货" ? "ai_knowledge" : "graduate_rant")));
}

function trendCard(item) {
  if (trendCards.has(item)) return trendCards.get(item);
  const card = node("li", "director-card trend-row");
  const meta = node("div", "trend-meta trend-badges");
  const score = node("span", item.score >= 45 ? "trend-score high" : "trend-score", `${item.score} 分`);
  score.setAttribute("aria-label", `相关度 ${item.score} 分`);
  meta.append(score, ...trendSourceIds(item).map(id => node("span", "trend-origin", trendSourceName(id, item))),
    node("span", "", item.emotion_tag), node("span", "trend-skin", item.recommended_skin));
  const heading = node("h3");
  const select = node("button", "trend-select", item.title);
  select.type = "button";
  select.setAttribute("aria-controls", "trend-detail");
  select.setAttribute("aria-pressed", "false");
  heading.append(select);
  card.addEventListener("click", event => {
    selectTrend(item);
    if (!event.target.closest("a, .trend-save") && window.matchMedia("(width < 960px)").matches) {
      $("trend-overview").focus();
      $("trend-overview").scrollIntoView({ block: "start" });
    }
  });
  const suggestion = (item.suggested_angle || "").trim();
  const prefix = `围绕「${item.title}」`;
  const angle = suggestion.startsWith(prefix) ? suggestion.slice(prefix.length).replace(/^[\s，,：:、]+/, "") : suggestion;
  const description = node("p", "trend-angle", angle);
  description.title = angle;
  const save = button("收进灵感本", "link-button trend-save", async () => {
    save.disabled = true;
    try {
      await request(`${directorPath}/inspirations`, "POST", {
        text: item.suggested_angle, title: item.title, tag: item.emotion_tag,
        source: item.url || item.source_name
      });
      save.textContent = "已收进灵感本";
      loadInspirations();
    } catch (error) {
      save.disabled = false;
      message("trend-message", error.message, true);
    }
  });
  const actions = node("div", "director-actions");
  if (item.url) actions.append(directorLink(item.url, "查看来源"));
  actions.append(save);
  card.append(meta, heading, description, actions);
  trendCards.set(item, card);
  return card;
}

function renderTrends() {
  const source = $("trend-source").value;
  const emotion = $("trend-emotion").value;
  const selection = featuredTrends ? trendItems.filter(item => item.score >= 30).slice(0, 15) : trendItems;
  const visible = selection.filter(item => (!source || trendSourceIds(item).includes(source)) &&
    (!emotion || item.emotion_tag === emotion) &&
    (!trendKeyword || item.matched_keywords?.includes(trendKeyword)));
  for (const chip of $("trend-chips").querySelectorAll("button")) {
    chip.setAttribute("aria-pressed", String(chip.textContent === trendKeyword));
  }
  $("trend-featured").setAttribute("aria-pressed", String(featuredTrends));
  $("trend-all").setAttribute("aria-pressed", String(!featuredTrends));
  $("trend-meta").textContent = trendUpdated ? `${trendUpdated} · 当前 ${visible.length} 条` : "还没有热点记录";
  let empty = "没有匹配的热点。可调整筛选条件，或切到全部热点。";
  if (!trendItems.length) empty = trendUpdated ? "这次没有读到热点，可以再刷新一次。" : "点击「刷新热点」查看可拍选题。";
  directorList("trend-list", visible, trendCard, empty);
  selectTrend(visible.includes(selectedTrend) ? selectedTrend : visible[0] || null);
}

function displayTrends(result) {
  trendItems = [...result.items].sort((a, b) => b.score - a.score);
  if (selectedTrend) {
    const previous = selectedTrend;
    selectedTrend = trendItems.find(item => previous.url ? item.url === previous.url : item.title === previous.title);
  }
  const keywords = result.keywords;
  if (!keywords.includes(trendKeyword)) trendKeyword = "";
  $("trend-chips").replaceChildren(...keywords.map(word => button(word, "radar-chip", () => {
    trendKeyword = trendKeyword === word ? "" : word;
    renderTrends();
  })));
  if (!keywords.length) $("trend-chips").append(node("p", "muted", "可在关注词设置中添加。"));
  trendUpdated = result.fetched_at ? `更新于 ${new Date(result.fetched_at).toLocaleString("zh-CN")}` : "";
  const available = new Map();
  for (const item of trendItems) {
    for (const id of trendSourceIds(item)) available.set(id, trendSourceName(id, item));
  }
  const source = $("trend-source");
  const previous = source.value;
  source.replaceChildren(new Option("全部", ""), ...Array.from(available, ([id, name]) => new Option(name, id)));
  source.value = available.has(previous) ? previous : "";
  $("trend-total").textContent = `(${trendItems.length})`;
  const unavailable = Object.keys(result.source_errors || {}).map(id => trendSources[id] || id);
  message("trend-message", unavailable.length ? `暂未读到 ${unavailable.join("、")} 的热点。` : "");
  renderTrends();
}

async function loadTrends(refresh = false) {
  const control = $("trend-refresh");
  if (control.disabled) return;
  const input = $("trend-keywords");
  const previous = input.value;
  control.disabled = true;
  message("trend-message", refresh ? "正在刷新各平台热点…" : "正在读取上次的热点…");
  try {
    const keywords = wordList(previous);
    const result = refresh
      ? await request(`${directorPath}/trends/refresh`, "POST", { keywords })
      : await request(`${directorPath}/trends`);
    if (input.value === previous) input.value = result.keywords.join("、");
    trendsLoaded = true;
    displayTrends(result);
  } catch (error) {
    message("trend-message", error.message, true);
  } finally {
    control.disabled = false;
  }
}

function resetInspiration() {
  clearTimeout(inspirationTimer);
  inspirationDraft = { id: null, saved: "", pending: Promise.resolve(true) };
  $("inspiration-text").value = "";
  message("inspiration-save-message");
}

function saveInspiration() {
  const draft = inspirationDraft;
  const text = $("inspiration-text").value.trim();
  draft.pending = draft.pending.then(async () => {
    if (!text || text === draft.saved) return true;
    if (draft === inspirationDraft) message("inspiration-save-message", "正在保存…");
    try {
      const route = `${directorPath}/inspirations`;
      const item = draft.id
        ? await request(`${route}/${draft.id}`, "PATCH", { text, tag: null, title: null })
        : await request(route, "POST", { text });
      draft.id = item.id;
      draft.saved = item.text;
      if (draft === inspirationDraft && $("inspiration-text").value.trim() === text) {
        message("inspiration-save-message", `已保存 · ${item.tag}`);
      }
      loadInspirations();
      return true;
    } catch (error) {
      if (draft === inspirationDraft) message("inspiration-save-message", error.message, true);
      return false;
    }
  });
  return draft.pending;
}

async function loadInspirations() {
  const version = ++inspirationListVersion;
  const radar = directorPanel === "radar";
  const tag = radar ? "" : $("inspiration-tag").value;
  try {
    const query = tag ? `?tag=${encodeURIComponent(tag)}` : "";
    const items = await request(`${directorPath}/inspirations${query}`);
    if (version !== inspirationListVersion) return;
    if (radar) {
      directorList("trend-recent", items.slice(0, 2), item => node("li", "", item.text), "暂无灵感。");
      return;
    }
    message("inspiration-list-message");
    directorList("inspiration-list", items, item => {
      const card = node("li", "director-card");
      const actions = node("div", "director-actions");
      const remove = button("删除", "button secondary", async () => {
        remove.disabled = true;
        const draft = inspirationDraft;
        if (draft.id === item.id) {
          clearTimeout(inspirationTimer);
          await draft.pending;
        }
        try {
          await request(`${directorPath}/inspirations/${item.id}`, "DELETE");
          if (inspirationDraft.id === item.id) resetInspiration();
          loadInspirations();
        } catch (error) {
          remove.disabled = false;
          message("inspiration-list-message", error.message, true);
        }
      });
      const source = item.source === "manual" ? "随手记" : /^https?:\/\//i.test(item.source) ? "查看来源" : item.source;
      const meta = node("p", "trend-meta");
      meta.append(`${item.tag} · `, directorLink(item.source, source));
      actions.append(button("拿去开写", "link-button", () => startStudio(item.title, item.text,
          item.tag === "干货" ? "ai_knowledge" : "graduate_rant")), remove);
      if (item.title !== item.text) card.append(node("h3", "", item.title));
      card.append(node("p", "director-text", item.text), meta, actions);
      return card;
    }, tag ? `暂时没有「${tag}」灵感。` : "这里会显示随手记和收藏的热点。");
  } catch (error) {
    if (version !== inspirationListVersion) return;
    if (radar) $("trend-recent").replaceChildren(node("li", "muted", "最近灵感暂时无法读取。"));
    else message("inspiration-list-message", error.message, true);
  }
}

function showBreakdown(item, input) {
  ++breakdownRunVersion;
  shownBreakdown = item?.id;
  const box = $("breakdown-result");
  const form = $("breakdown-form");
  form.hidden = Boolean(item);
  $("breakdown-run").disabled = false;
  message("breakdown-message");
  box.replaceChildren();
  box.hidden = !item;
  if (!item) return;
  const captions = item.media_info.cues?.map(cue => cue.text).join("\n");
  const source = input || { title: item.title, text: captions === item.text ? "" : item.text,
    source_url: item.source_url, media_path: item.media_path, save: true };
  const actions = node("div", "director-actions breakdown-actions");
  const template = item.skeleton_formula.template_text.replaceAll("Hook钩子", "开场钩子");
  if (template && item.rhythm_table.length) {
    actions.append(button("套用骨架开写", "button primary",
      () => startStudio(item.title, template, item.recommended_mode)));
  }
  const retry = button("重新拆解", "button secondary", () => {
    analyzeBreakdown({ ...source, save: false }, retry, source);
  });
  actions.append(retry, button("修改文案", "link-button", () => {
    showBreakdown(null);
    for (const key of ["text", "title", "source_url", "media_path"]) form.elements[key].value = source[key] || "";
    form.elements.save.checked = source.save;
    const useFile = !source.text && source.media_path;
    if (useFile) form.querySelector("details").open = true;
    form.elements[useFile ? "media_path" : "text"].focus();
  }));
  const hook = item.hook_analysis;
  box.append(node("h2", "", item.title), node("p", "muted", `推荐画风 · ${item.recommended_skin}`), actions,
    node("h3", "", "前 3 秒钩子"));
  if (item.source_url) box.append(directorLink(item.source_url, "查看原帖"));
  box.append(node("p", "", hook.type ? `${hook.type} · ${hook.hook_score} 分` : "前 3 秒没有可拆的台词。"));
  if (hook.text) {
    box.append(node("p", "director-text", hook.text),
      node("p", "muted", `冲突词 · ${hook.conflict_words.join("、") || "未找到"}`));
  }
  const media = item.media_info;
  if (media.duration_sec != null) box.append(node("p", "muted", `媒体时长 ${media.duration_sec.toFixed(1)} 秒`));
  if (media.silence_detected) {
    const spans = media.silence_segments.map(span => `${span.start_sec}–${span.end_sec} 秒`);
    box.append(node("p", "muted", spans.length ? `静音段 · ${spans.join("、")}` : "未发现明显静音段。"));
  }
  for (const warning of media.warnings) box.append(node("p", "director-warning", warning));
  if (!item.rhythm_table.length) return;
  const table = node("table", "director-table");
  table.createCaption().textContent = "逐句情绪节奏";
  const heading = table.createTHead().insertRow();
  for (const label of ["台词", "作用", "估时", "字幕时间"]) {
    const cell = node("th", "", label);
    cell.scope = "col";
    heading.append(cell);
  }
  const body = table.createTBody();
  for (const row of item.rhythm_table) {
    const tr = body.insertRow();
    const span = row.start_sec == null ? "—" : `${row.start_sec}–${row.end_sec}s`;
    for (const text of [row.text, row.role.replace("Hook钩子", "开场钩子"), `${row.est_sec}s`, span]) {
      tr.insertCell().textContent = text;
    }
  }
  const tableWrap = node("div", "director-table-wrap");
  tableWrap.append(table);
  const skeleton = node("textarea");
  skeleton.rows = Math.min(12, item.rhythm_table.length + 1);
  skeleton.readOnly = true;
  skeleton.value = template;
  box.append(tableWrap, labeled("可套用的填空骨架", skeleton));
}

async function loadBreakdowns() {
  const version = ++breakdownListVersion;
  try {
    const items = await request(`${directorPath}/breakdowns`);
    if (version !== breakdownListVersion) return;
    message("breakdown-history-message");
    directorList("breakdown-history", items, item => {
      const card = node("li", "director-card");
      const actions = node("div", "director-actions");
      const open = button("查看拆解", "button secondary", () => {
        showBreakdown(item);
        focusBreakdownResult();
      });
      const remove = button("删除", "button secondary", async () => {
        remove.disabled = true;
        try {
          await request(`${directorPath}/breakdowns/${item.id}`, "DELETE");
          if (shownBreakdown === item.id) showBreakdown(null);
          loadBreakdowns();
        } catch (error) {
          remove.disabled = false;
          message("breakdown-history-message", error.message, true);
        }
      });
      actions.append(open, remove);
      card.append(node("h3", "", item.title),
        node("p", "muted", `${new Date(item.created_at).toLocaleString("zh-CN")} · ${item.recommended_skin}`), actions);
      return card;
    }, "保存的拆解会显示在这里。");
  } catch (error) {
    if (version === breakdownListVersion) message("breakdown-history-message", error.message, true);
  }
}

function focusBreakdownResult() {
  const box = $("breakdown-result");
  if (box.closest("[hidden]")) return;
  box.focus({ preventScroll: true });
  box.scrollIntoView({ block: "start" });
}

function renderScriptHealth(box, result) {
  const hook = result.hook_check;
  const categories = { ai_cliche: "套路词", preaching: "说教句", parallelism: "成套句式" };
  const metrics = node("div", "health-metrics");
  metrics.append(node("span", "muted", "人话评分"), node("strong", "", `${result.score} / 100`),
    node("span", "muted", `${result.grade} · 预估 ${result.est_duration_sec.toFixed(1)} 秒 · 4.5 字/秒`));
  box.replaceChildren(metrics, node("h3", "", "前 3 秒"),
    node("p", "", hook.passed ? "开场已有具体场景或情绪。" : hook.suggestion));
  if (hook.opening_text) box.append(node("p", "director-text muted", hook.opening_text));
  box.append(node("h3", "", "AI 腔问题"));
  if (result.issues.length) {
    const issues = node("ul", "director-findings");
    for (const issue of result.issues) {
      const row = node("li", "");
      row.append(node("mark", "", issue.text),
        node("span", "", ` · ${categories[issue.category]} · 可改成「${issue.suggestion}」`));
      issues.append(row);
    }
    box.append(issues);
  } else box.append(node("p", "muted", "这段稿子没有检出常见 AI 腔。"));
  box.append(node("h3", "", "随变启航提醒"));
  if (result.suibian_warnings.length) {
    const warnings = node("ul", "director-findings");
    for (const warning of result.suibian_warnings) {
      warnings.append(node("li", warning.blocking ? "director-warning" : "muted", warning.message));
    }
    box.append(warnings);
  } else box.append(node("p", "muted", "预估时长达到 30 秒，未检出相关违禁词。"));
  box.hidden = false;
}

function showScriptHealth(result) {
  renderScriptHealth($("health-result"), result);
  $("health-empty").hidden = true;
  cleanedScript = result.auto_cleaned_text;
  $("health-actions").hidden = false;
  $("health-replace").disabled = !cleanedScript.trim() || cleanedScript === $("health-text").value;
  $("health-to-studio").disabled = !cleanedScript.trim();
  $("health-run").classList.toggle("primary", !cleanedScript.trim());
}

function checkHealthNow(immediate = false) {
  clearTimeout(healthTimer);
  const version = ++healthVersion;
  const text = $("health-text").value;
  const mode = $("health-mode").value;
  cleanedScript = "";
  $("health-replace").disabled = true;
  $("health-to-studio").disabled = true;
  $("health-actions").hidden = true;
  $("health-run").classList.add("primary");
  if (!text.trim()) {
    $("health-result").hidden = true;
    $("health-empty").hidden = false;
    message("health-message", immediate ? "请先输入口播稿。" : "");
    return;
  }
  message("health-message", immediate ? "正在体检…" : "正在更新体检结果…");
  const run = async () => {
    try {
      const result = await request(`${directorPath}/health-check`, "POST", { text, mode });
      if (version !== healthVersion || text !== $("health-text").value) return;
      showScriptHealth(result);
      message("health-message");
    } catch (error) {
      if (version === healthVersion) message("health-message", error.message, true);
    }
  };
  if (immediate) run();
  else healthTimer = setTimeout(run, 400);
}

function healthScriptLines(text) {
  const segmenter = new Intl.Segmenter("zh", { granularity: "sentence" });
  const lines = [];
  for (const paragraph of text.split(/\r\n|[\r\n]/)) {
    for (const { segment } of segmenter.segment(paragraph.trim())) {
      // The production endpoint accepts up to 500 Unicode characters per line.
      for (const part of segment.trim().match(/[\s\S]{1,500}/gu) || []) {
        lines.push({ speaker: "旁白", text: part, emphasis: [], sfx: "" });
      }
    }
  }
  return lines;
}

async function importHealthScript() {
  const control = $("health-to-studio");
  if (control.disabled || !cleanedScript) return;
  const lines = healthScriptLines(cleanedScript);
  if (lines.length > 160) {
    message("health-message", "这份稿件超过 160 句，请分成两篇后再带去写作。", true);
    return;
  }
  const version = healthVersion;
  const projectMode = $("health-mode").value;
  const mode = projectMode === "suibian" ? "xiaod_drama" : "graduate_rant";
  control.disabled = true;
  try {
    const modes = await loadStudioModes();
    if (version !== healthVersion || control.closest("[hidden]")) return;
    if (!modes) {
      message("health-message", "写作模式读取失败，请再试一次。", true);
      return;
    }
    if (studioPushing || studioBusy) {
      message("health-message", "写作室正在处理上一份稿件，请稍后再带入。", true);
      return;
    }
    const title = [...lines[0].text].slice(0, 32).join("");
    if (!startStudio(title, "", mode)) return;
    displayStudioScript({ id: null, title, topic: title, mode, project_mode: projectMode,
      recommended_skin: modes[mode].recommended_skin, lines, health: null });
    $("studio-script-title").focus({ preventScroll: true });
  } finally {
    if (version === healthVersion) control.disabled = false;
  }
}

let studioModes = null;
let studioModesPending = null;
let studioMode = "hubo_explainer";
let studioOptions = null;
let studioHook = null;
let studioTitle = null;
let studioScript = null;
let studioStep = 1;
let studioVersion = 0;
let studioDraftVersion = 0;
let studioHealthVersion = 0;
let studioHealthTimer = 0;
let studioCleaned = [];
let studioBusy = false;
let studioPushing = false;
const studioEngineLabels = {
  fast: "极速本地", codex: "Codex 深度创作", openai_compatible: "自定义 API"
};

const vaultPanels = [$("lobby-vault"), $("studio-vault")];
const vaultPath = `${directorPath}/vault`;
let vaultLoading = null;
let vaultBusy = false;

function vaultMessage(panel, text = "", error = false) {
  const notice = panel.querySelector(".notice");
  notice.textContent = text;
  notice.hidden = !text;
  notice.classList.toggle("is-error", error);
}

async function useVaultScript(panel, item, importNow) {
  if (vaultBusy) return;
  if (busy || renderBusy || studioPushing || studioBusy) {
    vaultMessage(panel, "请等待当前任务完成。", true);
    return;
  }
  vaultBusy = true;
  for (const area of vaultPanels) for (const control of area.querySelectorAll("button")) control.disabled = true;
  vaultMessage(panel, importNow ? "正在创建项目…" : "正在载入台词…");
  const path = `${vaultPath}/${encodeURIComponent(item.id)}`;
  try {
    if (importNow) {
      if (dirty) await saveDraft();
      const created = await request(`${path}/import`, "POST", {});
      if ($("studio-vault").open) $("studio-vault").close();
      showWorkspace(false);
      await openProject(created.project_id, created.project);
    } else {
      const { script } = await request(path);
      const mode = script.mode === "suibian" ? "xiaod_drama" : "graduate_rant";
      await loadStudioModes();
      if (panel === $("studio-vault") && !panel.open) {
        vaultMessage(panel);
        return;
      }
      if (!startStudio(script.topic || "", "", mode)) {
        vaultMessage(panel);
        return;
      }
      const lines = script.lines.map(source => {
        const line = typeof source === "string" ? { text: source } : source;
        const emphasis = line.emphasis ?? line.keywords ?? "";
        return { ...line, speaker: line.speaker || "旁白", sfx: line.sfx ?? line.sfx_hint ?? "",
          emphasis: Array.isArray(emphasis) ? emphasis : emphasis.split(/[、，,]+/).filter(Boolean) };
      });
      displayStudioScript({ ...script, lines, id: null, project_mode: script.mode, mode,
        recommended_skin: script.style, health: null });
      $("studio-script-title").focus();
    }
    vaultMessage(panel);
  } catch (error) {
    vaultMessage(panel, error.message, true);
  } finally {
    vaultBusy = false;
    for (const area of vaultPanels) for (const control of area.querySelectorAll("button")) control.disabled = false;
  }
}

function vaultRow(panel, item) {
  const row = node("li", "director-card");
  const mode = item.mode === "suibian" ? "小D随变剧" : "日常口播";
  const actions = node("div", "director-actions");
  actions.append(iconButton("载入写作室", "button small", "pencil", () => useVaultScript(panel, item, false)),
    iconButton("一键建项开拍", "button small", "play", () => useVaultScript(panel, item, true)));
  row.append(node("h3", "", item.title),
    node("p", "trend-meta", `${mode} · 约 ${item.est_duration_sec} 秒 · ${item.style}`),
    node("p", "director-text", item.hook), actions);
  return row;
}

async function loadVault() {
  if (vaultLoading || vaultBusy) return;
  vaultLoading = request(vaultPath);
  try {
    const { scripts } = await vaultLoading;
    $("studio-vault-count").textContent = ` (${scripts.length})`;
    for (const panel of vaultPanels) {
      const allPerfect = scripts.length && scripts.every(item => item.score === 100);
      panel.querySelector(".vault-count").textContent = allPerfect
        ? `（${scripts.length} 条现成 100 分稿）` : `（${scripts.length} 条）`;
      panel.querySelector("ul").replaceChildren(...scripts.map(item => vaultRow(panel, item)));
      vaultMessage(panel, scripts.length ? "" : "剧本储备库暂无稿件。");
    }
  } catch (error) {
    for (const panel of vaultPanels) {
      vaultMessage(panel, error.message, true);
      panel.querySelector(".notice").append(" ", button("重新读取", "link-button", loadVault));
    }
  } finally {
    vaultLoading = null;
  }
}

$("lobby-vault").addEventListener("toggle", () => { if ($("lobby-vault").open) loadVault(); });
for (const [trigger, dialogId, load] of [
  ["studio-vault-open", "studio-vault", loadVault],
  ["studio-drafts-open", "studio-drafts-dialog", loadStudioDrafts]
]) {
  const dialog = $(dialogId);
  $(trigger).addEventListener("click", () => {
    dialog.hidden = false;
    dialog.showModal();
    load();
  });
  dialog.addEventListener("close", () => { if (!dialog.open) dialog.hidden = true; });
}

function showStudioStep(step, focus = false) {
  studioStep = step;
  const sections = ["studio-form", "studio-choices", "studio-script"];
  for (const [index, id] of sections.entries()) $(id).hidden = index + 1 !== step;
  updateStudioControls();
  if (focus && !$("director-studio").hidden && !$("director-workspace").hidden) {
    const target = step === 1 ? $("studio-topic") : step === 2
      ? $("studio-hooks").querySelector("button") : $("studio-script-title");
    target?.focus({ preventScroll: true });
    window.scrollTo(0, 0);
  }
}

function updateStudioControls() {
  const locked = studioBusy || studioPushing;
  $("studio-fields").disabled = locked;
  $("studio-generate").disabled = !studioModes || studioBusy || studioPushing;
  $("studio-expand").disabled = !studioHook || studioBusy || studioPushing;
  $("studio-push").disabled = !studioScript || studioBusy || studioPushing;
  for (const [index, id] of ["studio-generate", "studio-expand", "studio-push"].entries()) {
    $(id).classList.toggle("primary", index + 1 === studioStep);
  }
  for (const control of $("studio-steps").querySelectorAll("button")) {
    const step = Number(control.dataset.step);
    control.disabled = locked || (step === 2 && !studioOptions) || (step === 3 && !studioScript);
    control.setAttribute("aria-pressed", String(step === studioStep));
    if (step === studioStep) control.setAttribute("aria-current", "step");
    else control.removeAttribute("aria-current");
  }
  $("studio-vault-open").disabled = $("studio-drafts-open").disabled = locked;
  $("studio-topic-edit").disabled = locked;
  for (const group of ["studio-hooks", "studio-titles"]) {
    for (const control of $(group).querySelectorAll("button")) control.disabled = locked;
  }
  $("studio-script").inert = studioPushing;
}

function showStudioMode() {
  const config = studioModes?.[studioMode];
  if (!config) return;
  $("studio-mode").value = studioMode;
  for (const control of $("studio-mode-buttons").querySelectorAll("button")) {
    control.setAttribute("aria-pressed", String(control.value === studioMode));
  }
  $("studio-mode-info").textContent =
    `${config.duration_range.join("–")} 秒 · ${config.skins.join(" / ")} · ${config.description}`;
  $("studio-characters").hidden = !config.characters.length;
  $("studio-character-list").replaceChildren(...config.characters.map(character =>
    node("li", "", `${character.name} · ${character.description}`)));
}

async function loadStudioModes() {
  if (studioModes) return studioModes;
  if (!studioModesPending) {
    studioModesPending = (async () => {
      try {
        const { modes } = await request(`${studioPath}/modes`);
        studioModes = modes;
        $("studio-mode").replaceChildren(...Object.entries(modes).map(([id, config]) => new Option(config.name, id)));
        $("studio-mode-buttons").replaceChildren(...Object.entries(modes).map(([id, config]) => {
          const control = button(config.name, "", () => {
            if (studioMode === id) return;
            $("studio-mode").value = id;
            $("studio-mode").dispatchEvent(new Event("change"));
          });
          control.value = id;
          return control;
        }));
        showStudioMode();
        return modes;
      } catch (error) {
        message("studio-message", error.message, true);
      } finally {
        studioModesPending = null;
        updateStudioControls();
      }
    })();
  }
  return studioModesPending;
}

function resetStudioOptions() {
  ++studioVersion;
  studioOptions = studioHook = studioTitle = null;
  studioBusy = false;
  $("studio-progress").hidden = true;
  message("studio-message");
  showStudioStep(1);
}

function canReplaceStudioScript() {
  return !studioScript || typeof window.confirm !== "function" ||
    window.confirm("继续会替换当前分句稿和手动修改的内容。确定继续吗？");
}

function startStudio(topic, skeleton = "", mode = "graduate_rant") {
  if (studioBusy || studioPushing || !canReplaceStudioScript()) return false;
  for (const id of ["studio-vault", "studio-drafts-dialog"]) if ($(id).open) $(id).close();
  resetStudioOptions();
  displayStudioScript(null);
  studioMode = mode;
  $("studio-topic").value = topic.slice(0, 500);
  $("studio-skeleton").value = skeleton.slice(0, 12000);
  $("studio-reference").open = false;
  $("studio-characters").open = false;
  showStudioMode();
  showWorkspace(true, "studio");
  window.scrollTo(0, 0);
  $("studio-topic").focus({ preventScroll: true });
  return true;
}

function displayStudioOptions() {
  const choice = (item, selected, select, hook = false) => {
    const control = button(hook ? "" : item.text, hook ? "button secondary studio-hook" : "button secondary small",
      () => {
        select(item);
        const group = control.parentElement;
        for (const option of group.children) option.setAttribute("aria-pressed", String(option === control));
        updateStudioControls();
      });
    control.setAttribute("aria-pressed", String(item.id === selected?.id));
    if (hook) {
      control.append(node("span", "muted", item.hook_type), node("strong", "", item.text),
        node("span", "muted", item.angle));
    } else control.title = item.style;
    return control;
  };
  $("studio-hooks").replaceChildren(...studioOptions.hooks.map(item =>
    choice(item, studioHook, value => { studioHook = value; }, true)));
  $("studio-titles").replaceChildren(...studioOptions.titles.map(item =>
    choice(item, studioTitle, value => { studioTitle = value; })));
  $("studio-topic-summary").textContent = $("studio-topic").value.trim();
  showStudioStep(2, true);
}

function insertStudioLine(index) {
  if (!studioScript || studioScript.lines.length >= MAX_LINES) return;
  const speaker = studioScript.lines[index - 1]?.speaker || "旁白";
  studioScript.lines.splice(index, 0, { text: "", speaker, sfx: "", emphasis: [] });
  renderStudioLines();
  checkStudioHealth();
  $(`studio-line-${index}`).focus();
}

function renderStudioLines() {
  const fields = studioScript.lines.map((line, index) => {
    const row = node("div", "studio-line");
    const top = node("div", "line-top studio-line-top");
    const inputArea = node("div", "line-input");
    const text = node("textarea", "line-text");
    text.id = `studio-line-${index}`;
    text.setAttribute("aria-label", `第 ${index + 1} 句 · ${line.speaker}`);
    text.placeholder = "输入本句台词";
    text.value = line.text;
    inputArea.dataset.value = line.text;
    inputArea.append(text);
    text.rows = 1;
    text.maxLength = 500;
    text.addEventListener("input", () => {
      line.text = text.value;
      inputArea.dataset.value = line.text;
      closeRewrites();
      checkStudioHealth();
    });
    const meta = node("details", "line-details studio-line-details");
    const summary = node("summary");
    const syncSummary = () => {
      summary.textContent = `重点词：${line.emphasis.join("、") || "无"} · 音效：${line.sfx || "无"}`;
    };
    const emphasis = node("input");
    emphasis.value = line.emphasis.join("、");
    emphasis.maxLength = 120;
    emphasis.addEventListener("input", () => {
      line.emphasis = emphasis.value.split(/[、，,]+/).map(word => word.trim()).filter(Boolean);
      syncSummary();
    });
    const sfx = node("input");
    sfx.value = line.sfx;
    sfx.maxLength = 160;
    sfx.addEventListener("input", () => { line.sfx = sfx.value; syncSummary(); });
    syncSummary();
    const metaFields = node("div", "studio-settings");
    metaFields.append(labeled("重点词", emphasis), labeled("音效提示", sfx));
    meta.append(summary, metaFields);
    const options = node("div", "studio-rewrites");
    options.id = `studio-rewrites-${index}`;
    options.hidden = true;
    let rewriteVersion = 0;
    const closeRewrites = () => {
      ++rewriteVersion;
      options.hidden = true;
      rewrite.setAttribute("aria-expanded", "false");
    };
    const rewrite = iconButton("换句更狠的人话", "link-button studio-rewrite", "pencil", async () => {
      if (!options.hidden) {
        closeRewrites();
        return;
      }
      const script = studioScript;
      const original = text.value.trim();
      const engine = $("studio-engine").value;
      const version = ++rewriteVersion;
      options.hidden = false;
      rewrite.setAttribute("aria-expanded", "true");
      const feedback = node("p", "notice", original ? `正在通过${studioEngineLabels[engine]}改写本句…` : "请先填写本句台词。");
      feedback.setAttribute("role", "status");
      options.replaceChildren(feedback);
      if (!original) return;
      try {
        const result = await request(`${studioPath}/rewrite-line`, "POST", {
          line_text: original, topic: script.topic, mode: script.mode, engine
        });
        if (version !== rewriteVersion || !row.isConnected || script !== studioScript) return;
        feedback.textContent = result.fallback_reason ? `${result.fallback_reason}，已用极速本地生成。` : "";
        feedback.hidden = !feedback.textContent;
        const list = node("ul", "rewrite-choices");
        list.append(...result.candidates.map(item => {
          const entry = node("li");
          const choose = iconButton("", "rewrite-choice", "check", () => {
            text.value = line.text = item.text;
            inputArea.dataset.value = item.text;
            closeRewrites();
            rewrite.focus();
            checkStudioHealth();
          });
          const copy = node("span");
          copy.append(node("small", "muted", item.angle), node("span", "", item.text));
          choose.append(copy);
          entry.append(choose);
          return entry;
        }));
        options.append(list);
      } catch (error) {
        if (version === rewriteVersion) {
          feedback.textContent = error.message;
          feedback.classList.add("is-error");
        }
      }
    });
    rewrite.setAttribute("aria-expanded", "false");
    rewrite.setAttribute("aria-controls", options.id);
    row.addEventListener("keydown", event => {
      if (event.key === "Escape" && !options.hidden) {
        closeRewrites();
        rewrite.focus();
      }
    });
    const tools = node("div", "studio-line-tools");
    const insert = iconButton("在本句后新增一句", "button icon", "plus", () => insertStudioLine(index + 1), false);
    insert.disabled = studioScript.lines.length >= MAX_LINES;
    const remove = iconButton("删除本句", "button icon", "trash", () => {
      studioScript.lines.splice(index, 1);
      renderStudioLines();
      checkStudioHealth();
      const next = $(`studio-line-${Math.min(index, studioScript.lines.length - 1)}`);
      (next || $("studio-add-line")).focus();
    }, false);
    tools.append(rewrite, insert, remove);
    top.append(node("span", "line-number", String(index + 1).padStart(2, "0")),
      node("span", "speaker-chip", line.speaker), inputArea, tools);
    row.append(top, options, meta);
    return row;
  });
  $("studio-lines").replaceChildren(...fields);
  $("studio-add-line").disabled = fields.length >= MAX_LINES;
}

function displayStudioScript(item) {
  ++studioHealthVersion;
  clearTimeout(studioHealthTimer);
  studioScript = item;
  studioCleaned = [];
  $("studio-health").hidden = !item;
  $("studio-health-empty").hidden = Boolean(item);
  $("studio-clean").disabled = true;
  message("studio-health-message");
  message("studio-push-message");
  if (item) {
    $("studio-script-title").value = item.title;
    const styles = [...new Set([...(studioModes?.[item.mode]?.skins || []), item.recommended_skin])];
    $("studio-style").replaceChildren(...styles.map(style => new Option(style, style)));
    $("studio-style").value = item.recommended_skin;
    renderStudioLines();
    if (item.health) renderStudioHealth(item.health);
    else $("studio-health").hidden = true;
    if (!item.health || item.health.issues.length) checkStudioHealth();
  }
  showStudioStep(item ? 3 : 1, Boolean(item));
}

function renderStudioHealth(result) {
  const box = $("studio-health");
  const metrics = node("div", "studio-metrics");
  for (const [label, value] of [["人话评分", `${result.score} / 100`],
    ["预估秒数", `${result.est_duration_sec.toFixed(1)} 秒`]]) {
    const metric = node("div");
    metric.append(node("span", "muted", label), node("strong", "", value));
    metrics.append(metric);
  }
  const issues = node("details", "studio-health-details");
  const warnings = result.suibian_warnings;
  const gatePassed = result.est_duration_sec >= 30;
  const gate = node("p", gatePassed ? "muted" : "director-warning",
    `随变 30 秒门禁 · ${gatePassed ? "时长达标" : "时长不足"}`);
  issues.append(node("summary", "", "查看体检明细"));
  const list = node("ul", "director-findings");
  const findings = [result.hook_check.passed ? "开场已有具体场景或情绪。" : result.hook_check.suggestion,
    ...result.issues.map(issue => `「${issue.text}」可改成「${issue.suggestion}」`),
    ...warnings.map(warning => warning.message)];
  list.append(...findings.filter(Boolean).map(text => node("li", "", text)));
  issues.append(list);
  box.replaceChildren(metrics, gate, issues);
  box.hidden = false;
}

function checkStudioHealth() {
  clearTimeout(studioHealthTimer);
  const version = ++studioHealthVersion;
  $("studio-clean").disabled = true;
  const lines = studioScript.lines.map(line => line.text.trim());
  if (!lines.length || lines.some(line => !line)) {
    $("studio-health").hidden = true;
    message("studio-health-message", "补齐空白台词后继续体检。");
    return;
  }
  message("studio-health-message", "正在更新体检…");
  studioHealthTimer = setTimeout(async () => {
    try {
      const result = await request(`${directorPath}/health-check`, "POST", {
        lines, mode: studioScript.project_mode
      });
      if (version !== studioHealthVersion) return;
      studioCleaned = result.cleaned_lines;
      renderStudioHealth(result);
      $("studio-clean").disabled = !lines.some((line, index) => line !== studioCleaned[index]);
      message("studio-health-message");
    } catch (error) {
      if (version === studioHealthVersion) message("studio-health-message", error.message, true);
    }
  }, 300);
}

async function loadStudioDrafts() {
  const version = ++studioDraftVersion;
  try {
    const items = await request(`${studioPath}/drafts`);
    if (version !== studioDraftVersion) return;
    message("studio-drafts-message");
    directorList("studio-drafts", items, item => {
      const card = node("li", "director-card");
      const actions = node("div", "director-actions");
      const open = button("打开草稿", "button secondary small", () => {
        if (startStudio(item.topic, item.skeleton, item.mode)) {
          displayStudioScript({ ...item, lines: item.lines.map(line => ({ ...line })) });
        }
      });
      const remove = button("删除", "button secondary small", async () => {
        remove.disabled = true;
        try {
          await request(`${studioPath}/drafts/${item.id}`, "DELETE");
          if (studioScript?.id === item.id) studioScript = { ...studioScript, id: null };
          loadStudioDrafts();
        } catch (error) {
          remove.disabled = false;
          message("studio-drafts-message", error.message, true);
        }
      });
      actions.append(open, remove);
      card.append(node("h3", "", item.title), node("span", "muted", studioModes?.[item.mode]?.name || item.recommended_skin),
        actions);
      return card;
    }, "展开脚本后自动保存初稿。");
  } catch (error) {
    if (version === studioDraftVersion) message("studio-drafts-message", error.message, true);
  }
}

async function generateStudio(action, context) {
  if (studioBusy || studioPushing || !canReplaceStudioScript()) return;
  const version = ++studioVersion;
  studioBusy = true;
  updateStudioControls();
  const control = $(action === "hooks" ? "studio-generate" : "studio-expand").querySelector("span");
  const originalLabel = control.textContent;
  const engine = studioEngineLabels[context.engine] || studioEngineLabels.fast;
  const task = action === "hooks" ? "构思前 3 秒钩子" : "展开分句脚本";
  control.textContent = action === "hooks" ? "正在构思钩子…" : "正在展开脚本…";
  const slow = context.engine === "codex" || context.engine === "openai_compatible";
  const progress = $("studio-progress");
  progress.hidden = false;
  message("studio-message", `正在通过${engine}${task}${context.engine === "codex" ? "，通常约需 15–30 秒" : ""}…`);
  const waiting = slow ? setTimeout(() => {
    if (version === studioVersion) message("studio-message", `正在等待${engine}返回${action === "hooks" ? "开场候选" : "分句稿"}…`);
  }, 15000) : null;
  try {
    const result = await request(`${studioPath}/${action}`, "POST", context);
    if (action === "expand") loadStudioDrafts();
    if (version !== studioVersion) return;
    studioBusy = false;
    if (action === "hooks") {
      studioOptions = result;
      studioHook = null;
      studioTitle = result.titles[0];
      displayStudioScript(null);
      displayStudioOptions();
    } else displayStudioScript(result);
    message("studio-message", result.fallback_reason ? `${result.fallback_reason}，已用极速本地生成。` :
      `${action === "hooks" ? "开场候选已生成" : "分句脚本已生成"} · ${studioEngineLabels[result.engine_used] || engine}`);
  } catch (error) {
    if (version === studioVersion) message("studio-message", error.message, true);
  } finally {
    clearTimeout(waiting);
    control.textContent = originalLabel;
    if (version === studioVersion) {
      studioBusy = false;
      progress.hidden = true;
      updateStudioControls();
    }
  }
}

async function pushStudioScript() {
  if (!studioScript || studioPushing || studioBusy) return;
  if (busy || renderBusy) {
    message("studio-push-message", "制片工作台正在处理上一个任务，请稍后再送。", true);
    return;
  }
  const title = $("studio-script-title").value.trim();
  const { lines, project_mode: mode, topic, id: draft_id } = studioScript;
  if (!title || !lines.length || lines.some(line => !line.text.trim())) {
    message("studio-push-message", "请填写成稿标题和每一句台词。", true);
    return;
  }
  const payload = { title, style: $("studio-style").value, mode, topic, draft_id,
    lines: lines.map(line => ({ ...line, keywords: line.emphasis, sfx_hint: line.sfx })) };
  studioPushing = true;
  updateStudioControls();
  message("studio-push-message", "正在建项…");
  try {
    if (dirty) await saveDraft();
    const created = await request(`${studioPath}/push-to-production`, "POST", payload);
    message("studio-push-message", "已送入制片总控台。");
    showWorkspace(false);
    await loadLobby();
    await openProject(created.project_id);
  } catch (error) {
    message("studio-push-message", error.message, true);
  } finally {
    studioPushing = false;
    updateStudioControls();
  }
}

$("studio-form").addEventListener("submit", event => {
  event.preventDefault();
  generateStudio("hooks", Object.fromEntries(new FormData(event.currentTarget)));
});
for (const id of ["studio-topic", "studio-skeleton"]) $(id).addEventListener("input", resetStudioOptions);
for (const control of $("studio-steps").querySelectorAll("button")) {
  control.addEventListener("click", () => {
    message("studio-message");
    showStudioStep(Number(control.dataset.step), true);
  });
}
$("studio-topic-edit").addEventListener("click", () => {
  message("studio-message");
  showStudioStep(1, true);
});
$("studio-add-line").addEventListener("click", () => insertStudioLine(studioScript.lines.length));
$("studio-mode").addEventListener("change", event => {
  studioMode = event.target.value;
  showStudioMode();
  resetStudioOptions();
});
$("studio-expand").addEventListener("click", () => {
  if (!studioHook) return;
  const context = Object.fromEntries(new FormData($("studio-form")));
  generateStudio("expand", { ...context, selected_hook: studioHook, selected_title: studioTitle });
});
$("studio-clean").addEventListener("click", () => {
  studioScript.lines.forEach((line, index) => {
    if (line.text.trim() !== studioCleaned[index]) line.text = studioCleaned[index];
  });
  renderStudioLines();
  checkStudioHealth();
});
$("studio-push").addEventListener("click", pushStudioScript);

$("nav-director").addEventListener("click", () => showWorkspace(true));
$("nav-production").addEventListener("click", () => showWorkspace(false));
$("nav-settings").addEventListener("click", () => {
  if (busy || renderBusy) message("navigation-message", "正在处理当前项目，请稍后再切换。");
  else if ($("preferences").hidden) openPreferences();
});
for (const tab of directorTabs) {
  tab.addEventListener("click", () => showWorkspace(true, tab.dataset.directorPanel));
}
for (const [control, navigate] of productionRoutes) {
  control.addEventListener("click", () => {
    showWorkspace(false);
    if (!$(control.getAttribute("aria-controls")).hidden) {
      message("navigation-message");
      return;
    }
    const guide = stageGuide(control);
    if (guide || busy || renderBusy || (control.id === "nav-review" && (reviewSaving || revisionSending))) {
      message("navigation-message", guide || "正在处理当前项目，请稍后再切换。");
      $("navigation-message").scrollIntoView({ block: "start" });
      return;
    }
    navigate();
  });
}
$("trend-form").addEventListener("submit", event => {
  event.preventDefault();
  loadTrends(true);
});
$("trend-settings-toggle").addEventListener("click", event => {
  const form = $("trend-form");
  form.hidden = !form.hidden;
  event.currentTarget.setAttribute("aria-expanded", String(!form.hidden));
  if (!form.hidden) $("trend-keywords").focus();
});
for (const [id, featured] of [["trend-featured", true], ["trend-all", false]]) {
  $(id).addEventListener("click", () => {
    featuredTrends = featured;
    renderTrends();
  });
}
for (const id of ["trend-source", "trend-emotion"]) $(id).addEventListener("change", renderTrends);
$("trend-capture").addEventListener("submit", async event => {
  event.preventDefault();
  const input = $("trend-note");
  const save = event.currentTarget.querySelector("button");
  if (save.disabled) return;
  const text = input.value.trim();
  if (!text) {
    message("trend-note-message", "先写下灵感再保存。", true);
    input.focus();
    return;
  }
  save.disabled = true;
  message("trend-note-message");
  try {
    await request(`${directorPath}/inspirations`, "POST", { text });
    if (input.value.trim() === text) input.value = "";
    message("trend-note-message", "已存入灵感本。");
    loadInspirations();
  } catch (error) {
    message("trend-note-message", error.message, true);
  } finally {
    save.disabled = false;
  }
});
$("inspiration-text").addEventListener("input", event => {
  clearTimeout(inspirationTimer);
  if (!event.target.value) resetInspiration();
  else if (event.target.value.trim() && !event.isComposing) {
    message("inspiration-save-message", "停笔后自动保存");
    inspirationTimer = setTimeout(saveInspiration, 600);
  }
});
$("inspiration-text").addEventListener("blur", () => {
  clearTimeout(inspirationTimer);
  saveInspiration();
});
$("inspiration-next").addEventListener("click", async () => {
  clearTimeout(inspirationTimer);
  const input = $("inspiration-text");
  const text = input.value;
  const draft = inspirationDraft;
  if (await saveInspiration() && draft === inspirationDraft && input.value === text) resetInspiration();
  input.focus();
});
$("inspiration-tag").addEventListener("change", loadInspirations);
async function analyzeBreakdown(fields, control, source = fields) {
  if (control.disabled) return;
  const version = ++breakdownRunVersion;
  control.disabled = true;
  message("breakdown-message", "正在拆解…");
  try {
    const item = await request(`${directorPath}/breakdowns/analyze`, "POST", fields);
    if (fields.save) loadBreakdowns();
    if (version !== breakdownRunVersion) return;
    showBreakdown(item, source);
    message("breakdown-message", fields.save ? "已保存到历史记录。" : "拆解完成。");
    focusBreakdownResult();
  } catch (error) {
    if (version === breakdownRunVersion) message("breakdown-message", error.message, true);
  } finally {
    control.disabled = false;
  }
}
$("breakdown-form").addEventListener("submit", event => {
  event.preventDefault();
  const fields = Object.fromEntries(new FormData(event.currentTarget));
  fields.save = fields.save === "on";
  analyzeBreakdown(fields, $("breakdown-run"));
});
$("breakdown-form").addEventListener("invalid", event => {
  const details = event.target.closest("details");
  if (details) details.open = true;
}, true);
$("health-form").addEventListener("submit", event => {
  event.preventDefault();
  checkHealthNow(true);
});
$("health-text").addEventListener("input", () => checkHealthNow());
$("health-mode").addEventListener("change", () => checkHealthNow());
$("health-replace").addEventListener("click", () => {
  const input = $("health-text");
  input.value = cleanedScript;
  input.focus();
  checkHealthNow(true);
});
$("health-to-studio").addEventListener("click", importHealthScript);

async function refreshDouyinCliStatus() {
  const el = $("pref-douyin-cli-state");
  if (!el) return;
  try {
    const status = await request("/api/douyin/official/status");
    el.textContent = status.message || (status.installed ? "已安装" : "未安装");
  } catch (error) {
    el.textContent = error.message || "检测官方 CLI 状态失败。";
  }
}

async function beginDouyinQr(force = false) {
  const dialog = $("douyin-qr-dialog");
  const img = $("douyin-qr-img");
  const expiry = $("douyin-qr-expiry");
  if (!dialog.open) dialog.showModal();
  img.hidden = true;
  expiry.hidden = true;
  message("douyin-qr-message", "正在向抖音官方 CLI 请求登录二维码…");
  $("douyin-qr-complete").disabled = true;
  $("douyin-qr-refresh").disabled = true;
  try {
    const result = await request("/api/douyin/official/login/begin", "POST", { force });
    message("douyin-qr-message", result.message || "");
    if (result.status === "authorized") {
      refreshDouyinCliStatus();
      return;
    }
    if (result.qr_url) {
      img.src = result.qr_url;
      img.hidden = false;
    }
    if (result.expires_at) {
      expiry.textContent = `二维码有效期至 ${result.expires_at}`;
      expiry.hidden = false;
    }
    $("douyin-qr-complete").disabled = false;
  } catch (error) {
    message("douyin-qr-message", error.message, true);
  } finally {
    $("douyin-qr-refresh").disabled = false;
  }
}

async function completeDouyinQr() {
  $("douyin-qr-complete").disabled = true;
  message("douyin-qr-message", "正在核对抖音授权结果…");
  try {
    const result = await request("/api/douyin/official/login/complete", "POST", {});
    message("douyin-qr-message", result.message || "", result.status === "failed");
    if (result.status === "authorized") {
      $("douyin-qr-img").hidden = true;
      refreshDouyinCliStatus();
      setTimeout(() => { if ($("douyin-qr-dialog").open) $("douyin-qr-dialog").close(); }, 900);
    } else {
      $("douyin-qr-complete").disabled = false;
    }
  } catch (error) {
    message("douyin-qr-message", error.message, true);
    $("douyin-qr-complete").disabled = false;
  }
}

async function loadOfficialDouyinVideos(refresh = false) {
  const dialog = $("douyin-videos-dialog");
  if (!dialog.open) dialog.showModal();
  $("douyin-videos-refresh").disabled = true;
  $("douyin-videos-login").hidden = true;
  message("douyin-videos-message", refresh ? "正在同步抖音作品…" : "正在读取抖音作品…");
  try {
    const data = await request(`/api/douyin/official/videos${refresh ? "?refresh=1" : ""}`);
    message("douyin-videos-message", data.message || "", !data.installed);
    $("douyin-videos-login").hidden = !data.installed || Boolean(data.logged_in);
    directorList("douyin-videos-list", data.videos || [], item => {
      const card = node("li", "director-card");
      const meta = `播放 ${item.play_count || 0} · 点赞 ${item.digg_count || 0} · 评论 ${item.comment_count || 0}`;
      const actions = node("div", "director-actions");
      actions.append(
        button("拿去写续集", "button primary small", () => {
          dialog.close();
          startStudio(item.title, `延续这条已发布抖音作品的热度与观点：${item.title}`);
        }),
        button("去拆解", "button secondary small", () => {
          dialog.close();
          showWorkspace(true, "breakdown");
          const form = $("breakdown-form");
          form.elements.namedItem("text").value = item.title;
          if (item.share_url) form.elements.namedItem("source_url").value = item.share_url;
        })
      );
      card.append(node("h3", "", item.title), node("p", "muted", meta), actions);
      return card;
    }, data.logged_in ? "暂无可展示的已发布作品。" : "扫码授权后，你已发布的抖音作品会显示在这里。");
  } catch (error) {
    message("douyin-videos-message", error.message, true);
  } finally {
    $("douyin-videos-refresh").disabled = false;
  }
}

if ($("pref-tikhub-clear")) {
  $("pref-tikhub-clear").addEventListener("click", () => {
    $("pref-tikhub-key").value = "";
    clearTikHub = Boolean(preferences && preferences.has_tikhub_key);
    paintKeyState();
    message("test-tikhub-message");
    message("settings-message");
  });
}
if ($("douyin-qr-open")) $("douyin-qr-open").addEventListener("click", () => beginDouyinQr(false));
if ($("douyin-qr-refresh")) $("douyin-qr-refresh").addEventListener("click", () => beginDouyinQr(true));
if ($("douyin-qr-complete")) $("douyin-qr-complete").addEventListener("click", completeDouyinQr);
if ($("douyin-my-videos-open")) $("douyin-my-videos-open").addEventListener("click", () => loadOfficialDouyinVideos(false));
if ($("douyin-videos-refresh")) $("douyin-videos-refresh").addEventListener("click", () => loadOfficialDouyinVideos(true));
if ($("douyin-videos-login")) {
  $("douyin-videos-login").addEventListener("click", () => {
    $("douyin-videos-dialog").close();
    beginDouyinQr(false);
  });
}
if ($("douyin-share-form")) {
  $("douyin-share-form").addEventListener("submit", async event => {
    event.preventDefault();
    const input = $("douyin-share-url");
    const run = $("douyin-share-run");
    const shareUrl = input.value.trim();
    if (!shareUrl) {
      message("douyin-share-message", "请先粘贴抖音分享口令或视频链接。", true);
      return;
    }
    run.disabled = true;
    message("douyin-share-message", "正在通过 TikHub 解析抖音作品并拆解结构…");
    try {
      const result = await request("/api/douyin/tikhub/analyze", "POST", { share_url: shareUrl, save: true });
      const meta = result.douyin_meta || {};
      const stats = meta.stats || {};
      const summary = [
        meta.author ? `作者 ${meta.author}` : "",
        meta.duration_sec ? `时长 ${meta.duration_sec} 秒` : "",
        `点赞 ${stats.digg_count || 0}`,
        `评论 ${stats.comment_count || 0}`,
        `转发 ${stats.share_count || 0}`
      ].filter(Boolean).join(" · ");
      message("douyin-share-message", summary ? `解析成功：${summary}` : "抖音作品解析并拆解完成。");
      showBreakdown(result);
      loadBreakdowns();
      focusBreakdownResult();
    } catch (error) {
      message("douyin-share-message", error.message, true);
    } finally {
      run.disabled = false;
    }
  });
}

async function refreshOpencliStatus() {
  const target = $("opencli-status-text");
  if (!target) return;
  target.textContent = "正在检测 OpenCLI 状态…";
  try {
    const info = await request("/api/opencli/status");
    if (!info.installed) {
      target.textContent = "未安装 @jackwener/opencli（可点「一键更新到最新版」安装）";
    } else {
      const daemon = info.daemon_running ? "守护进程正常" : "守护进程未启动";
      const ext = info.extension_connected ? "Chrome 扩展已连接" : "Chrome 扩展未连接（需加载 Browser Bridge）";
      target.textContent = `已安装 v${info.version || "未知"} · ${daemon} · ${ext}`;
    }
    if (info.issues?.length) {
      message("opencli-settings-message", info.issues[0], !info.extension_connected);
    } else {
      message("opencli-settings-message", "OpenCLI 运行与浏览器连接正常，可直接在「今日热点」搜全平台爆款。");
    }
  } catch (error) {
    target.textContent = "检测失败";
    message("opencli-settings-message", error.message, true);
  }
}

async function runOpencliUpdate(execute) {
  const btn = $(execute ? "opencli-upgrade" : "opencli-check-update");
  if (btn) btn.disabled = true;
  message("opencli-settings-message", execute ? "正在更新 @jackwener/opencli 到最新版…" : "正在检查 npm 最新版本…");
  try {
    const res = await request("/api/opencli/update", "POST", { execute });
    message("opencli-settings-message", res.message || "检查完成。");
    if (execute) await refreshOpencliStatus();
  } catch (error) {
    message("opencli-settings-message", error.message, true);
  } finally {
    if (btn) btn.disabled = false;
  }
}

$("opencli-refresh")?.addEventListener("click", refreshOpencliStatus);
$("opencli-check-update")?.addEventListener("click", () => runOpencliUpdate(false));
$("opencli-upgrade")?.addEventListener("click", () => runOpencliUpdate(true));

if ($("opencli-search-form")) {
  $("opencli-search-form").addEventListener("submit", async event => {
    event.preventDefault();
    const platform = $("opencli-platform").value;
    const query = $("opencli-query").value.trim();
    const run = $("opencli-search-run");
    const list = $("opencli-results");
    run.disabled = true;
    message("opencli-search-message", `正在通过 OpenCLI 只读查询 ${$("opencli-platform").selectedOptions[0]?.text || platform}…`);
    try {
      const res = await request("/api/opencli/search", "POST", { platform, query, limit: 12 });
      const items = res.items || [];
      list.hidden = !items.length;
      if (!items.length) {
        message("opencli-search-message", "没有查到匹配内容，可以换个关键词试试。");
        list.replaceChildren();
        return;
      }
      message("opencli-search-message", `已获取 ${res.platform_name} ${items.length} 条${res.mode === "search" ? "搜索结果" : "热门内容"}。`);
      list.replaceChildren(...items.map(item => {
        const li = node("li", "director-item");
        const meta = [item.platform_name, item.author, item.metrics].filter(Boolean).join(" · ");
        const head = node("div", "director-item-head");
        const titleEl = node("strong", "", item.title);
        head.append(titleEl);
        const sub = node("p", "muted", [meta, item.summary].filter(Boolean).join(" — "));
        const actions = node("div", "actions");
        const writeBtn = button("拿去开写", "button secondary small", () => {
          startStudio(item.title, item.summary || "", "hubo_explainer");
        });
        const dissectBtn = button("送去拆解", "button secondary small", () => {
          showWorkspace(true, "breakdown");
          if ($("breakdown-text")) {
            $("breakdown-text").value = [item.title, item.summary, item.url].filter(Boolean).join("\n");
          }
        });
        const saveBtn = button("存进灵感", "button secondary small", async () => {
          try {
            await request("/api/director/ideas", "POST", {
              title: item.title,
              note: [meta, item.summary, item.url].filter(Boolean).join("\n"),
              source_url: item.url || "",
              tags: [item.platform_name, "OpenCLI"],
            });
            saveBtn.textContent = "已存灵感";
            saveBtn.disabled = true;
          } catch (err) {
            message("opencli-search-message", err.message, true);
          }
        });
        actions.append(writeBtn, dissectBtn, saveBtn);
        if (item.url) {
          const link = node("a", "link-button", "原帖");
          link.href = item.url;
          link.target = "_blank";
          link.rel = "noopener noreferrer";
          actions.append(link);
        }
        li.append(head, sub, actions);
        return li;
      }));
    } catch (error) {
      message("opencli-search-message", error.message, true);
    } finally {
      run.disabled = false;
    }
  });
}

function toLocalIsoWithOffset(localDatetimeValue) {
  if (!localDatetimeValue) return "";
  const dt = new Date(localDatetimeValue);
  if (Number.isNaN(dt.getTime())) return localDatetimeValue;
  const pad = n => String(Math.abs(Math.trunc(n))).padStart(2, "0");
  const tzMin = -dt.getTimezoneOffset();
  const sign = tzMin >= 0 ? "+" : "-";
  const hh = pad(tzMin / 60);
  const mm = pad(tzMin % 60);
  return `${dt.getFullYear()}-${pad(dt.getMonth() + 1)}-${pad(dt.getDate())}T${pad(dt.getHours())}:${pad(dt.getMinutes())}:00${sign}${hh}:${mm}`;
}

function prefillOpencliPublish(forceRefresh = false) {
  const card = $("opencli-direct-publish");
  if (!card || !project) return;
  card.hidden = !!project.sample;
  if (project.sample) return;
  const changedProject = forceRefresh || card.dataset.projectId !== project.id;
  if (changedProject) {
    card.dataset.projectId = project.id;
    $("opencli-douyin-form")?.reset();
    $("opencli-xhs-form")?.reset();
    if ($("opencli-dy-schedule")) $("opencli-dy-schedule").disabled = false;
    if ($("opencli-dy-submit")) $("opencli-dy-submit").textContent = "一键分发到抖音";
  }
  const kit = project.publish_kit || {};
  const repurposeXhs = project.repurpose?.xiaohongshu || {};
  const dyTitle = $("opencli-dy-title");
  const dyCaption = $("opencli-dy-caption");
  const xhsTitle = $("opencli-xhs-title");
  const xhsContent = $("opencli-xhs-content");
  const xhsTopics = $("opencli-xhs-topics");
  const bestTitle = (kit.publish_titles && kit.publish_titles[0]) || project.title || "";
  if (dyTitle && (changedProject || !dyTitle.value.trim())) dyTitle.value = bestTitle.slice(0, 30);
  if (dyCaption && (changedProject || !dyCaption.value.trim())) {
    dyCaption.value = (kit.copy_ready_text || (kit.hashtags ? kit.hashtags.join(" ") : "") || "").slice(0, 1000);
  }
  if (xhsTitle && (changedProject || !xhsTitle.value.trim())) {
    xhsTitle.value = ((repurposeXhs.title || bestTitle) || "").slice(0, 20);
  }
  if (xhsContent && (changedProject || !xhsContent.value.trim())) {
    const fallbackLines = (project.lines || []).map(l => l.text).filter(Boolean).join("\n");
    xhsContent.value = (repurposeXhs.body || kit.copy_ready_text || fallbackLines).slice(0, 1000);
  }
  if (xhsTopics && (changedProject || !xhsTopics.value.trim())) {
    const tags = repurposeXhs.tags || kit.hashtags || [];
    if (Array.isArray(tags) && tags.length) {
      xhsTopics.value = tags.map(t => String(t).replace(/^#/, "")).join(", ");
    }
  }
  const dySubmit = $("opencli-dy-submit");
  if (dySubmit) dySubmit.disabled = !hasDelivery();
  message("opencli-dy-message", "");
  message("opencli-xhs-message", "");
}

$("opencli-dy-mode")?.addEventListener("change", () => {
  const isDraft = $("opencli-dy-mode").value === "draft";
  if ($("opencli-dy-schedule")) $("opencli-dy-schedule").disabled = isDraft;
  if ($("opencli-dy-submit")) {
    $("opencli-dy-submit").textContent = isDraft ? "上传并存至抖音草稿箱" : "一键分发到抖音";
  }
});

$("opencli-douyin-form")?.addEventListener("submit", async event => {
  event.preventDefault();
  if (!project || project.sample) return;
  const mode = $("opencli-dy-mode").value;
  const title = $("opencli-dy-title").value.trim();
  const caption = $("opencli-dy-caption").value.trim();
  const rawSched = $("opencli-dy-schedule").value.trim();
  const schedule_at = mode === "schedule" ? toLocalIsoWithOffset(rawSched) : "";
  const visibility = $("opencli-dy-visibility").value;
  const use_cover = $("opencli-dy-cover").checked;
  const actionLabel = mode === "schedule"
    ? `提交抖音定时自动发布（${schedule_at || "约 2 小时 15 分钟后自动发出，无需进草稿箱"}）`
    : "上传并保存到抖音创作者中心草稿箱";
  if (!window.confirm(`确认将当前成片「${title}」${actionLabel}吗？`)) return;
  const btn = $("opencli-dy-submit");
  btn.disabled = true;
  message("opencli-dy-message", "正在通过 OpenCLI 上传视频与封面到抖音创作者中心，请保持 Chrome 开着…");
  try {
    const res = await request("/api/opencli/publish/douyin", "POST", {
      project_id: project.id,
      title,
      caption,
      mode,
      schedule_at,
      visibility,
      use_cover,
    });
    message("opencli-dy-message", res.message || "抖音分发任务已提交。");
  } catch (error) {
    message("opencli-dy-message", error.message, true);
  } finally {
    btn.disabled = !hasDelivery();
  }
});

$("opencli-xhs-form")?.addEventListener("submit", async event => {
  event.preventDefault();
  if (!project || project.sample) return;
  const title = $("opencli-xhs-title").value.trim();
  const content = $("opencli-xhs-content").value.trim();
  const topics = $("opencli-xhs-topics").value.trim();
  const draft = $("opencli-xhs-draft").checked;
  const actionLabel = draft ? "保存到小红书草稿箱" : "直接公开发布到小红书";
  if (!window.confirm(`确认将图文笔记「${title}」${actionLabel}吗？`)) return;
  const btn = $("opencli-xhs-submit");
  btn.disabled = true;
  message("opencli-xhs-message", draft ? "正在通过 OpenCLI 保存小红书草稿…" : "正在通过 OpenCLI 发布到小红书，请保持 Chrome 开着…");
  try {
    const res = await request("/api/opencli/publish/xiaohongshu", "POST", {
      project_id: project.id,
      title,
      content,
      topics,
      draft,
    });
    message("opencli-xhs-message", res.message || "小红书图文已提交。");
  } catch (error) {
    message("opencli-xhs-message", error.message, true);
  } finally {
    btn.disabled = false;
  }
});

installTheme();
skinCards();
loadSkinCatalog();
loadLobby();
loadTracks();
readPreferences().then(config => {
  preferences ??= config;
  applyDefaults(preferences);
}).catch(() => { /* The settings page offers a retry. */ });
