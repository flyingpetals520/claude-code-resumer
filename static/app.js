"use strict";

const PAGE_SIZE = 100;
const $ = (selector) => document.querySelector(selector);

const els = {
  sidebar: $(".sidebar"),
  search: $("#search"),
  refresh: $("#refresh"),
  allFolders: $("#all-folders"),
  allCount: $("#all-count"),
  folderList: $("#folder-list"),
  stats: $("#stats"),
  contentHead: $("#content-head"),
  sessionList: $("#session-list"),
  indexbar: $("#indexbar"),
  indexbarFill: $("#indexbar-fill"),
  indexbarText: $("#indexbar-text"),
  offline: $("#offline"),
  retry: $("#retry"),
  drawer: $("#drawer"),
  drawerHead: $("#drawer-head"),
  drawerBody: $("#drawer-body"),
  drawerFoot: $("#drawer-foot"),
  backdrop: $("#backdrop"),
  modalRoot: $("#modal-root"),
  toasts: $("#toasts"),
};

const state = {
  tree: null,
  selectedPath: null,
  query: "",
  searchResults: null,
  preview: null,
  scanRunning: false,
  online: true,
};

const COLLAPSED_KEY = "claude-session-viz-collapsed";
let collapsedPaths = null;
let searchTimer = null;
let reconnectTimer = null;

/* ---------- tiny DOM helper ---------- */

function appendChildren(node, children) {
  for (const child of children.flat(Infinity)) {
    if (child === null || child === undefined || child === false) continue;
    node.append(child instanceof Node ? child : document.createTextNode(String(child)));
  }
}

function h(tag, props = {}, ...children) {
  const node = document.createElement(tag);
  for (const [key, value] of Object.entries(props)) {
    if (value === null || value === undefined || value === false) continue;
    if (key === "class") node.className = value;
    else if (key === "text") node.textContent = value;
    else if (key === "html") node.innerHTML = value; // only for server-escaped snippets
    else if (key === "dataset") Object.assign(node.dataset, value);
    else if (key === "style") node.style.cssText = value;
    else if (key.startsWith("on") && typeof value === "function") {
      node.addEventListener(key.slice(2).toLowerCase(), value);
    } else if (key in node) node[key] = value;
    else node.setAttribute(key, value);
  }
  appendChildren(node, children);
  return node;
}

function icon(name, className = "icon") {
  const SVG_NS = "http://www.w3.org/2000/svg";
  const svg = document.createElementNS(SVG_NS, "svg");
  svg.setAttribute("class", className);
  svg.setAttribute("aria-hidden", "true");
  const use = document.createElementNS(SVG_NS, "use");
  use.setAttribute("href", `#i-${name}`);
  svg.append(use);
  return svg;
}

/* ---------- formatting ---------- */

function formatSize(bytes) {
  if (!Number.isFinite(bytes) || bytes <= 0) return "0 B";
  const units = ["B", "KB", "MB", "GB", "TB"];
  let value = bytes;
  let unit = 0;
  while (value >= 1024 && unit < units.length - 1) {
    value /= 1024;
    unit += 1;
  }
  const rounded = value >= 10 || unit === 0 ? Math.round(value) : value.toFixed(1);
  return `${rounded} ${units[unit]}`;
}

function relativeTime(iso) {
  if (!iso) return "未知时间";
  const date = new Date(iso);
  if (Number.isNaN(date.getTime())) return iso;
  const diff = (Date.now() - date.getTime()) / 1000;
  if (diff < 0) return "刚刚";
  if (diff < 60) return "刚刚";
  if (diff < 3600) return `${Math.floor(diff / 60)} 分钟前`;
  if (diff < 86400) return `${Math.floor(diff / 3600)} 小时前`;
  if (diff < 7 * 86400) return `${Math.floor(diff / 86400)} 天前`;
  return date.toLocaleDateString("zh-CN", {
    year: "numeric", month: "2-digit", day: "2-digit",
  });
}

function exactTime(iso) {
  if (!iso) return "";
  const date = new Date(iso);
  if (Number.isNaN(date.getTime())) return iso;
  return date.toLocaleString("zh-CN", { hour12: false });
}

function shortModel(model) {
  if (!model) return "";
  const short = model.replace(/^claude-/, "").replace(/-\d{8}$/, "");
  return short.length > 24 ? short.slice(0, 24) + "…" : short;
}

