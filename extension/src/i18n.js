// Gemini Bridge 轻量级多语言模块（零依赖，兼容浏览器扩展、桌面伴侣与 Node 单测）
// 单一配置源：以本机后端 ui_prefs.json (dashboard.uiLanguage) 为准，本地 storage 作离线兜底缓存。

import EN from "./locales/en.js";
import ZH_CN from "./locales/zh-CN.js";

export const LOCALES = Object.freeze({
  en: EN,
  "zh-CN": ZH_CN,
});

export const SUPPORTED_LANGS = Object.freeze(Object.keys(LOCALES));

export const LANG_OPTIONS = Object.freeze([
  { code: "auto", labelKey: "lang.auto" },
  { code: "en", label: "English" },
  { code: "zh-CN", label: "简体中文" },
]);

const STORAGE_KEY = "gemini_bridge_ui_lang_v1";
const listeners = new Set();

let currentPref = "auto";
let currentEffective = detectBrowserLang();

function matchSupported(raw) {
  const text = String(raw ?? "").trim().replace(/_/g, "-");
  if (!text) return null;
  const lower = text.toLowerCase();
  if (lower === "auto" || lower === "system" || lower === "default") return "auto";
  for (const code of SUPPORTED_LANGS) {
    if (lower === code.toLowerCase()) return code;
  }
  const primary = lower.split("-")[0];
  if (primary === "zh") return "zh-CN";
  if (primary === "en") return "en";
  return null;
}

export function normalizeLangPref(raw) {
  return matchSupported(raw) ?? "auto";
}

export function detectBrowserLang() {
  try {
    const nav = globalThis.navigator;
    const candidates = [
      ...(Array.isArray(nav?.languages) ? nav.languages : []),
      nav?.language,
    ].filter(Boolean);
    for (const item of candidates) {
      const matched = matchSupported(item);
      if (matched && matched !== "auto") return matched;
    }
  } catch {}
  return "en";
}

export function resolveLang(pref = currentPref) {
  const norm = normalizeLangPref(pref);
  if (norm === "auto") return detectBrowserLang();
  return norm;
}

export function getLangPref() {
  return currentPref;
}

export function getLang() {
  return currentEffective;
}

function readCachedPrefSync() {
  try {
    const raw = globalThis.localStorage?.getItem?.(STORAGE_KEY);
    if (raw) return normalizeLangPref(raw);
  } catch {}
  return null;
}

function writeCachedPref(pref) {
  try {
    globalThis.localStorage?.setItem?.(STORAGE_KEY, pref);
  } catch {}
  const area = (globalThis.browser ?? globalThis.chrome)?.storage?.local;
  if (!area) return;
  try {
    if (globalThis.browser?.storage?.local?.set) {
      area.set({ [STORAGE_KEY]: pref }).catch(() => {});
    } else if (globalThis.chrome?.storage?.local?.set) {
      area.set({ [STORAGE_KEY]: pref }, () => {});
    }
  } catch {}
}

export async function loadCachedLangPref() {
  const syncVal = readCachedPrefSync();
  const area = (globalThis.browser ?? globalThis.chrome)?.storage?.local;
  let stored = syncVal;
  if (area) {
    try {
      if (globalThis.browser?.storage?.local?.get) {
        const res = await area.get(STORAGE_KEY);
        if (res?.[STORAGE_KEY]) stored = normalizeLangPref(res[STORAGE_KEY]);
      } else if (globalThis.chrome?.storage?.local?.get) {
        stored = await new Promise((resolve) => {
          area.get([STORAGE_KEY], (res) => {
            if (globalThis.chrome?.runtime?.lastError) return resolve(syncVal);
            resolve(res?.[STORAGE_KEY] ? normalizeLangPref(res[STORAGE_KEY]) : syncVal);
          });
        });
      }
    } catch {}
  }
  if (stored) {
    setLangPref(stored, { persistLocal: false, silent: false });
  }
  return currentPref;
}

function shouldSyncDocumentLang() {
  try {
    const host = String(globalThis.location?.hostname ?? "").toLowerCase();
    if (host === "gemini.google.com" || host.endsWith(".gemini.google.com")) {
      return false;
    }
    return Boolean(globalThis.document?.documentElement);
  } catch {
    return false;
  }
}

export function setLangPref(pref, { persistLocal = true, silent = false } = {}) {
  const norm = normalizeLangPref(pref);
  const nextEffective = resolveLang(norm);
  const changed = norm !== currentPref || nextEffective !== currentEffective;
  currentPref = norm;
  currentEffective = nextEffective;
  if (persistLocal) {
    writeCachedPref(norm);
  }
  try {
    if (shouldSyncDocumentLang()) {
      globalThis.document.documentElement.lang = currentEffective;
    }
  } catch {}
  if (changed && !silent) {
    for (const fn of listeners) {
      try {
        fn({ pref: currentPref, lang: currentEffective });
      } catch {}
    }
  }
  return { pref: currentPref, lang: currentEffective, changed };
}

export function syncLangFromDashboard(uiLanguage) {
  if (!uiLanguage || typeof uiLanguage !== "object") return false;
  const pref = normalizeLangPref(uiLanguage.pref);
  const effective =
    pref === "auto" && uiLanguage.effective && LOCALES[uiLanguage.effective]
      ? uiLanguage.effective
      : resolveLang(pref);
  const changed = pref !== currentPref || effective !== currentEffective;
  currentPref = pref;
  currentEffective = effective;
  writeCachedPref(pref);
  try {
    if (shouldSyncDocumentLang()) {
      globalThis.document.documentElement.lang = currentEffective;
    }
  } catch {}
  if (changed) {
    for (const fn of listeners) {
      try {
        fn({ pref: currentPref, lang: currentEffective });
      } catch {}
    }
  }
  return changed;
}

export function onLangChange(listener) {
  if (typeof listener !== "function") return () => {};
  listeners.add(listener);
  return () => listeners.delete(listener);
}

export function t(key, vars = null, langOverride = null) {
  const lang = langOverride && LOCALES[langOverride] ? langOverride : currentEffective;
  const dict = LOCALES[lang] ?? EN;
  let template = dict[key];
  if (template === undefined) template = EN[key];
  if (template === undefined) return String(key);
  if (!vars || typeof vars !== "object") return template;
  return String(template).replace(/\{([a-zA-Z0-9_]+)\}/g, (match, name) =>
    Object.prototype.hasOwnProperty.call(vars, name) ? String(vars[name]) : match
  );
}

export function applyDomI18n(root = globalThis.document) {
  if (!root?.querySelectorAll) return;
  for (const el of root.querySelectorAll("[data-i18n]")) {
    const key = el.getAttribute("data-i18n");
    if (key) el.textContent = t(key);
  }
  for (const el of root.querySelectorAll("[data-i18n-placeholder]")) {
    const key = el.getAttribute("data-i18n-placeholder");
    if (key) el.setAttribute("placeholder", t(key));
  }
  for (const el of root.querySelectorAll("[data-i18n-title]")) {
    const key = el.getAttribute("data-i18n-title");
    if (key) el.setAttribute("title", t(key));
  }
  for (const el of root.querySelectorAll("[data-i18n-aria-label]")) {
    const key = el.getAttribute("data-i18n-aria-label");
    if (key) el.setAttribute("aria-label", t(key));
  }
}

// Initialize from synchronous local cache if available (prevents initial flash in desktop companion)
const initialCached = readCachedPrefSync();
if (initialCached) {
  currentPref = initialCached;
  currentEffective = resolveLang(initialCached);
}
