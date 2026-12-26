const API = "/api";
let token = localStorage.getItem("bb_token");

function esc(value) {
  return String(value ?? "").replace(/[&<>"']/g, function (c) {
    return ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[c];
  });
}

function toast(msg, cls) {
  const t = document.getElementById("toast");
  t.textContent = msg;
  t.className = "toast show " + (cls || "");
  setTimeout(function () { t.classList.remove("show"); }, 2600);
}

async function api(path, opts) {
  opts = opts || {};
  const headers = Object.assign({ "Content-Type": "application/json" }, opts.headers || {});
  if (token) headers.Authorization = "Bearer " + token;
  const res = await fetch(API + path, Object.assign({ method: "GET" }, opts, { headers }));
  if (res.status === 401) {
    token = null;
    localStorage.removeItem("bb_token");
    showLogin();
    throw new Error("未登录或会话过期");
  }
  const text = await res.text();
  let body = {};
  try { body = text ? JSON.parse(text) : {}; } catch (e) { body = { detail: text }; }
  if (!res.ok) throw new Error(body.detail || res.statusText || "请求失败");
  return body;
}

function showLogin() {
  document.getElementById("loginPage").classList.remove("hidden");
  document.getElementById("dashboard").classList.add("hidden");
}

function showDashboard() {
  document.getElementById("loginPage").classList.add("hidden");
  document.getElementById("dashboard").classList.remove("hidden");
  switchView(document.querySelector("#nav a.active")?.dataset?.view || "dash");
}

document.getElementById("togglePass").addEventListener("click", function () {
  const input = document.getElementById("lgPass");
  const btn = document.getElementById("togglePass");
  if (input.type === "password") {
    input.type = "text";
    btn.textContent = "🙈";
    btn.title = "隐藏密码";
  } else {
    input.type = "password";
    btn.textContent = "👁";
    btn.title = "显示密码";
  }
});

document.getElementById("loginForm").addEventListener("submit", async function (e) {
  e.preventDefault();
  const hint = document.getElementById("lgHint");
  hint.textContent = "登录中...";
  hint.className = "hint";
  try {
    const data = await api("/login", {
      method: "POST",
      body: JSON.stringify({ username: document.getElementById("lgUser").value.trim(), password: document.getElementById("lgPass").value }),
    });
    token = data.token;
    localStorage.setItem("bb_token", token);
    showDashboard();
  } catch (err) {
    hint.textContent = err.message;
    hint.className = "hint err";
  }
});

document.getElementById("logoutBtn").addEventListener("click", function () {
  token = null;
  localStorage.removeItem("bb_token");
  showLogin();
});

document.getElementById("nav").addEventListener("click", function (e) {
  const a = e.target.closest("a[data-view]");
  if (a) switchView(a.dataset.view);
});

function switchView(name) {
  document.querySelectorAll("#nav a").forEach(function (a) { a.classList.toggle("active", a.dataset.view === name); });
  document.querySelectorAll(".view").forEach(function (v) { v.classList.toggle("active", v.id === "view-" + name); });
  const titles = {
    dash: ["概览", "账户与签到状态"],
    accounts: ["账户列表", "按渠道分开管理账户与 Key"],
    ledger: ["积分流水", "每个账户什么时候入账、什么时候消耗"],
    voice: ["音色工坊", "上传音频或视频克隆声音，或按描述生成新音色"],
    relay: ["API 中转", "本地把 base_url 指到这里，鉴权照旧用该账户的 Key"],
    keys: ["中转密钥", "本后台发出去的 Key：限定渠道、模型和额度"],
    servers: ["服务器管理", "别的服务器上的后台，这边只放入口，点一下带着票跳过去"],
    logs: ["签到日志", "最近签到记录"],
    backup: ["数据备份", "账户与签到数据定期快照到对象存储，重启后自动回灌"],
  };
  document.getElementById("viewTitle").textContent = titles[name]?.[0] || "概览";
  document.getElementById("viewSub").textContent = titles[name]?.[1] || "";
  if (name === "dash") loadStats();
  if (name === "accounts") loadAccounts();
  if (name === "ledger") loadLedger();
  if (name === "logs") loadLogs();
  if (name === "relay") loadRelayDefaults();
  if (name === "keys") loadKeys();
  if (name === "servers") loadConsoles();
  if (name === "voice") loadVoiceWorkbench();
  if (name === "backup") loadBackup();
}

async function loadStats() {
  try {
    const stats = await api("/stats");
    document.getElementById("statCards").innerHTML =
      `<div class="card"><div class="label"><span class="icon blue">♟</span>总账户数</div><div class="value">${Number(stats.account_count || 0)}</div><div class="foot">已配置账户</div></div>` +
      `<div class="card"><div class="label"><span class="icon green">★</span>总积分</div><div class="value">${Number(stats.total_credits || 0).toLocaleString()}</div><div class="foot">所有账户当前积分合计</div></div>` +
      `<div class="card"><div class="label"><span class="icon yellow">✓</span>今日签到</div><div class="value">${Number(stats.today_checkins || 0)}</div><div class="foot">今日成功签到次数</div></div>`;
  } catch (err) {
    toast(err.message, "err");
  }
}

function statusTag(status) {
  const map = { connected: "正常", partial: "部分可用", failed: "异常", pending_login: "待登录", unchecked: "未验证" };
  const cls = status === "connected" ? "success" : status === "failed" ? "danger" : "warning";
  return `<span class="tag ${cls}">${esc(map[status] || status || "未验证")}</span>`;
}

let relayItems = [];

// Which channel the table is showing. The tabs above it are built from whatever
// platforms actually have a row, so adding a site adds a tab by itself.
let channel = localStorage.getItem("bb_channel") || "all";

// A relay-only row is an upstream we forward to, not an account we sign in to, so
// it has no credits, no daily reward and no login button.
const PLATFORM_LABELS = { breezeblue: "BreezeBlue", tokenharbor: "Token Harbor", custom: "自定义上游" };
const CHANNEL_URLS = { tokenharbor: "https://tokenharbor.ai/v1" };

// Keys this back office issues itself: a channel list, a model list, and ceilings.
let keyItems = [];
let keyPresets = [];
let keyCatalog = [];

function fmtNum(n) { return Number(n || 0).toLocaleString(); }

function quotaText(k) {
  const bits = [];
  if (k.daily_token_limit) bits.push(`${fmtNum(k.daily_token_limit)} Token/日`);
  if (k.weekly_token_limit) bits.push(`${fmtNum(k.weekly_token_limit)} Token/周`);
  if (k.daily_request_limit) bits.push(`${fmtNum(k.daily_request_limit)} 次/日`);
  return bits.length ? bits.join("，") : "不限量";
}

function modelKind(m) {
  const id = String(m.model_id || m.id || "").toLowerCase();
  if (m.voice_type || /tts|voice|speech|audio/.test(id)) return "语音";
  if (/image|photo|dall/.test(id)) return "图片";
  if (/video/.test(id)) return "视频";
  if (/embed/.test(id)) return "向量";
  return "文本";
}

// The model list a channel chooser should offer: id first, because that is what the
// caller has to type, with the kind and the channel it came from underneath.
function keyModelsFor(platforms) {
  const out = [];
  (keyCatalog || []).forEach(function (a) {
    const p = a.platform || "breezeblue";
    if (platforms.length && platforms.indexOf(p) < 0) return;
    (a.models || []).forEach(function (m) {
      const id = m.model_id || m.id;
      if (id && !out.some(function (x) { return x[0] === id; })) {
        out.push([id, id, modelKind(m) + " · " + (PLATFORM_LABELS[p] || p)]);
      }
    });
  });
  return out;
}

function renderChecks(boxId, items) {
  const box = document.getElementById(boxId);
  if (!box) return;
  box.innerHTML = items.length
    ? items.map(function (c) {
        return `<label class='check-card'><input type='checkbox' value='${esc(c[0])}'><span>${esc(c[1])}</span>`
          + (c[2] ? `<small>${esc(c[2])}</small>` : "") + "</label>";
      }).join("")
    : "<div class='pick-empty'>这里还没有可选的渠道或模型</div>";
}

function pickedIds(boxId) {
  return [].map.call(document.querySelectorAll("#" + boxId + " input:checked"), function (b) { return b.value; });
}

function pickSet(boxId, on) {
  document.querySelectorAll("#" + boxId + " input").forEach(function (b) { b.checked = on; });
  if (boxId === "keyChannelBox") refillKeyModels();
}

