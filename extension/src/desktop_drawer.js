// Both native entry points mount the same Shadow DOM and decision handlers as Gemini Web.
import { connectionNameForm, mountGeminiBridgeOverlay } from "./bridge_overlay.js";
import * as api from "./api.js";
import { applyDomI18n, syncLangFromDashboard, t } from "./i18n.js";

function desktopTransport() {
  return {
    mode: "desktop",
    managed: true,
    getDashboard: () => api.getDashboard(),
    listApprovals: api.listApprovals,
    listActivity: api.listActivity,
    stopCall: api.stopCall,
    enqueueNote: api.enqueueNote,
    preferredConnectionId: localStorage.getItem("gb.desktop.connection") || "",
    setPreferredConnectionId: id => localStorage.setItem("gb.desktop.connection", id),
  };
}

// This surface has its own non-activating HWND. Keep the full drawer in its
// original window so it can take keyboard focus without moving the toolbar.
export function mountToolbar() {
  const media = matchMedia("(prefers-color-scheme: dark)");
  const theme = () => media.matches ? "dark" : "light";
  const start = () => {
    const native = window.pywebview.api;
    const transport = {
      ...desktopTransport(),
      toolbarOnly: true,
      openTab: tab => native.open_tab(tab),
      openService: () => native.open_tab("setup"),
      connectorState: (name, cid) => native.connector_state(name, cid || ""),
      moveAnchor: (dx, dy, final) => native.move_anchor(dx, dy, final),
      reportBounds: (...args) => native.toolbar_bounds(...args),
      setConnector: (name, active, cid) => native.set_connector(name, active, cid || ""),
      supportsTickets: true,
    };
    const overlay = mountGeminiBridgeOverlay({ transport, theme: theme() });
    media.addEventListener("change", () => overlay.setTheme(theme()));
    window.__bridgeLayout = layout => overlay.setToolbarLayout(layout);
    window.addEventListener("contextmenu", event => {
      event.preventDefault();
      native.reset_anchor();
    });
    native.toolbar_ready();
  };
  if (window.pywebview?.api?.toolbar_ready) start();
  else window.addEventListener("pywebviewready", start, { once: true });
}

export function mountDrawer(service) {
  const root = document.documentElement;
  const media = matchMedia("(prefers-color-scheme: dark)");
  const theme = () => media.matches ? "dark" : "light";
  let overlay;

  const closeDrawer = () => window.pywebview.api.dismiss_drawer();
  const transport = {
    decideApproval: api.decideApproval,
    saveProjectPolicy: api.saveProjectPolicy,
    pickWorkspaceDirectory: api.pickWorkspaceDirectory,
    addWorkspace: api.addWorkspace,
    removeWorkspace: api.removeWorkspace,
    setDriveRoots: api.setDriveRoots,
    setLanguage: api.setLanguage,
    setConnectionName: api.setConnectionName,
    setSessionName: api.setSessionName,
    setSessionMode: api.setSessionMode,
    setSessionProject: api.setSessionProject,
    setDesktopSecretUrl: api.setDesktopSecretUrl,
    revealPath: api.revealPath,
    cancelNote: api.cancelNote,
    startTunnel: () => api.restartDesktopService({ mode: "tunnel" }),
    approveLink: code => api.approveLink(code),
    copyText: text => api.copyDesktopText(text),
    openService: () => open("service"),
    closeDrawer,
  };
  const follow = document.getElementById("desktop-follow");
  const close = document.getElementById("desktop-close");
  const openPerms = document.getElementById("desktop-open-permissions");
  close.addEventListener("click", closeDrawer);
  if (openPerms) {
    openPerms.hidden = false;
    openPerms.addEventListener("click", () => open("settings"));
  }
  follow.addEventListener("change", async () => {
    follow.checked = await window.pywebview.api.set_island_enabled(follow.checked);
  });

  let timer, generation = 0;
  async function refreshService() {
    const current = generation;
    const info = await api.getServiceCard();
    if (generation !== current) return;
    if (syncLangFromDashboard(info.uiLanguage)) applyDomI18n();
    close.setAttribute("aria-label", t("overlay.close"));
    follow.parentElement.hidden = info.islandEnabled == null;
    follow.checked = Boolean(info.islandEnabled);
    service.update(info);
    fit();
  }

  const naming = document.createElement("section");
  naming.className = "naming-card";
  document.body.append(naming);
  async function nameConnection(tab, current) {
    const heading = document.createElement("h2");
    const hint = document.createElement("p");
    const dismiss = close.cloneNode(true);
    dismiss.removeAttribute("id");
    dismiss.addEventListener("click", closeDrawer);
    naming.replaceChildren(dismiss, heading, hint);
    try {
      const dash = await api.getDashboard();
      if (generation !== current) return;
      if (syncLangFromDashboard(dash.uiLanguage)) applyDomI18n();
      const number = tab.startsWith("session:") ? Number(tab.slice(8)) : null;
      const conn = number ? { id: number, label: t("session.label", { number }) }
        : dash.connections.find(c => c.id === tab.slice(5));
      if (!conn) return closeDrawer();
      dismiss.setAttribute("aria-label", t("overlay.close"));
      heading.textContent = number ? t("session.ask", { number }) : t("connection.ask");
      hint.textContent = t(number ? "session.hint" : "connection.hint");
      const form = connectionNameForm(conn, t, number ? api.setSessionName : api.setConnectionName, () => {
        if (generation === current) closeDrawer();
      }, true);
      naming.append(form);
      form.querySelector("input").focus();
    } catch (err) {
      hint.textContent = err.message;
    }
    fit();
  }
  function fit() {
    if (!window.pywebview?.api) return;
    const mode = root.dataset.drawer;
    const height = mode === "name" ? naming.offsetHeight
      : mode === "service" ? service.section.offsetHeight
      : document.querySelector('[data-gemini-bridge-host="top"]')?.offsetHeight;
    if (height) window.pywebview.api.fit_drawer(height);
  }
  const size = new ResizeObserver(fit);
  function suspend() {
    generation++;
    clearInterval(timer);
    size.disconnect();
    overlay?.destroy();
    overlay = null;
  }
  function open(tab) {
    window.__bridgeTab = tab;
    const approval = tab.startsWith("approval:");
    const management = tab === "service";
    const mode = /^(name|session):/.test(tab) ? "name" : management ? "service" : approval ? "review" : "island";
    if (mode !== root.dataset.drawer) suspend();
    root.dataset.drawer = mode;
    if (mode === "name") {
      size.observe(naming);
      nameConnection(tab, ++generation);
    } else if (management) {
      service.expand();
      size.observe(service.section);
      clearInterval(timer);
      timer = setInterval(refreshService, 1500);
      refreshService();
    } else {
      if (!overlay) {
        overlay = mountGeminiBridgeOverlay({ transport: { ...desktopTransport(), ...transport, reviewOnly: approval }, theme: theme() });
        document.querySelectorAll("[data-gemini-bridge-host]").forEach(node => size.observe(node));
      }
      overlay.openDrawer(
        tab === "setup" ? "setup" : tab === "activity" ? "records" : tab === "notes" ? "notes" : "settings",
        approval ? tab.slice("approval:".length) : null
      );
    }
    document.scrollingElement.scrollTop = 0;
  }
  window.__bridgeRefresh = refreshService;
  media.addEventListener("change", () => overlay?.setTheme(theme()));
  window.__bridgeOpen = open;
  window.__bridgeSuspend = suspend;
  open(window.__bridgeTab || "service");
}
