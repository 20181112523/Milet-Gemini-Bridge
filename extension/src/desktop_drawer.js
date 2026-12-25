// Both native entry points mount the same Shadow DOM and decision handlers as Gemini Web.
import { connectionNameForm, mountGeminiBridgeOverlay } from "./bridge_overlay.js";
import * as api from "./api.js";
import { LANG_OPTIONS, applyDomI18n, getLangPref, setLangPref, syncLangFromDashboard, t } from "./i18n.js";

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
    externalNav: true,
    closeDrawer,
  };
  const follow = document.getElementById("desktop-follow");
  const close = document.getElementById("desktop-close");
  const openPerms = document.getElementById("desktop-open-permissions");
  close.addEventListener("click", closeDrawer);
  if (openPerms) {
    openPerms.hidden = true;
  }
  follow.addEventListener("change", async () => {
    follow.checked = await window.pywebview.api.set_island_enabled(follow.checked);
  });

  // 统一两级菜单定义：权限（默认高频） / 连接 / 设置
  const NAV_MENU = [
    {
      id: "permissions",
      labelKey: "drawerNav.permissions",
      defaultTab: "settings",
      subs: [
        { tab: "settings", labelKey: "drawerNav.subWorkspaces" },
        { tab: "records", labelKey: "drawerNav.subRecords" },
      ],
    },
    {
      id: "connect",
      labelKey: "drawerNav.connect",
      defaultTab: "service",
      subs: [
        { tab: "service", labelKey: "drawerNav.subStatus" },
        { tab: "service:channel", labelKey: "drawerNav.subChannel" },
      ],
    },
    {
      id: "prefs",
      labelKey: "drawerNav.settings",
      defaultTab: "prefs:general",
      subs: [
        { tab: "prefs:general", labelKey: "drawerNav.subGeneral" },
        { tab: "prefs:advanced", labelKey: "drawerNav.subAdvanced" },
      ],
    },
  ];

  const nav = document.createElement("header");
  nav.id = "drawer-nav";
  nav.className = "drawer-nav";
  const navTop = document.createElement("div");
  navTop.className = "drawer-nav-primary";
  const primaryTabs = document.createElement("div");
  primaryTabs.className = "drawer-nav-tabs";
  primaryTabs.setAttribute("role", "tablist");
  const navRight = document.createElement("div");
  navRight.className = "drawer-nav-right";
  const navDot = document.createElement("span");
  navDot.className = "drawer-nav-dot";
  navDot.dataset.state = "waiting";
  const navClose = document.createElement("button");
  navClose.type = "button";
  navClose.className = "drawer-nav-close";
  navClose.textContent = "×";
  navClose.addEventListener("click", closeDrawer);
  navRight.append(navDot, navClose);
  navTop.append(primaryTabs, navRight);

  const navSub = document.createElement("div");
  navSub.className = "drawer-nav-sub";
  navSub.setAttribute("role", "tablist");
  nav.append(navTop, navSub);
  document.body.prepend(nav);

  const prefs = document.createElement("section");
  prefs.id = "drawer-prefs";
  prefs.className = "drawer-prefs";
  document.body.append(prefs);

  let currentPrimary = "permissions";
  let currentSubTab = "settings";
  let lastServiceInfo = null;

  function resolveNavRoute(tab) {
    if (tab === "records" || tab === "activity") return { primary: "permissions", sub: "records" };
    if (tab === "service:channel") return { primary: "connect", sub: "service:channel" };
    if (tab === "service" || tab === "setup") return { primary: "connect", sub: "service" };
    if (tab === "prefs:advanced") return { primary: "prefs", sub: "prefs:advanced" };
    if (tab === "prefs" || tab === "prefs:general") return { primary: "prefs", sub: "prefs:general" };
    return { primary: "permissions", sub: "settings" };
  }

  const primaryButtons = [];
  function renderNav() {
    navClose.setAttribute("aria-label", t("overlay.close"));
    if (primaryTabs.childElementCount !== NAV_MENU.length) {
      primaryTabs.replaceChildren();
      primaryButtons.length = 0;
      for (const group of NAV_MENU) {
        const btn = document.createElement("button");
        btn.type = "button";
        btn.className = "drawer-nav-tab";
        btn.setAttribute("role", "tab");
        btn.addEventListener("click", () => {
          if (group.id === currentPrimary) return;
          open(group.defaultTab);
        });
        primaryTabs.append(btn);
        primaryButtons.push(btn);
      }
    }
    NAV_MENU.forEach((group, i) => {
      const btn = primaryButtons[i];
      const active = group.id === currentPrimary;
      btn.setAttribute("aria-selected", String(active));
      btn.dataset.active = String(active);
      btn.textContent = t(group.labelKey);
    });

    const activeGroup = NAV_MENU.find(g => g.id === currentPrimary) || NAV_MENU[0];
    const subButtons = [...navSub.children];
    if (subButtons.length !== activeGroup.subs.length) {
      navSub.replaceChildren();
      subButtons.length = 0;
      activeGroup.subs.forEach((_sub, i) => {
        const btn = document.createElement("button");
        btn.type = "button";
        btn.className = "drawer-sub-tab";
        btn.setAttribute("role", "tab");
        btn.dataset.subIndex = String(i);
        btn.addEventListener("click", () => {
          const subs = (NAV_MENU.find(g => g.id === currentPrimary) || NAV_MENU[0]).subs;
          const sub = subs[Number(btn.dataset.subIndex)];
          if (!sub) return;
          if (sub.tab === currentSubTab && window.__bridgeTab === sub.tab) return;
          open(sub.tab);
        });
        navSub.append(btn);
        subButtons.push(btn);
      });
    }
    activeGroup.subs.forEach((sub, i) => {
      const btn = subButtons[i];
      const active = sub.tab === currentSubTab;
      btn.setAttribute("aria-selected", String(active));
      btn.dataset.active = String(active);
      btn.textContent = t(sub.labelKey);
    });
  }

  function updateNavDot(info) {
    if (!info) return;
    lastServiceInfo = info;
    const lc = info.lifecycle || info.serviceState || "";
    const connected = lc === "running" && Boolean(info.mcpEndpoint) && Boolean(info.connected);
    const ready = lc === "running" && Boolean(info.mcpEndpoint);
    navDot.dataset.state = lc === "error" ? "error" : connected ? "connected" : ready ? "waiting" : "stopped";
    navDot.title = connected ? t("desktop.connected") : ready ? t("desktop.geminiWaiting") : t("desktop.stopped");
  }

  let openDropdownClose = null;
  function closeAnyDropdown() {
    if (openDropdownClose) {
      const fn = openDropdownClose;
      openDropdownClose = null;
      fn();
    }
  }
  document.addEventListener("pointerdown", event => {
    if (openDropdownClose && !event.target.closest?.(".gb-cselect")) closeAnyDropdown();
  });
  document.addEventListener("keydown", event => {
    if (event.key === "Escape" && openDropdownClose) {
      event.stopPropagation();
      closeAnyDropdown();
    }
  });

  function createCustomSelect({ options, value, ariaLabel, onChange, disabled = false }) {
    const wrap = document.createElement("div");
    wrap.className = "gb-cselect";
    const trigger = document.createElement("button");
    trigger.type = "button";
    trigger.className = "gb-cselect-trigger";
    trigger.setAttribute("aria-haspopup", "listbox");
    trigger.setAttribute("aria-expanded", "false");
    if (ariaLabel) trigger.setAttribute("aria-label", ariaLabel);
    trigger.disabled = Boolean(disabled);
    const labelSpan = document.createElement("span");
    labelSpan.className = "gb-cselect-label";
    const caret = document.createElement("span");
    caret.className = "gb-cselect-caret";
    caret.innerHTML = '<svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="m6 9 6 6 6-6"/></svg>';
    trigger.append(labelSpan, caret);

    const menu = document.createElement("div");
    menu.className = "gb-cselect-menu";
    menu.setAttribute("role", "listbox");
    menu.hidden = true;

    let currentVal = value;
    let currentOpts = options;
    let renderedKey = null;

    function closeMenu(restoreFocus = false) {
      if (menu.hidden && wrap.dataset.open !== "true") return;
      menu.hidden = true;
      wrap.dataset.open = "false";
      delete wrap.dataset.placement;
      trigger.setAttribute("aria-expanded", "false");
      if (openDropdownClose === closeMenu) openDropdownClose = null;
      if (restoreFocus && !trigger.disabled) trigger.focus();
    }

    function selectValue(nextValue) {
      closeMenu(true);
      if (nextValue !== currentVal) {
        currentVal = nextValue;
        syncDisplay();
        onChange?.(nextValue);
      }
    }

    function syncDisplay() {
      const active = currentOpts.find(o => o.value === currentVal) || currentOpts[0];
      const nextLabel = active ? active.label : "";
      if (labelSpan.textContent !== nextLabel) labelSpan.textContent = nextLabel;
      const key = JSON.stringify([currentVal, currentOpts]);
      if (key === renderedKey) return;
      renderedKey = key;
      menu.replaceChildren();
      for (const opt of currentOpts) {
        const item = document.createElement("button");
        item.type = "button";
        item.className = "gb-cselect-option";
        item.setAttribute("role", "option");
        const selected = opt.value === currentVal;
        item.setAttribute("aria-selected", String(selected));
        item.dataset.selected = String(selected);
        const text = document.createElement("span");
        text.textContent = opt.label;
        const check = document.createElement("span");
        check.className = "gb-cselect-check";
        check.innerHTML = selected
          ? '<svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M20 6 9 17l-5-5"/></svg>'
          : "";
        item.append(text, check);
        item.addEventListener("click", () => selectValue(opt.value));
        menu.append(item);
      }
    }

    function openMenu(focusSelected = false) {
      if (trigger.disabled) return;
      closeAnyDropdown();
      menu.hidden = false;
      wrap.dataset.open = "true";
      trigger.setAttribute("aria-expanded", "true");
      const rect = trigger.getBoundingClientRect();
      const menuHeight = menu.offsetHeight || 0;
      const spaceBelow = window.innerHeight - rect.bottom - 10;
      const spaceAbove = rect.top - 10;
      wrap.dataset.placement = menuHeight > spaceBelow && spaceAbove > spaceBelow ? "top" : "bottom";
      openDropdownClose = closeMenu;
      if (focusSelected) {
        const selectedBtn = menu.querySelector('.gb-cselect-option[data-selected="true"]') || menu.firstElementChild;
        selectedBtn?.focus();
      }
    }

    trigger.addEventListener("click", event => {
      event.stopPropagation();
      if (menu.hidden) openMenu(false);
      else closeMenu(false);
    });

    trigger.addEventListener("keydown", event => {
      if (trigger.disabled) return;
      if (event.key === "ArrowDown" || event.key === "ArrowUp") {
        event.preventDefault();
        openMenu(true);
      }
    });

    menu.addEventListener("keydown", event => {
      const items = Array.from(menu.querySelectorAll(".gb-cselect-option"));
      if (!items.length) return;
      const idx = items.indexOf(document.activeElement);
      if (event.key === "ArrowDown") {
        event.preventDefault();
        items[(idx + 1 + items.length) % items.length].focus();
      } else if (event.key === "ArrowUp") {
        event.preventDefault();
        items[(idx - 1 + items.length) % items.length].focus();
      } else if (event.key === "Home") {
        event.preventDefault();
        items[0].focus();
      } else if (event.key === "End") {
        event.preventDefault();
        items[items.length - 1].focus();
      } else if (event.key === "Escape") {
        event.preventDefault();
        event.stopPropagation();
        closeMenu(true);
      } else if (event.key === "Tab") {
        closeMenu(false);
      }
    });

    wrap.append(trigger, menu);
    syncDisplay();
    return {
      el: wrap,
      focus() {
        if (!trigger.disabled) trigger.focus();
      },
      update(nextOpts, nextVal, nextDisabled, nextAriaLabel) {
        if (nextOpts) currentOpts = nextOpts;
        if (nextVal !== undefined) currentVal = nextVal;
        if (nextDisabled !== undefined) {
          const isDisabled = Boolean(nextDisabled);
          trigger.disabled = isDisabled;
          if (isDisabled) closeMenu(false);
        }
        if (nextAriaLabel) trigger.setAttribute("aria-label", nextAriaLabel);
        syncDisplay();
      },
    };
  }

  // 把通道配置里的原生 #desktop-provider 也替换为同款自定义圆角下拉，并实时同步状态
  const nativeProvider = document.getElementById("desktop-provider");
  let providerSelectUi = null;
  function syncProviderSelectUi() {
    if (!nativeProvider) return;
    const opts = Array.from(nativeProvider.options).map(o => ({ value: o.value, label: o.textContent }));
    const label = t("desktop.provider");
    if (!providerSelectUi) {
      nativeProvider.hidden = true;
      providerSelectUi = createCustomSelect({
        options: opts,
        value: nativeProvider.value,
        ariaLabel: label,
        disabled: nativeProvider.disabled,
        onChange: next => {
          nativeProvider.value = next;
          nativeProvider.dispatchEvent(new Event("change", { bubbles: true }));
        },
      });
      providerSelectUi.el.classList.add("gb-cselect-fill");
      nativeProvider.insertAdjacentElement("afterend", providerSelectUi.el);
      const assocLabel = document.querySelector('label[for="desktop-provider"]');
      assocLabel?.addEventListener("click", event => {
        event.preventDefault();
        providerSelectUi.focus();
      });
      nativeProvider.addEventListener("change", syncProviderSelectUi);
      const observer = new MutationObserver(syncProviderSelectUi);
      observer.observe(nativeProvider, { attributes: true, attributeFilter: ["disabled"] });
    } else {
      providerSelectUi.update(opts, nativeProvider.value, nativeProvider.disabled, label);
    }
  }
  syncProviderSelectUi();

  function makePrefRow(titleText, descText, control) {
    const row = document.createElement("div");
    row.className = "drawer-pref-row";
    const info = document.createElement("div");
    info.className = "drawer-pref-info";
    const title = document.createElement("div");
    title.className = "drawer-pref-title";
    title.textContent = titleText;
    const desc = document.createElement("div");
    desc.className = "drawer-pref-desc";
    desc.textContent = descText;
    info.append(title, desc);
    row.append(info, control);
    return row;
  }

  function renderPrefs(subTab, { preserveOpenDropdown = false } = {}) {
    if (preserveOpenDropdown && prefs.querySelector('.gb-cselect[data-open="true"]')) return;
    closeAnyDropdown();
    prefs.replaceChildren();
    const list = document.createElement("div");
    list.className = "drawer-pref-list";

    if (subTab === "prefs:advanced") {
      const pairBtn = document.createElement("button");
      pairBtn.type = "button";
      pairBtn.className = "desktop-btn";
      pairBtn.textContent = t("drawerNav.pairGuideBtn");
      pairBtn.addEventListener("click", () => open("setup"));
      list.append(makePrefRow(t("drawerNav.pairGuideTitle"), t("drawerNav.pairGuideDesc"), pairBtn));

      const chanBtn = document.createElement("button");
      chanBtn.type = "button";
      chanBtn.className = "desktop-btn";
      chanBtn.textContent = t("drawerNav.channelDiagBtn");
      chanBtn.addEventListener("click", () => open("service:channel"));
      list.append(makePrefRow(t("drawerNav.channelDiagTitle"), t("drawerNav.channelDiagDesc"), chanBtn));

      const skillBtn = document.createElement("button");
      skillBtn.type = "button";
      skillBtn.className = "desktop-btn";
      skillBtn.textContent = t("drawerNav.skillFolderBtn");
      skillBtn.addEventListener("click", () => api.openSkillFolder().catch(() => {}));
      list.append(makePrefRow(t("drawerNav.skillFolderTitle"), t("drawerNav.skillFolderDesc"), skillBtn));
    } else {
      const curLang = getLangPref();
      const langOpts = LANG_OPTIONS.map(opt => ({
        value: opt.code,
        label: opt.labelKey ? t(opt.labelKey) : opt.label,
      }));
      const langDropdown = createCustomSelect({
        options: langOpts,
        value: curLang,
        ariaLabel: t("lang.toggleAria"),
        onChange: async next => {
          setLangPref(next);
          try {
            await api.setLanguage(next);
          } catch {}
          applyDomI18n();
          syncProviderSelectUi();
          renderNav();
          renderPrefs(currentSubTab);
          fit();
        },
      });
      list.append(makePrefRow(t("drawerNav.langTitle"), t("drawerNav.langDesc"), langDropdown.el));

      const islandLabel = document.createElement("label");
      islandLabel.className = "drawer-pref-switch";
      const islandCb = document.createElement("input");
      islandCb.type = "checkbox";
      islandCb.checked = Boolean(lastServiceInfo?.islandEnabled);
      islandCb.disabled = lastServiceInfo?.islandEnabled == null;
      islandCb.addEventListener("change", async () => {
        const next = await window.pywebview.api.set_island_enabled(islandCb.checked);
        islandCb.checked = Boolean(next);
        follow.checked = Boolean(next);
        if (lastServiceInfo) lastServiceInfo.islandEnabled = Boolean(next);
      });
      const slider = document.createElement("span");
      slider.className = "drawer-pref-slider";
      islandLabel.append(islandCb, slider);
      list.append(makePrefRow(t("drawerNav.islandTitle"), t("drawerNav.islandDesc"), islandLabel));

      const themeBadge = document.createElement("span");
      themeBadge.className = "drawer-pref-badge";
      themeBadge.textContent = t(theme() === "dark" ? "theme.dark" : "theme.light");
      list.append(makePrefRow(t("drawerNav.themeTitle"), t("drawerNav.themeDesc"), themeBadge));
    }

    prefs.append(list);
    fit();
  }

  let timer, generation = 0;
  async function refreshService() {
    const current = generation;
    const info = await api.getServiceCard();
    if (generation !== current) return;
    if (syncLangFromDashboard(info.uiLanguage)) {
      applyDomI18n();
      renderNav();
    }
    updateNavDot(info);
    close.setAttribute("aria-label", t("overlay.close"));
    follow.parentElement.hidden = info.islandEnabled == null;
    follow.checked = Boolean(info.islandEnabled);
    service.update(info);
    syncProviderSelectUi();
    if (root.dataset.drawer === "prefs") {
      renderPrefs(currentSubTab, { preserveOpenDropdown: true });
    }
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
  let lastFitHeight = 0;
  let fitFrame = 0;
  function applyFit() {
    fitFrame = 0;
    if (!window.pywebview?.api) return;
    const mode = root.dataset.drawer;
    // 仪表盘首帧还在加载时只显示很矮的占位卡片；此时不要把原生窗口缩矮，
    // 否则每次打开都会先缩成一截、数据回来后再弹高。
    if ((mode === "island" || mode === "review") && (!overlay || !overlay.isDashboardReady?.())) return;
    const navH = nav.hidden ? 0 : nav.offsetHeight;
    const contentH = mode === "name" ? naming.offsetHeight
      : mode === "service" ? service.section.offsetHeight
      : mode === "prefs" ? prefs.offsetHeight
      : document.querySelector('[data-gemini-bridge-host="top"]')?.offsetHeight || 0;
    const height = Math.round(navH + contentH);
    // 高度未发生实质变化时不重复调整原生窗口
    if (!height || Math.abs(height - lastFitHeight) < 2) return;
    lastFitHeight = height;
    try {
      window.pywebview.api.fit_drawer(height, window.__bridgeTab || "")?.catch?.(() => {});
    } catch {}
  }
  function fit(immediate = false) {
    if (!window.pywebview?.api) return;
    // 合并同一帧内的多次尺寸回调
    if (immediate) {
      if (fitFrame) cancelAnimationFrame(fitFrame);
      applyFit();
    } else if (!fitFrame) {
      fitFrame = requestAnimationFrame(applyFit);
    }
  }
  const size = new ResizeObserver(() => fit());
  function suspend() {
    generation++;
    closeAnyDropdown();
    clearInterval(timer);
    if (fitFrame) cancelAnimationFrame(fitFrame);
    fitFrame = 0;
    lastFitHeight = 0;
    size.disconnect();
    overlay?.destroy();
    overlay = null;
  }
  function open(tab) {
    window.__bridgeTab = tab;
    closeAnyDropdown();
    const approval = tab.startsWith("approval:");
    const isName = /^(name|session):/.test(tab);
    const isService = tab === "service" || tab === "service:channel";
    const isPrefs = tab === "prefs" || tab.startsWith("prefs:");
    const mode = isName ? "name" : isService ? "service" : isPrefs ? "prefs" : approval ? "review" : "island";
    if (mode !== root.dataset.drawer) suspend();
    root.dataset.drawer = mode;

    const showNav = !approval && !isName;
    nav.hidden = !showNav;
    if (showNav) {
      const route = resolveNavRoute(tab);
      currentPrimary = route.primary;
      currentSubTab = route.sub;
      renderNav();
      size.observe(nav);
    }

    if (mode === "name") {
      size.observe(naming);
      nameConnection(tab, ++generation);
    } else if (mode === "service") {
      service.expand(tab === "service:channel");
      syncProviderSelectUi();
      size.observe(service.section);
      clearInterval(timer);
      timer = setInterval(refreshService, 1500);
      refreshService();
    } else if (mode === "prefs") {
      size.observe(prefs);
      renderPrefs(currentSubTab);
      api.getServiceCard().then(info => {
        updateNavDot(info);
        if (root.dataset.drawer === "prefs") renderPrefs(currentSubTab, { preserveOpenDropdown: true });
      }).catch(() => {});
    } else {
      if (!overlay) {
        overlay = mountGeminiBridgeOverlay({ transport: { ...desktopTransport(), ...transport, reviewOnly: approval }, theme: theme() });
        document.querySelectorAll("[data-gemini-bridge-host]").forEach(node => size.observe(node));
      }
      overlay.openDrawer(
        tab === "setup" ? "setup" : (tab === "activity" || tab === "records") ? "records" : tab === "notes" ? "notes" : "settings",
        approval ? tab.slice("approval:".length) : null
      );
      if (showNav) {
        api.getServiceCard().then(updateNavDot).catch(() => {});
      }
    }
    document.scrollingElement.scrollTop = 0;
    fit(true);
  }
  window.__bridgeRefresh = refreshService;
  media.addEventListener("change", () => {
    overlay?.setTheme(theme());
    if (root.dataset.drawer === "prefs") renderPrefs(currentSubTab, { preserveOpenDropdown: true });
  });
  window.__bridgeOpen = open;
  window.__bridgeSuspend = suspend;
  open(window.__bridgeTab || "settings");
}