function renderKeyTable() {
  const head = ["名称", "限定渠道", "限定模型", "额度", "RPM", "今日", "本周", "状态", "操作"];
  const el = document.getElementById("keyTable");
  if (!keyItems.length) {
    el.innerHTML = `<tr><td colspan='${head.length}' style='text-align:center;color:var(--muted);padding:30px'>还没有中转 Key</td></tr>`;
    return;
  }
  // A key with no channel list is free to roam, so it belongs under every tab.
  const rows = keyItems.filter(function (k) {
    return channel === "all" || !(k.platforms || []).length
      || (k.platforms || []).indexOf(channel) >= 0;
  });
  if (!rows.length) {
    el.innerHTML = `<tr><td colspan='${head.length}' style='text-align:center;color:var(--muted);padding:30px'>这个渠道下还没有中转 Key</td></tr>`;
    return;
  }
  let html = "<thead><tr>" + head.map(function (h) { return `<th>${h}</th>`; }).join("") + "</tr></thead><tbody>";
  for (const k of rows) {
    const chans = (k.platforms || []).map(function (p) { return PLATFORM_LABELS[p] || p; }).join("、") || "全部渠道";
    const models = k.allowed_models || [];
    const modelText = models.length
      ? `<span title="${esc(models.join(", "))}">${esc(models[0])}${models.length > 1 ? ` 等 ${models.length} 个` : ""}</span>`
      : "全部模型";
    const u = k.usage || {};
    html += `<tr><td><div>${esc(k.name)}</div><small style='color:var(--muted)'>${esc(k.key_masked || "")}</small></td>`
      + `<td>${esc(chans)}</td><td>${modelText}</td><td>${esc(quotaText(k))}</td>`
      + `<td>${k.rpm_limit ? esc(String(k.rpm_limit)) + "/分" : "不限"}</td>`
      + `<td>${fmtNum(u.today_requests)} 次<br><small style='color:var(--muted)'>${fmtNum(u.today_tokens)} Token</small></td>`
      + `<td>${fmtNum(u.week_requests)} 次<br><small style='color:var(--muted)'>${fmtNum(u.week_tokens)} Token</small></td>`
      + `<td>${k.enabled ? '<span class="tag success">启用</span>' : '<span class="tag">停用</span>'}</td>`
      + `<td style='white-space:nowrap'><button class='btn ghost small' onclick='toggleKey(${k.id}, ${k.enabled ? 0 : 1})'>${k.enabled ? "停用" : "启用"}</button>`
      + ` <button class='btn ghost small' onclick='showKeyFull(${k.id})'>看 Key</button>`
      + ` <button class='btn danger small' onclick='deleteKey(${k.id})'>删</button></td></tr>`;
  }
  el.innerHTML = html + "</tbody>";
}

async function loadKeys() {
  try {
    document.getElementById("keyBase").textContent = location.origin + "/v1";
    const data = await api("/relay-keys");
    keyItems = data.items || [];
    keyPresets = data.presets || [];
    keyCatalog = await api("/accounts?catalog=1");
    renderKeyTable();
  } catch (err) {
    toast(err.message, "err");
  }
}

function showKeyFull(id) {
  const k = keyItems.find(function (x) { return x.id === id; }) || {};
  toast("历史 Key 只能看到打码的：" + (k.key_masked || ""), "");
}

async function toggleKey(id, on) {
  try {
    await api(`/relay-keys/${id}`, { method: "PUT", body: JSON.stringify({ enabled: !!on }) });
    toast(on ? "已启用" : "已停用", "ok");
    loadKeys();
  } catch (err) { toast(err.message, "err"); }
}

async function deleteKey(id) {
  if (!confirm("确定删除这把 Key？用它发的请求会立刻失效。")) return;
  try {
    await api(`/relay-keys/${id}`, { method: "DELETE" });
    toast("已删除", "ok");
    loadKeys();
  } catch (err) { toast(err.message, "err"); }
}

function showAddKeyModal() {
  // Inside a channel tab the channel is already chosen, so the form stops asking again.
  const scoped = channel !== "all" ? channel : "";
  const channels = Object.keys(PLATFORM_LABELS).filter(function (p) {
    return keyCatalog.some(function (a) { return (a.platform || "breezeblue") === p; });
  });
  const modal = document.getElementById("modal");
  modal.classList.remove("hidden");
  const box = document.getElementById("modalBox");
  box.classList.add("wide");
  box.innerHTML =
    "<h3>新建中转 Key</h3>" +
    "<form id='addKeyForm'>" +
    "<label><span>名称</span><input id='keyName' placeholder='给这把 Key 起个名字'></label>" +
    `<div class='pick'${scoped ? " hidden" : ""}>` +
    "<div class='pick-bar'><span>可用渠道</span><i class='tools'>" +
    "<button type='button' onclick=\"pickSet('keyChannelBox', true)\">全选</button>" +
    "<button type='button' onclick=\"pickSet('keyChannelBox', false)\">清空</button></i></div>" +
    "<div class='pick-hint'>不勾选就是全部渠道都能用。</div>" +
    "<div class='pick-box' id='keyChannelBox'></div></div>" +
    "<div class='pick'>" +
    "<div class='pick-bar'><span>指定模型</span><i class='tools'>" +
    "<button type='button' onclick=\"pickSet('keyModelBox', true)\">全选</button>" +
    "<button type='button' onclick=\"pickSet('keyModelBox', false)\">清空</button></i></div>" +
    "<div class='pick-hint'>不勾选就是所选渠道内的全部模型，勾选后只开放对应模型。</div>" +
    "<div class='pick-box' id='keyModelBox'></div></div>" +
    "<label><span>额度预设</span><select id='keyPreset'></select></label>" +
    "<div class='hint' id='keyPresetHint'></div>" +
    "<div style='display:grid;gap:12px;grid-template-columns:repeat(auto-fit,minmax(150px,1fr))'>" +
    "<label style='display:block'><span>每日请求数</span><input id='keyReq' type='number' value='0'></label>" +
    "<label style='display:block'><span>每日 Token</span><input id='keyTok' type='number' value='0'></label>" +
    "<label style='display:block'><span>每分钟请求</span><input id='keyRpm' type='number' value='0'></label>" +
    "</div>" +
    "<div class='actions'><button class='btn ghost' type='button' onclick='closeModal()'>取消</button>" +
    " <button class='btn primary' type='submit'>建 Key</button></div>" +
    "</form>";
  fillSelect("keyPreset", [["custom", "自定义"]].concat(keyPresets.map(function (p) { return [p.id, p.label]; })), "自定义");
  refillKeyPreset();
  renderChecks("keyChannelBox", channels.map(function (p) { return [p, PLATFORM_LABELS[p] || p, ""]; }));
  document.querySelectorAll("#keyChannelBox input").forEach(function (b) { b.checked = b.value === scoped; });
  // Checking a channel is what narrows the model list below it.
  document.querySelectorAll("#keyChannelBox input").forEach(function (b) { b.addEventListener("change", refillKeyModels); });
  refillKeyModels();
  document.getElementById("keyPreset").addEventListener("change", refillKeyPreset);
  document.getElementById("addKeyForm").addEventListener("submit", async function (e) {
    e.preventDefault();
    try {
      const res = await api("/relay-keys", {
        method: "POST",
        body: JSON.stringify({
          name: document.getElementById("keyName").value.trim(),
          platforms: pickedIds("keyChannelBox"),
          allowed_models: pickedIds("keyModelBox"),
          quota_preset: document.getElementById("keyPreset").value,
          rpm_limit: Number(document.getElementById("keyRpm").value || 0),
          daily_request_limit: Number(document.getElementById("keyReq").value || 0),
          daily_token_limit: Number(document.getElementById("keyTok").value || 0),
        }),
      });
      closeModal();
      showCreatedKey(res);
      loadKeys();
    } catch (err) { toast(err.message, "err"); }
  });
}

function refillKeyModels() {
  // Checking a channel narrows the model list to that channel, and any model that
  // leaves the list stops being part of the key's scope.
  const on = pickedIds("keyChannelBox");
  const had = pickedIds("keyModelBox");
  renderChecks("keyModelBox", keyModelsFor(on));
  document.querySelectorAll("#keyModelBox input").forEach(function (b) { b.checked = had.indexOf(b.value) >= 0; });
}

