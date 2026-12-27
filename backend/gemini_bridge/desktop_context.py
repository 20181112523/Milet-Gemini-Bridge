"""Desktop context watermark estimate and /compact checkpoint snapshots."""

from __future__ import annotations

from datetime import datetime
import math
from pathlib import Path
import re
import sqlite3
import time
from typing import Any

from . import memory_store
from .settings import read_json

CONTEXT_LIMITS = (128000, 256000, 1000000)
DEFAULT_LIMIT = 256000
BASE_TOKENS = 12000
MAX_ACTIVITY_ROWS = 400
MAX_ITEM_CHARS = 24000
AUTO_MEMORY_MAX_ROWS = 40
AUTO_MEMORY_MAX_REFS = 12
AUTO_MEMORY_CONTENT_CHARS = 6000
_AUTO_REF_PATTERN = re.compile(r"[A-Za-z]:\\[^\s\"'<>|，,;；。]+|/(?:[\w.\-]+/)+[\w.\-]+")


def normalize_limit(value: Any) -> int:
    try:
        limit = int(value)
    except (TypeError, ValueError):
        return DEFAULT_LIMIT
    return limit if limit in CONTEXT_LIMITS else DEFAULT_LIMIT


def estimate_tokens(text: str | None) -> int:
    """Character-based token estimate (4 chars per token, rounded up)."""
    size = len(text or "")
    return math.ceil(size / 4) if size else 0


def _log_text(value: Any) -> str:
    if isinstance(value, str):
        return value
    if value is None:
        return ""
    try:
        return str(value)
    except Exception:
        return ""


def read_activity_rows(directory: Path, *, limit: int = MAX_ACTIVITY_ROWS) -> list[dict[str, Any]]:
    """Read recent activity events from the local control store without creating it."""
    db_path = Path(directory) / "control.sqlite3"
    if not db_path.is_file():
        return []
    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=1.0)
        conn.row_factory = sqlite3.Row
        try:
            rows = conn.execute(
                "SELECT seq, aid, cid, project, action, status, created, summary, log "
                "FROM activity ORDER BY seq DESC LIMIT ?",
                (max(1, int(limit)),),
            ).fetchall()
        finally:
            conn.close()
    except (OSError, sqlite3.Error):
        return []
    return [
        {
            "id": int(r["seq"] or 0),
            "action": str(r["action"] or ""),
            "status": str(r["status"] or ""),
            "created": float(r["created"] or 0.0),
            "summary": str(r["summary"] or ""),
            "log": _log_text(r["log"]),
            "project": str(r["project"] or ""),
        }
        for r in rows
    ]


def compute_context_metrics(
    activities: list[dict[str, Any]],
    *,
    limit_tokens: int = DEFAULT_LIMIT,
    baseline_seq: int = 0,
    base_tokens: int = BASE_TOKENS,
) -> dict[str, Any]:
    """Estimate the current conversation load from tool activity after a baseline."""
    limit = normalize_limit(limit_tokens)
    baseline = max(0, int(baseline_seq or 0))
    max_seq = baseline
    tool_calls = 0
    tool_tokens = 0
    for item in activities or []:
        if not isinstance(item, dict):
            continue
        try:
            seq = int(item.get("id") or item.get("seq") or 0)
        except (TypeError, ValueError):
            seq = 0
        if seq > max_seq:
            max_seq = seq
        if baseline > 0 and seq > 0 and seq <= baseline:
            continue
        tool_calls += 1
        raw = f"{item.get('action') or ''} {item.get('summary') or ''} {item.get('log') or ''}"
        tool_tokens += estimate_tokens(raw[:MAX_ITEM_CHARS])
    total = max(0, int(base_tokens)) + tool_tokens
    percent = round(min(999.0, total * 100.0 / limit), 1)
    if percent >= 85.0:
        level = "high"
    elif percent >= 60.0:
        level = "warn"
    else:
        level = "ok"
    return {
        "limitTokens": limit,
        "baselineSeq": baseline,
        "maxSeq": max_seq,
        "toolCalls": tool_calls,
        "toolTokens": tool_tokens,
        "baseTokens": max(0, int(base_tokens)),
        "totalTokens": total,
        "percent": percent,
        "level": level,
        "availableLimits": list(CONTEXT_LIMITS),
    }


