const $ = (id) => document.getElementById(id);

const DEFAULT_SITES = ["wispbyte.com", "breezeblue.ai", "tokenharbor.ai", "orkestr.eu"];
// Chromium/Edge 里 storeId 是 "0"/"1"（普通 / 无痕）而不是名字，两种写法都认。
const STORE_LABEL = { 0: "普通", 1: "InPrivate", default: "普通", incognito: "InPrivate" };
const label = (id) => STORE_LABEL[String(id)] || String(id);
const WANTS = { normal: "普通", otr: "InPrivate" };
const sameStore = (id, want) => want === "both" || label(id) === WANTS[want];
// 名字像会话票据的排到前面，方便一眼看到要交出去的那一条。
const SESSIONY = /sess|sid|auth|login|token|jwt|laravel|connect|csrf|xsrf|pass/i;

let rows = [];
let prev = {};
let diag = { parts: "", inOtr: false, seesOtr: false };

const fmt = (ms) => (ms ? new Date(ms).toLocaleString("zh-CN", { hour12: false }) : "会话（关浏览器即失效）");
const left = (ms) => {
  if (!ms) return "—";
  const s = Math.round((ms - Date.now()) / 1000);
  if (s < 0) return "已过期";
  if (s < 3600) return `${Math.round(s / 60)} 分钟`;
  if (s < 86400) return `${(s / 3600).toFixed(1)} 小时`;
  return `${(s / 86400).toFixed(1)} 天`;
};
const short = (v) => (v.length > 26 ? `${v.slice(0, 10)}…${v.slice(-6)}` : v);
const esc = (s) => String(s).replace(/[&<>"]/g, (c) => `&#${c.charCodeAt(0)};`);

// getAll 不带存储区时可能只回默认区，所以逐个存储区各取一次再合并去重。
async function pull(query) {
  let stores = [];
  try { stores = await chrome.cookies.getAllCookieStores(); } catch { stores = []; }
  stores = stores.length ? stores : [{ storeId: "0" }];
  const merged = new Map();
  for (const st of stores) {
    const sid = String(st.id ?? st.storeId ?? "0");
    let list = [];
    try { list = await chrome.cookies.getAll({ ...query, storeId: sid }); }
    catch { try { list = await chrome.cookies.getAll(query); } catch { list = []; } }
    for (const c of list) merged.set(`${c.storeId ?? sid}|${c.name}|${c.domain}|${c.path}`, c);
  }
  return { list: [...merged.values()], stores: stores.map((s) => String(s.id ?? s.storeId ?? "?")) };
}

async function readCookies() {
  const domain = $("domain").value.trim().replace(/^https?:\/\//, "").replace(/\/.*$/, "");
  if (!domain) return;
  const want = $("store").value;
  const hit = await pull({ domain });
  const everything = await pull({});
  const counts = {};
  for (const c of everything.list) {
    const id = String(c.storeId ?? "0");
    counts[id] = (counts[id] || 0) + 1;
  }
  diag = {
    parts: Object.keys(counts).map((s) => `${label(s)} ${counts[s]} 条`).join("，") || "一条都看不到",
    inOtr: !!(chrome.extension && chrome.extension.inIncognitoContext),
    seesOtr: Object.keys(counts).some((s) => label(s) === "InPrivate"),
    stores: hit.stores,
  };
  const all = hit.list;
  rows = all
    .filter((c) => sameStore(c.storeId, want))
    .map((c) => ({
      name: c.name,
      value: c.value,
      domain: c.domain,
      path: c.path,
      httpOnly: !!c.httpOnly,
      secure: !!c.secure,
      sameSite: c.sameSite,
      storeId: String(c.storeId || "default"),
      session: c.expirationDate === undefined,
      expiresAt: c.expirationDate ? Math.round(c.expirationDate * 1000) : null,
    }));
  rows.sort((a, b) => (Number(b.httpOnly) - Number(a.httpOnly)) ||
                     (Number(SESSIONY.test(b.name)) - Number(SESSIONY.test(a.name))) ||
                     a.name.localeCompare(b.name));
  const key = `snap:${domain}`;
  const saved = await chrome.storage.local.get(key);
  prev = (saved[key] && saved[key].cookies) || {};
  await chrome.storage.local.set({
    [key]: { readAt: Date.now(), cookies: Object.fromEntries(
      rows.map((r) => [r.name, { expirationDate: r.expiresAt, value: r.value }])) },
    sites: [...new Set([...DEFAULT_SITES, ...((await chrome.storage.local.get("sites")).sites || []), domain])],
  });
  render(domain);
}

function verdict(domain) {
  const box = $("verdict");
  const seen = rows.filter((r) => prev[r.name]);
  if (!seen.length) {
    box.className = "verdict none";
    box.textContent = `首次读取 ${domain}，没有历史可比。隔几分钟再点一次「读取」，就能看出是不是滑动续期。`;
    return;
  }
  const grew = [];
  const fixed = [];
  for (const r of seen) {
    const before = prev[r.name].expirationDate ?? null;
    if (before && r.expiresAt && r.expiresAt > before) {
      grew.push(`${r.name}（比上次晚 ${Math.round((r.expiresAt - before) / 60000)} 分钟）`);
    }
    else if (before && r.expiresAt) fixed.push(r.name);
  }
  if (grew.length) {
    box.className = "verdict";
    box.innerHTML = `<b>会滑动续期</b>：${esc(grew.slice(0, 3).join("、"))} 的到期时间被请求刷新了，我这边定时打一发就能一直续，你不用反复贴。`;
  } else if (fixed.length) {
    box.className = "verdict abs";
    box.innerHTML = `<b>看着是固定有效期</b>：${esc(fixed.slice(0, 3).join("、"))} 到期时间和上次一致，没被请求刷新。到点就得让你重新登录贴一次。`;
  } else {
    box.className = "verdict none";
    box.textContent = "这些都是会话 Cookie，浏览器一关就没了，跟网站自己的 TTL 无关。";
  }
}

function advice() {
  return diag.seesOtr
    ? "能看见 InPrivate 区了，但这个域名下一条都没有——确认你是在这个无痕窗口里登录的，无痕窗口一关 Cookie 就没了。"
    : `扩展现在只看得见 ${diag.parts}，说明它还没被允许在 InPrivate 里跑。去 edge://extensions → 这张卡片的「详细信息」→ 打开「在 InPrivate 窗口中允许扩展」，然后回无痕窗口重新点一次图标。`;
}

function render(domain) {
  $("domain").value = domain || $("domain").value;
  $("stores").textContent =
    `弹出层在${diag.inOtr ? "InPrivate" : "普通"}上下文 · 浏览器有存储区 ${(diag.stores || []).join(" / ") || "?"} · 扩展能读到：${diag.parts}`;
  $("sites").innerHTML = [...new Set([...DEFAULT_SITES, domain].filter(Boolean))]
    .map((s) => `<option value="${esc(s)}"></option>`).join("");
  if (!rows.length) {
    $("body").innerHTML = `<div class="empty">这个域名下一条 Cookie 都没读到。<br>${esc(advice())}</div>`;
    $("verdict").className = "verdict none";
    return;
  }
  const head = `<tr><th>名称</th><th>值</th><th>域名 / 区域</th><th>到期</th><th>剩余</th></tr>`;
  const body = rows.map((r, i) => {
    const before = prev[r.name] && prev[r.name].expirationDate;
    const grew = before && r.expiresAt && r.expiresAt > before;
    return `<tr>
      <td><span class="name">${esc(r.name)}</span>${r.httpOnly ? '<span class="tag http">HttpOnly</span>' : ""}${r.session ? '<span class="tag sess">会话</span>' : ""}</td>
      <td class="val" data-i="${i}" title="点一下看全文">${esc(short(r.value))}</td>
      <td>${esc(r.domain)}<br><span class="tag store">${esc(label(r.storeId))}</span></td>
      <td class="exp">${fmt(r.expiresAt)}${grew ? `<br><span class="delta">比上次 +${Math.round((r.expiresAt - before) / 60000)} 分钟</span>` : ""}</td>
      <td class="exp">${left(r.expiresAt)}</td>
    </tr>`;
  }).join("");
  $("body").innerHTML = `<table>${head}${body}</table>`;
  $("body").querySelectorAll("td.val").forEach((td) => td.addEventListener("click", () => {
    const r = rows[Number(td.dataset.i)];
    td.classList.toggle("shown");
    td.textContent = td.classList.contains("shown") ? r.value : short(r.value);
  }));
  verdict(domain);
}

function payload() {
  return {
    queried: $("domain").value.trim(),
    readAt: new Date().toISOString(),
    userAgent: navigator.userAgent,
    diag: diag,
    cookieHeader: rows.map((r) => `${r.name}=${r.value}`).join("; "),
    cookies: rows.map((r) => ({
      name: r.name, value: r.value, domain: r.domain, path: r.path,
      httpOnly: r.httpOnly, secure: r.secure, sameSite: r.sameSite, storeId: r.storeId,
      session: r.session, expirationDate: r.expiresAt,
      expiresAt: r.expiresAt ? new Date(r.expiresAt).toISOString() : null,
    })),
  };
}

async function copy(text, label) {
  await navigator.clipboard.writeText(text);
  $("hint").textContent = `${label}已在剪贴板`;
}

async function boot() {
  const saved = await chrome.storage.local.get(["lastDomain", "sites"]);
  $("domain").value = saved.lastDomain || "wispbyte.com";
  $("sites").innerHTML = [...new Set([...DEFAULT_SITES, ...(saved.sites || [])])]
    .map((s) => `<option value="${esc(s)}"></option>`).join("");
  $("domain").addEventListener("change", () => chrome.storage.local.set({ lastDomain: $("domain").value }));
  $("read").addEventListener("click", () => {
    chrome.storage.local.set({ lastDomain: $("domain").value });
    readCookies().catch((e) => { $("body").innerHTML = `<div class="empty">${esc(e.message)}</div>`; });
  });
  $("store").addEventListener("change", readCookies);
  $("copyHdr").addEventListener("click", () => copy(rows.map((r) => `${r.name}=${r.value}`).join("; "), "Cookie 头"));
  $("copyJson").addEventListener("click", () => copy(JSON.stringify(payload(), null, 2), "完整 JSON"));
  $("wipe").addEventListener("click", async () => {
    await chrome.storage.local.remove(`snap:${$("domain").value.trim()}`);
    prev = {};
    render();
    $("hint").textContent = "历史已清空";
  });
  readCookies().catch(() => {});
}

boot();