function refillKeyPreset() {
  const sel = document.getElementById("keyPreset");
  const preset = keyPresets.find(function (p) { return p.id === sel.value; });
  document.getElementById("keyPresetHint").textContent = preset
    ? `不填就是这套：${preset.limits[0] ? fmtNum(preset.limits[0]) + " Token/日" : "Token 不限"}，${preset.limits[2] ? fmtNum(preset.limits[2]) + " 次/日" : "次数不限"}。填了数字以你填的为准。`
    : "自己定上限，0 就是不限。";
}

function showCreatedKey(res) {
  const modal = document.getElementById("modal");
  modal.classList.remove("hidden");
  const it = res.item || {};
  document.getElementById("modalBox").innerHTML =
    "<h3>Key 建好了，只显示这一次</h3>" +
    `<label><span>Key</span><input id='newKeyValue' value="${esc(res.key || "")}" readonly></label>` +
    `<label><span>base_url</span><input value="${esc(res.base_url || (location.origin + '/v1'))}" readonly></label>` +
    `<p style='color:var(--muted);font-size:12.5px'>渠道 ${esc((it.platforms || []).map(function (p) { return PLATFORM_LABELS[p] || p; }).join("、") || "全部")} · 模型 ${(it.allowed_models || []).length ? (it.allowed_models.length + " 个") : "全部"} · 额度 ${esc(quotaText(it))}</p>` +
    "<div class='actions'><button class='btn ghost' onclick='closeModal()'>关闭</button>" +
    " <button class='btn primary' onclick=\"copyText(document.getElementById('newKeyValue').value, 'Key 已复制')\">复制</button></div>";
}

function platformTag(a) {
  const label = PLATFORM_LABELS[a.platform] || a.platform || "";
  if (!a.relay_only || channel === (a.platform || "breezeblue")) return "";
  return ` <span class="tag">${esc(label)}</span>`;
}

function renderChannels() {
  const counts = {};
  relayItems.forEach(function (a) { const p = a.platform || "breezeblue"; counts[p] = (counts[p] || 0) + 1; });
  const tabs = [["all", "全部", relayItems.length]].concat(Object.keys(PLATFORM_LABELS)
    .filter(function (p) { return counts[p]; })
    .map(function (p) { return [p, PLATFORM_LABELS[p], counts[p]]; }));
  document.getElementById("channelTabs").innerHTML = tabs.map(function (t) {
    return `<button class="seg${channel === t[0] ? " active" : ""}" onclick="setChannel('${t[0]}')">${esc(t[1])}<b>${t[2]}</b></button>`;
  }).join("");
  const one = channel !== "all" && channel !== "breezeblue";
  document.getElementById("addAccountBtn2").textContent = one ? "+ 添加 Key" : "+ 添加账户";
  document.getElementById("accountsPanelTitle").textContent = channel === "all" ? "账户列表" : PLATFORM_LABELS[channel];
}

function setChannel(name) {
  channel = name;
  localStorage.setItem("bb_channel", name);
  renderChannels();
  // The bar filters whatever you are looking at, not just the account table.
  const active = document.querySelector("#nav a.active");
  const view = active ? active.dataset.view : "accounts";
  if (view === "relay") loadRelayDefaults();
  else if (view === "keys") loadKeys();
  else loadAccounts();
}

function inChannel(a) {
  return channel === "all" || (a.platform || "breezeblue") === channel;
}

async function loadAccounts() {
  try {
    relayItems = await api("/accounts");
    renderChannels();
      const rows = relayItems.filter(inChannel);
    // A single relay channel has nothing to sign in to, so those columns drop out.
    const wide = channel === "all" || channel === "breezeblue";
    const head = ["ID", wide ? "账户" : "上游", "状态"]
      .concat(wide ? ["积分", "今日签到"] : [])
      .concat([wide ? "API Key" : "Key", wide ? "可调用目录" : "可中转模型", "操作"]);
    if (!rows.length) {
      document.getElementById("accountTable").innerHTML = `<tr><td colspan='${head.length}' style='text-align:center;color:var(--muted);padding:30px'>这个渠道还没有添加${wide ? "账户" : "上游"}</td></tr>`;
      return;
    }
    let html = "<thead><tr>" + head.map(function (h) { return `<th>${h}</th>`; }).join("") + "</tr></thead><tbody>";
    for (const a of rows) {
      const relay = !!a.relay_only;
      const checkin = a.checked_in_today ? '<span class="tag success">已签到</span>' : '<span class="tag danger">未签到</span>';
      const key = a.has_api_key ? `<span title="${esc(a.api_key_masked)}">${esc(a.api_key_masked || "已创建")}</span>` : "<span style='color:var(--muted)'>未创建</span>";
      const catalog = (a.model_count || a.voice_count)
        ? `<span title="模型 ${a.model_count} 个 / 音色 ${a.voice_count} 个">模型 ${a.model_count} · 音色 ${a.voice_count}</span>`
        : "<span style='color:var(--muted)'>未同步</span>";
      const who = relay
        ? `<div>${esc(a.label || "")}</div><small style='color:var(--muted)'>${esc(a.base_url || "")}</small>`
        : `<div>${esc(a.email)}</div><small style='color:var(--muted)'>${esc(a.label || "")}</small>`;
      const na = "<span style='color:var(--muted)'>不适用</span>";
      const tools = [
        relay ? "" : `<button class='btn ghost small' onclick='loginAccount(${a.id})'>登录</button>`,
        relay ? "" : `<button class='btn ghost small' onclick='checkinAccount(${a.id})'>签到</button>`,
        relay ? "" : `<button class='btn ghost small' onclick='createKey(${a.id})'>Key</button>`,
        `<button class='btn ghost small' onclick='syncAccount(${a.id})'>同步</button>`,
        `<button class='btn ghost small' onclick='useRelay(${a.id})'>中转</button>`,
        `<button class='btn danger small' onclick='deleteAccount(${a.id})'>删</button>`,
      ].join(" ");
      const cells = [a.id, `${who}${platformTag(a)}`, statusTag(a.status)];
      if (wide) cells.push(relay ? na : Number(a.credits || 0).toLocaleString(), relay ? na : checkin);
      cells.push(key, relay ? `模型 ${a.model_count} 个` : catalog, `<span style='white-space:nowrap'>${tools}</span>`);
      html += `<tr>${cells.map(function (c) { return `<td>${c}</td>`; }).join("")}</tr>`;
    }
    document.getElementById("accountTable").innerHTML = html + "</tbody>";
  } catch (err) {
    toast(err.message, "err");
  }
}

async function loginAccount(id) {
  try {
    await api(`/accounts/${id}/login`, { method: "POST", body: "{}" });
    toast("账户登录成功", "ok");
    loadAccounts();
  } catch (err) {
    toast(err.message, "err");
  }
}

async function checkinAccount(id) {
  try {
    const result = await api(`/accounts/${id}/checkin`, { method: "POST", body: "{}" });
    const earned = Number(result.credits_earned || 0);
    // The upstream still reports the reward it paid earlier; do not present that as
    // a fresh win when the day was already claimed.
    if (result.already_claimed) {
      toast(`今日已签到，当前积分 ${Number(result.credits || 0).toLocaleString()}`, "");
    } else {
      toast(`签到成功，获得 ${earned} 积分，当前积分 ${Number(result.credits || 0).toLocaleString()}`, "ok");
    }
    loadAccounts();
  } catch (err) {
    toast(err.message, "err");
  }
}

async function syncAccount(id) {
  try {
    const res = await api(`/accounts/${id}/sync`, { method: "POST", body: "{}" });
    toast(`同步成功，当前积分 ${Number(res.item?.credits || 0).toLocaleString()}`, "ok");
    loadAccounts();
  } catch (err) {
    toast(err.message, "err");
  }
}

async function deleteAccount(id) {
  if (!confirm("确定删除这个账户？")) return;
  try {
    await api(`/accounts/${id}`, { method: "DELETE" });
    toast("账户已删除", "ok");
    loadAccounts();
  } catch (err) {
    toast(err.message, "err");
  }
}

async function createKey(id) {
  try {
    const res = await api(`/accounts/${id}/keys`, { method: "POST", body: JSON.stringify({ name: "BreezeBlue Manager" }) });
    showKeyModal(res.api_key || "", res.item || {});
    toast(res.created ? "API Key 已创建并保存" : "已存在 API Key", "ok");
    loadAccounts();
  } catch (err) {
    toast(err.message, "err");
  }
}

