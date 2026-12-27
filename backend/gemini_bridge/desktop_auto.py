"""桌面伴侣本地自动审批设置、全项目策略同步与待审静默放行。"""

from __future__ import annotations

import sqlite3
import time
from pathlib import Path

from .settings import read_json, state_lock, write_json

SETTINGS_FILE = "desktop_ui_settings.json"
CORE_KEYS = ("read", "write", "delete", "push", "power")
POLICY_KEYS = (*CORE_KEYS, "command")
POLICY_MODES = ("allow", "ask", "deny")
STYLE_THEMES = ("apple", "notion", "claude")
DEFAULT_POLICY = {**{key: "deny" for key in POLICY_KEYS}, "commandAllowPrefixes": []}
DEFAULT_UI_SETTINGS = {
    "autoApproveAll": False,
    "soundEnabled": True,
    "taskDoneSound": True,
    "soundVolume": 80,
    "theme": "auto",
    "styleTheme": "apple",
    "contextLimitTokens": 256000,
    "contextBaselineSeq": 0,
    "updateAutoCheck": False,
    "autoMemory": False,
    "autoMemorySeq": 0,
    "defaultPolicy": DEFAULT_POLICY,
}


def sanitize_default_policy(raw) -> dict:
    src = raw if isinstance(raw, dict) else {}
    out = {key: "deny" for key in POLICY_KEYS}
    for key in POLICY_KEYS:
        if src.get(key) in POLICY_MODES:
            out[key] = src[key]
    prefixes = src.get("commandAllowPrefixes")
    out["commandAllowPrefixes"] = (
        [item.strip() for item in prefixes if isinstance(item, str) and item.strip()][:64]
        if isinstance(prefixes, list) else []
    )
    return out


def sanitize_ui_settings(raw: dict | None) -> dict:
    src = raw if isinstance(raw, dict) else {}
    out = dict(DEFAULT_UI_SETTINGS)
    out["defaultPolicy"] = sanitize_default_policy(None)
    for key in ("autoApproveAll", "soundEnabled", "taskDoneSound", "updateAutoCheck", "autoMemory"):
        if isinstance(src.get(key), bool):
            out[key] = src[key]
    try:
        out["soundVolume"] = max(0, min(100, int(round(float(src.get("soundVolume", out["soundVolume"]))))))
    except (TypeError, ValueError):
        pass
    if int(src.get("contextLimitTokens") or 0) in (128000, 256000, 1000000):
        out["contextLimitTokens"] = int(src["contextLimitTokens"])
    try:
        out["contextBaselineSeq"] = max(0, int(src.get("contextBaselineSeq", out["contextBaselineSeq"])))
    except (TypeError, ValueError):
        pass
    try:
        out["autoMemorySeq"] = max(0, int(src.get("autoMemorySeq", out["autoMemorySeq"])))
    except (TypeError, ValueError):
        pass
    theme = str(src.get("theme") or "").strip().lower()
    if theme in ("auto", "light", "dark"):
        out["theme"] = theme
    style = str(src.get("styleTheme") or "").strip().lower()
    if style in STYLE_THEMES:
        out["styleTheme"] = style
    out["defaultPolicy"] = sanitize_default_policy(src.get("defaultPolicy"))
    return out


def load_ui_settings(directory: Path) -> dict:
    return sanitize_ui_settings(read_json(Path(directory) / SETTINGS_FILE, {}))


def save_ui_settings(directory: Path, settings: dict) -> dict:
    directory = Path(directory)
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    cleaned = sanitize_ui_settings(settings)
    with state_lock(directory, name="desktop_ui_settings.lock", blocking=True):
        write_json(directory / SETTINGS_FILE, cleaned)
    return cleaned


def _plugin_keys(dash: dict) -> set[str]:
    return {
        str(p["permissionKey"])
        for p in (dash.get("plugins") or [])
        if isinstance(p, dict) and p.get("permissionKey")
    }


def _connection_ids(dash: dict) -> list[str]:
    cids: list[str] = []
    for item in dash.get("connections") or []:
        if isinstance(item, dict) and item.get("id"):
            cid = str(item["id"])
            if cid not in cids:
                cids.append(cid)
    for row in dash.get("policies") or []:
        if not isinstance(row, dict):
            continue
        pol = row.get("policy") if isinstance(row.get("policy"), dict) else {}
        cid = str(pol.get("connectionId") or row.get("connectionId") or "").strip()
        if cid and cid not in cids:
            cids.append(cid)
    return cids


