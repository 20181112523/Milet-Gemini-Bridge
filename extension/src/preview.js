// 本地预览页控制逻辑（独立外置模块，正式扩展包不打包本文件）

import { mountGeminiBridgeOverlay } from "./bridge_overlay.js";
import { MockWorkbenchBackend, SCENARIOS } from "./mock_fixtures.js";
import { TURN_PROGRESS_STORAGE_KEY, fnv1a32Hex, normalizeQueryText } from "./turn_progress.js";

const mock = new MockWorkbenchBackend("pending");
const previewNow = Date.now();
const turn1Hash = fnv1a32Hex(normalizeQueryText("帮我检查 SearchBar.tsx 的空输入提交逻辑并补丁修复"));
const previewPath = location.pathname || "/preview.html";
const previewTurnStoreData = {
  version: 1,
  chats: {
    [previewPath]: {
      updatedAt: previewNow - 60_000,
      turns: [
        {
          turnKey: `0:${turn1Hash}`,
          turnIndex: 0,
          queryHash: turn1Hash,
          status: "finished",
          startedAt: previewNow - 140_000,
          endedAt: previewNow - 95_000,
          elapsedMs: 45_000,
          latestProgressId: "prev_t1_p2",
          stage: "verify",
          step: "3/3",
          needAttention: false,
          plan: [
            { item: "检查 SearchBar.tsx 提交处理逻辑", status: "done" },
            { item: "补丁增加 query.trim() 清洗", status: "done" },
            { item: "运行 npm test 验证既有单测", status: "done" },
          ],
          timeline: [
            { id: "prev_t1_p1", type: "message", ts: previewNow - 138_000, summary: "先看一下 `SearchBar.tsx` 的表单提交实现和相关单测。", stage: "explore" },
            { id: "prev_t1_r1", type: "tool", ts: previewNow - 134_000, action: "read_lines", status: "succeeded", summary: "读取 /workspace/acme-web/src/components/SearchBar.tsx", projectId: "acme-web", durationMs: 85 },
            { id: "prev_t1_r2", type: "tool", ts: previewNow - 132_000, action: "search_files", status: "succeeded", summary: "搜索 SearchBar 引用与测试用例", projectId: "acme-web", durationMs: 120 },
            { id: "prev_t1_e1", type: "tool", ts: previewNow - 120_000, action: "apply_patch", status: "succeeded", summary: "修改 /workspace/acme-web/src/components/SearchBar.tsx", projectId: "acme-web", durationMs: 240 },
            { id: "prev_t1_p2", type: "message", ts: previewNow - 100_000, summary: "补丁和 48 条单测都过了，正在整理最终答复。", stage: "verify" },
          ],
          claimedProgressIds: ["prev_t1_p1", "prev_t1_p2"],
          claimedToolIds: ["prev_t1_r1", "prev_t1_r2", "prev_t1_e1"],
        },
      ],
    },
  },
};
const previewTurnStorage = {
  async get(key) {
    return key === TURN_PROGRESS_STORAGE_KEY ? JSON.parse(JSON.stringify(previewTurnStoreData)) : null;
  },
  async set() {},
};

