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
    clearActivity: api.clearActivity,
    stopCall: api.stopCall,
    enqueueNote: api.enqueueNote,
    preferredConnectionId: localStorage.getItem("gb.desktop.connection") || "",
    setPreferredConnectionId: id => localStorage.setItem("gb.desktop.connection", id),
    getUiSettings: () => api.getUiSettings(),
    setUiSettings: config => api.setUiSettings(config),
  };
}

// This surface has its own non-activating HWND. Keep the full drawer in its
// original window so it can take keyboard focus without moving the toolbar.
async function loadToolbarExtras() {
  const [ctx, mem, update] = await Promise.all([
    api.getContextMetrics().catch(() => null),
    api.getMemoryStats().catch(() => null),
    api.getUpdateBadge().catch(() => null),
  ]);
  return {
    ctx,
    memCount: mem && typeof mem.memoryCount === "number" ? mem.memoryCount : null,
    update,
  };
}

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
      getToolbarExtras: loadToolbarExtras,
      setSessionProject: api.setSessionProject,
      resetSessionProject: api.resetSessionProject,
      setPendingWorkspace: api.setPendingWorkspace,
      chatTicket: api.chatTicket,
      supportsTickets: true,
    };
    const overlay = mountGeminiBridgeOverlay({ transport, theme: theme() });
    media.addEventListener("change", () => overlay.setTheme(theme()));
    api.getUiSettings().then((loaded) => {
      if (loaded?.styleTheme) overlay.setStyle?.(loaded.styleTheme);
    }).catch(() => {});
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
  let currentStyle = "apple";
  function applyStyle(next) {
    currentStyle = ["apple", "notion", "claude"].includes(next) ? next : "apple";
    root.dataset.gbStyle = currentStyle;
    overlay?.setStyle?.(currentStyle);
  }

  const closeDrawer = () => window.pywebview.api.dismiss_drawer();
  const transport = {
    decideApproval: api.decideApproval,
    saveProjectPolicy: api.saveProjectPolicy,
    pickWorkspaceDirectory: api.pickWorkspaceDirectory,
    addWorkspace: api.addWorkspace,
    removeWorkspace: api.removeWorkspace,
    getGlobalPolicy: api.getGlobalPolicy,
    setGlobalPolicy: api.setGlobalPolicy,
    setDriveRoots: api.setDriveRoots,
    setLanguage: api.setLanguage,
    setConnectionName: api.setConnectionName,
    setSessionName: api.setSessionName,
    setSessionMode: api.setSessionMode,
    setSessionProject: api.setSessionProject,
    resetSessionProject: api.resetSessionProject,
    chatTicket: api.chatTicket,
    setPendingWorkspace: api.setPendingWorkspace,
    setDesktopSecretUrl: api.setDesktopSecretUrl,
    revealPath: api.revealPath,
    cancelNote: api.cancelNote,
    deleteNote: api.deleteNote,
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
      id: "notes",
      labelKey: "drawerNav.notes",
      defaultTab: "notes",
      subs: [
        { tab: "notes", labelKey: "drawerNav.subNotes" },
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
      id: "memory",
      labelKey: "drawerNav.memory",
      defaultTab: "memory",
      subs: [
        { tab: "memory", labelKey: "drawerNav.subMemory" },
        { tab: "memory:checkpoints", labelKey: "drawerNav.subCheckpoints" },
        { tab: "memory:projects", labelKey: "drawerNav.subProjects" },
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
  const navCtx = document.createElement("button");
  navCtx.type = "button";
  navCtx.className = "drawer-nav-ctx";
  navCtx.dataset.level = "ok";
  navCtx.hidden = true;
  navRight.append(navCtx, navDot, navClose);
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

  const dropHint = document.createElement("div");
  dropHint.className = "desktop-drop-hint";
  const dropHintText = document.createElement("span");
  dropHintText.className = "desktop-drop-hint-text";
  dropHint.append(dropHintText);
  document.body.append(dropHint);
  let dragDepth = 0;
  const carriesFiles = event => {
    const types = event.dataTransfer?.types;
    if (!types) return false;
    for (const type of types) if (type === "Files") return true;
    return false;
  };
  window.addEventListener("dragenter", event => {
    if (!carriesFiles(event)) return;
    event.preventDefault();
    dragDepth += 1;
    dropHintText.textContent = t("overlay.wsDropOverlay");
    root.dataset.wsDragging = "1";
  });
  window.addEventListener("dragover", event => {
    if (!carriesFiles(event)) return;
    event.preventDefault();
    if (event.dataTransfer) event.dataTransfer.dropEffect = "copy";
  });
  window.addEventListener("dragleave", event => {
    if (!carriesFiles(event)) return;
    dragDepth = Math.max(0, dragDepth - 1);
    if (!dragDepth) delete root.dataset.wsDragging;
  });
  window.addEventListener("drop", event => {
    if (!carriesFiles(event)) return;
    event.preventDefault();
    dragDepth = 0;
    delete root.dataset.wsDragging;
  });

  let currentPrimary = "permissions";
  let currentSubTab = "settings";
  let lastServiceInfo = null;

  function resolveNavRoute(tab) {
    if (tab === "records" || tab === "activity") return { primary: "permissions", sub: "records" };
    if (tab === "notes") return { primary: "notes", sub: "notes" };
    if (tab === "service:channel") return { primary: "connect", sub: "service:channel" };
    if (tab === "service" || tab === "setup") return { primary: "connect", sub: "service" };
    if (tab === "prefs:advanced") return { primary: "prefs", sub: "prefs:advanced" };
    if (tab === "prefs" || tab === "prefs:general") return { primary: "prefs", sub: "prefs:general" };
    if (tab === "memory:checkpoints") return { primary: "memory", sub: "memory:checkpoints" };
    if (tab === "memory:projects") return { primary: "memory", sub: "memory:projects" };
    if (tab === "memory") return { primary: "memory", sub: "memory" };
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

  let uiSettingsCache = null;
  async function saveUiSettings(patch) {
    uiSettingsCache = { ...(uiSettingsCache || {}), ...patch };
    try {
      const saved = await api.setUiSettings(patch);
      if (saved) uiSettingsCache = saved;
    } catch {}
    return uiSettingsCache;
  }

  const STYLE_OPTIONS = [
    { id: "apple", nameKey: "style.apple", descKey: "style.appleDesc" },
    { id: "notion", nameKey: "style.notion", descKey: "style.notionDesc" },
    { id: "claude", nameKey: "style.claude", descKey: "style.claudeDesc" },
  ];

  function buildStyleCards() {
    const block = document.createElement("div");
    block.className = "style-block";
    const head = document.createElement("div");
    head.className = "style-block-head";
    const title = document.createElement("div");
    title.className = "drawer-pref-title";
    title.textContent = t("style.title");
    const desc = document.createElement("div");
    desc.className = "drawer-pref-desc";
    desc.textContent = t("style.desc");
    head.append(title, desc);
    const cards = document.createElement("div");
    cards.className = "style-cards";
    cards.setAttribute("role", "radiogroup");
    cards.setAttribute("aria-label", t("style.title"));
    for (const opt of STYLE_OPTIONS) {
      const card = document.createElement("button");
      card.type = "button";
      card.className = "style-card";
      card.dataset.style = opt.id;
      card.setAttribute("role", "radio");
      card.setAttribute("aria-checked", String(currentStyle === opt.id));
      const preview = document.createElement("span");
      preview.className = "style-card-preview";
      const bar = document.createElement("span");
      bar.className = "scp-bar";
      for (let i = 0; i < 3; i += 1) bar.append(document.createElement("i"));
      const body = document.createElement("span");
      body.className = "scp-body";
      const sample = document.createElement("span");
      sample.className = "scp-title";
      sample.textContent = "Aa";
      const line = document.createElement("span");
      line.className = "scp-line";
      const actions = document.createElement("span");
      actions.className = "scp-actions";
      const btnA = document.createElement("span");
      btnA.className = "scp-btn";
      const btnB = document.createElement("span");
      btnB.className = "scp-btn scp-btn-pri";
      actions.append(btnA, btnB);
      body.append(sample, line, actions);
      preview.append(bar, body);
      const name = document.createElement("span");
      name.className = "style-card-name";
      name.textContent = t(opt.nameKey);
      const cardDesc = document.createElement("span");
      cardDesc.className = "style-card-desc";
      cardDesc.textContent = t(opt.descKey);
      const check = document.createElement("span");
      check.className = "style-card-check";
      check.textContent = "\u2713";
      card.append(preview, name, cardDesc, check);
      card.addEventListener("click", async () => {
        if (currentStyle === opt.id) return;
        applyStyle(opt.id);
        await saveUiSettings({ styleTheme: opt.id });
        if (root.dataset.drawer === "prefs") renderPrefs(currentSubTab, { preserveOpenDropdown: true });
      });
      cards.append(card);
    }
    block.append(head, cards);
    return block;
  }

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

      if (!uiSettingsCache) {
        api.getUiSettings().then((loaded) => {
          uiSettingsCache = loaded;
          if (loaded && root.dataset.drawer === "prefs" && currentSubTab === "prefs:advanced") {
            renderPrefs(currentSubTab, { preserveOpenDropdown: true });
          }
        }).catch(() => {});
      } else {
        const autoLabel = document.createElement("label");
        autoLabel.className = "drawer-pref-switch";
        const autoCb = document.createElement("input");
        autoCb.type = "checkbox";
        autoCb.checked = Boolean(uiSettingsCache.updateAutoCheck);
        autoCb.addEventListener("change", async () => {
          await saveUiSettings({ updateAutoCheck: autoCb.checked });
        });
        const autoSlider = document.createElement("span");
        autoSlider.className = "drawer-pref-slider";
        autoLabel.append(autoCb, autoSlider);
        list.append(makePrefRow(t("update.autoTitle"), t("update.autoDesc"), autoLabel));
      }
      list.append(buildUpdateCard());
    } else {
      list.append(buildStyleCards());
      list.append(buildContextCard());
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

      if (!uiSettingsCache) {
        api.getUiSettings().then((loaded) => {
          uiSettingsCache = loaded;
          if (loaded?.styleTheme) applyStyle(loaded.styleTheme);
          if (loaded && root.dataset.drawer === "prefs") {
            renderPrefs(currentSubTab, { preserveOpenDropdown: true });
          }
        }).catch(() => {});
      } else {
        const soundLabel = document.createElement("label");
        soundLabel.className = "drawer-pref-switch";
        const soundCb = document.createElement("input");
        soundCb.type = "checkbox";
        soundCb.checked = Boolean(uiSettingsCache.soundEnabled);
        soundCb.addEventListener("change", async () => {
          await saveUiSettings({ soundEnabled: soundCb.checked });
        });
        const soundSlider = document.createElement("span");
        soundSlider.className = "drawer-pref-slider";
        soundLabel.append(soundCb, soundSlider);
        list.append(makePrefRow(t("drawerNav.soundTitle"), t("drawerNav.soundDesc"), soundLabel));

        const doneLabel = document.createElement("label");
        doneLabel.className = "drawer-pref-switch";
        const doneCb = document.createElement("input");
        doneCb.type = "checkbox";
        doneCb.checked = Boolean(uiSettingsCache.taskDoneSound);
        doneCb.addEventListener("change", async () => {
          await saveUiSettings({ taskDoneSound: doneCb.checked });
        });
        const doneSlider = document.createElement("span");
        doneSlider.className = "drawer-pref-slider";
        doneLabel.append(doneCb, doneSlider);
        list.append(makePrefRow(t("drawerNav.taskDoneTitle"), t("drawerNav.taskDoneDesc"), doneLabel));

        const volumeWrap = document.createElement("div");
        volumeWrap.className = "drawer-pref-volume";
        const volumeInput = document.createElement("input");
        volumeInput.type = "range";
        volumeInput.min = "0";
        volumeInput.max = "100";
        volumeInput.step = "5";
        volumeInput.value = String(Number(uiSettingsCache.soundVolume ?? 80));
        volumeInput.setAttribute("aria-label", t("drawerNav.volumeTitle"));
        const volumeValue = document.createElement("span");
        volumeValue.className = "drawer-pref-volume-value";
        volumeValue.textContent = `${volumeInput.value}%`;
        volumeInput.addEventListener("input", () => {
          volumeValue.textContent = `${volumeInput.value}%`;
        });
        volumeInput.addEventListener("change", async () => {
          await saveUiSettings({ soundVolume: Number(volumeInput.value) });
        });
        const testChimeBtn = document.createElement("button");
        testChimeBtn.type = "button";
        testChimeBtn.className = "desktop-btn drawer-pref-chime-btn";
        testChimeBtn.textContent = t("drawerNav.testChimeBtn");
        testChimeBtn.addEventListener("click", () => api.playUiChime("normal").catch(() => {}));
        volumeWrap.append(volumeInput, volumeValue, testChimeBtn);
        list.append(makePrefRow(t("drawerNav.volumeTitle"), t("drawerNav.volumeDesc"), volumeWrap));
      }
    }

    prefs.append(list);
    fit();
  }

  // ---- 上下文水位 / 记忆库 / 检查点 / 原地更新 ----
  function formatTokensShort(value) {
    const n = Number(value) || 0;
    if (n >= 1000000) return `${(n / 1000000).toFixed(1)}M`;
    if (n >= 1000) return `${Math.round(n / 1000)}K`;
    return String(n);
  }

  let contextCache = null;
  function renderContextChip(metrics) {
    if (!metrics) return;
    contextCache = metrics;
    navCtx.hidden = false;
    navCtx.dataset.level = metrics.level || "ok";
    navCtx.textContent = t("context.chip", { percent: Math.round(Number(metrics.percent) || 0) });
    navCtx.title = `${t("context.chipTitle")} · ${t("context.used", {
      used: formatTokensShort(metrics.totalTokens),
      limit: formatTokensShort(metrics.limitTokens),
    })}`;
  }
  async function refreshContextChip() {
    try {
      renderContextChip(await api.getContextMetrics());
    } catch {}
  }
  navCtx.addEventListener("click", () => open("prefs:general"));

  function memEl(tag, cls, text) {
    const node = document.createElement(tag);
    if (cls) node.className = cls;
    if (text !== undefined && text !== null) node.textContent = text;
    return node;
  }

  const memPanel = document.createElement("section");
  memPanel.id = "drawer-memory";
  memPanel.className = "drawer-memory";
  document.body.append(memPanel);

  const memState = {
    view: "memory",
    query: "",
    project: "all",
    kind: "all",
    memories: [],
    checkpoints: [],
    projects: [],
    selected: new Set(),
    currentId: "",
    currentCkpt: "",
    creating: false,
    editing: null,
    ckptBody: "",
    deleteArmed: "",
    status: "",
  };

  const MEM_KINDS = [
    { value: "pin", key: "memory.kindPin" },
    { value: "pitfall", key: "memory.kindPitfall" },
    { value: "asset", key: "memory.kindAsset" },
    { value: "fact", key: "memory.kindFact" },
  ];
  const memKindLabel = kind => t((MEM_KINDS.find(o => o.value === kind) || MEM_KINDS[3]).key);

  const memHead = memEl("div", "mem-head");
  const memTitle = memEl("div", "mem-head-title", t("memory.title"));
  const memHeadActions = memEl("div", "mem-head-actions");
  const memCompactBtn = memEl("button", "desktop-btn mem-compact-btn", t("memory.compactBtn"));
  memCompactBtn.type = "button";
  const memNewBtn = memEl("button", "desktop-btn primary mem-new-btn", t("memory.newBtn"));
  memNewBtn.type = "button";
  memHeadActions.append(memCompactBtn, memNewBtn);
  memHead.append(memTitle, memHeadActions);

  const memSearchRow = memEl("div", "mem-search-row");
  const memSearch = document.createElement("input");
  memSearch.type = "search";
  memSearch.className = "desktop-input mem-search";
  memSearch.placeholder = t("memory.searchPlaceholder");
  memSearch.setAttribute("aria-label", t("memory.searchPlaceholder"));
  const memProjectSel = document.createElement("select");
  memProjectSel.className = "desktop-input mem-select";
  const memKindSel = document.createElement("select");
  memKindSel.className = "desktop-input mem-select";
  memSearchRow.append(memSearch, memProjectSel, memKindSel);

  const memSplit = memEl("div", "mem-split");
  const memList = memEl("div", "mem-list");
  const memEditor = memEl("div", "mem-editor");
  memSplit.append(memList, memEditor);

  const memFooter = memEl("div", "mem-footer");
  const memStatusEl = memEl("span", "mem-status", "");
  const memStatsEl = memEl("span", "mem-stats", "");
  const memFooterActions = memEl("span", "mem-footer-actions");
  const memAutoBtn = memEl("button", "desktop-link-btn mem-auto-btn", t("memory.autoOff"));
  memAutoBtn.type = "button";
  memAutoBtn.title = t("memory.autoTitle");
  memAutoBtn.dataset.on = "false";
  const memCopyCompactBtn = memEl("button", "desktop-link-btn mem-link-btn", t("memory.compactPromptBtn"));
  memCopyCompactBtn.type = "button";
  const memInjectBtn = memEl("button", "desktop-btn primary mem-inject-btn", t("memory.inject"));
  memInjectBtn.type = "button";
  memFooterActions.append(memAutoBtn, memCopyCompactBtn, memInjectBtn);
  memFooter.append(memStatusEl, memStatsEl, memFooterActions);

  memPanel.append(memHead, memSearchRow, memSplit, memFooter);

  let memStats = null;
  function paintMemoryStats() {
    const on = Boolean(memStats?.autoMemory);
    memAutoBtn.textContent = on ? t("memory.autoOn") : t("memory.autoOff");
    memAutoBtn.dataset.on = String(on);
    memStatsEl.textContent = memStats
      ? t("memory.autoStats", {
          memories: Number(memStats.memoryCount) || 0,
          snapshots: Number(memStats.checkpointCount) || 0,
          files: Number(memStats.trackedFiles) || 0,
        })
      : "";
  }
  async function refreshMemoryStats() {
    try {
      memStats = await api.getMemoryStats();
      paintMemoryStats();
    } catch {}
  }

  function setMemStatus(text, tone = "") {
    memState.status = text || "";
    memStatusEl.textContent = memState.status;
    memStatusEl.dataset.tone = tone;
  }

  function rebuildProjectOptions() {
    memProjectSel.replaceChildren();
    const all = document.createElement("option");
    all.value = "all";
    all.textContent = t("memory.filterProject");
    memProjectSel.append(all);
    for (const p of memState.projects) {
      const opt = document.createElement("option");
      opt.value = p.name;
      opt.textContent = `${p.name} (${p.count})`;
      memProjectSel.append(opt);
    }
    const exists = [...memProjectSel.options].some(o => o.value === memState.project);
    if (!exists) memState.project = "all";
    memProjectSel.value = memState.project;
  }

  function rebuildKindOptions() {
    memKindSel.replaceChildren();
    const all = document.createElement("option");
    all.value = "all";
    all.textContent = t("memory.filterKindAll");
    memKindSel.append(all);
    for (const k of MEM_KINDS) {
      const opt = document.createElement("option");
      opt.value = k.value;
      opt.textContent = memKindLabel(k.value);
      memKindSel.append(opt);
    }
    memKindSel.value = memState.kind;
  }

  function updateMemoryChrome() {
    const view = memState.view;
    memTitle.textContent = t("memory.title");
    memNewBtn.hidden = view !== "memory";
    memProjectSel.hidden = view !== "memory";
    memKindSel.hidden = view !== "memory";
    memInjectBtn.hidden = view === "projects";
  }

  function updateMemoryFooter() {
    if (memState.view === "checkpoints") {
      memInjectBtn.textContent = t("memory.ckptInject");
    } else if (memState.selected.size > 1) {
      memInjectBtn.textContent = `${t("memory.inject")} (${t("memory.selectedCount", { count: memState.selected.size })})`;
    } else {
      memInjectBtn.textContent = t("memory.inject");
    }
    memInjectBtn.hidden = memState.view === "projects";
  }

  function renderMemoryList() {
    memList.replaceChildren();
    if (memState.view === "checkpoints") {
      if (!memState.checkpoints.length) {
        memList.append(memEl("div", "mem-empty", t("memory.ckptEmpty")));
        return;
      }
      for (const ck of memState.checkpoints) {
        const card = memEl("button", "mem-card mem-ckpt-card");
        card.type = "button";
        card.dataset.current = String(ck.id === memState.currentCkpt);
        card.append(
          memEl("div", "mem-card-top", `${ck.auto ? "🤖" : "📦"} ${ck.createdAt || ""}`),
          memEl("div", "mem-card-title", ck.displayTitle),
          memEl("div", "mem-card-snippet", ck.preview || ""),
        );
        card.addEventListener("click", () => selectCheckpoint(ck.id));
        memList.append(card);
      }
      return;
    }
    if (memState.view === "projects") {
      if (!memState.projects.length) {
        memList.append(memEl("div", "mem-empty", t("memory.projectsEmpty")));
        return;
      }
      for (const p of memState.projects) {
        const card = memEl("button", "mem-card mem-project-card");
        card.type = "button";
        card.append(memEl("div", "mem-card-title", p.name), memEl("div", "mem-card-snippet", String(p.count)));
        card.addEventListener("click", () => {
          memState.project = p.name;
          open("memory");
        });
        memList.append(card);
      }
      return;
    }
    if (!memState.memories.length) {
      memList.append(memEl("div", "mem-empty", t("memory.empty")));
      return;
    }
    for (const rec of memState.memories) {
      const card = memEl("div", "mem-card");
      card.dataset.current = String(rec.id === memState.currentId && !memState.creating);
      const check = document.createElement("input");
      check.type = "checkbox";
      check.className = "mem-check";
      check.checked = memState.selected.has(rec.id);
      check.setAttribute("aria-label", rec.title || "");
      check.addEventListener("click", event => event.stopPropagation());
      check.addEventListener("change", () => {
        if (check.checked) memState.selected.add(rec.id);
        else memState.selected.delete(rec.id);
        updateMemoryFooter();
      });
      const body = memEl("button", "mem-card-body");
      body.type = "button";
      body.append(
        memEl("div", "mem-card-top", `${rec.kindLabel || memKindLabel(rec.kind)} · ${rec.projectDisplay || "global"}`),
        memEl("div", "mem-card-title", rec.title),
        memEl("div", "mem-card-snippet", rec.snippet || ""),
      );
      body.addEventListener("click", () => selectMemory(rec.id));
      card.append(check, body);
      memList.append(card);
    }
  }

  let deleteTimer = 0;
  function disarmDelete() {
    memState.deleteArmed = "";
    clearTimeout(deleteTimer);
    deleteTimer = 0;
  }
  function armOrDelete(key, action, render) {
    if (memState.deleteArmed === key) {
      disarmDelete();
      Promise.resolve(action()).catch(() => {});
      return;
    }
    memState.deleteArmed = key;
    clearTimeout(deleteTimer);
    deleteTimer = setTimeout(() => {
      memState.deleteArmed = "";
      render();
    }, 2500);
    render();
  }

  function fieldRow(labelText, control) {
    const wrap = memEl("label", "mem-field");
    wrap.append(memEl("span", "mem-field-label", labelText), control);
    return wrap;
  }

  function currentDraft() {
    if (memState.creating) {
      if (!memState.editing || memState.editing.__new !== true) {
        memState.editing = {
          __new: true,
          id: "",
          title: "",
          projectDisplay: memState.project !== "all" ? memState.project : "global",
          kind: memState.kind !== "all" ? memState.kind : "pin",
          tags: "",
          content: "",
        };
      }
      return memState.editing;
    }
    const rec = memState.memories.find(m => m.id === memState.currentId);
    if (!rec) return null;
    if (!memState.editing || memState.editing.id !== rec.id) {
      memState.editing = {
        id: rec.id,
        title: rec.title,
        projectDisplay: rec.projectDisplay || "global",
        kind: rec.kind || "pin",
        tags: (rec.tags || []).join(", "),
        content: rec.content || "",
      };
    }
    return memState.editing;
  }

  function selectMemory(id) {
    disarmDelete();
    memState.creating = false;
    memState.currentId = id;
    memState.editing = null;
    renderMemoryList();
    renderMemoryEditor();
    updateMemoryFooter();
  }

  function selectCheckpoint(id) {
    disarmDelete();
    memState.currentCkpt = id;
    memState.ckptBody = "";
    renderMemoryList();
    renderMemoryEditor();
    loadCheckpointBody(id);
  }

  async function loadCheckpointBody(id) {
    try {
      const res = await api.readCheckpoint(id);
      if (memState.currentCkpt !== id) return;
      if (res?.ok) {
        memState.ckptBody = res.body || "";
      } else {
        memState.ckptBody = res?.error || "";
      }
    } catch (err) {
      memState.ckptBody = err?.message || "";
    }
    if (memState.currentCkpt === id) renderMemoryEditor();
  }

  function renderCheckpointEditor() {
    const ck = memState.checkpoints.find(c => c.id === memState.currentCkpt);
    if (!ck) {
      memEditor.append(memEl("div", "mem-empty", t("memory.ckptSelectHint")));
      return;
    }
    const head = memEl("div", "mem-editor-head");
    head.append(memEl("div", "mem-editor-title", ck.displayTitle));
    const actions = memEl("div", "mem-editor-actions");
    const delBtn = memEl("button", "desktop-link-btn mem-danger-btn",
      memState.deleteArmed === ck.id ? `${t("memory.deleteTitle")}?` : t("memory.ckptDelete"));
    delBtn.type = "button";
    delBtn.addEventListener("click", () => armOrDelete(ck.id, () => removeCheckpoint(ck.id), renderMemoryEditor));
    actions.append(delBtn);
    head.append(actions);
    memEditor.append(head);
    memEditor.append(memEl("div", "mem-ckpt-meta",
      `${ck.createdAt || ""} · ${t("memory.ckptChars", { chars: ck.chars || 0 })}${ck.workspace ? ` · ${ck.workspace}` : ""}`));
    memEditor.append(memEl("pre", "mem-ckpt-body", memState.ckptBody || ""));
  }

  function renderProjectEditor() {
    const project = memState.projects.find(p => p.name === memState.project) || memState.projects[0];
    if (!project) {
      memEditor.append(memEl("div", "mem-empty", t("memory.projectsEmpty")));
      return;
    }
    const head = memEl("div", "mem-editor-head");
    head.append(memEl("div", "mem-editor-title", project.name));
    const openBtn = memEl("button", "desktop-btn primary mem-save-btn", t("memory.projectOpen"));
    openBtn.type = "button";
    openBtn.addEventListener("click", () => {
      memState.project = project.name;
      open("memory");
    });
    head.append(openBtn);
    memEditor.append(head, memEl("div", "mem-ckpt-meta", `${project.count} · ${memKindLabel("pin")} / ${memKindLabel("pitfall")} / ${memKindLabel("asset")} / ${memKindLabel("fact")}`));
  }

  function renderMemoryEditor() {
    memEditor.replaceChildren();
    if (memState.view === "checkpoints") {
      renderCheckpointEditor();
      return;
    }
    if (memState.view === "projects") {
      renderProjectEditor();
      return;
    }
    const draft = currentDraft();
    if (!draft) {
      memEditor.append(memEl("div", "mem-empty", t("memory.selectHint")));
      return;
    }
    const head = memEl("div", "mem-editor-head");
    head.append(memEl("div", "mem-editor-title", memState.creating ? t("memory.newBtn") : (draft.id || "")));
    const actions = memEl("div", "mem-editor-actions");
    if (!memState.creating && draft.id) {
      const delBtn = memEl("button", "desktop-link-btn mem-danger-btn",
        memState.deleteArmed === draft.id ? `${t("memory.deleteTitle")}?` : t("memory.deleteTitle"));
      delBtn.type = "button";
      delBtn.addEventListener("click", () => armOrDelete(draft.id, () => removeMemory(draft.id), renderMemoryEditor));
      actions.append(delBtn);
    }
    const saveBtn = memEl("button", "desktop-btn primary mem-save-btn", t("memory.save"));
    saveBtn.type = "button";
    saveBtn.addEventListener("click", saveMemoryDraft);
    actions.append(saveBtn);
    head.append(actions);

    const titleInput = document.createElement("input");
    titleInput.className = "desktop-input";
    titleInput.value = draft.title;
    titleInput.placeholder = t("memory.fieldTitle");
    titleInput.setAttribute("aria-label", t("memory.fieldTitle"));
    titleInput.addEventListener("input", () => { draft.title = titleInput.value; });

    const projectInput = document.createElement("input");
    projectInput.className = "desktop-input";
    projectInput.value = draft.projectDisplay;
    projectInput.setAttribute("aria-label", t("memory.fieldProject"));
    projectInput.addEventListener("input", () => { draft.projectDisplay = projectInput.value; });

    const kindSelect = document.createElement("select");
    kindSelect.className = "desktop-input mem-select";
    kindSelect.setAttribute("aria-label", t("memory.filterKindAll"));
    for (const k of MEM_KINDS) {
      const opt = document.createElement("option");
      opt.value = k.value;
      opt.textContent = memKindLabel(k.value);
      kindSelect.append(opt);
    }
    kindSelect.value = draft.kind;
    kindSelect.addEventListener("change", () => { draft.kind = kindSelect.value; });

    const tagsInput = document.createElement("input");
    tagsInput.className = "desktop-input";
    tagsInput.value = draft.tags;
    tagsInput.placeholder = t("memory.fieldTags");
    tagsInput.setAttribute("aria-label", t("memory.fieldTags"));
    tagsInput.addEventListener("input", () => { draft.tags = tagsInput.value; });

    const contentInput = document.createElement("textarea");
    contentInput.className = "desktop-input mem-content";
    contentInput.value = draft.content;
    contentInput.placeholder = t("memory.fieldContent");
    contentInput.setAttribute("aria-label", t("memory.fieldContent"));
    contentInput.rows = 8;
    contentInput.addEventListener("input", () => { draft.content = contentInput.value; });

    const metaRow = memEl("div", "mem-meta-row");
    metaRow.append(fieldRow(t("memory.fieldProject"), projectInput), fieldRow(t("memory.fieldTags"), tagsInput));
    const kindRow = fieldRow(t("memory.filterKindAll"), kindSelect);
    memEditor.append(
      head,
      fieldRow(t("memory.fieldTitle"), titleInput),
      metaRow,
      kindRow,
      fieldRow(t("memory.fieldContent"), contentInput),
    );
  }

  async function saveMemoryDraft() {
    const draft = currentDraft();
    if (!draft) return;
    if (!draft.title.trim() || !draft.content.trim()) {
      setMemStatus(t("memory.needTitleContent"), "danger");
      return;
    }
    try {
      const res = await api.saveMemory({
        id: draft.id || "",
        title: draft.title,
        content: draft.content,
        kind: draft.kind,
        projectDisplay: draft.projectDisplay,
        tags: draft.tags,
      });
      if (!res?.ok) {
        setMemStatus(res?.error || t("memory.needTitleContent"), "danger");
        return;
      }
      memState.creating = false;
      memState.currentId = res.record.id;
      memState.editing = {
        id: res.record.id,
        title: res.record.title,
        projectDisplay: res.record.projectDisplay,
        kind: res.record.kind,
        tags: (res.record.tags || []).join(", "),
        content: res.record.content,
      };
      setMemStatus(t("memory.saved"), "ok");
      await loadMemoryView();
    } catch (err) {
      setMemStatus(err?.message || t("memory.needTitleContent"), "danger");
    }
  }

  async function removeMemory(id) {
    try {
      await api.deleteMemory(id);
      memState.selected.delete(id);
      if (memState.currentId === id) {
        memState.currentId = "";
        memState.editing = null;
      }
      setMemStatus(t("memory.deleted"), "ok");
      await loadMemoryView();
    } catch (err) {
      setMemStatus(err?.message || t("memory.deleted"), "danger");
    }
  }

  async function removeCheckpoint(id) {
    try {
      await api.deleteCheckpoint(id);
      if (memState.currentCkpt === id) {
        memState.currentCkpt = "";
        memState.ckptBody = "";
      }
      memState.checkpoints = memState.checkpoints.filter(c => c.id !== id);
      setMemStatus(t("memory.ckptDeleted"), "ok");
      renderMemoryList();
      renderMemoryEditor();
    } catch (err) {
      setMemStatus(err?.message || t("memory.ckptDeleted"), "danger");
    }
  }

  async function loadMemoryView() {
    try {
      if (memState.view === "checkpoints") {
        const res = await api.listCheckpoints(memState.query);
        memState.checkpoints = res?.items || [];
        if (memState.currentCkpt && !memState.checkpoints.some(c => c.id === memState.currentCkpt)) {
          memState.currentCkpt = "";
          memState.ckptBody = "";
        }
        if (!memState.currentCkpt && memState.checkpoints.length) {
          memState.currentCkpt = memState.checkpoints[0].id;
          memState.ckptBody = "";
        }
        renderMemoryList();
        renderMemoryEditor();
        if (memState.currentCkpt && !memState.ckptBody) await loadCheckpointBody(memState.currentCkpt);
      } else {
        const proj = await api.getMemoryProjects();
        memState.projects = proj?.projects || [];
        rebuildProjectOptions();
        if (memState.view === "projects") {
          renderMemoryList();
          renderMemoryEditor();
        } else {
          const res = await api.listMemories(
            memState.query,
            memState.project === "all" ? "" : memState.project,
            memState.kind === "all" ? "" : memState.kind,
          );
          memState.memories = res?.items || [];
          if (memState.currentId && !memState.memories.some(m => m.id === memState.currentId)) {
            memState.currentId = "";
            memState.editing = null;
          }
          if (!memState.currentId && !memState.creating && memState.memories.length) {
            memState.currentId = memState.memories[0].id;
            memState.editing = null;
          }
          renderMemoryList();
          renderMemoryEditor();
        }
      }
      updateMemoryFooter();
      refreshMemoryStats();
    } catch (err) {
      setMemStatus(err?.message || t("memory.empty"), "danger");
    }
  }

  function openMemory(tab) {
    memState.view = tab === "memory:checkpoints" ? "checkpoints" : tab === "memory:projects" ? "projects" : "memory";
    disarmDelete();
    memState.editing = null;
    updateMemoryChrome();
    rebuildKindOptions();
    memSearch.value = memState.query;
    renderMemoryList();
    renderMemoryEditor();
    updateMemoryFooter();
    setMemStatus("");
    loadMemoryView();
  }

  async function injectMemorySelection() {
    try {
      if (memState.view === "checkpoints") {
        if (!memState.currentCkpt) {
          setMemStatus(t("memory.ckptSelectHint"), "danger");
          return;
        }
        const res = await api.injectMemory({ checkpointId: memState.currentCkpt });
        if (!res?.ok) {
          setMemStatus(res?.error || t("memory.selectFirst"), "danger");
          return;
        }
        setMemStatus(t("memory.injected", { label: res.label || "" }), "ok");
        return;
      }
      let ids = [...memState.selected];
      if (!ids.length && memState.currentId) ids = [memState.currentId];
      if (!ids.length) {
        setMemStatus(t("memory.selectFirst"), "danger");
        return;
      }
      const res = await api.injectMemory({ memoryIds: ids });
      if (!res?.ok) {
        setMemStatus(res?.error || t("memory.selectFirst"), "danger");
        return;
      }
      setMemStatus(t("memory.injected", { label: res.label || "" }), "ok");
    } catch (err) {
      setMemStatus(err?.message || t("memory.selectFirst"), "danger");
    }
  }

  memNewBtn.addEventListener("click", () => {
    disarmDelete();
    memState.creating = true;
    memState.currentId = "";
    memState.editing = null;
    renderMemoryList();
    renderMemoryEditor();
  });
  memCompactBtn.addEventListener("click", async () => {
    try {
      const res = await api.createCheckpoint("");
      if (res?.checkpoint && res?.resumePrompt) {
        await api.copyDesktopText(res.resumePrompt);
        setMemStatus(t("memory.compactDone"), "ok");
        if (memState.view === "checkpoints") await loadMemoryView();
      }
    } catch (err) {
      setMemStatus(err?.message || t("memory.compactDone"), "danger");
    }
  });
  memCopyCompactBtn.addEventListener("click", async () => {
    try {
      const res = await api.getCompactPrompt();
      if (res?.prompt) {
        await api.copyDesktopText(res.prompt);
        setMemStatus(t("memory.copiedPrompt"), "ok");
      }
    } catch (err) {
      setMemStatus(err?.message || t("memory.copiedPrompt"), "danger");
    }
  });
  memInjectBtn.addEventListener("click", () => injectMemorySelection());
  memAutoBtn.addEventListener("click", async () => {
    try {
      const next = !(memStats && memStats.autoMemory);
      memStats = await api.setAutoMemory(next);
      paintMemoryStats();
      setMemStatus(next ? t("memory.autoEnabled") : t("memory.autoDisabled"), "ok");
    } catch (err) {
      setMemStatus(err?.message || t("memory.autoOff"), "danger");
    }
  });

  let memSearchTimer = 0;
  memSearch.addEventListener("input", () => {
    memState.query = memSearch.value;
    clearTimeout(memSearchTimer);
    memSearchTimer = setTimeout(() => loadMemoryView(), 180);
  });
  memProjectSel.addEventListener("change", () => {
    memState.project = memProjectSel.value;
    loadMemoryView();
  });
  memKindSel.addEventListener("change", () => {
    memState.kind = memKindSel.value;
    loadMemoryView();
  });

  function buildContextCard() {
    const card = memEl("div", "drawer-ctx-card");
    const head = memEl("div", "drawer-ctx-head");
    const info = memEl("div", "drawer-ctx-info");
    info.append(memEl("div", "drawer-pref-title", t("context.title")), memEl("div", "drawer-pref-desc", t("context.desc")));
    const pct = memEl("span", "drawer-ctx-percent", "—");
    head.append(info, pct);
    const bar = memEl("div", "drawer-ctx-bar");
    const fill = memEl("span", "drawer-ctx-fill");
    bar.append(fill);
    const meta = memEl("div", "drawer-ctx-meta", "");
    const actions = memEl("div", "drawer-ctx-actions");
    const limitWrap = memEl("div", "drawer-ctx-limits");
    const limitBtns = [];
    for (const [value, label] of [[128000, "128K"], [256000, "256K"], [1000000, "1M"]]) {
      const btn = memEl("button", "drawer-ctx-limit", label);
      btn.type = "button";
      btn.addEventListener("click", async () => {
        try {
          apply(await api.setContextLimit(value));
        } catch {}
      });
      limitBtns.push([value, btn]);
      limitWrap.append(btn);
    }
    const resetBtn = memEl("button", "desktop-link-btn drawer-ctx-reset", t("context.reset"));
    resetBtn.type = "button";
    resetBtn.addEventListener("click", async () => {
      try {
        apply(await api.resetContextBaseline());
        statusEl.textContent = t("context.resetDone");
        statusEl.dataset.tone = "ok";
      } catch {}
    });
    const compactBtn = memEl("button", "desktop-link-btn drawer-ctx-compact", t("memory.compactBtn"));
    compactBtn.type = "button";
    compactBtn.addEventListener("click", async () => {
      try {
        const res = await api.createCheckpoint("");
        if (res?.resumePrompt) {
          await api.copyDesktopText(res.resumePrompt);
          statusEl.textContent = t("memory.compactDone");
          statusEl.dataset.tone = "ok";
        }
      } catch (err) {
        statusEl.textContent = err?.message || "";
        statusEl.dataset.tone = "danger";
      }
    });
    const statusEl = memEl("span", "drawer-ctx-status", "");
    actions.append(limitWrap, resetBtn, compactBtn);
    card.append(head, bar, meta, actions, statusEl);

    function apply(metrics) {
      if (!metrics) return;
      contextCache = metrics;
      renderContextChip(metrics);
      const percent = Math.max(0, Math.round(Number(metrics.percent) || 0));
      pct.textContent = `${percent}%`;
      card.dataset.level = metrics.level || "ok";
      fill.style.width = `${Math.min(100, percent)}%`;
      meta.textContent = `${t("context.used", {
        used: formatTokensShort(metrics.totalTokens),
        limit: formatTokensShort(metrics.limitTokens),
      })} · ${Number(metrics.toolCalls) || 0}×`;
      for (const [value, btn] of limitBtns) btn.dataset.active = String(Number(metrics.limitTokens) === value);
    }
    apply(contextCache);
    api.getContextMetrics().then(apply).catch(() => {});
    return card;
  }

  const updateState = { checked: false, info: null };

  function buildUpdateCard() {
    const card = memEl("div", "drawer-update-card");
    const head = memEl("div", "drawer-update-head");
    const info = memEl("div", "drawer-pref-info");
    info.append(memEl("div", "drawer-pref-title", t("update.title")), memEl("div", "drawer-pref-desc", t("update.desc")));
    const actions = memEl("div", "drawer-update-actions");
    const checkBtn = memEl("button", "desktop-btn drawer-update-check", t("update.checkBtn"));
    checkBtn.type = "button";
    const applyBtn = memEl("button", "desktop-btn primary drawer-update-apply", t("update.applyBtn"));
    applyBtn.type = "button";
    applyBtn.hidden = true;
    actions.append(checkBtn, applyBtn);
    head.append(info, actions);
    const statusEl = memEl("div", "drawer-update-status", "");
    card.append(head, statusEl);

    let result = updateState.info;
    let busy = "";
    function paint() {
      checkBtn.disabled = Boolean(busy);
      applyBtn.disabled = Boolean(busy);
      checkBtn.textContent = busy === "check" ? t("update.checking") : t("update.checkBtn");
      applyBtn.textContent = busy === "apply" ? t("update.applying") : t("update.applyBtn");
      applyBtn.hidden = !(result && result.hasUpdate && result.downloadUrl);
      statusEl.dataset.tone = "";
      if (!result) {
        statusEl.textContent = "";
        return;
      }
      if (result.error) {
        statusEl.dataset.tone = "danger";
        statusEl.textContent = t("update.failed", { error: result.error });
      } else if (result.hasUpdate) {
        statusEl.dataset.tone = "ok";
        statusEl.textContent = t("update.available", { version: result.latestVersion });
      } else {
        statusEl.textContent = t("update.upToDate", { version: result.currentVersion });
      }
    }
    async function runCheck(force) {
      if (busy) return;
      busy = "check";
      paint();
      try {
        result = await api.checkUpdate(force);
      } catch (err) {
        result = { error: err?.message || t("update.checkBtn") };
      }
      busy = "";
      updateState.info = result;
      updateState.checked = true;
      paint();
    }
    checkBtn.addEventListener("click", () => runCheck(true));
    applyBtn.addEventListener("click", async () => {
      if (!result?.downloadUrl || busy) return;
      busy = "apply";
      paint();
      try {
        const res = await api.applyUpdate(result.downloadUrl);
        if (res?.ok) {
          statusEl.dataset.tone = "ok";
          statusEl.textContent = t("update.applied", { version: res.version || "" });
          return;
        }
        result = { ...result, error: res?.error || "apply failed" };
      } catch (err) {
        result = { ...result, error: err?.message || "apply failed" };
      }
      busy = "";
      paint();
      if (result.error) {
        statusEl.dataset.tone = "danger";
        statusEl.textContent = t("update.applyFailed", { error: result.error });
      }
    });
    paint();
    if (!updateState.checked) {
      if (uiSettingsCache) {
        if (uiSettingsCache.updateAutoCheck) runCheck(false);
      } else {
        api.getUiSettings().then((loaded) => {
          if (loaded?.updateAutoCheck && !updateState.checked) runCheck(false);
        }).catch(() => {});
      }
    }
    return card;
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
    refreshContextChip();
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
  function notifyReady(tab) {
    try {
      window.pywebview?.api?.drawer_ready?.(tab)?.catch?.(() => {});
    } catch {}
  }
  // The native window keeps one fixed size; content taller than the panel
  // scrolls inside the page, so tab switches never resize or jump.
  const fit = () => {};
  let overlayKind = null;
  function suspend() {
    generation++;
    closeAnyDropdown();
    clearInterval(timer);
    // Keep the overlay mounted: hide it via CSS and pause its polling instead
    // of tearing it down, so returning to it never reloads the whole panel.
    overlay?.setActive?.(false);
  }
  function open(tab) {
    window.__bridgeTab = tab;
    generation++;
    closeAnyDropdown();
    clearInterval(timer);
    const approval = tab.startsWith("approval:");
    const isName = /^(name|session):/.test(tab);
    const isService = tab === "service" || tab === "service:channel";
    const isPrefs = tab === "prefs" || tab.startsWith("prefs:");
    const isMemory = tab === "memory" || tab.startsWith("memory:");
    const mode = isName ? "name" : isService ? "service" : isPrefs ? "prefs" : isMemory ? "memory" : approval ? "review" : "island";
    root.dataset.drawer = mode;
    if (mode !== "island" && mode !== "review") overlay?.setActive?.(false);

    const showNav = !approval && !isName;
    nav.hidden = !showNav;
    if (showNav) {
      const route = resolveNavRoute(tab);
      currentPrimary = route.primary;
      currentSubTab = route.sub;
      renderNav();
    }

    let ready = Promise.resolve();
    if (mode === "name") {
      ready = nameConnection(tab, ++generation);
    } else if (mode === "service") {
      service.expand(tab === "service:channel");
      syncProviderSelectUi();
      clearInterval(timer);
      timer = setInterval(refreshService, 1500);
      ready = refreshService();
    } else if (mode === "prefs") {
      renderPrefs(currentSubTab);
      ready = api.getServiceCard().then(info => {
        updateNavDot(info);
        if (root.dataset.drawer === "prefs") renderPrefs(currentSubTab, { preserveOpenDropdown: true });
      }).catch(() => {});
    } else if (mode === "memory") {
      openMemory(tab);
      refreshContextChip();
      api.getServiceCard().then(updateNavDot).catch(() => {});
    } else {
      const kind = approval ? "review" : "island";
      if (!overlay || overlayKind !== kind) {
        overlay?.destroy?.();
        overlay = mountGeminiBridgeOverlay({ transport: { ...desktopTransport(), ...transport, reviewOnly: approval }, theme: theme(), style: currentStyle });
        overlayKind = kind;
      }
      overlay.setActive?.(true);
      const focusWorkspace = tab === "session-workspace";
      overlay.openDrawer(
        tab === "setup" ? "setup" : (tab === "activity" || tab === "records") ? "records" : tab === "notes" ? "notes" : "settings",
        approval ? tab.slice("approval:".length) : null
      );
      if (focusWorkspace) overlay.focusSessionWorkspace?.();
      ready = overlay.whenReady?.() || Promise.resolve();
      if (showNav) {
        api.getServiceCard().then(updateNavDot).catch(() => {});
      }
    }
    document.scrollingElement.scrollTop = 0;
    Promise.resolve(ready).catch(() => {}).then(() => notifyReady(tab));
  }
  window.__bridgeRefresh = refreshService;
  media.addEventListener("change", () => {
    overlay?.setTheme(theme());
    if (root.dataset.drawer === "prefs") renderPrefs(currentSubTab, { preserveOpenDropdown: true });
  });
  window.__bridgeOpen = open;
  window.__bridgeSuspend = suspend;
  // 拖入文件夹时由 Python 端捕获真实路径并回调；停在工作区页直接创建，其他页先切到权限页
  window.__bridgeWorkspaceDrop = payload => {
    const tab = window.__bridgeTab || "settings";
    if (root.dataset.drawer === "island" && tab === "settings" && overlay) {
      overlay.handleWorkspaceDrop?.(payload);
      return;
    }
    open("settings");
    setTimeout(() => overlay?.handleWorkspaceDrop?.(payload), 50);
  };
  open(window.__bridgeTab || "settings");
  api.getUiSettings().then((loaded) => {
    if (!loaded) return;
    uiSettingsCache = loaded;
    if (loaded.styleTheme) applyStyle(loaded.styleTheme);
    if (root.dataset.drawer === "prefs") renderPrefs(currentSubTab, { preserveOpenDropdown: true });
  }).catch(() => {});
}