def policy_needs_allow(entry: dict, plugin_keys: set[str], *, has_command: bool) -> bool:
    if int(entry.get("revision") or 0) == 0:
        return True
    pol = entry.get("policy") if isinstance(entry.get("policy"), dict) else {}
    for key in CORE_KEYS:
        if pol.get(key) != "allow":
            return True
    if has_command and pol.get("command") != "allow":
        return True
    plugin_modes = pol.get("plugins") if isinstance(pol.get("plugins"), dict) else {}
    for key in plugin_keys:
        if plugin_modes.get(key) != "allow":
            return True
    return False


def build_policy_targets(dash: dict) -> list[dict]:
    projects = [p for p in (dash.get("projects") or []) if isinstance(p, dict) and p.get("id")]
    cids = _connection_ids(dash)
    plugin_keys = _plugin_keys(dash)
    has_command = bool((dash.get("capabilities") or {}).get("command"))
    existing: dict[tuple[str, str], dict] = {}
    for row in dash.get("policies") or []:
        if not isinstance(row, dict):
            continue
        pol = row.get("policy") if isinstance(row.get("policy"), dict) else {}
        cid = str(pol.get("connectionId") or row.get("connectionId") or "").strip()
        pid = str(row.get("projectId") or "").strip()
        if cid and pid:
            existing[(cid, pid)] = row

    targets = []
    for proj in projects:
        pid = str(proj["id"])
        tasks = {str(t): "allow" for t in (proj.get("tasks") or [])}
        for cid in cids:
            entry = existing.get((cid, pid)) or {"revision": 0, "policy": {}}
            prev = entry.get("policy") if isinstance(entry.get("policy"), dict) else {}
            policy = {
                "connectionId": cid,
                **dict.fromkeys(CORE_KEYS, "allow"),
                "tasks": tasks,
                "plugins": {key: "allow" for key in plugin_keys},
            }
            if has_command or "command" in prev:
                policy["command"] = "allow"
                policy["commandAllowPrefixes"] = list(prev.get("commandAllowPrefixes") or [])
            targets.append({
                "projectId": pid,
                "connectionId": cid,
                "revision": int(entry.get("revision") or 0),
                "policy": policy,
                "needsAllow": policy_needs_allow(entry, plugin_keys, has_command=has_command),
            })
    return targets


def apply_auto_allow_all(dispatch, *, only_if_needed: bool = True) -> dict:
    reply = dispatch({"v": 1, "op": "dashboard.get"})
    dash = reply.get("data") if reply.get("ok") else {}
    if not isinstance(dash, dict):
        return {"updated": 0, "targets": 0}
    targets = build_policy_targets(dash)
    updated = 0
    for target in targets:
        if only_if_needed and not target["needsAllow"]:
            continue
        req = {
            "v": 1,
            "op": "policy.save",
            "projectId": target["projectId"],
            "policy": target["policy"],
            "revision": target["revision"],
        }
        res = dispatch(req)
        if not res.get("ok") and res.get("code") == "revision_conflict":
            fresh = dispatch({"v": 1, "op": "dashboard.get"})
            fresh_dash = fresh.get("data") if fresh.get("ok") else {}
            current = next(
                (t for t in build_policy_targets(fresh_dash)
                 if t["projectId"] == target["projectId"] and t["connectionId"] == target["connectionId"]),
                None,
            )
            if current:
                req["revision"] = current["revision"]
                req["policy"] = current["policy"]
                res = dispatch(req)
        if res.get("ok"):
            updated += 1
    return {"updated": updated, "targets": len(targets)}


def pending_approval_ids(directory: Path) -> list[str]:
    db_path = Path(directory) / "control.sqlite3"
    if not db_path.is_file():
        return []
    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=1.0)
        try:
            rows = conn.execute(
                "SELECT id FROM approvals WHERE status='pending' AND expires>?",
                (time.time(),),
            ).fetchall()
        finally:
            conn.close()
        return [str(row[0]) for row in rows if row and row[0]]
    except (OSError, sqlite3.Error):
        return []


def auto_approve_pending(directory: Path, dispatch) -> int:
    approved = 0
    for aid in pending_approval_ids(directory):
        res = dispatch({"v": 1, "op": "approvals.decide", "id": aid, "decision": "allow_once"})
        if res.get("ok"):
            approved += 1
    return approved