/* ---------- API ---------- */

async function api(path, options = {}) {
  const opts = { ...options, headers: { ...(options.headers || {}) } };
  if (opts.body && typeof opts.body !== "string") opts.body = JSON.stringify(opts.body);
  if (opts.body) opts.headers["Content-Type"] = "application/json";

  let response;
  try {
    response = await fetch(path, opts);
  } catch {
    markOffline();
    throw new Error("无法连接到本地服务，请确认 start.bat 正在运行");
  }
  markOnline();

  const contentType = response.headers.get("content-type") || "";
  const data = contentType.includes("application/json")
    ? await response.json()
    : null;
  if (!response.ok) {
    throw new Error((data && data.error) || `请求失败 (${response.status})`);
  }
  return data;
}

/* ---------- connection state ---------- */

function markOffline() {
  if (!state.online) return;
  state.online = false;
  els.offline.hidden = false;
  scheduleReconnect();
}

function markOnline() {
  if (state.online) return;
  state.online = true;
  els.offline.hidden = true;
  if (reconnectTimer) {
    clearTimeout(reconnectTimer);
    reconnectTimer = null;
  }
  toast("已重新连接到本地服务", "success");
  loadTree();
}

function scheduleReconnect() {
  if (reconnectTimer) return;
  reconnectTimer = setTimeout(async () => {
    reconnectTimer = null;
    try {
      await fetch("/api/status", { cache: "no-store" });
      markOnline();
    } catch {
      scheduleReconnect();
    }
  }, 3000);
}

/* ---------- toast ---------- */

function toast(message, type = "info", timeout = 4200) {
  const iconName = { info: "info", success: "check", error: "alert", warning: "alert" }[type] || "info";
  const node = h("div", { class: `toast toast-${type}` }, icon(iconName), h("div", { text: message }));
  els.toasts.append(node);
  setTimeout(() => {
    node.style.transition = "opacity 180ms ease";
    node.style.opacity = "0";
    setTimeout(() => node.remove(), 200);
  }, timeout);
}

async function copyText(text) {
  try {
    await navigator.clipboard.writeText(text);
    return true;
  } catch {
    const area = document.createElement("textarea");
    area.value = text;
    area.style.position = "fixed";
    area.style.opacity = "0";
    document.body.append(area);
    area.select();
    let ok = false;
    try { ok = document.execCommand("copy"); } catch { ok = false; }
    area.remove();
    return ok;
  }
}

/* ---------- empty / skeleton ---------- */

function emptyState(iconName, title, description) {
  return h("div", { class: "empty-state" },
    icon(iconName),
    h("h3", { text: title }),
    h("p", { text: description }),
  );
}

function skeletonRows(count = 4) {
  const box = h("div", { class: "skeleton" });
  for (let i = 0; i < count; i += 1) box.append(h("div", { class: "skeleton-row" }));
  return box;
}

/* ---------- tree loading ---------- */

async function loadTree() {
  try {
    const tree = await api("/api/tree");
    state.tree = tree;
    if (state.selectedPath && !foldersUnder(state.selectedPath).length) {
      state.selectedPath = null;
    }
    renderSidebar();
    if (!state.query) renderMain();
    if (tree.scanning) startPolling();
  } catch (error) {
    toast(error.message, "error");
  }
}

async function startPolling() {
  if (state.scanRunning) return;
  state.scanRunning = true;
  while (state.scanRunning) {
    let status;
    try {
      status = await api("/api/status");
    } catch {
      break;
    }
    updateIndexbar(status);
    if (!status.scanning) {
      state.scanRunning = false;
      await loadTree();
      const stats = status.lastStats;
      if (stats && (stats.updated || stats.removed)) {
        toast(`索引完成：更新 ${stats.updated} 个，移除 ${stats.removed} 个，耗时 ${stats.elapsed}s`, "success");
      }
      setTimeout(() => { els.indexbar.hidden = true; }, 1800);
      return;
    }
    await new Promise((resolve) => setTimeout(resolve, 800));
  }
  state.scanRunning = false;
}

function updateIndexbar(status) {
  if (!status || !status.scanning) return;
  const total = status.total || 0;
  const done = status.done || 0;
  els.indexbar.hidden = false;
  els.indexbarFill.style.width = total ? `${Math.round((done / total) * 100)}%` : "10%";
  els.indexbarText.textContent = total
    ? `正在索引 ${done}/${total} 个文件…`
    : "正在扫描会话目录…";
}

