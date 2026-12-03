import {setupTemplateEditor} from "./template-editor.js";
import {recorderMeter} from "./recorder-meter.js";

const $ = id => document.getElementById(id);
const meter = recorderMeter($("waveform"), $("elapsed"));
const el = (tag, text, cls) => {
  const n = document.createElement(tag);
  if (text !== undefined) n.textContent = text;
  if (cls) n.className = cls;
  return n;
};
const clickable = (text, handler) => {
  const b = el("button", text);
  b.onclick = () => run(handler);
  return b;
};
let config, draft, mode = "", editor = null, track = null;
let ws = null, connecting = null, recording = false, stopping = false, busyTurn = false;
let tailTimer = 0, settleTimer = 0, tailSent = false;
let context = null, stream = null, processor = null, source = null, silence = null;
let busySave = false, micRequest = 0, historyEntries = [], recent = [], noticeTimer = 0;
const deletedDrafts = new Set();
try { recent = JSON.parse(localStorage.getItem("form-recent") || "[]"); } catch {}
const templates = () => config.templates;
const template = () => draft?.template || templates().find(t => t.id === draft?.templateId);
const currentVersion = t => t?.custom ? templates().find(x => x.family === t.family) : t;
const titleOf = id => templates().find(t => t.id === id)?.title || "自动识别草稿";
const baseUrl = () => "/api/drafts/" + draft.draftId;
const msg = text => {
  $("notice").textContent = text;
  clearTimeout(noticeTimer);
  noticeTimer = setTimeout(() => $("notice").textContent = "", 6500);
};
async function run(fn) {
  try { return await fn(); } catch (e) { msg(e.message || String(e)); }
}
async function api(path, body) {
  const options = body === undefined ? {} : {method:"POST", headers:{"Content-Type":"application/json"}, body:JSON.stringify(body)};
  const response = await fetch(path, options);
  const data = await response.json();
  if (!response.ok) throw Object.assign(new Error(data.detail || "请求失败"), {status:response.status});
  return data;
}
function removeButton(label, remove, onError = msg) {
  const button = el("button", "×", "remove-entry");
  button.type = "button";
  button.title = label;
  button.setAttribute("aria-label", label);
  button.onclick = async () => {
    button.disabled = true;
    try { await remove(); }
    catch (error) { await onError(error.message); }
    finally { button.disabled = false; }
  };
  return button;
}
function setDraftMenu(open) {
  $("draft-list").hidden = !open;
  $("drafts").setAttribute("aria-expanded", String(open));
}
function renderRecent() {
  localStorage.setItem("form-recent", JSON.stringify(recent));
  const titles = recent.map(x => x.name || x.title || titleOf(x.template));
  const unique = new Set(), duplicates = new Set();
  for (const title of titles) {
    if (unique.has(title)) duplicates.add(title);
    unique.add(title);
  }
  $("draft-list").replaceChildren(...recent.map((x, index) => {
    const title = titles[index];
    const name = duplicates.has(title) ? title + " · " + x.id.slice(0,4) : title;
    const row = el("div", undefined, "entry-actions");
    const open = clickable(name, async () => {
      setDraftMenu(false);
      $("drafts").focus();
      if (x.id !== draft.draftId) await selectMode(x.mode, false, x);
    });
    open.className = "draft-entry";
    open.title = name;
    if (x.id === draft?.draftId) {
      open.setAttribute("aria-current", "true");
      $("draft-name").textContent = name;
      $("drafts").setAttribute("aria-label", "打开草稿列表，当前草稿：" + name);
    }
    row.append(open, removeButton("删除草稿「" + name + "」", () => removeDraft(x.id)));
    return row;
  }));
}
function remember() {
  const item = {id:draft.draftId, template:draft.templateId, title:template()?.title, name:draft.name, mode};
  if ($("draft-list").childElementCount && Object.keys(item).every(k => item[k] === recent[0]?.[k])) return;
  recent = [item, ...recent.filter(x => x.id !== item.id)].slice(0, 60);
  renderRecent();
}
async function restoreRecent() {
  for (const item of [...recent]) {
    try {
      const next = await api("/api/drafts/" + item.id);
      mode = item.mode;
      paint(next);
      return;
    } catch (error) {
      if (error.status !== 404) throw error;
      recent = recent.filter(x => x.id !== item.id);
    }
  }
  mode = "";
  paint(await api("/api/drafts", {templateId:null}));
}
async function removeDraft(id) {
  await api("/api/drafts/" + id + "/delete", {});
  deletedDrafts.add(id);
  recent = recent.filter(x => x.id !== id);
  if (id === draft.draftId) {
    endSession();
    editor = null;
    clearLog();
    setDraftMenu(false);
    localStorage.setItem("form-recent", JSON.stringify(recent));
    await restoreRecent();
    renderRecent();
    $("drafts").focus();
  } else {
    renderRecent();
    if (!$("draft-list").hidden) $("draft-list").querySelector(".draft-entry")?.focus();
  }
  msg("已删除草稿。");
}
function paint(d, changed = []) {
  if (deletedDrafts.has(d.draftId)) return;
  draft = d;
  remember();
  syncModeSelection();
  const t = template();
  const latest = currentVersion(t);
  $("edit-template").hidden = !latest?.custom;
  $("sheet-title").textContent = d.name || t?.title || "等待识别表单";
  let sheetLabel = "表单预览";
  if (d.name) {
    let state = "草稿";
    if (d.savedRevision != null) state = d.savedRevision === d.revision ? "已保存" : "有新修改";
    sheetLabel = t.title + " · " + state;
  }
  $("sheet-label").textContent = sheetLabel;
  if (t?.custom && !latest) $("sheet-label").textContent += " · 模板已删除";
  for (const id of ["edit", "meter-wrap", "history", "actions"]) $(id).hidden = !t;
  $("empty-preview").hidden = Boolean(t);
  $("change-key").hidden = !t || Boolean(editor) || !changed.length;
  const q = $("question");
  q.hidden = !draft.pending;
  q.replaceChildren();
  if (draft.pending) {
    q.append(el("span", draft.pending.question));
    q.append(clickable("取消本次追问", () => action("dismiss")));
  }
  if (!t) {
    $("fields").replaceChildren();
    return;
  }
  const req = t.fields.filter(f => f.required);
  const filled = req.filter(f => draft.values[f.id] != null).length;
  $("state").textContent = d.status === "submitted" ? "已确认提交" : filled === req.length ? "待确认提交" : "等待补充信息";
  $("progress").textContent = req.length ? filled + " / " + req.length + " 项必填已完成" : "所有字段均为选填";
  $("fill").style.width = (req.length ? filled / req.length * 100 : 100) + "%";
  $("edit").textContent = editor ? "保存编辑" : "编辑字段";
  $("submit").disabled = d.status === "submitted" && !editor;
  if (!editor || !$("fields").querySelector(".field-input")) {
    $("fields").replaceChildren(fieldTable(t, d, Boolean(editor), changed));
  }
  const list = $("history-list");
  list.replaceChildren();
  const undone = new Set(d.history.map(x => x.undoOf));
  for (const r of [...d.history].reverse()) {
    const row = el("div", undefined, "history-row");
    const text = el("div");
    text.append(el("small", {voice:"语音",manual:"手动",undo:"撤销"}[r.source]));
    for (const c of r.changes) {
      const label = t.fields.find(f => f.id === c.field)?.label || c.field;
      text.append(el("div", label + "：" + (c.before ?? "空") + " → " + (c.after ?? "空")));
    }
    row.append(text);
    if (r.source !== "undo" && !undone.has(r.revision)) row.append(clickable("撤销", () => action("undo", {target:r.revision})));
    list.append(row);
  }
  if (!d.history.length) list.append(el("small", "尚无字段修改。"));
}
function fieldTable(t, d, editing = false, changed = []) {
  const table = el("div", undefined, "field-table");
  for (const f of t.fields) {
    const row = el("div", undefined, "row" + (changed.includes(f.id) ? " changed" : ""));
    const label = el(editing ? "label" : "div", f.label, "label");
    if (f.required) label.append(el("i","*"));
    const value = d.values[f.id];
    const cell = el("div", undefined, "value");
    if (editing) {
      const input = el(f.type === "multiline" ? "textarea" : "input");
      input.id = "field-" + f.id;
      label.htmlFor = input.id;
      input.dataset.field = f.id;
      input.className = "field-input";
      if (f.required) input.setAttribute("aria-required", "true");
      if (f.type === "multiline") input.rows = 2;
      if (f.type === "date") input.type = "date";
      if (f.type === "time_or_period") input.placeholder = "例如：下午或 14:30";
      if (["money","integer"].includes(f.type)) input.inputMode = "decimal";
      input.value = value ?? "";
      cell.append(input);
    } else {
      cell.textContent = value === null ? "待填写" : String(value) + (f.type === "money" ? " 元" : "");
      if (value === null) cell.classList.add("empty");
    }
    row.append(label, cell); table.append(row);
  }
  return table;
}
async function saveEdits(name = null) {
  const named = name !== null;
  if (!editor && !named) return;
  if (busySave) throw new Error("正在保存本次编辑。");
  const patch = {};
  for (const input of $("fields").querySelectorAll(".field-input")) {
    const k = input.dataset.field;
    if (input.value !== String(editor.values[k] ?? "")) patch[k] = input.value;
  }
  if (!Object.keys(patch).length && !named) { editor = null; paint(draft); return; }
  busySave = true;
  try {
    const body = {revision:editor?.revision ?? draft.revision, values:patch};
    if (named) body.name = name;
    const d = await api(baseUrl() + (named ? "/save" : "/edit"), body);
    editor = null;
    paint(d.revision >= draft.revision ? d : draft, Object.keys(patch));
    sync();
  } catch (e) {
    if (e.status === 409) {
      const latest = await api(baseUrl());
      if (!editor) { paint(latest); throw e; }
      editor = {revision:latest.revision, values:{...latest.values}};
      draft = latest;
      $("fields").replaceChildren(fieldTable(template(), latest, true));
      for (const [k,v] of Object.entries(patch)) $("field-"+k).value = v;
      throw new Error("草稿有较新的修改。已保留你的输入，核对后可再次保存。");
    }
    throw e;
  } finally { busySave = false; }
}
const sync = () => { if (ws?.readyState === WebSocket.OPEN) ws.send(JSON.stringify({type:"sync"})); };
async function action(name, extra = {}) {
  await saveEdits();
  try {
    const d = await api(baseUrl()+"/"+name, {revision:draft.revision,...extra});
    if (name === "select") mode = d.templateId;
    paint(d); sync(); return d;
  } catch (e) {
    if (e.status === 409) paint(await api(baseUrl()));
    throw e;
  }
}
async function download(kind) {
  await saveEdits();
  await downloadSnapshot(kind, draft.draftId, draft.revision, draft.name || template()?.title);
}
async function downloadSnapshot(kind, id, revision, title) {
  const res = await fetch("/api/drafts/"+id+"/export/"+kind+"?revision="+revision);
  if (!res.ok) throw new Error((await res.json()).detail);
  const link = document.createElement("a");
  link.href = URL.createObjectURL(await res.blob());
  const filename = res.headers.get("Content-Disposition")?.match(/filename\*=UTF-8''(.+)/i);
  link.download = filename ? decodeURIComponent(filename[1]) : title+"."+kind;
  document.body.append(link); link.click(); link.remove();
  setTimeout(() => URL.revokeObjectURL(link.href), 30000);
  msg("已导出 " + kind.toUpperCase());
}
function log(text, speaker, key = "") {
  const entry = key && historyEntries.find(x => x.key === key);
  if (entry) entry.text = text;
  else historyEntries.push({text,speaker,key});
  historyEntries = historyEntries.slice(-40);
  const nodes = historyEntries.map(x => {
    const p = el("div", undefined, "entry"); p.append(el("small", x.speaker), document.createTextNode(x.text)); return p;
  });
  $("transcript").replaceChildren(...nodes);
  $("transcript").scrollTop = $("transcript").scrollHeight;
}
function clearLog() {
  historyEntries = [];
  $("transcript").replaceChildren(el("p", "开始录音后，这里会显示你的口述内容。", "empty"));
}
async function selectMode(id, forceNew = false, existing = null) {
  await saveEdits();
  if (!forceNew && !existing && draft && id === mode && (draft.templateId || !id)) return;
  if (!forceNew && !existing && draft && !draft.templateId && id) {
    await action("select", {templateId:id});
    if (draft.pending) await textTurn("我选择"+titleOf(id)+"。请结合之前口述和待确认内容填写。");
    return;
  }
  endSession();
  const previous = existing || (!forceNew && recent.find(x => x.mode === id));
  const d = previous ? await api("/api/drafts/"+previous.id) : await api("/api/drafts", {templateId:id || null});
  mode = existing ? existing.mode : id; editor = null; clearLog(); paint(d);
}
function visual(status, hint) {
  $("live").textContent = status;
  $("voice-hint").textContent = hint;
  $("record").textContent = stopping ? "正在处理…" : recording ? "停止录音" : "开始录音";
  $("record").disabled = stopping;
  document.querySelector(".voice").classList.toggle("recording", recording);
}
function idle() { visual("麦克风待机", "可连续口述，也可以直接更正字段。"); }
async function connection() {
  if (connecting) return connecting;
  if (ws?.readyState === WebSocket.OPEN) return ws;
  config = await api("/api/config");
  renderModes();
  paint(draft);
  $("config-note").hidden = config.voiceConfigured;
  if (!config.voiceConfigured) throw new Error($("config-note").textContent);
  if (connecting) return connecting;
  const socket = new WebSocket((location.protocol === "https:" ? "wss://" : "ws://")+location.host+"/api/voice/"+draft.draftId);
  ws = socket;
  connecting = new Promise((resolve,reject) => {
    let ready = false, failure = "";
    const timer = setTimeout(() => { failure = "语音连接超时，请稍后重试。"; socket.close(); }, 22000);
    socket.onmessage = e => {
      if (ws !== socket) return;
      const m = JSON.parse(e.data);
      if (m.type === "ready") { clearTimeout(timer); ready = true; resolve(socket); }
      if (m.type === "error") { failure = m.text; busyTurn = false; msg(m.text); log(m.text,"系统"); }
      if (m.type === "hearing") {
        busyTurn = true;
        clearTimeout(settleTimer);
        if (stopping) armStopTimeout(12000);
        else visual("正在听写", "说完一句后，系统会更新对应字段。");
      }
      if (m.type === "transcript") log(m.text,"你",m.item);
      if (m.type === "message") log(m.text,"助手");
      if (m.type === "draft") {
        if (m.draft.draftId !== draft.draftId || m.draft.revision < draft.revision) return;
        const last = m.draft.history.at(-1);
        paint(m.draft, last?.changes.map(x => x.field) || []);
        if (m.draft.pending) log(m.draft.pending.question,"助手");
      }
      if (m.type === "turn_end" || m.type === "speech_progress") {
        busyTurn = Boolean(m.pending);
        if (stopping) { finishWhenSettled(); return; }
        if (busyTurn) return;
        if (recording) visual("录音中", "可继续补充，也可以说出要更正的字段。");
        else idle();
      }
    };
    socket.onerror = () => { failure ||= "连接失败，请确认本地服务和网络状态。"; };
    socket.onclose = () => {
      clearTimeout(timer);
      if (!ready) reject(new Error(failure || "语音连接已关闭。"));
      if (ws !== socket) return;
      const interrupted = recording || busyTurn;
      endSession();
      if (interrupted) msg(failure || "连接已断开，已填内容已保存。请重新开始并重说最后一句。");
    };
  });
  try { return await connecting; } finally { if (socket === ws) connecting = null; }
}
function releaseAudio() {
  stream?.getTracks().forEach(t => t.stop());
  source?.disconnect(); processor?.disconnect(); silence?.disconnect();
  if (context && context.state !== "closed") context.close().catch(()=>{});
  stream = context = processor = source = silence = null;
}
function endSession() {
  micRequest++;
  clearTimeout(track); track = null;
  clearTimeout(settleTimer); tailSent = false;
  clearInterval(tailTimer);
  releaseAudio();
  meter.reset();
  const old = ws; ws = null; connecting = null;
  if (old && old.readyState < WebSocket.CLOSING) old.close();
  recording = stopping = busyTurn = false; idle();
}
async function startMic() {
  if (recording) { stopMic(); return; }
  if (!navigator.mediaDevices?.getUserMedia) throw new Error("请在 localhost 或 HTTPS 页面使用麦克风。");
  $("record").disabled = true;
  const ticket = ++micRequest;
  try {
    visual("正在连接", "连接后请允许浏览器使用麦克风。"); $("record").disabled = true;
    const socket = await connection();
    if (ticket !== micRequest) return;
    const acquired = await navigator.mediaDevices.getUserMedia({audio:{channelCount:1,echoCancellation:true,noiseSuppression:true}});
    if (ticket !== micRequest) { acquired.getTracks().forEach(t=>t.stop()); return; }
    stream = acquired;
    context = new AudioContext({sampleRate:16000});
    await context.audioWorklet.addModule("/pcm.js");
    if (ticket !== micRequest) return;
    await context.resume();
    source = context.createMediaStreamSource(stream); processor = new AudioWorkletNode(context,"form-pcm");
    silence = context.createGain(); silence.gain.value = 0;
    processor.port.onmessage = e => {
      if (socket.readyState !== WebSocket.OPEN) return;
      if (e.data === "flushed") {
        // Send trailing silence so the last utterance can finish after the microphone stops.
        const quiet = new Int16Array(1600).buffer;
        let frames = 0;
        clearInterval(tailTimer);
        tailTimer = setInterval(() => {
          if (!stopping || socket !== ws || socket.readyState !== WebSocket.OPEN) {
            clearInterval(tailTimer);
            return;
          }
          socket.send(quiet);
          frames++;
          if (frames === 36) {
            clearInterval(tailTimer);
            tailSent = true;
            finishWhenSettled();
          }
        }, 100);
      } else {
        socket.send(e.data);
        if (recording) meter.update(e.data, context.sampleRate);
      }
    };
    source.connect(processor).connect(silence).connect(context.destination);
    recording = true; visual("录音中", "说完一句后，系统会更新对应字段。");
  } catch(e) {
    endSession();
    if (e.name === "NotAllowedError") throw new Error("麦克风权限未开启，请在浏览器地址栏允许访问。");
    throw e;
  }
}
function finishWhenSettled() {
  clearTimeout(settleTimer);
  if (stopping && tailSent && !busyTurn) {
    // Allow the last frames on the socket to trigger a speech-start notification.
    settleTimer = setTimeout(endSession, 800);
  }
}
function armStopTimeout(milliseconds) {
  clearTimeout(track);
  track = setTimeout(() => {
    if (busyTurn) msg("本轮识别等待超时，已写入的字段已保存。");
    endSession();
  }, milliseconds);
}
function stopMic() {
  if (!recording || stopping) return;
  stopping = true; recording = false;
  source?.disconnect(); stream?.getTracks().forEach(t=>t.stop());
  processor?.port.postMessage("flush");
  visual("正在结束录音", "正在填写最后一句口述的内容。");
  armStopTimeout(15000);
}
async function textTurn(value) {
  if (busyTurn) throw new Error("请等当前语句处理完毕后再发送。");
  await saveEdits();
  const socket = await connection();
  busyTurn = true; socket.send(JSON.stringify({type:"text",text:value})); log(value,"你");
}

