// 跨浏览器 Native Messaging v1 + 独立桌面伴侣同进程桥接客户端
// 兼容 Firefox browser.*、Chrome / Edge / Brave chrome.* 以及 pywebview 桌面伴侣

export const HOST = "com.geminibridge.host";

export function isDesktopApp() {
  try {
    const proto = globalThis.location?.protocol ?? "";
    if (proto === "moz-extension:" || proto === "chrome-extension:") return false;
    if (globalThis.__GEMINI_BRIDGE_DESKTOP__ === true) return true;
    if (typeof globalThis.pywebview?.api?.dispatch === "function") return true;
    const search = globalThis.location?.search ?? "";
    return new URLSearchParams(search).get("desktop") === "1";
  } catch {
    return false;
  }
}

function waitForDesktopApi(timeoutMs = 5000) {
  if (typeof globalThis.pywebview?.api?.dispatch === "function") {
    return Promise.resolve(globalThis.pywebview.api);
  }
  return new Promise((resolve, reject) => {
    let settled = false;
    const finish = (ok, val) => {
      if (settled) return;
      settled = true;
      clearTimeout(timer);
      globalThis.removeEventListener?.("pywebviewready", onReady);
      if (ok) resolve(val);
      else reject(val);
    };
    const onReady = () => {
      if (typeof globalThis.pywebview?.api?.dispatch === "function") {
        finish(true, globalThis.pywebview.api);
      }
    };
    const timer = setTimeout(() => {
      if (typeof globalThis.pywebview?.api?.dispatch === "function") {
        finish(true, globalThis.pywebview.api);
      } else {
        finish(
          false,
          Object.assign(new Error("桌面伴侣桥接尚未就绪，请稍后刷新重试。"), {
            code: "desktop_not_ready",
          })
        );
      }
    }, timeoutMs);
    globalThis.addEventListener?.("pywebviewready", onReady, { once: true });
  });
}

function classifyNativeError(rawMessage) {
  const text = String(rawMessage ?? "");
  const lower = text.toLowerCase();
  if (
    lower.includes("specified native messaging host not found") ||
    lower.includes("no such native application") ||
    lower.includes("native host has exited") ||
    lower.includes("access to the specified native messaging host is forbidden")
  ) {
    return {
      code: "host_not_installed",
      message: "未检测到本机 Gemini Bridge 通信助手（请先运行安装脚本并注册当前浏览器）。",
    };
  }
  return {
    code: "native_disconnected",
    message: text || "无法连接到本机 Gemini Bridge 助手。",
  };
}

async function sendNativeRaw(host, payload) {
  if (isDesktopApp()) {
    const api = await waitForDesktopApi();
    return api.dispatch(payload);
  }
  if (globalThis.browser?.runtime?.sendNativeMessage) {
    return globalThis.browser.runtime.sendNativeMessage(host, payload).catch((err) => {
      const info = classifyNativeError(err?.message ?? err);
      throw Object.assign(new Error(info.message), { code: info.code });
    });
  }
  if (globalThis.chrome?.runtime?.sendNativeMessage) {
    return new Promise((resolve, reject) => {
      try {
        globalThis.chrome.runtime.sendNativeMessage(host, payload, (reply) => {
          const lastErr = globalThis.chrome.runtime.lastError;
          if (lastErr) {
            const info = classifyNativeError(lastErr.message);
            reject(Object.assign(new Error(info.message), { code: info.code }));
            return;
          }
          resolve(reply);
        });
      } catch (err) {
        const info = classifyNativeError(err?.message ?? err);
        reject(Object.assign(new Error(info.message), { code: info.code }));
      }
    });
  }
  return Promise.reject(
    Object.assign(new Error("当前浏览器环境未提供本机通信接口（nativeMessaging）。"), {
      code: "unavailable",
    })
  );
}

async function request(op, fields = {}) {
  const reply = await sendNativeRaw(HOST, { v: 1, op, ...fields });
  if (reply?.v !== 1 || reply.ok !== true) {
    throw Object.assign(new Error(reply?.error?.message ?? "本机消息协议不匹配"), {
      code: reply?.error?.code ?? "protocol",
    });
  }
  return reply.data;
}

let supportsDashboardChatPath = true;
export async function getDashboard(options = null) {
  const chatPath =
    typeof options === "string"
      ? options
      : typeof options?.chatPath === "string"
        ? options.chatPath
        : "";
  if (chatPath && supportsDashboardChatPath) {
    try {
      return await request("dashboard.get", { chatPath });
    } catch (error) {
      if (error?.code !== "invalid_request") throw error;
      supportsDashboardChatPath = false;
    }
  }
  return request("dashboard.get");
}

export const saveProjectPolicy = (projectId, policy, revision) =>
  request("policy.save", { projectId, policy, revision });