/* ---------- sidebar file tree ---------- */

function loadCollapsedPaths() {
  if (collapsedPaths) return collapsedPaths;
  try {
    const raw = localStorage.getItem(COLLAPSED_KEY);
    if (raw) {
      const list = JSON.parse(raw);
      collapsedPaths = new Set(Array.isArray(list) ? list : []);
      return collapsedPaths;
    }
  } catch {
    // Corrupt or unavailable storage: fall back to defaults.
  }
  collapsedPaths = new Set();
  return collapsedPaths;
}

function saveCollapsedPaths() {
  try {
    localStorage.setItem(COLLAPSED_KEY, JSON.stringify([...loadCollapsedPaths()]));
  } catch {
    // Ignore storage failures (private mode, quota, ...).
  }
}

function toggleNode(path) {
  const set = loadCollapsedPaths();
  if (set.has(path)) set.delete(path);
  else set.add(path);
  saveCollapsedPaths();
  renderSidebar();
}

function splitPath(path) {
  const normalized = String(path || "").replace(/\//g, "\\");
  const parts = normalized.split("\\").filter(Boolean);
  return parts.length ? parts : [String(path || "未知路径")];
}

function buildFolderTree(folders) {
  const roots = new Map();
  const ensureNode = (map, name, path) => {
    let node = map.get(name);
    if (!node) {
      node = {
        name,
        path,
        children: new Map(),
        folders: [],
        count: 0,
        totalSize: 0,
        lastActivity: null,
      };
      map.set(name, node);
    }
    return node;
  };

  for (const folder of folders) {
    let map = roots;
    let currentPath = "";
    let node = null;
    for (const part of splitPath(folder.path)) {
      currentPath = currentPath ? `${currentPath}\\${part}` : part;
      node = ensureNode(map, part, currentPath);
      map = node.children;
    }
    if (node) node.folders.push(folder);
  }

  const aggregate = (node) => {
    let count = 0;
    let size = 0;
    let last = null;
    for (const folder of node.folders) {
      count += folder.sessions.length;
      size += folder.totalSize;
      if (folder.lastActivity && (!last || folder.lastActivity > last)) {
        last = folder.lastActivity;
      }
    }
    for (const child of node.children.values()) {
      const sub = aggregate(child);
      count += sub.count;
      size += sub.size;
      if (sub.last && (!last || sub.last > last)) last = sub.last;
    }
    node.count = count;
    node.totalSize = size;
    node.lastActivity = last;
    return { count, size, last };
  };

  const rootList = [...roots.values()];
  for (const root of rootList) aggregate(root);
  rootList.sort((a, b) => a.name.localeCompare(b.name, "zh-CN"));
  return rootList;
}

function sessionPathInfo(session, folder) {
  const initial = session.cwdInitial || session.cwd || (folder && folder.path) || "";
  const last = session.cwdLast || initial;
  return {
    initial,
    last,
    changed: Boolean(initial && last && initial !== last),
  };
}

function pathLine(label, value) {
  const text = value || "路径未知";
  return h("div", { class: "path-line" },
    h("span", { class: "path-tag", text: label }),
    h("span", { class: "path-value", text, title: text }),
  );
}

function sessionLeaf(session, folder, depth) {
  const current = Boolean(state.preview && state.preview.sessionId === session.id);
  const paths = sessionPathInfo(session, folder);
  const title = `${session.title}\n启动: ${paths.initial || "路径未知"}`
    + (paths.changed ? `\n最后 cwd: ${paths.last}` : "");
  return h("button", {
    class: "session-leaf" + (current ? " current" : ""),
    type: "button",
    style: `--depth:${depth}`,
    title,
    onclick: () => openPreview(session.id),
  },
    icon("message"),
    h("span", { class: "session-leaf-title", text: session.title }),
    h("span", { class: "session-leaf-time", text: relativeTime(session.updatedAt) }),
  );
}

function renderTreeNode(node, depth) {
  const expanded = !loadCollapsedPaths().has(node.path);
  const hasChildren = node.children.size > 0
    || node.folders.some((folder) => folder.sessions.length > 0);
  const showChildren = hasChildren && expanded;
  const active = state.selectedPath === node.path;

  const toggle = hasChildren
    ? h("button", {
        class: "tree-toggle",
        type: "button",
        "aria-expanded": String(showChildren),
        "aria-label": `${showChildren ? "折叠" : "展开"} ${node.name}`,
        title: showChildren ? "折叠" : "展开",
        onclick: (event) => {
          event.stopPropagation();
          toggleNode(node.path);
        },
      }, icon("right"))
    : h("span", { class: "tree-toggle-spacer" });

  const row = h("div", {
    class: "tree-row" + (active ? " active" : ""),
    style: `--depth:${depth}`,
  },
    toggle,
    h("button", {
      class: "tree-label",
      type: "button",
      title: `${node.path}\n${node.count} 个会话 · ${formatSize(node.totalSize)}`,
      onclick: () => selectPath(node.path),
    },
      icon("folder"),
      h("span", { class: "tree-name", text: node.name }),
      node.count ? h("span", { class: "tree-count", text: String(node.count) }) : null,
    ),
  );

  if (!showChildren) return h("div", { class: "tree-node" }, row);

  const children = h("div", { class: "tree-children" });
  const childNodes = [...node.children.values()]
    .sort((a, b) => a.name.localeCompare(b.name, "zh-CN"));
  for (const child of childNodes) children.append(renderTreeNode(child, depth + 1));
  for (const folder of node.folders) {
    for (const session of folder.sessions) {
      children.append(sessionLeaf(session, folder, depth + 1));
    }
  }
  return h("div", { class: "tree-node" }, row, children);
}

function renderSidebar() {
  const tree = state.tree;
  const previousScroll = els.sidebar ? els.sidebar.scrollTop : 0;
  els.allFolders.classList.toggle("active", state.selectedPath === null);

  if (!tree) {
    els.folderList.replaceChildren();
    els.allCount.textContent = "0";
    els.stats.replaceChildren();
    return;
  }

  els.allCount.textContent = String(tree.stats.sessions);

  const root = h("div", { class: "tree" });
  for (const node of buildFolderTree(tree.folders)) {
    root.append(renderTreeNode(node, 0));
  }
  els.folderList.replaceChildren(root);

  els.stats.replaceChildren(
    h("div", { text: `${tree.stats.folders} 个文件夹 · ${tree.stats.sessions} 个会话` }),
    h("div", { text: `共 ${formatSize(tree.stats.totalSize)}` }),
  );
  if (els.sidebar) els.sidebar.scrollTop = previousScroll;
}

function foldersUnder(path) {
  if (!path || !state.tree) return state.tree ? state.tree.folders : [];
  const needle = String(path).toLowerCase().replace(/\\+$/, "");
  return state.tree.folders.filter((folder) => {
    const candidate = String(folder.path || "").toLowerCase();
    return candidate === needle || candidate.startsWith(`${needle}\\`);
  });
}

function selectPath(path) {
  state.selectedPath = path;
  if (path) {
    const collapsed = loadCollapsedPaths();
    if (collapsed.delete(path)) saveCollapsedPaths();
  }
  if (state.query) {
    state.query = "";
    state.searchResults = null;
    els.search.value = "";
  }
  renderSidebar();
  renderMain();
}

/* ---------- main list ---------- */

function renderMain() {
  if (!state.tree) {
    els.contentHead.replaceChildren();
    els.sessionList.replaceChildren(skeletonRows());
    return;
  }

  const folders = foldersUnder(state.selectedPath);
  const sessionCount = folders.reduce((sum, f) => sum + f.sessions.length, 0);
  const totalSize = folders.reduce((sum, f) => sum + f.totalSize, 0);
  const title = state.selectedPath || "全部会话";

  els.contentHead.replaceChildren(
    h("h1", { class: "content-title", text: title }),
    h("span", { class: "content-sub", text: `${sessionCount} 个会话 · ${formatSize(totalSize)}` }),
  );

  els.sessionList.replaceChildren();

  if (!sessionCount) {
    els.sessionList.append(emptyState(
      "message",
      "还没有会话",
      "运行 Claude Code 后，这里会自动出现会话记录。",
    ));
    return;
  }

  for (const folder of folders) {
    const section = h("section", { class: "folder-section" });
    section.append(h("div", { class: "folder-section-head" },
      icon("folder"),
      h("span", { class: "folder-section-path", text: folder.path }),
      h("span", {
        class: "folder-section-meta",
        text: `${folder.sessions.length} 个会话 · ${formatSize(folder.totalSize)}`,
      }),
    ));
    for (const session of folder.sessions) {
      section.append(sessionCard(session, folder));
    }
    els.sessionList.append(section);
  }
}

function sessionCard(session, folder) {
  const messageCount = session.messageCount
    ?? (session.userMsgs + session.assistantMsgs);
  const prompt = session.firstPrompt
    || (session.isEmpty ? "（该会话没有消息内容）" : "（没有记录到首条提问）");
  const paths = sessionPathInfo(session, folder);

  const badges = h("div", { class: "badges" },
    h("span", {
      class: "badge",
      text: relativeTime(session.updatedAt),
      title: exactTime(session.updatedAt),
    }),
    h("span", { class: "badge", text: `${messageCount} 条消息` }),
    h("span", { class: "badge", text: formatSize(session.size) }),
    session.model ? h("span", { class: "badge badge-accent", text: shortModel(session.model) }) : null,
    session.hasImages ? h("span", { class: "badge", text: "含图片" }) : null,
    session.isEmpty ? h("span", { class: "badge badge-warn", text: "空会话" }) : null,
    paths.changed ? h("span", { class: "badge badge-warn", text: "目录已切换" }) : null,
  );

  return h("article", { class: "card" + (session.isEmpty ? " is-empty" : "") },
    h("div", { class: "card-main" },
      h("div", { class: "card-title-row" },
        session.titleSource === "ai" ? icon("sparkle") : null,
        h("h3", { class: "card-title", text: session.title, title: session.title }),
      ),
      h("p", {
        class: "card-prompt" + (session.firstPrompt ? "" : " is-empty"),
        text: prompt,
        title: prompt,
      }),
      h("div", { class: "card-paths" },
        pathLine("启动", paths.initial),
        paths.changed ? pathLine("最后 cwd", paths.last) : null,
      ),
      badges,
    ),
    h("div", { class: "card-actions" },
      h("button", {
        class: "btn btn-ghost", type: "button",
        onclick: () => openPreview(session.id),
      }, "预览"),
      h("button", {
        class: "btn btn-primary", type: "button",
        title: "按上次会话状态 Resume（不加额外参数）",
        onclick: (event) => resumeSession(session, event.currentTarget, false),
      }, icon("play"), "Resume"),
      h("button", {
        class: "btn btn-warn-ghost", type: "button",
        title: "以 --dangerously-skip-permissions 全允许模式 Resume（跳过权限确认）",
        onclick: (event) => resumeSession(session, event.currentTarget, true),
      }, "全允许"),
      h("button", {
        class: "btn btn-ghost", type: "button", title: "复制默认 resume 命令",
        onclick: () => copyResume(session, paths.initial, false),
      }, icon("copy"), "复制"),
      h("button", {
        class: "btn btn-danger-ghost", type: "button", title: "删除会话",
        onclick: () => confirmDelete(session),
      }, icon("trash"), "删除"),
    ),
  );
}

/* ---------- search ---------- */

function onSearchInput() {
  const query = els.search.value.trim();
  state.query = query;
  clearTimeout(searchTimer);

  if (!query) {
    state.searchResults = null;
    renderMain();
    return;
  }

  state.searchResults = null;
  els.contentHead.replaceChildren(
    h("h1", { class: "content-title", text: `搜索 “${query}”` }),
    h("span", { class: "content-sub", text: "搜索中…" }),
  );
  els.sessionList.replaceChildren(skeletonRows(3));
  searchTimer = setTimeout(() => runSearch(query), 250);
}

async function runSearch(query) {
  if (!query || state.query !== query) return;
  try {
    const data = await api(`/api/search?q=${encodeURIComponent(query)}`);
    if (state.query !== query) return;
    state.searchResults = data;
    renderSearchResults();
  } catch (error) {
    toast(error.message, "error");
  }
}

function renderSearchResults() {
  const data = state.searchResults;
  els.contentHead.replaceChildren(
    h("h1", { class: "content-title", text: `搜索 “${state.query}”` }),
    h("span", {
      class: "content-sub",
      text: data ? `${data.results.length} 个会话命中` : "搜索中…",
    }),
  );
  els.sessionList.replaceChildren();

  if (!data) {
    els.sessionList.append(skeletonRows(3));
    return;
  }
  if (!data.results.length) {
    els.sessionList.append(emptyState(
      "search",
      "没有找到匹配的会话",
      "试试更短或更通用的关键词；1–2 个字也可以搜。",
    ));
    return;
  }

  for (const result of data.results) {
    const initialCwd = result.cwdInitial || result.cwd || result.projectDir;
    const lastCwd = result.cwdLast || initialCwd;
    const card = h("article", { class: "search-result" });
    card.append(h("div", { class: "search-result-head" },
      h("div", { class: "search-result-info" },
        h("h3", { class: "search-result-title", text: result.title }),
        h("div", { class: "search-result-path", text: initialCwd }),
        lastCwd !== initialCwd
          ? h("div", { class: "search-result-path2", text: `最后 cwd：${lastCwd}` })
          : null,
      ),
      h("span", { class: "search-result-count", text: `${result.matchCount} 处命中` }),
    ));
    for (const hit of result.hits) {
      card.append(h("button", {
        class: "hit", type: "button",
        title: "打开会话并定位到这条消息",
        onclick: () => openPreview(result.sessionId, { ordinal: hit.ordinal }),
      },
        h("span", { class: "hit-role", text: hit.role === "user" ? "你" : "AI" }),
        h("span", { html: hit.snippet }),
      ));
    }
    els.sessionList.append(card);
  }
}

/* ---------- preview drawer ---------- */

async function openPreview(sessionId, options = {}) {
  const limit = PAGE_SIZE;
  let offset = 0;
  if (Number.isInteger(options.ordinal) && options.ordinal >= 0) {
    offset = Math.floor(options.ordinal / limit) * limit;
  }
  state.preview = {
    sessionId,
    offset,
    limit,
    total: 0,
    messages: [],
    session: null,
    target: Number.isInteger(options.ordinal) ? options.ordinal : null,
  };
  els.drawer.hidden = false;
  els.backdrop.hidden = false;
  renderSidebar();
  els.drawerHead.replaceChildren();
  els.drawerBody.replaceChildren(skeletonRows(3));
  els.drawerFoot.replaceChildren();
  try {
    await loadPreviewPage(offset);
  } catch (error) {
    toast(error.message, "error");
    closeDrawer();
  }
}

async function loadPreviewPage(offset) {
  const preview = state.preview;
  if (!preview) return;
  const safeOffset = Math.max(0, offset);
  const data = await api(
    `/api/session/${encodeURIComponent(preview.sessionId)}?offset=${safeOffset}&limit=${preview.limit}`,
  );
  preview.session = data.session;
  preview.total = data.total;
  preview.offset = data.offset;
  preview.messages = data.messages;
  const target = preview.target;
  preview.target = null;
  renderDrawer();
  els.drawerBody.scrollTop = 0;
  if (target !== null) requestAnimationFrame(() => scrollToTarget(target));
}

function scrollToTarget(ordinal) {
  const node = els.drawerBody.querySelector(`[data-ordinal="${ordinal}"]`);
  if (!node) return;
  node.classList.add("target");
  node.scrollIntoView({ block: "center", behavior: "smooth" });
}

function renderDrawer() {
  const preview = state.preview;
  if (!preview || !preview.session) return;
  const session = preview.session;
  const paths = sessionPathInfo(session, null);

  els.drawerHead.replaceChildren(
    h("div", { class: "drawer-title-row" },
      h("h2", { class: "drawer-title", text: session.title }),
      h("button", {
        class: "btn btn-ghost btn-sm", type: "button", title: "关闭 (Esc)",
        onclick: closeDrawer,
      }, icon("close")),
    ),
    h("div", { class: "drawer-paths" },
      pathLine("启动目录", paths.initial),
      paths.changed ? pathLine("最后 cwd", paths.last) : null,
    ),
    h("div", {
      class: "drawer-meta",
      text: `${preview.total} 条消息 · ${formatSize(session.size)}`,
    }),
    h("div", {
      class: "drawer-note",
      text: "默认沿用上次会话的权限状态；点「全允许」才会加 --dangerously-skip-permissions。",
    }),
    h("div", { class: "drawer-actions" },
      h("button", {
        class: "btn btn-primary", type: "button",
        title: "按上次会话状态 Resume（不加额外参数）",
        onclick: (event) => resumeSession(session, event.currentTarget, false),
      }, icon("play"), "Resume"),
      h("button", {
        class: "btn btn-warn-ghost", type: "button",
        title: "以 --dangerously-skip-permissions 全允许模式 Resume（跳过权限确认）",
        onclick: (event) => resumeSession(session, event.currentTarget, true),
      }, "全允许"),
      h("button", {
        class: "btn btn-ghost", type: "button",
        onclick: () => copyResume(session, paths.initial, false),
      }, icon("copy"), "复制命令"),
    ),
  );

  els.drawerBody.replaceChildren();
  if (!preview.messages.length) {
    els.drawerBody.append(emptyState("message", "没有可显示的消息", "该会话可能是空的。"));
  } else {
    for (const message of preview.messages) {
      els.drawerBody.append(messageElement(message, preview.sessionId));
    }
  }
  renderDrawerFoot();
}

function renderDrawerFoot() {
  const preview = state.preview;
  if (!preview) return;
  const first = preview.messages.length ? preview.messages[0].ordinal + 1 : 0;
  const last = preview.messages.length
    ? preview.messages[preview.messages.length - 1].ordinal + 1
    : 0;
  const canPrev = preview.offset > 0;
  const canNext = preview.offset + preview.limit < preview.total;

  els.drawerFoot.replaceChildren(
    h("span", { text: preview.total ? `第 ${first}–${last} 条 / 共 ${preview.total} 条` : "共 0 条" }),
    h("div", { class: "pager" },
      h("button", {
        class: "btn btn-ghost btn-sm", type: "button", disabled: !canPrev,
        onclick: () => loadPreviewPage(preview.offset - preview.limit).catch((e) => toast(e.message, "error")),
      }, icon("left"), "更早"),
      h("button", {
        class: "btn btn-ghost btn-sm", type: "button", disabled: !canNext,
        onclick: () => loadPreviewPage(preview.offset + preview.limit).catch((e) => toast(e.message, "error")),
      }, "更晚", icon("right")),
    ),
  );
}

function messageElement(message, sessionId) {
  const isUser = message.role === "user";
  const body = h("div", { class: "msg-body" });
  body.append(h("div", { class: "msg-head" },
    h("span", { text: isUser ? "你" : "AI" }),
    h("span", { class: "msg-ordinal", text: `#${message.ordinal}` }),
    message.model ? h("span", { text: shortModel(message.model) }) : null,
    message.ts ? h("span", { text: relativeTime(message.ts), title: exactTime(message.ts) }) : null,
  ));

  switch (message.kind) {
    case "text":
      body.append(h("div", { class: "bubble", text: message.text || "" }));
      break;
    case "thinking":
      body.append(collapsible("思考过程", message.text));
      break;
    case "tool_use":
      body.append(collapsible(`工具 · ${message.toolName || "unknown"}`, message.text));
      break;
    case "tool_result":
      body.append(collapsible(
        message.meta && message.meta.is_error ? "工具结果（错误）" : "工具结果",
        message.text,
        Boolean(message.meta && message.meta.is_error),
      ));
      break;
    case "image": {
      const wrap = h("div", { class: "msg-image" });
      if (message.meta && message.meta.image) {
        const img = h("img", {
          alt: "会话图片",
          loading: "lazy",
          src: `/api/image/${encodeURIComponent(sessionId)}/${message.ordinal}`,
        });
        img.addEventListener("click", () => window.open(img.src, "_blank", "noopener"));
        wrap.append(img);
      } else {
        wrap.append(h("div", { class: "bubble", text: message.text || "[图片]" }));
      }
      body.append(wrap);
      break;
    }
    default:
      body.append(h("div", { class: "bubble", text: message.text || "" }));
  }

  return h("div", {
    class: `msg msg-${message.role}`,
    dataset: { ordinal: String(message.ordinal) },
  }, h("div", { class: "msg-avatar", text: isUser ? "你" : "C" }), body);
}

function collapsible(summary, text, isError = false) {
  return h("details", { class: "msg-detail" + (isError ? " is-error" : "") },
    h("summary", {}, h("span", { text: summary })),
    h("pre", { class: "msg-pre", text: text || "（空）" }),
  );
}

function closeDrawer() {
  els.drawer.hidden = true;
  els.backdrop.hidden = true;
  state.preview = null;
  renderSidebar();
}

/* ---------- actions ---------- */

async function resumeSession(session, button, fullPermission = false) {
  if (button) button.disabled = true;
  try {
    const result = await api("/api/resume", {
      method: "POST",
      body: {
        sessionId: session.id,
        fullPermission: Boolean(fullPermission),
      },
    });
    if (result.ok) {
      toast(`已在终端中启动：${result.command}`, "success");
    } else {
      const copied = await copyText(result.command);
      toast(
        `${result.error || "无法自动打开终端"}${copied ? "，命令已复制" : ""}`,
        "warning",
      );
    }
  } catch (error) {
    toast(error.message, "error");
  } finally {
    if (button) setTimeout(() => { button.disabled = false; }, 800);
  }
}

async function copyResume(session, cwd, fullPermission = false) {
  let command = `cd /d "${cwd || ""}" && claude --resume ${session.id}`;
  if (fullPermission) command += " --dangerously-skip-permissions";
  const ok = await copyText(command);
  toast(ok ? `已复制：${command}` : "复制失败", ok ? "success" : "error");
}

function confirmDelete(session) {
  showConfirm({
    title: "删除这个会话？",
    body: `「${session.title}」的文件将被移动到 trash/ 目录，可从那里手动恢复。`,
    confirmLabel: "移动到 trash",
    danger: true,
  }).then(async (confirmed) => {
    if (!confirmed) return;
    try {
      const result = await api(
        `/api/session/${encodeURIComponent(session.id)}/delete`,
        { method: "POST", body: {} },
      );
      toast(`已移入 trash：${result.trashedTo || ""}`, "success");
      if (state.preview && state.preview.sessionId === session.id) closeDrawer();
      await loadTree();
      if (state.query) runSearch(state.query);
    } catch (error) {
      toast(error.message, "error");
    }
  });
}

function showConfirm({ title, body, confirmLabel = "确定", danger = false }) {
  return new Promise((resolve) => {
    const close = (value) => {
      overlay.remove();
      document.removeEventListener("keydown", onKey);
      resolve(value);
    };
    const onKey = (event) => {
      if (event.key === "Escape") close(false);
    };
    const confirmButton = h("button", {
      class: `btn ${danger ? "btn-danger-ghost" : "btn-primary"}`,
      type: "button",
      onclick: () => close(true),
    }, confirmLabel);
    const overlay = h("div", { class: "modal-overlay", role: "dialog", "aria-modal": "true" },
      h("div", { class: "modal" },
        h("h2", { class: "modal-title", text: title }),
        h("p", { class: "modal-body", text: body }),
        h("div", { class: "modal-actions" },
          h("button", {
            class: "btn btn-ghost", type: "button",
            onclick: () => close(false),
          }, "取消"),
          confirmButton,
        ),
      ),
    );
    overlay.addEventListener("click", (event) => {
      if (event.target === overlay) close(false);
    });
    document.addEventListener("keydown", onKey);
    els.modalRoot.append(overlay);
    confirmButton.focus();
  });
}

/* ---------- wiring ---------- */

els.search.addEventListener("input", onSearchInput);
els.allFolders.addEventListener("click", () => selectPath(null));
els.backdrop.addEventListener("click", closeDrawer);
els.retry.addEventListener("click", async () => {
  try {
    await fetch("/api/status", { cache: "no-store" });
    markOnline();
  } catch {
    toast("仍然无法连接，请确认 start.bat 已启动", "warning");
  }
});
els.refresh.addEventListener("click", async () => {
  els.refresh.disabled = true;
  try {
    await api("/api/rescan", { method: "POST", body: {} });
    els.indexbar.hidden = false;
    els.indexbarFill.style.width = "10%";
    els.indexbarText.textContent = "正在扫描会话目录…";
    startPolling();
  } catch (error) {
    toast(error.message, "error");
  } finally {
    setTimeout(() => { els.refresh.disabled = false; }, 600);
  }
});

document.addEventListener("keydown", (event) => {
  if ((event.ctrlKey || event.metaKey) && event.key.toLowerCase() === "k") {
    event.preventDefault();
    els.search.focus();
    els.search.select();
    return;
  }
  if (event.key === "Escape" && state.preview && !els.modalRoot.childElementCount) {
    closeDrawer();
  }
});

loadTree().then(() => {
  if (state.tree && state.tree.scanning) startPolling();
});