const transport = {
  mode: "preview",
  browserKind: "chromium",
  extensionId: "",
  iconUrl: "icons/icon.svg",
  turnProgressStorage: previewTurnStorage,
  getDashboard: async (options = null) => {
    const dash = await mock.getDashboard(options);
    return {
      ...dash,
      activeCalls: [
        {
          id: "prev_t2_run1",
          action: "run_command",
          projectId: "acme-web",
          sessionPath: previewPath,
          startedAt: new Date(previewNow - 6_000).toISOString(),
          summary: "node extension/test_frontend.mjs",
        },
      ],
      progressUpdates: [
        {
          id: "prev_t2_p2",
          cid: "conn_gemini_web",
          projectId: "acme-web",
          sessionPath: previewPath,
          stage: "verify",
          step: "2/3",
          summary: "正在运行 `node extension/test_frontend.mjs` 验证多轮隔离与持久化回挂。",
          plan: [
            { item: "核对多轮时间线聚合逻辑", status: "done" },
            { item: "运行前端全量回归测试", status: "in_progress" },
            { item: "产出 Firefox / Chromium 双端包", status: "pending" },
          ],
          needAttention: false,
          createdAt: new Date(previewNow - 7_000).toISOString(),
        },
        {
          id: "prev_t2_p1",
          cid: "conn_gemini_web",
          projectId: "acme-web",
          sessionPath: previewPath,
          stage: "explore",
          step: "1/3",
          summary: "已读取 `turn_progress.js` 和 `bridge_overlay.js`，准备开始回归测试。",
          plan: [],
          needAttention: false,
          createdAt: new Date(previewNow - 18_000).toISOString(),
        },
      ],
    };
  },
  saveProjectPolicy: (projectId, policy, revision) =>
    mock.saveProjectPolicy(projectId, policy, revision),
  listApprovals: () => mock.listApprovals(),
  decideApproval: (id, decision) => mock.decideApproval(id, decision),
  listActivity: async (cursor = null) => {
    const res = await mock.listActivity(cursor);
    if (cursor) return res;
    return {
      ...res,
      items: [
        {
          id: "prev_t2_patch1",
          action: "apply_patch",
          actionLabel: "局部修改文件",
          status: "succeeded",
          projectId: "acme-web",
          sessionPath: previewPath,
          createdAt: new Date(previewNow - 11_000).toISOString(),
          summary: "修改 /workspace/acme-web/extension/src/bridge_overlay.js",
        },
        {
          id: "prev_t2_read2",
          action: "read_lines",
          actionLabel: "按行读取代码",
          status: "succeeded",
          projectId: "acme-web",
          sessionPath: previewPath,
          createdAt: new Date(previewNow - 14_000).toISOString(),
          summary: "读取 /workspace/acme-web/extension/src/turn_progress.js",
        },
        {
          id: "prev_t2_read1",
          action: "read_file",
          actionLabel: "读取文件",
          status: "succeeded",
          projectId: "acme-web",
          sessionPath: previewPath,
          createdAt: new Date(previewNow - 15_000).toISOString(),
          summary: "读取 /workspace/acme-web/extension/build.mjs",
        },
        ...(res.items || []),
      ],
    };
  },
  clearActivity: () => mock.clearActivity(),
  pickWorkspaceDirectory: (initialPath = "") => mock.pickWorkspaceDirectory(initialPath),
  addWorkspace: (path, name = "", makeDefault = false) => mock.addWorkspace(path, name, makeDefault),
  removeWorkspace: (projectId) => mock.removeWorkspace(projectId),
  stopCall: () => Promise.resolve({ ok: true }),
  revealPath: (path, projectId = null) => mock.revealPath(path, projectId),
  resolveFileCard: (fileRef) =>
    Promise.resolve({
      path: `/workspace/acme-web/${String(fileRef ?? "").replace(/^\/+/, "")}`,
      kind: "file",
    }),
  revealFileCard: (fileRef) => mock.revealPath(String(fileRef ?? ""), "acme-web"),
  enqueueNote: (text, mode = "note", cid = "*", options = {}) => mock.enqueueNote(text, mode, cid, options),
  cancelNote: (id) => mock.cancelNote(id),
  deleteNote: (id) => mock.deleteNote(id),
  chatTicket: (cid, path, draftToken, lookupOnly = false) =>
    Promise.resolve({
      sessionToken: draftToken || "preview-token-0001",
      cid,
      path,
      lookupOnly: Boolean(lookupOnly),
    }),
  setSessionMode: (cid, path, mode) => mock.setSessionMode(cid, path, mode),
  setSessionProject: (cid, path, project) => mock.setSessionProject(cid, path, project),
  setLanguage: (lang) =>
    Promise.resolve({
      uiLanguage: {
        pref: String(lang ?? "auto"),
        effective: lang === "en" ? "en" : lang === "zh-CN" ? "zh-CN" : "en",
        supported: ["en", "zh-CN"],
      },
    }),
  checkUpdate: () =>
    Promise.resolve({
      ok: true,
      currentVersion: "0.2.0",
      latestVersion: "0.2.0",
      hasUpdate: false,
      repoUrl: "https://github.com/20181112523/Milet-Gemini-Bridge",
      releaseUrl: "https://github.com/20181112523/Milet-Gemini-Bridge/releases/latest",
    }),
};