function setupSavedForms() {
  const saveDialog = $("save-dialog"), library = $("library");
  const nameInput = $("form-name"), search = $("search-name");
  const formatDate = new Intl.DateTimeFormat("zh-CN", {dateStyle:"medium", timeStyle:"medium"});
  let request = 0, selected = null;

  $("save-named").onclick = () => {
    nameInput.value = draft.name || "";
    $("save-error").textContent = "";
    saveDialog.showModal();
    nameInput.focus(); nameInput.select();
  };
  $("cancel-save").onclick = () => saveDialog.close();
  $("name-form").onsubmit = async event => {
    event.preventDefault();
    $("save-error").textContent = "";
    $("confirm-save").disabled = true;
    try {
      await saveEdits(nameInput.value.trim());
      saveDialog.close();
      msg("已保存，可在历史记录中查找。");
    } catch (error) {
      $("save-error").textContent = error.message;
    } finally { $("confirm-save").disabled = false; }
  };

  async function showSaved(row) {
    const ticket = ++request;
    const d = await api("/api/drafts/" + row.draftId + "/revisions/" + row.savedRevision);
    if (!library.open || ticket !== request) return;
    selected = row;
    $("saved-title").textContent = d.name;
    const savedTemplate = d.template || templates().find(t => t.id === d.templateId);
    $("saved-meta").textContent = savedTemplate.title + " · 保存于 " + formatDate.format(new Date(row.savedAt));
    $("saved-fields").replaceChildren(fieldTable(savedTemplate, d));
    $("resume-saved").hidden = !row.hasDraft;
    $("saved-exports").hidden = Boolean(row.hasDraft);
    $("library-search").hidden = true;
    $("library-detail").hidden = false;
    $("back-to-results").focus();
  }

  async function searchSaved() {
    const ticket = ++request, q = search.value.trim();
    const list = $("saved-list");
    $("library-error").textContent = "";
    list.setAttribute("aria-busy", "true");
    try {
      const rows = await api("/api/saved-forms?q=" + encodeURIComponent(q));
      if (!library.open || ticket !== request) return;
      list.replaceChildren();
      if (!rows.length) list.append(el("p", q ? "没有找到名称匹配的表单。" : "还没有保存的表单。", "empty"));
      for (const row of rows) {
        const button = el("button", undefined, "saved-entry");
        const info = el("span");
        info.append(el("strong", row.name), el("small", (row.templateTitle || titleOf(row.templateId)) + " · " + formatDate.format(new Date(row.savedAt))));
        button.append(info, el("small", "查看"));
        button.onclick = () => showSaved(row).catch(error => { $("library-error").textContent = error.message; });
        const entry = el("div", undefined, "entry-actions");
        const remove = removeButton("删除历史记录「" + row.name + "」", async () => {
          const result = await api("/api/saved-forms/" + row.draftId + "/" + row.savedRevision + "/delete", {});
          const updated = result.draft;
          if (updated && updated.draftId === draft.draftId && updated.revision >= draft.revision) {
            if (editor?.revision === updated.revision - 1) editor.revision = updated.revision;
            paint(updated);
            sync();
          }
          if (library.open && !$("library-search").hidden) {
            const index = Array.from(list.children).indexOf(entry);
            await searchSaved();
            if (document.activeElement === document.body || document.activeElement === library) {
              (list.children[Math.min(index, list.children.length - 1)]?.querySelector("button") || search).focus();
            }
          }
        }, async message => {
          await searchSaved();
          $("library-error").textContent = message;
        });
        entry.append(button, remove);
        list.append(entry);
      }
    } catch (error) {
      if (ticket === request) { list.replaceChildren(); $("library-error").textContent = error.message; }
    } finally { if (ticket === request) list.removeAttribute("aria-busy"); }
  }

  function showList() {
    selected = null;
    $("library-search").hidden = false;
    $("library-detail").hidden = true;
    search.focus();
    searchSaved();
  }
  $("open-library").onclick = () => { search.value = ""; library.showModal(); showList(); };
  $("close-library").onclick = () => library.close();
  library.onclose = () => { request++; };
  $("back-to-results").onclick = showList;
  search.oninput = searchSaved;
  for (const button of $("saved-exports").querySelectorAll("button")) {
    button.onclick = () => downloadSnapshot(button.textContent.toLowerCase(), selected.draftId,
      selected.savedRevision, selected.name).catch(error => { $("library-error").textContent = error.message; });
  }
  $("resume-saved").onclick = async () => {
    if (!selected) return;
    const row = selected;
    const previous = recent.find(x => x.id === row.draftId) || {id:row.draftId, mode:row.templateId};
    try {
      await selectMode(previous.mode, false, previous);
      library.close();
    } catch (error) { $("library-error").textContent = error.message; }
  };
}