export async function listApprovals() {
  const items = [];
  let cursor = null;
  do {
    const page = await request("approvals.list", cursor ? { cursor } : {});
    items.push(...(page?.items ?? []));
    cursor = page?.nextCursor ?? null;
  } while (cursor);
  return { items };
}

export const decideApproval = (id, decision) => request("approvals.decide", { id, decision });

export const listActivity = (cursor = null) => request("activity.list", { cursor });

export const clearActivity = () => request("activity.clear", {});

export const revealPath = (path, projectId = null) => request("path.reveal", { path, projectId });

export const resolveFileCard = (fileRef, chatPath) =>
  request("fileCards.resolve", { fileRef, chatPath });

export const revealFileCard = (fileRef, chatPath) =>
  request("fileCards.reveal", { fileRef, chatPath });

export const pickWorkspaceDirectory = (initialPath = "") =>
  request("projects.pick", initialPath ? { initialPath } : {});

export const addWorkspace = (path, name = "", makeDefault = false) =>
  request("projects.add", { path, name, makeDefault });

export const setDriveRoots = (allowed) =>
  request("access.setDriveRoots", { allowed: Boolean(allowed) });

export async function removeWorkspace(projectId) {
  const pid = String(projectId ?? "").trim();
  if (isDesktopApp()) {
    const api = await waitForDesktopApi();
    if (typeof api.remove_project === "function") {
      const reply = await api.remove_project(pid);
      if (!reply?.ok) {
        throw Object.assign(new Error(reply?.error || "移除工作区失败。"), {
          code: reply?.code || "remove_failed",
        });
      }
      return reply;
    }
  }
  return request("projects.remove", { projectId: pid });
}

export const stopCall = (id) => request("calls.stop", { id });

export const enqueueNote = (text, mode = "note", cid = "*", options = {}) =>
  request("notes.enqueue", {
    text,
    mode,
    cid,
    ...(options?.sessionPath ? { sessionPath: options.sessionPath } : {}),
    ...(options?.scope ? { scope: options.scope } : {}),
    ...(options?.from ? { from: options.from } : {}),
  });

export const cancelNote = (id) => request("notes.cancel", { id });

export const deleteNote = (id) => request("notes.delete", { id });

export const chatTicket = (cid, path, draftToken, lookupOnly = false) =>
  request("session.ticket", { cid, path, lookupOnly, ...(draftToken ? { draftToken } : {}) });

export const setSessionMode = (cid, path, mode) =>
  request("session.mode", { cid, path, mode });

export const setSessionProject = (cid, path, project) =>
  request("session.project", { cid, path, project });

export const resetSessionProject = (cid, path, normal = false) =>
  request("session.projectReset", { cid, path, ...(normal ? { normal: true } : {}) });

export async function setPendingWorkspace(project, cid = "") {
  if (!isDesktopApp()) return null;
  const api = await waitForDesktopApi();
  if (typeof api.set_pending_workspace !== "function") return null;
  return api.set_pending_workspace(project ?? null, String(cid ?? ""));
}

export const setSessionName = (number, name) => request("session.name", { number, name });
export const setConnectionName = (cid, name) => request("connections.name", { cid, name });
export const getServiceCard = async () => (await waitForDesktopApi()).service_card();
export const setDesktopSecretUrl = (enabled) => request("prefs.setDesktopSecretUrl", { enabled });
export const launchDesktop = () => request("desktop.launch");
export const openDesktopTab = (tab) => request("desktop.openTab", { tab });
export const saveConnectionPrefs = (prefs) => request("connection.save", prefs);
export const applyConnectionPrefs = () => request("connection.apply");
export const startNativeRelayLogin = (relayUrl = "") =>
  request("connection.relayLogin", relayUrl ? { relayUrl: String(relayUrl) } : {});
export const setLanguage = (lang) =>
  request("prefs.setLanguage", { lang: String(lang ?? "auto") });

export const sendDesktopNotification = (title, message) =>
  request("notify.send", { title: String(title ?? ""), message: String(message ?? "") });

// 以下为独立桌面伴侣专属桥接调用（浏览器扩展环境不使用）
export async function getDesktopInfo() {
  const api = await waitForDesktopApi();
  return api.get_desktop_info();
}

export async function approveLink(rawCode) {
  const api = await waitForDesktopApi();
  return api.approve_link(String(rawCode ?? ""));
}

export async function pickFolderAndAdd() {
  const api = await waitForDesktopApi();
  return api.pick_folder_and_add();
}

export async function addDesktopFolder(path) {
  const api = await waitForDesktopApi();
  return api.add_folder_path(path);
}

export async function copyDesktopText(text) {
  const api = await waitForDesktopApi();
  return api.copy_text(String(text ?? ""));
}

export async function setAlwaysOnTop(enabled) {
  const api = await waitForDesktopApi();
  return api.set_always_on_top(Boolean(enabled));
}