function showKeyModal(fullKey, item) {
  const modal = document.getElementById("modal");
  modal.classList.remove("hidden");
  document.getElementById("modalBox").innerHTML =
    "<h3>API Key</h3>" +
    `<p>账户：${esc(item.email || "")}</p>` +
    (fullKey
      ? `<label><span>一次性密钥</span><input id='fullKeyInput' value="${esc(fullKey)}" readonly></label><div class='actions'><button class='btn ghost' onclick='closeModal()'>关闭</button> <button class='btn primary' onclick='copyFullKey()'>复制</button></div>`
      : `<p>密钥已保存，平台显示：${esc(item.api_key_masked || "已创建")}</p><p style='color:var(--muted)'>BreezeBlue 只在创建时返回一次性密钥，历史密钥无法再次读取。</p><div class='actions'><button class='btn primary' onclick='closeModal()'>关闭</button></div>`);
}

// Clipboard with a fall-back: http and older webviews refuse the async API.
async function copyText(text, okMessage) {
  try {
    await navigator.clipboard.writeText(text);
  } catch (e) {
    const box = document.createElement("textarea");
    box.value = text;
    document.body.appendChild(box);
    box.select();
    document.execCommand("copy");
    box.remove();
  }
  toast(okMessage || "已复制", "ok");
}
async function copyFullKey() {
  const input = document.getElementById("fullKeyInput");
  try {
    await navigator.clipboard.writeText(input.value);
    toast("已复制", "ok");
  } catch (e) {
    input.select();
    document.execCommand("copy");
    toast("已复制", "ok");
  }
}

function showAddAccountModal() {
  const modal = document.getElementById("modal");
  modal.classList.remove("hidden");
  const box = document.getElementById("modalBox");
  box.innerHTML =
    "<h3>添加" + (channel === "all" ? "账户" : PLATFORM_LABELS[channel]) + "</h3>" +
    "<form id='addAccountForm'>" +
    "<label id='addKindWrap'><span>类型</span><select id='addKind'><option value='breezeblue'>BreezeBlue 账户（要登录签到）</option><option value='relay'>只中转的上游（地址 + Key）</option></select></label>" +
    "<label><span>名称/备注</span><input name='label' placeholder='可选'></label>" +
    "<label class='only-breeze'><span>邮箱</span><input name='email'></label>" +
    "<label class='only-breeze'><span>密码</span><input name='password' type='password'></label>" +
    "<label class='only-breeze'><span>自动签到</span><input name='auto_checkin' type='checkbox' checked></label>" +
    `<label class='only-relay' style='display:none'><span>上游地址</span><input name='base_url' placeholder='https://上游地址/v1'></label>` +
    "<label class='only-relay' style='display:none'><span>上游 Key</span><input name='api_key' type='password' placeholder='只浏览目录可留空'></label>" +
    "<div class='actions'><button class='btn ghost' type='button' onclick='closeModal()'>取消</button> <button class='btn primary' type='submit'>添加</button></div>" +
    "</form>";
  const form = document.getElementById("addAccountForm");
  const kindSel = document.getElementById("addKind");
  // Inside one channel the channel already is the type, and the address is settled,
  // so a Key is usually all there is left to paste.
  const sameChannel = relayItems.find(function (a) { return (a.platform || "breezeblue") === channel; });
  if (channel !== "all") {
    kindSel.value = channel === "breezeblue" ? "breezeblue" : "relay";
    if (sameChannel) form.base_url.value = sameChannel.base_url || "";
    else if (CHANNEL_URLS[channel]) form.base_url.value = CHANNEL_URLS[channel];
  }
  // A hidden input that is still "required" blocks submit, so required travels with
  // whichever type is showing.
  function syncKind() {
    const breeze = kindSel.value !== "relay";
    form.querySelectorAll(".only-breeze, .only-relay").forEach(function (el) {
      el.style.display = (el.classList.contains("only-breeze") === breeze) ? "" : "none";
    });
    form.querySelectorAll("[required]").forEach(function (el) { el.required = false; });
    if (breeze) { form.email.required = true; form.password.required = true; }
    document.getElementById("addKindWrap").style.display = channel === "all" ? "" : "none";
  }
  kindSel.addEventListener("change", syncKind);
  syncKind();
  form.addEventListener("submit", async function (e) {
    e.preventDefault();
    try {
      const relay = kindSel.value === "relay";
      await api("/accounts", {
        method: "POST",
        body: JSON.stringify(relay
          ? { label: form.label.value.trim(), base_url: form.base_url.value.trim(), api_key: form.api_key.value.trim() }
          : { label: form.label.value.trim(), email: form.email.value.trim(), password: form.password.value, auto_checkin: form.auto_checkin.checked }),
      });
      toast(relay ? "上游已加入，正在拉它的模型目录" : "账户添加成功，正在后台登录、创建 Key 并签到", "ok");
      closeModal();
      switchView("accounts");
      loadAccounts();
    } catch (err) {
      toast(err.message, "err");
    }
  });
}

function closeModal() {
  document.getElementById("modal").classList.add("hidden");
  document.getElementById("modalBox").classList.remove("wide");
}

async function loadBackup() {
  try {
    const data = await api("/backup");
    const cfg = data.config || {};
    const rows = [
      ["当前数据库", data.database === "postgres" ? "PostgreSQL (官方附加组件)" : "SQLite（容器内，靠快照保护）"],
      ["选择原因", data.database_note || "-"],
      ["快照目标", data.snapshots_to || "未配置"],
      ["桶", cfg.bucket || "-"],
      ["目录前缀", cfg.prefix || "-"],
      ["快照目录", cfg.snapshot_prefix || "-"],
      ["保留份数", String(cfg.retention ?? "-")],
      ["快照间隔", cfg.interval_seconds ? `${Math.round(cfg.interval_seconds / 3600 * 10) / 10} 小时` : "-"],
      ["访问密钥", cfg.has_secret ? `${cfg.access_key || ""}（已配置）` : "未配置"],
    ];
    document.getElementById("backupMeta").innerHTML = rows
      .map(([k, v]) => `<div class="kv"><span>${esc(k)}</span><b>${esc(v)}</b></div>`)
      .join("") + (data.error ? `<p style="color:var(--danger)">读取失败：${esc(data.error)}</p>` : "");
    const snaps = data.snapshots || [];
    if (!snaps.length) {
      document.getElementById("backupTable").innerHTML = "<tr><td colspan='3' style='text-align:center;color:var(--muted);padding:30px'>暂无快照</td></tr>";
      return;
    }
    let html = "<thead><tr><th>快照</th><th>大小</th><th>时间</th></tr></thead><tbody>";
    for (const s of snaps) {
      html += `<tr><td>${esc(String(s.key || "").split("/").pop())}</td><td>${(Number(s.size || 0) / 1024).toFixed(1)} KB</td><td>${esc(String(s.last_modified || "").replace("T", " ").replace("Z", " UTC"))}</td></tr>`;
    }
    document.getElementById("backupTable").innerHTML = html + "</tbody>";
  } catch (err) {
    toast(err.message, "err");
  }
}

async function backupNow() {
  try {
    toast("正在备份...");
    const res = await api("/backup/run", { method: "POST", body: "{}" });
    const r = res.result || {};
    if (r.ok) toast(`备份完成：${String(r.key || "").split("/").pop()}（${(Number(r.bytes || 0) / 1024).toFixed(1)} KB）`, "ok");
    else toast(`备份失败：${r.reason || "未知错误"}`, "err");
    loadBackup();
  } catch (err) {
    toast(err.message, "err");
  }
}

async function loadLogs() {
  try {
    const logs = await api("/logs");
    if (!logs.length) {
      document.getElementById("logTable").innerHTML = "<tr><td colspan='5' style='text-align:center;color:var(--muted);padding:30px'>暂无签到日志</td></tr>";
      return;
    }
    let html = "<thead><tr><th>时间</th><th>账户</th><th>状态</th><th>积分</th><th>消息</th></tr></thead><tbody>";
    for (const l of logs) {
      const tag = l.success ? '<span class="tag success">成功</span>' : '<span class="tag danger">失败</span>';
      html += `<tr><td>${esc(l.ts || "")}</td><td>${esc(l.account_email || "")}</td><td>${tag}</td><td>${Number(l.credits_earned || 0).toLocaleString()}</td><td>${esc(l.message || "")}</td></tr>`;
    }
    html += "</tbody>";
    document.getElementById("logTable").innerHTML = html;
  } catch (err) {
    toast(err.message, "err");
  }
}