function renderModes() {
  const menu = $("modes");
  const builtin = el("optgroup"), custom = el("optgroup");
  builtin.label = "内置表单";
  custom.label = "我的模板";
  for (const t of templates()) {
    const group = t.custom ? custom : builtin;
    group.append(new Option(t.title, t.id));
  }
  menu.replaceChildren(new Option("自动识别", ""), builtin);
  if (custom.childElementCount) menu.append(custom);
  syncModeSelection();
}

function syncModeSelection() {
  const menu = $("modes");
  const historical = $("historical-mode");
  if (historical && historical.value !== mode) historical.remove();
  menu.value = mode;
  if (menu.selectedIndex < 0 && draft?.template) {
    const t = draft.template;
    const suffix = currentVersion(t) ? "" : "（已删除）";
    const option = new Option(t.title + suffix, mode);
    option.id = "historical-mode";
    option.hidden = option.disabled = true;
    menu.add(option);
    menu.value = mode;
  }
}

async function init() {
  const compact = window.matchMedia("(max-width: 730px)");
  const layoutSupplement = () => { $("supplement").open = !compact.matches; };
  layoutSupplement();
  compact.addEventListener("change", layoutSupplement);
  config = await api("/api/config");
  renderModes();
  $("config-note").hidden = config.voiceConfigured;
  await restoreRecent();
  const menu = $("modes");
  $("choose-type").onclick = () => {
    menu.focus();
    menu.showPicker?.();
  };
  menu.disabled = false;
  menu.onchange = () => run(async () => {
    const target = menu.value;
    const hadFocus = document.activeElement === menu;
    menu.disabled = true;
    try { await selectMode(target); }
    finally {
      syncModeSelection();
      menu.disabled = false;
      if (hadFocus && document.activeElement === document.body) menu.focus({preventScroll:true});
    }
  });
  setupSavedForms();
  const openTemplate = setupTemplateEditor({
    fieldTypes:config.fieldTypes,
    save:async (original, body) => {
      await saveEdits();
      const path = original ? "/api/templates/" + original.id + "/revise" : "/api/templates";
      const definition = await api(path, body);
      config.templates = [...templates().filter(t => t.family !== definition.family), definition];
      renderModes();
      return definition;
    },
    use:async definition => {
      if (draft.templateId !== definition.id) await selectMode(definition.id, true);
      msg("模板已保存，可在“表单类型”的“我的模板”中选择。");
    },
    remove:async original => {
      await api("/api/templates/" + original.id + "/delete", {});
      config.templates = templates().filter(t => t.family !== original.family);
      renderModes();
      paint(draft);
      msg("已删除“" + original.title + "”。");
    },
    onError:msg
  });
  $("new-template").onclick = () => openTemplate();
  $("edit-template").onclick = () => run(async () => {
    config = await api("/api/config");
    renderModes();
    paint(draft);
    const latest = currentVersion(template());
    if (latest?.custom) openTemplate(latest);
    else msg("这个模板已删除，当前草稿仍可继续填写。");
  });
  $("edit").onclick = () => run(async () => {
    if (editor) return saveEdits();
    editor = {revision:draft.revision, values:{...draft.values}}; paint(draft);
    document.querySelector(".field-input")?.focus();
  });
  $("new").onclick = () => run(()=>selectMode(mode && template()?.custom ? (currentVersion(template())?.id || "") : mode,true));
  $("drafts").onclick = () => setDraftMenu($("draft-list").hidden);
  document.addEventListener("click", event => {
    if (!event.composedPath().includes($("draft-menu"))) setDraftMenu(false);
  });
  $("draft-menu").addEventListener("focusout", event => {
    if (event.relatedTarget && !$("draft-menu").contains(event.relatedTarget)) setDraftMenu(false);
  });
  $("draft-menu").addEventListener("keydown", event => {
    if (event.key === "Escape" && !$("draft-list").hidden) {
      setDraftMenu(false);
      $("drafts").focus();
    }
  });
  for (const b of document.querySelectorAll("[data-format]")) b.onclick = () => run(()=>download(b.dataset.format));
  $("record").onclick = () => run(startMic);
  $("submit").onclick = () => run(async()=>{ await action("submit"); msg("表单已确认提交并保存到本机。"); });
  $("text-form").onsubmit = e => { e.preventDefault(); run(async()=>{
    const value = $("utterance").value.trim(); if (!value) return;
    await textTurn(value); $("utterance").value="";
  }); };
}
run(init);