export async function openTailscale() {
  const api = await waitForDesktopApi();
  return api.open_tailscale();
}

export async function startRelayLogin(relayUrl) {
  if (!isDesktopApp()) {
    return startNativeRelayLogin(relayUrl);
  }
  const api = await waitForDesktopApi();
  return api.start_relay_login(String(relayUrl || ""));
}

export async function openSkillFolder() {
  const api = await waitForDesktopApi();
  return api.open_skill_folder();
}

export async function startDesktopService(config) {
  const api = await waitForDesktopApi();
  return api.start_service(config ?? null);
}

export async function stopDesktopService() {
  const api = await waitForDesktopApi();
  return api.stop_service();
}

export async function restartDesktopService(config) {
  const api = await waitForDesktopApi();
  return api.restart_service(config ?? null);
}

export async function rotateSecretUrl() {
  const api = await waitForDesktopApi();
  return api.rotate_secret_url();
}

// Cloudflare 固定域名引导配置（仅独立桌面伴侣支持）
export async function cfStatus() {
  const api = await waitForDesktopApi();
  return api.cf_status();
}

export async function cfLogin(relogin = false) {
  const api = await waitForDesktopApi();
  return api.cf_login(Boolean(relogin));
}

export async function cfZones() {
  const api = await waitForDesktopApi();
  return api.cf_zones();
}

export async function cfTunnels() {
  const api = await waitForDesktopApi();
  return api.cf_tunnels();
}

export async function cfApply(payload) {
  const api = await waitForDesktopApi();
  return api.cf_apply(payload ?? {});
}

// 本地自动审批与提示音设置（仅独立桌面伴侣支持）
export async function getUiSettings() {
  const api = await waitForDesktopApi();
  return api.ui_settings();
}

export async function setUiSettings(config) {
  const api = await waitForDesktopApi();
  return api.set_ui_settings(config ?? {});
}

export async function playUiChime(level = "normal") {
  const api = await waitForDesktopApi();
  return api.play_ui_chime(String(level || "normal"));
}

// 上下文水位、检查点与记忆库（仅独立桌面伴侣支持）
export async function getContextMetrics() {
  const api = await waitForDesktopApi();
  return api.context_metrics();
}

export async function setContextLimit(limit) {
  const api = await waitForDesktopApi();
  return api.set_context_limit(Number(limit));
}

export async function resetContextBaseline() {
  const api = await waitForDesktopApi();
  return api.reset_context_baseline();
}

export async function getCompactPrompt() {
  const api = await waitForDesktopApi();
  return api.compact_prompt();
}

export async function createCheckpoint(title = "") {
  const api = await waitForDesktopApi();
  return api.create_checkpoint(String(title ?? ""));
}

export async function getMemoryProjects() {
  const api = await waitForDesktopApi();
  return api.memory_projects();
}

export async function listMemories(query = "", project = "", kind = "") {
  const api = await waitForDesktopApi();
  return api.memory_list(String(query ?? ""), String(project ?? ""), String(kind ?? ""));
}

export async function saveMemory(record) {
  const api = await waitForDesktopApi();
  return api.memory_save(record ?? {});
}

export async function deleteMemory(memoryId) {
  const api = await waitForDesktopApi();
  return api.memory_delete(String(memoryId ?? ""));
}

export async function listCheckpoints(query = "") {
  const api = await waitForDesktopApi();
  return api.checkpoint_list(String(query ?? ""));
}

export async function readCheckpoint(checkpointId) {
  const api = await waitForDesktopApi();
  return api.checkpoint_read(String(checkpointId ?? ""));
}

export async function deleteCheckpoint(checkpointId) {
  const api = await waitForDesktopApi();
  return api.checkpoint_delete(String(checkpointId ?? ""));
}

export async function injectMemory(payload) {
  const api = await waitForDesktopApi();
  return api.memory_inject(payload ?? {});
}

export async function getMemoryStats() {
  const api = await waitForDesktopApi();
  return api.memory_stats();
}

export async function setAutoMemory(enabled = false) {
  const api = await waitForDesktopApi();
  return api.set_auto_memory(Boolean(enabled));
}

export async function getUpdateBadge() {
  const api = await waitForDesktopApi();
  return api.update_badge();
}

export async function checkUpdate(force = false) {
  const api = await waitForDesktopApi();
  return api.update_check(Boolean(force));
}

export async function applyUpdate(downloadUrl = "") {
  const api = await waitForDesktopApi();
  return api.update_apply(String(downloadUrl ?? ""));
}

export async function getGlobalPolicy() {
  const api = await waitForDesktopApi();
  return api.global_policy();
}

export async function setGlobalPolicy(policy) {
  const api = await waitForDesktopApi();
  return api.set_global_policy(policy ?? {});
}