// --- 积分流水：合并各账户的入账与消耗 ---------------------------------------
let ledgerData = { accounts: [], items: [], errors: [], fetched_at: "" };

function ledgerTime(value) {
  if (!value) return "-";
  const date = new Date(value);
  if (isNaN(date.getTime())) return String(value);
  const p = function (n) { return String(n).padStart(2, "0"); };
  return `${date.getFullYear()}-${p(date.getMonth() + 1)}-${p(date.getDate())} ${p(date.getHours())}:${p(date.getMinutes())}:${p(date.getSeconds())}`;
}

function ledgerAmount(value) {
  const n = Number(value || 0);
  const body = Math.abs(n).toLocaleString("zh-CN", { maximumFractionDigits: 4 });
  return (n >= 0 ? "+" : "-") + body;
}

function renderLedger() {
  const select = document.getElementById("ledgerAccount");
  const chosen = select.value || "all";
  const accounts = ledgerData.accounts || [];
  select.innerHTML = '<option value="all">全部账户</option>' + accounts.map(function (a) {
    const name = a.email || a.label || ("#" + a.id);
    return `<option value="${a.id}">${esc(name)}（${Number(a.credits || 0).toLocaleString("zh-CN")}）</option>`;
  }).join("");
  select.value = accounts.some(function (a) { return String(a.id) === chosen; }) ? chosen : "all";
  const current = select.value;
  const items = (ledgerData.items || []).filter(function (it) {
    return current === "all" || String(it.account_id) === current;
  });
  const errors = (ledgerData.errors || []).filter(function (e) {
    return current === "all" || String(e.account_id) === current;
  });
  const topup = items.reduce(function (sum, it) { return sum + (it.kind === "topup" ? Number(it.amount || 0) : 0); }, 0);
  const spent = items.reduce(function (sum, it) { return sum + (it.kind === "charge" ? Number(it.amount || 0) : 0); }, 0);
  document.getElementById("ledgerSummary").innerHTML =
    `<span>共 <b>${items.length}</b> 条记录</span>` +
    `<span>入账合计 <b class="in">+${topup.toLocaleString("zh-CN", { maximumFractionDigits: 4 })}</b></span>` +
    `<span>消耗合计 <b class="out">-${Math.abs(spent).toLocaleString("zh-CN", { maximumFractionDigits: 4 })}</b></span>` +
    (ledgerData.fetched_at ? `<span>读取于 ${esc(String(ledgerData.fetched_at).replace("T", " ").slice(0, 19))}</span>` : "") +
    `<span>上游每个账户返回最近 20 条入账 / 20 条消耗</span>`;
  const errBox = document.getElementById("ledgerErrors");
  if (errors.length) {
    errBox.classList.remove("hidden");
    errBox.innerHTML = errors.map(function (e) {
      return `<div>${esc(e.account || ("#" + e.account_id))}：${esc(e.message || "读取失败")}</div>`;
    }).join("");
  } else {
    errBox.classList.add("hidden");
    errBox.innerHTML = "";
  }
  const table = document.getElementById("ledgerTable");
  if (!items.length) {
    table.innerHTML = "<tr><td colspan='5' style='text-align:center;color:var(--muted);padding:30px'>暂无积分流水</td></tr>";
    return;
  }
  let html = "<thead><tr><th>时间</th><th>账户</th><th>类型</th><th>变动</th><th>说明</th></tr></thead><tbody>";
  for (const it of items) {
    const isTopup = it.kind === "topup";
    const tag = isTopup ? '<span class="tag success">入账</span>' : '<span class="tag warning">消耗</span>';
    const amount = `<span class="${isTopup ? "ledger-amount-in" : "ledger-amount-out"}">${esc(ledgerAmount(it.amount))}</span>`;
    const detail = it.detail ? `<div class="ledger-detail">${esc(it.detail)}</div>` : "";
    const status = (it.status && !isTopup) ? ` <span class="ledger-detail">HTTP ${esc(it.status)}</span>` : "";
    html += `<tr><td class="ledger-time">${esc(ledgerTime(it.time))}</td><td>${esc(it.account || "")}</td><td>${tag}</td><td>${amount}</td>` +
      `<td>${esc(it.title || "")}${status}${detail}</td></tr>`;
  }
  table.innerHTML = html + "</tbody>";
}

async function loadLedger() {
  const table = document.getElementById("ledgerTable");
  table.innerHTML = "<tr><td colspan='5' style='text-align:center;color:var(--muted);padding:30px'>正在读取上游积分流水…</td></tr>";
  try {
    ledgerData = await api("/credits/ledger");
    renderLedger();
  } catch (err) {
    table.innerHTML = `<tr><td colspan='5' style='text-align:center;color:var(--danger);padding:30px'>${esc(err.message || "读取失败")}</td></tr>`;
    toast(err.message, "err");
  }
}

document.getElementById("ledgerAccount").addEventListener("change", renderLedger);
document.getElementById("refreshLedgerBtn").addEventListener("click", loadLedger);

function fillSelect(id, pairs, placeholder) {
  const el = document.getElementById(id);
  el.innerHTML = pairs.length
    ? pairs.map(function (p) { return `<option value="${esc(p[0])}">${esc(p[1])}</option>`; }).join("")
    : `<option value="">${esc(placeholder)}</option>`;
}

function relayBodyObject() {
  const raw = document.getElementById("relayBody").value.trim();
  if (!raw) return {};
  try {
    const parsed = JSON.parse(raw);
    return (parsed && typeof parsed === "object") ? parsed : null;
  } catch (e) { return null; }
}

function writeRelayBody(obj) {
  document.getElementById("relayBody").value = JSON.stringify(obj, null, 2);
}

let voicePreview = null;
let pendingRelayVoice = "";

function findKey(node, names) {
  if (Array.isArray(node)) {
    for (const item of node) { const found = findKey(item, names); if (found) return found; }
  } else if (node && typeof node === "object") {
    for (const k of Object.keys(node)) { if (names.includes(k) && typeof node[k] === "string" && node[k]) return node[k]; }
    for (const k of Object.keys(node)) { const found = findKey(node[k], names); if (found) return found; }
  }
  return "";
}

function sniffAudioMime(b64) {
  let head = "";
  try { head = atob(b64.slice(0, 8)); } catch (e) { return "audio/mpeg"; }
  if (head.startsWith("RIFF")) return "audio/wav";
  if (head.startsWith("OggS")) return "audio/ogg";
  if (head.startsWith("ID3")) return "audio/mpeg";
  if (head.slice(4, 8) === "ftyp") return "audio/mp4";
  return "audio/mpeg";
}

// BreezeBlue hands previews back as base64 in the JSON body, not as a URL.
function findMediaClips(node, out) {
  out = out || [];
  if (Array.isArray(node)) { node.forEach(function (n) { findMediaClips(n, out); }); }
  else if (node && typeof node === "object") {
    Object.keys(node).forEach(function (k) {
      if (/audio_?base_?64/i.test(k) && typeof node[k] === "string" && node[k]) out.push({ src: "data:" + sniffAudioMime(node[k]) + ";base64," + node[k] });
      else findMediaClips(node[k], out);
    });
  } else if (typeof node === "string" && /\.(mp3|wav|ogg|m4a|flac)(\?|$)/i.test(node)) { out.push({ src: node }); }
  return out;
}

function shrinkJson(data) {
  return JSON.stringify(data, function (k, v) {
    return (typeof v === "string" && v.length > 160) ? v.slice(0, 48) + "…（共 " + v.length + " 字符）" : v;
  }, 2);
}

function applyVoiceMode() {
  const clone = document.getElementById("voiceMode").value === "clone";
  document.getElementById("voiceTextWrap").hidden = false;
  document.getElementById("voiceTextLabel").textContent = clone
    ? "样本里说的话（可选，填在这里就让新音色念一遍）"
    : "试听文本";
  document.getElementById("voiceDescLabel").textContent = clone ? "音色描述（克隆模式可留空）" : "想要什么样的声音（必填）";
}