const overlay = mountGeminiBridgeOverlay({
  transport,
  theme: "dark",
  shadowMode: "open",
});

const scenarioSel = document.getElementById("scenario-select");
for (const sc of SCENARIOS) {
  const opt = document.createElement("option");
  opt.value = sc.id;
  opt.textContent = `场景：${sc.label}`;
  if (sc.id === "pending") opt.selected = true;
  scenarioSel.append(opt);
}

scenarioSel.addEventListener("change", () => {
  mock.setScenario(scenarioSel.value);
  overlay.refresh(true);
});

const viewChatBtn = document.getElementById("view-chat");
const viewHomeBtn = document.getElementById("view-home");
const chatView = document.getElementById("chat-view");
const homeView = document.getElementById("home-view");
const composerEl = document.querySelector(".composer-dock .gemini-composer");

function setView(mode) {
  const isChat = mode === "chat";
  chatView.hidden = !isChat;
  homeView.hidden = isChat;
  viewChatBtn.setAttribute("aria-pressed", String(isChat));
  viewHomeBtn.setAttribute("aria-pressed", String(!isChat));
  if (isChat) composerEl.setAttribute("data-gemini-bridge-composer", "1");
  else composerEl.removeAttribute("data-gemini-bridge-composer");
  overlay.refresh(false);
}

viewChatBtn.addEventListener("click", () => setView("chat"));
viewHomeBtn.addEventListener("click", () => setView("home"));

const chatCol = document.getElementById("chat-col");
let consentSeq = 0;
document.getElementById("spawn-consent").addEventListener("click", () => {
  setView("chat");
  consentSeq += 1;
  const card = document.createElement("div");
  card.className = "fake-web-consent";
  const sourceHeading = document.createElement("h3");
  sourceHeading.style.cssText = "margin:0;font-size:12px;font-weight:600;color:var(--muted);";
  sourceHeading.textContent = "Gemini Bridge";
  const title = document.createElement("div");
  title.className = "fake-web-consent-title";
  title.textContent = `Gemini 网页层确认（模拟 #${consentSeq}）：是否允许 Gemini Bridge 调用 read_project_files？`;
  const row = document.createElement("div");
  row.className = "fake-web-consent-btns";

  const makeBtn = (label, primary = false) => {
    const b = document.createElement("button");
    b.type = "button";
    b.className = primary ? "fake-web-btn primary" : "fake-web-btn";
    b.textContent = label;
    b.addEventListener("click", () => {
      title.textContent = `已选择「${label}」（网页层模拟卡片已处理）`;
      row.remove();
    });
    return b;
  };
  row.append(makeBtn("允许一次", true), makeBtn("始终允许"), makeBtn("不允许"));
  card.append(sourceHeading, title, row);
  chatCol.append(card);
  card.scrollIntoView({ behavior: "smooth", block: "end" });
  overlay.rescanConsent();
});

const themeBtn = document.getElementById("theme-btn");
let currentTheme = "dark";
themeBtn.addEventListener("click", () => {
  currentTheme = currentTheme === "dark" ? "light" : "dark";
  if (currentTheme === "light") document.documentElement.setAttribute("data-theme", "light");
  else document.documentElement.removeAttribute("data-theme");
  themeBtn.textContent = currentTheme === "dark" ? "深色" : "浅色";
  overlay.setTheme(currentTheme);
});