def _ui_settings(directory: Path) -> dict[str, Any]:
    from . import desktop_auto

    return desktop_auto.load_ui_settings(directory)


def _save_ui_settings(directory: Path, patch: dict[str, Any]) -> dict[str, Any]:
    from . import desktop_auto

    current = desktop_auto.load_ui_settings(directory)
    return desktop_auto.save_ui_settings(directory, {**current, **patch})


def context_metrics(directory: Path, *, activities: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    """Compute context metrics from persisted UI settings and recent activity."""
    settings = _ui_settings(directory)
    rows = read_activity_rows(directory) if activities is None else activities
    return compute_context_metrics(
        rows,
        limit_tokens=settings["contextLimitTokens"],
        baseline_seq=settings["contextBaselineSeq"],
    )


def set_context_limit(directory: Path, limit: Any) -> dict[str, Any]:
    normalized = normalize_limit(limit)
    _save_ui_settings(directory, {"contextLimitTokens": normalized})
    return context_metrics(directory)


def reset_context_baseline(directory: Path) -> dict[str, Any]:
    metrics = context_metrics(directory)
    baseline = max(int(metrics["maxSeq"] or 0), 1)
    _save_ui_settings(directory, {"contextBaselineSeq": baseline})
    result = context_metrics(directory)
    result["reset"] = True
    return result


def build_compact_prompt(connector_name: str) -> str:
    prefix = memory_store.mention_prefix(connector_name)
    return (
        f"{prefix}请把当前对话压缩成一份可续接的交接摘要：已完成改动、核心决策与约束、"
        "未完成待办、涉及文件路径、下一步指令；只输出摘要正文，不要执行其他操作。"
    )


def _format_activity_line(item: dict[str, Any]) -> str:
    stamp = ""
    created = float(item.get("created") or 0.0)
    if created > 0:
        stamp = datetime.fromtimestamp(created).strftime("%m-%d %H:%M")
    parts = [p for p in (stamp, str(item.get("action") or ""), str(item.get("status") or "")) if p]
    summary = " ".join(str(item.get("summary") or "").split())[:160]
    return f"- {' · '.join(parts)}{'：' if summary and parts else ''}{summary}"


def _workspace_name(directory: Path) -> str:
    config = read_json(Path(directory) / "projects.json", {})
    if isinstance(config, dict):
        default = str(config.get("default") or "").strip()
        projects = config.get("projects")
        if default and isinstance(projects, dict) and isinstance(projects.get(default), dict):
            return str(projects[default].get("path") or default)
        if default:
            return default
    return ""


def create_checkpoint(directory: Path, *, title: str = "", limit: int = 30) -> dict[str, Any]:
    """Snapshot recent local activity into a checkpoint markdown file."""
    from . import desktop_auto

    directory = Path(directory)
    workspace = _workspace_name(directory)
    rows = read_activity_rows(directory, limit=max(1, int(limit)))
    pending = 0
    try:
        pending = len(desktop_auto.pending_approval_ids(directory))
    except Exception:
        pending = 0
    now = datetime.now()
    clean_title = (title or "").strip() or f"会话检查点 {now.strftime('%m-%d %H:%M')}"
    lines = [
        f"# {clean_title}",
        "",
        f"- 生成时间：{now.strftime('%Y-%m-%d %H:%M:%S')}",
        f"- 工作区：{workspace or '未设置'}",
        f"- 待审批：{pending} 项",
        f"- 最近活动：{len(rows)} 条",
        "",
        "## 最近活动",
    ]
    if rows:
        lines.extend(_format_activity_line(item) for item in rows)
    else:
        lines.append("- （暂无本机工具活动记录）")
    lines.extend(["", "## 续接说明", "- 由本机 Gemini Bridge `/compact` 存档生成，可直接在新对话注入。"])
    _, checkpoint_dir = memory_store.memory_dirs(directory)
    record = memory_store.save_checkpoint(
        checkpoint_dir, title=clean_title, body="\n".join(lines), workspace=workspace, auto=False,
    )
    settings = _ui_settings(directory)
    connector_name = "Gemini Bridge"
    try:
        connector_name = str(settings.get("connectorName") or connector_name)
    except Exception:
        pass
    return {
        "checkpoint": record.to_dict(),
        "resumePrompt": memory_store.build_checkpoint_injection_prompt(connector_name, record),
    }


def checkpoint_resume_prompt(directory: Path, checkpoint_id: str, connector_name: str = "") -> str:
    """Build the resume prompt for one stored checkpoint."""
    _, checkpoint_dir = memory_store.memory_dirs(directory)
    target = next((c for c in memory_store.list_checkpoints(checkpoint_dir) if c.id == checkpoint_id), None)
    if target is None:
        raise ValueError("未找到该检查点")
    name = connector_name or "Gemini Bridge"
    return memory_store.build_checkpoint_injection_prompt(name, target)


def _auto_memory_refs(rows: list[dict[str, Any]]) -> list[str]:
    refs: list[str] = []
    for item in rows:
        blob = f"{item.get('summary') or ''} {item.get('log') or ''}"
        for match in _AUTO_REF_PATTERN.findall(blob):
            ref = match.rstrip(".,;:")
            if ref and ref not in refs:
                refs.append(ref)
            if len(refs) >= AUTO_MEMORY_MAX_REFS:
                return refs
    return refs


def auto_memory_step(directory: Path) -> dict[str, Any]:
    """Archive newly settled tool activity into the shared memory vault."""
    directory = Path(directory)
    settings = _ui_settings(directory)
    if not settings.get("autoMemory"):
        return {"enabled": False, "captured": 0}
    rows = read_activity_rows(directory)
    max_seq = max((int(r["id"]) for r in rows), default=0)
    last = int(settings.get("autoMemorySeq") or 0)
    if last <= 0 or last > max_seq:
        _save_ui_settings(directory, {"autoMemorySeq": max(max_seq, 1)})
        return {"enabled": True, "captured": 0, "initialized": True}
    fresh = sorted(
        (r for r in rows if int(r["id"]) > last and str(r.get("status") or "") not in ("running", "pending")),
        key=lambda r: int(r["id"]),
    )
    if not fresh:
        return {"enabled": True, "captured": 0}
    batch = fresh[:AUTO_MEMORY_MAX_ROWS]
    lines: list[str] = []
    for item in batch:
        stamp = ""
        created = float(item.get("created") or 0.0)
        if created > 0:
            stamp = datetime.fromtimestamp(created).strftime("%H:%M")
        parts = [p for p in (stamp, str(item.get("action") or ""), str(item.get("status") or "")) if p]
        summary = " ".join(str(item.get("summary") or "").split())[:140]
        lines.append(f"- {' · '.join(parts)}{'：' if summary and parts else ''}{summary}")
    memory_dir, _ = memory_store.memory_dirs(directory)
    try:
        record = memory_store.save_memory_record(
            memory_dir,
            title=f"自动记录 {datetime.now().strftime('%m-%d %H:%M:%S')}",
            content="\n".join(lines)[:AUTO_MEMORY_CONTENT_CHARS],
            kind="fact",
            project_display=memory_store.AUTO_MEMORY_TAG,
            tags=[memory_store.AUTO_MEMORY_TAG],
            refs=_auto_memory_refs(batch),
        )
    except ValueError:
        return {"enabled": True, "captured": 0}
    _save_ui_settings(directory, {"autoMemorySeq": int(batch[-1]["id"])})
    return {"enabled": True, "captured": len(batch), "memoryId": record.id, "seq": int(batch[-1]["id"])}


def touch_timestamp() -> float:
    return time.time()