async function loadVoiceWorkbench() {
  if (!relayItems.length) {
    try { relayItems = await api("/accounts"); } catch (err) { toast(err.message, "err"); return; }
  }
  fillSelect("voiceAccount", relayItems.map(function (a) {
    return [String(a.id), `${a.label || a.email}${a.has_api_key ? "" : " · 还没建 Key"}`];
  }), "还没有账户");
  const sel = document.getElementById("voiceAccount");
  const wanted = String(localStorage.getItem("bb_voice_account") || "");
  if ([].some.call(sel.options, function (o) { return o.value === wanted; })) sel.value = wanted;
  localStorage.setItem("bb_voice_account", sel.value);
  applyVoiceMode();
}

function renderVoiceResult(data) {
  const clips = (Array.isArray(data && data.clips) && data.clips.length)
    ? data.clips.filter(function (c) { return c && c.audio_base_64; }).map(function (c) {
        return { label: c.label || "试听音频", src: "data:" + (c.content_type || "audio/mpeg") + ";base64," + c.audio_base_64 };
      })
    : findMediaClips(data).map(function (c) { return { label: "试听音频", src: c.src }; });
  const generated = findKey(data, ["generated_voice_id", "generatedVoiceId"]);
  const savedId = String((data && data.saved && data.saved.voice_id) || "");
  voicePreview = { data: data, generatedId: generated, clips: clips };
  const use = savedId
    ? ` <button class="btn ghost small" onclick='useSavedVoice(${JSON.stringify(savedId).replace(/'/g, "&#39;")})'>拿它去合成</button>`
      + ` <button class="btn ghost small" onclick='dropSavedVoice(${JSON.stringify(savedId).replace(/'/g, "&#39;")})'>删掉它</button>`
    : "";
  let html = savedId
    ? `<div>已存入你的音色库：<code>${esc(savedId)}</code>${use}</div>`
    : generated ? `<div>已生成音色 ID：<code>${esc(generated)}</code>，试听满意再点保存</div>`
    : "<div>已拿到预览，但没找到可保存的音色 ID</div>";
  if (data && data.note) html += `<div style="color:var(--muted);font-size:12px">${esc(data.note)}</div>`;
  clips.forEach(function (c) {
    html += `<div><div style="color:var(--muted);font-size:12px">${esc(c.label)}</div><audio controls preload="none" src="${c.src}"></audio></div>`;
  });
  html += `<label style="display:block"><span>上游原始返回</span><textarea rows="6" readonly style="width:100%;min-height:140px">${esc(shrinkJson(data))}</textarea></label>`;
  document.getElementById("voiceResult").innerHTML = html;
  document.getElementById("voiceSaveBtn").disabled = !generated || Boolean(savedId);
}

async function runVoiceWorkbench() {
  const mode = document.getElementById("voiceMode").value;
  const id = document.getElementById("voiceAccount").value;
  const lang = document.getElementById("voiceLang").value.trim();
  const name = document.getElementById("voiceName").value.trim();
  const desc = document.getElementById("voiceDesc").value.trim();
  if (mode === "clone" && !document.getElementById("voiceFile").files.length) { toast("先选一个参考音频", "err"); return; }
  if (mode === "design" && !desc) { toast("用文字设计时，描述不能为空", "err"); return; }
  const btn = document.getElementById("voiceRunBtn");
  const label = btn.textContent;
  btn.disabled = true;
  btn.textContent = "处理中，可能要十几秒…";
  try {
    let result;
    if (mode === "clone") {
      const file = document.getElementById("voiceFile").files[0];
      const isVideo = /^video\//i.test(file.type) || /\.(mp4|mov|m4v|mkv|webm|avi|wmv|flv|mpe?g|ts)$/i.test(file.name);
      if (file.size > (isVideo ? 30 * 1024 * 1024 : 5 * 1024 * 1024)) {
        throw new Error(isVideo ? "视频样本不能超过 30 MB" : "参考音频不能超过 5 MB");
      }
      const form = new FormData();
      form.append("file", file, file.name);
      form.append("name", name);
      form.append("description", desc);
      form.append("text", document.getElementById("voiceText").value.trim());
      if (lang) form.append("language_code", lang);
      const res = await fetch(`/api/accounts/${id}/voice/clone`, { method: "POST", headers: { Authorization: "Bearer " + token }, body: form });
      const text = await res.text();
      let body = {};
      try { body = text ? JSON.parse(text) : {}; } catch (e) { body = { detail: text }; }
      if (!res.ok) throw new Error(body.detail || res.statusText || "克隆失败");
      result = body;
    } else {
      result = await api(`/accounts/${id}/voice/design`, { method: "POST", body: JSON.stringify({
        description: desc, text: document.getElementById("voiceText").value, language_code: lang || "zh", preview_count: 1,
      }) });
    }
    const shown = result.preview || result;
    renderVoiceResult(shown);
    toast(shown && shown.saved && shown.saved.voice_id ? "克隆出的音色已存进你的音色库，直接试听" : "做好了，先试听，满意再保存", "ok");
  } catch (err) {
    toast(err.message, "err");
  } finally {
    btn.disabled = false;
    btn.textContent = label;
  }
}

async function saveVoiceAsMyVoice() {
  if (!voicePreview || !voicePreview.generatedId) return;
  const id = document.getElementById("voiceAccount").value;
  try {
    const res = await api(`/accounts/${id}/voice/save`, { method: "POST", body: JSON.stringify({
      generated_voice_id: voicePreview.generatedId,
      name: document.getElementById("voiceName").value.trim() || "我的音色",
      language_code: document.getElementById("voiceLang").value.trim() || "zh",
      description: document.getElementById("voiceDesc").value.trim(),
    }) });
    const voiceId = findKey(res.saved, ["voice_id", "id"]) || voicePreview.generatedId;
    document.getElementById("voiceResult").insertAdjacentHTML("beforeend",
      `<div><span class="tag success">已保存为音色 ${esc(voiceId)}</span> <button class="btn ghost small" onclick='useSavedVoice(${JSON.stringify(voiceId).replace(/'/g, "&#39;")})'>拿它去合成</button></div>`);
    toast("音色已保存，可以去中转合成", "ok");
  } catch (err) {
    toast(err.message, "err");
  }
}

function useSavedVoice(voiceId) {
  localStorage.setItem("bb_relay_account", document.getElementById("voiceAccount").value);
  localStorage.setItem("bb_relay_preset", "__tts__");
  pendingRelayVoice = voiceId;
  switchView("relay");
}

// Free-plan accounts only get a handful of saved voices, so the workbench has to be
// able to give a slot back as soon as a try-out goes badly.
async function dropSavedVoice(voiceId) {
  const id = document.getElementById("voiceAccount").value;
  try {
    await api(`/accounts/${id}/voice/${encodeURIComponent(voiceId)}`, { method: "DELETE" });
    toast("已删掉 " + voiceId + "，腾出一个音色位", "ok");
    if (voicePreview) voicePreview.generatedId = "";
    document.getElementById("voiceSaveBtn").disabled = true;
  } catch (err) {
    toast(err.message, "err");
  }
}

// The catalog is what makes the relay usable: without the account's own model
// and voice list the user has to guess an id to put in the path.
async function refreshRelayCatalog() {
  const id = document.getElementById("relayAccount").value;
  if (!id) return;
  try {
    const cat = await api(`/accounts/${id}/catalog`);
    fillSelect("relayModel", (cat.models || []).map(function (m) { return [m.model_id, m.name || m.model_id]; }), "该账户尚未同步模型目录");
    // Show the voices this page produced first, and say where each one came from.
    const shelf = function (v) { return (v.origin === "default" || v.origin === "public" || !v.is_private) ? 1 : 0; };
    const voices = (cat.voices || []).slice().sort(function (a, b) { return shelf(a) - shelf(b); });
    fillSelect("relayVoice", voices.map(function (v) {
      const from = v.origin === "cloned" ? "克隆 · " : v.origin === "designed" ? "设计 · " : v.is_private ? "我的 · " : "";
      return [v.voice_id, from + (v.name || v.voice_id) + (v.language_code ? " · " + v.language_code : "")];
    }), "该账户尚未同步音色目录");
    if (!cat.synced_at) toast("该账户还没有同步过目录，先在账户列表点「同步」", "");
    if (pendingRelayVoice) {
      const voiceSel = document.getElementById("relayVoice");
      if ([].some.call(voiceSel.options, function (o) { return o.value === pendingRelayVoice; })) {
        voiceSel.value = pendingRelayVoice;
        const preset = localStorage.getItem("bb_relay_preset");
        if (preset) { document.getElementById("relayPreset").value = preset; }
        applyRelayPreset();
        applyRelayVoice();
        applyRelayModel();
        localStorage.removeItem("bb_relay_preset");
        pendingRelayVoice = "";
      }
    }
  } catch (err) {
    toast(err.message, "err");
  }
}

// Every platform the relay fronts gets its own short list of endpoints worth trying,
// plus the body shape that site expects: BreezeBlue wants model_id, an OpenAI-shaped
// upstream wants model.
const RELAY_PRESETS = {
  breezeblue: [
    { v: "/v1/balance", l: "查询余额" },
    { v: "/v1/usage", l: "用量明细" },
    { v: "/v1/models", l: "模型列表" },
    { v: "/v1/voices", l: "音色列表" },
    { v: "__tts__", l: "语音合成", method: "POST" },
  ],
  tokenharbor: [
    { v: "/v1/models", l: "模型列表" },
    { v: "/v1/chat/completions", l: "对话补全", method: "POST", modelKey: "model", body: function (m) {
      return { model: m, messages: [{ role: "user", content: "你好，用一句话介绍你自己。" }] };
    } },
    { v: "/v1/embeddings", l: "向量化", method: "POST", modelKey: "model", body: function (m) {
      return { model: m, input: "换成你要向量化的文本" };
    } },
  ],
  custom: [
    { v: "/v1/models", l: "模型列表" },
    { v: "/v1/chat/completions", l: "对话补全", method: "POST", modelKey: "model", body: function (m) {
      return { model: m, messages: [{ role: "user", content: "换成你要发送的内容" }] };
    } },
  ],
};

function relayRow() {
  const id = document.getElementById("relayAccount").value;
  return relayItems.find(function (a) { return String(a.id) === String(id); }) || {};
}

function relayPlatform() { return relayRow().platform || "breezeblue"; }

function relayPresetList() { return RELAY_PRESETS[relayPlatform()] || RELAY_PRESETS.custom; }

function relayPresetEntry() {
  const value = document.getElementById("relayPreset").value;
  return relayPresetList().find(function (p) { return p.v === value; }) || {};
}

async function loadRelayDefaults(preferId) {
  const sel = document.getElementById("relayAccount");
  if (!relayItems.length) {
    try { relayItems = await api("/accounts"); } catch (err) { toast(err.message, "err"); return; }
  }
  fillSelect("relayAccount", relayItems.filter(inChannel).map(function (a) {
    const tag = PLATFORM_LABELS[a.platform] || "";
    return [String(a.id), a.relay_only
      ? `${a.label || a.email} · ${tag} · 模型 ${a.model_count}`
      : `${a.label || a.email} · ${Number(a.credits || 0).toLocaleString()} 分 · ${a.checked_in_today ? "今日已签到" : "今日未签到"}`];
  }), "还没有账户");
  const wanted = String(preferId || localStorage.getItem("bb_relay_account") || sel.options[0].value || "");
  if ([].some.call(sel.options, function (o) { return o.value === wanted; })) sel.value = wanted;
  localStorage.setItem("bb_relay_account", sel.value);
  const relay = !!relayRow().relay_only;
  document.getElementById("relayVoiceLabel").style.display = relay ? "none" : "";
  document.getElementById("relayHint").textContent = relay
    ? `本地把 base_url 换成上面那个地址，鉴权用这个上游自己的 Key，请求会被原样转发到 ${PLATFORM_LABELS[relayPlatform()] || "上游"}。`
    : "本地只要把 base_url 换成下面这个地址，鉴权照旧用该账户自己的 BreezeBlue Key，请求会被原样转发到 BreezeBlue，计费也走那个账户。";
  fillSelect("relayPreset", relayPresetList().map(function (p) { return [p.v, p.l]; }), "没有预设");
  applyRelayPreset();
  await refreshRelayCatalog();
  // The catalog lands after the preset, so re-apply once to get the real model id in.
  applyRelayPreset();
}

function useRelay(id) {
  localStorage.setItem("bb_relay_account", String(id));
  switchView("relay");
}

function applyRelayPreset() {
  const entry = relayPresetEntry();
  const pathEl = document.getElementById("relayPath");
  document.getElementById("relayMethod").value = entry.method || "GET";
  if (entry.v === "__tts__") {
    pathEl.value = "/v1/text-to-speech/" + (document.getElementById("relayVoice").value || "{voice_id}");
    writeRelayBody({
      text: "示例文本，换成你要合成的内容。",
      model_id: document.getElementById("relayModel").value,
      language_code: "zh",
      voice_settings: { speed: 1, volume: 1, guidance_scale: 4 },
    });
    updateRelaySnippet();
    return;
  }
  pathEl.value = entry.v || "/v1/models";
  writeRelayBody(entry.body ? entry.body(document.getElementById("relayModel").value) : {});
  updateRelaySnippet();
}

function applyRelayModel() {
  const modelId = document.getElementById("relayModel").value;
  const obj = relayBodyObject();
  if (!obj) return;
  const key = relayPresetEntry().modelKey || "model_id";
  delete obj[key === "model" ? "model_id" : "model"];
  if (modelId) obj[key] = modelId; else delete obj[key];
  writeRelayBody(obj);
  updateRelaySnippet();
}

function applyRelayVoice() {
  const voice = document.getElementById("relayVoice").value;
  const pathEl = document.getElementById("relayPath");
  if (!voice || pathEl.value.indexOf("/text-to-speech/") === -1) return;
  pathEl.value = pathEl.value.replace(/\/text-to-speech\/[^?/]*/, "/text-to-speech/" + voice);
  updateRelaySnippet();
}

// The point of the relay is that a local machine points its usual SDK here, so
// the panel has to hand over a line the user can paste as-is.
function updateRelaySnippet() {
  const path = document.getElementById("relayPath").value.trim() || "/v1/balance";
  const method = document.getElementById("relayMethod").value;
  document.getElementById("relayBase").textContent = location.origin + "/v1";
  const raw = document.getElementById("relayBody").value.trim();
  const hasBody = ["POST", "PUT", "PATCH"].includes(method);
  const body = raw.replace(/\n\s+/g, " ").replace(/\s+/g, " ").trim();
  const parts = [`curl -X ${method} "${location.origin}${path}"`];
  const item = relayRow();
  const bearer = (item.platform || "breezeblue") !== "breezeblue";
  const cred = item.api_key_masked || `<该${bearer ? "上游" : "账户"}自己的 Key>`;
  parts.push(bearer ? `  -H "Authorization: Bearer ${cred}"` : `  -H "xi-api-key: ${cred}"`);
  if (hasBody) {
    parts.push('  -H "Content-Type: application/json"');
    parts.push(`  -d '${(body && body !== "{}") ? body : "{}"}'`);
  }
  const curl = parts.map(function (p, i) { return i === parts.length - 1 ? p : p + " \\\\"; }).join("\n");
  document.getElementById("relaySnippet").value =
    `# SDK 也一样：base_url = ${location.origin}/v1 ，api_key 用${bearer ? "该上游自己的" : "该账户的"} Key\n` + curl;
}

async function sendRelay() {
  const path = document.getElementById("relayPath").value.trim();
  const account = document.getElementById("relayAccount").value.trim();
  const method = document.getElementById("relayMethod").value;
  const bodyText = document.getElementById("relayBody").value;
  const media = document.getElementById("relayMedia");
  try {
    const url = new URL(path, location.origin);
    url.searchParams.set("account_id", account);
    const hasBody = ["POST", "PUT", "PATCH"].includes(method);
    const res = await fetch(url.pathname + url.search, {
      method,
      headers: { Authorization: "Bearer " + token, ...(hasBody ? { "Content-Type": "application/json" } : {}) },
      body: hasBody ? bodyText : undefined,
    });
    const type = res.headers.get("content-type") || "";
    if (type.indexOf("audio/") === 0) {
      const blob = await res.blob();
      media.innerHTML = `<audio controls src="${URL.createObjectURL(blob)}"></audio>`;
      document.getElementById("relayResponse").value = `${res.status} ${res.statusText} · ${type} · ${(blob.size / 1024).toFixed(1)} KB`;
      toast("音频已返回，可直接播放", "ok");
      return;
    }
    media.innerHTML = "";
    const text = await res.text();
    let pretty = text;
    try { pretty = JSON.stringify(JSON.parse(text), null, 2); } catch (e) {}
    document.getElementById("relayResponse").value = `${res.status} ${res.statusText}\n\n${pretty}`;
    if (!res.ok) toast("中转请求返回错误", "err");
  } catch (err) {
    toast(err.message, "err");
  }
}

document.getElementById("checkinAllBtn").addEventListener("click", async function () {
  try {
    const res = await api("/checkin/all", { method: "POST", body: "{}" });
    toast(`全部签到完成：成功 ${res.success}，失败 ${res.failed}`, res.failed ? "" : "ok");
    loadStats();
    loadAccounts();
  } catch (err) {
    toast(err.message, "err");
  }
});

document.getElementById("refreshBtn").addEventListener("click", function () {
  const active = document.querySelector("#nav a.active");
  if (active) switchView(active.dataset.view);
});

document.getElementById("refreshLogsBtn").addEventListener("click", loadLogs);
document.getElementById("addAccountBtn").addEventListener("click", showAddAccountModal);
document.getElementById("addKeyBtn").addEventListener("click", showAddKeyModal);
document.getElementById("addConsoleBtn").addEventListener("click", addConsole);
document.getElementById("keyBase").addEventListener("click", function () { copyText(this.textContent, "已复制，本地把 base_url 填成它就行"); });
document.getElementById("addAccountBtn2").addEventListener("click", showAddAccountModal);
document.getElementById("sendRelayBtn").addEventListener("click", sendRelay);
document.getElementById("backupNowBtn").addEventListener("click", backupNow);
document.getElementById("backupDashBtn").addEventListener("click", backupNow);
document.getElementById("relayAccount").addEventListener("change", function () { loadRelayDefaults(this.value); });
document.getElementById("relayPreset").addEventListener("change", applyRelayPreset);
document.getElementById("relayVoice").addEventListener("change", applyRelayVoice);
document.getElementById("relayModel").addEventListener("change", applyRelayModel);
document.getElementById("relayMethod").addEventListener("change", updateRelaySnippet);
document.getElementById("relayPath").addEventListener("input", updateRelaySnippet);
document.getElementById("relayBody").addEventListener("input", updateRelaySnippet);
document.getElementById("voiceMode").addEventListener("change", applyVoiceMode);
document.getElementById("voiceRunBtn").addEventListener("click", runVoiceWorkbench);
document.getElementById("voiceSaveBtn").addEventListener("click", saveVoiceAsMyVoice);
document.getElementById("copySnippetBtn").addEventListener("click", async function () {
  const el = document.getElementById("relaySnippet");
  try {
    await navigator.clipboard.writeText(el.value);
    toast("示例已复制", "ok");
  } catch (e) {
    el.select();
    document.execCommand("copy");
    toast("示例已复制", "ok");
  }
});

// The header address is the one thing a local machine has to copy, so clicking it
// anywhere on the chip copies it.
document.getElementById("relayBase").addEventListener("click", async function (e) {
  const el = e.currentTarget;
  const box = document.createElement("textarea");
  box.value = el.textContent;
  document.body.appendChild(box);
  box.select();
  try {
    await navigator.clipboard.writeText(el.textContent);
  } catch (e) {
    document.execCommand("copy");
  }
  box.remove();
  toast("已复制，本地把 base_url 填成它就等于走我们中转", "ok");
});

// --- 服务器管理：这边只放入口，保活和签到跑在对面那台自己的后台里 --------------

let consoleItems = [];

function renderConsoles() {
  const head = ["后台", "地址", "跳转时怎么认你", "状态", "操作"];
  const t = document.getElementById("consoleTable");
  if (!consoleItems.length) {
    t.innerHTML = `<tr><td colspan='${head.length}' style='text-align:center;color:var(--muted);padding:30px'>还没接入别的后台，点右上角加一个</td></tr>`;
    return;
  }
  t.innerHTML = "<thead><tr>" + head.map(function (h) { return `<th>${h}</th>`; }).join("") + "</tr></thead><tbody>"
    + consoleItems.map(function (it) {
        const st = it.enabled ? "<span class='tag success'>在用</span>" : "<span class='tag'>已停用</span>";
        return `<tr><td><div style='font-weight:600'>${esc(it.name)}</div></td>`
          + `<td><code style='font-size:12.5px'>${esc(it.url)}</code></td>`
          + `<td>${esc(it.auth_mode || "共用口令的滚动票")}</td>`
          + `<td>${st}</td>`
          + `<td style='white-space:nowrap'><button class='btn primary small' onclick='openConsole(${it.id})'>打开</button>`
          + ` <button class='btn ghost small' onclick='toggleConsole(${it.id})'>${it.enabled ? "停用" : "启用"}</button>`
          + ` <button class='btn ghost small' onclick='editConsole(${it.id})'>改</button>`
          + ` <button class='btn danger small' onclick='deleteConsole(${it.id})'>删</button></td></tr>`;
      }).join("") + "</tbody>";
}

async function loadConsoles() {
  try {
    const data = await api("/consoles");
    consoleItems = data.items || [];
    renderConsoles();
  } catch (err) {
    toast(err.message, "err");
  }
}

function consoleModal(it) {
  const editing = !!it;
  document.getElementById("modalBox").classList.remove("wide");
  document.getElementById("modalBox").innerHTML =
    "<h3>" + (editing ? "改一下这个入口" : "接入一个后台") + "</h3>" +
    "<label><span>名字</span><input id='cnName' value='" + (editing ? esc(it.name) : "") + "' placeholder='比如：二号机'></label>" +
    "<label><span>后台地址</span><input id='cnUrl' value='" + (editing ? esc(it.url) : "https://") + "' placeholder='https://xlvps.freesrv.com'></label>" +
    "<label><span>固定接入令牌（一般留空）</span><input id='cnToken' value='' placeholder='留空就走两边共用的那张滚动票'></label>" +
    "<p style='color:var(--muted);font-size:12.5px'>点「打开」时地址上会带一张 15 分钟的票，对面认它就直接放行；这条地址你自己新开窗口贴进去，那边照样要登录。</p>" +
    "<div class='actions'><button class='btn ghost' onclick='closeModal()'>取消</button>" +
    "<button class='btn primary' onclick='saveConsole(" + (editing ? it.id : 0) + ")'>保存</button></div>";
  document.getElementById("modal").classList.remove("hidden");
}

function addConsole() { consoleModal(null); }
function editConsole(id) { consoleModal(consoleItems.find(function (x) { return Number(x.id) === Number(id); })); }

async function saveConsole(id) {
  const body = {
    name: document.getElementById("cnName").value.trim(),
    url: document.getElementById("cnUrl").value.trim(),
  };
  const tk = document.getElementById("cnToken").value.trim();
  if (tk) body.token = tk;
  try {
    if (id) await api("/consoles/" + id, { method: "PATCH", body: JSON.stringify(body) });
    else await api("/consoles", { method: "POST", body: JSON.stringify(body) });
    closeModal();
    toast(id ? "已更新" : "入口挂上了，点「打开」直接进去", "ok");
    loadConsoles();
  } catch (err) {
    toast(err.message, "err");
  }
}

async function openConsole(id) {
  try {
    const data = await api("/consoles/" + id + "/open");
    window.open(data.url, "_blank", "noopener");
  } catch (err) {
    toast(err.message, "err");
  }
}

async function toggleConsole(id) {
  const it = consoleItems.find(function (x) { return Number(x.id) === Number(id); });
  try {
    await api("/consoles/" + id, { method: "PATCH", body: JSON.stringify({ enabled: !(it && it.enabled) }) });
    toast(it && it.enabled ? "先停用了" : "又启用了", "ok");
    loadConsoles();
  } catch (err) {
    toast(err.message, "err");
  }
}

async function deleteConsole(id) {
  if (!confirm("这个入口不在这边挂了？对面那台什么都没动。")) return;
  try {
    await api("/consoles/" + id, { method: "DELETE" });
    toast("已移除", "ok");
    loadConsoles();
  } catch (err) {
    toast(err.message, "err");
  }
}

function updateClock() {
  document.getElementById("clock").textContent = new Date().toLocaleTimeString("zh-CN", { hour: "2-digit", minute: "2-digit", second: "2-digit" });
}
setInterval(updateClock, 1000);
updateClock();

if (token) showDashboard(); else showLogin();
