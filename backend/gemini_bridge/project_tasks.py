import asyncio
import atexit
import json
import os
import re
import secrets
import stat
import subprocess
import threading
import time
from pathlib import Path
from typing import Annotated

from mcp.types import ToolAnnotations
from pydantic import Field

from .platform_files import open_read
from .local_runtime import LocalRun, stop_session


TAG_PATTERN = r"bridge-[0-9]{8}-[0-9a-f]{12}"
ITEM = re.compile(r"^([\w.-]+)\s+exit=(\S+)\s+errors=(\S+)\s*$")
RETAIN = 50


def write_record(path, value):
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(value, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, path)


class TaskRuns:
    def __init__(self, projects, bridge):
        self.projects = projects
        self.base = bridge / "task-history"
        self.runs = bridge / ".runs"
        self.base.mkdir(mode=0o700, exist_ok=True)
        self.active = {}
        self.lock = threading.RLock()

    def _prune(self):
        records = sorted(self.base.glob("bridge-*.json"), key=lambda p: p.stat().st_mtime, reverse=True)
        for old in records[RETAIN-1:]:
            if old.stem not in self.active:
                old.with_suffix(".log").unlink(missing_ok=True)
                old.unlink(missing_ok=True)

    def start(self, task, project, worktree):
        name, spec, cwd = self.projects.select(project, worktree)
        config = spec["tasks"].get(task)
        if config is None:
            raise ValueError(f"Unknown task {task!r}. Registered for {name}: {list(spec['tasks'])}")
        tag = f"bridge-{time.strftime('%Y%m%d')}-{secrets.token_hex(6)}"
        argv = [arg.replace("{tag}", tag) for arg in config["argv"]]
        artifacts = self.projects.path(cwd, config["artifacts"].replace("{tag}", tag))
        with self.lock:
            if len(self.active) >= 3:
                raise ValueError("Three project tasks are already running; poll or cancel one first.")
            self._prune()
            runtime = LocalRun(self.runs)
            try:
                # Keep the outer gate's stdout separate from its individual item logs.
                with (self.base / (tag + ".log")).open("xb") as output:
                    options = {"start_new_session": True}
                    job = None
                    if os.name == "nt":
                        from .windows_jobs import contained
                        job, argv = contained(argv)
                        options = {
                            "creationflags": subprocess.CREATE_NEW_PROCESS_GROUP
                            | getattr(subprocess, "CREATE_NO_WINDOW", 0)
                        }
                    proc = subprocess.Popen(argv, cwd=cwd, env=runtime.env, stdin=subprocess.DEVNULL,
                                            stdout=output, stderr=subprocess.STDOUT, **options)
                    proc.windows_job = job
            except BaseException:
                runtime.close()
                raise
            meta = {"job_id": tag, "project": name, "checkout": str(cwd), "task": task, "state": "running",
                    "started_at": time.time(), "timeout_seconds": config["timeout"], "artifacts": str(artifacts)}
            entry = {"proc": proc, "runtime": runtime, "meta": meta, "reason": None}
            self.active[tag] = entry
            try:
                write_record(self.base / (tag + ".json"), meta)
                thread = threading.Thread(target=self._watch, args=(entry,), daemon=True)
                entry["thread"] = thread
                thread.start()
            except BaseException:
                self.active.pop(tag, None)
                stop_session(proc)
                runtime.close()
                raise
            return dict(meta)

    def _watch(self, entry):
        meta, proc = entry["meta"], entry["proc"]
        try:
            try:
                proc.wait(timeout=meta["timeout_seconds"])
            except subprocess.TimeoutExpired:
                with self.lock:
                    entry["reason"] = entry["reason"] or "timed_out"
                stop_session(proc)
        finally:
            if os.name == "nt":
                job = getattr(proc, "windows_job", None)
                if job is not None:
                    proc.windows_job = None
                    try:
                        job.Close()
                    except Exception:
                        pass
            try:
                entry["runtime"].close()
            except Exception:
                pass
            with self.lock:
                try:
                    meta.update(state=entry["reason"] or ("succeeded" if proc.returncode == 0 else "failed"),
                                finished_at=time.time(), exit_code=proc.returncode)
                    write_record(self.base / (meta["job_id"] + ".json"), meta)
                finally:
                    self.active.pop(meta["job_id"], None)

    def status(self, tag, limit, item=None):
        if not re.fullmatch(TAG_PATTERN, tag):
            raise ValueError("Unknown task job_id.")
        with self.lock:
            path = self.base / (tag + ".json")
            if not path.is_file():
                raise ValueError("Unknown or expired task job_id.")
            meta = json.loads(path.read_text(encoding="utf-8"))
            if meta["state"] == "running" and tag not in self.active:
                meta.update(state="interrupted", exit_code=None)
            with path.with_suffix(".log").open("rb") as f:
                size = f.seek(0, os.SEEK_END)
                f.seek(max(0, size - limit))
                tail = f.read(limit).decode("utf-8", "replace")
                # Gate summaries are small; scan at most the final 1 MiB for item verdicts,
                # independently of the caller's requested display tail.
                f.seek(max(0, size - 1024 * 1024))
                items = {}
                for line in f.read().decode("utf-8", "replace").splitlines():
                    if m := ITEM.fullmatch(line):
                        k, status, errs = m.groups()
                        items[k] = (status, errs)
        failures = [{"item": k, "exit": status, "errors": errs, "log_path": f"{meta['artifacts']}/{k}.log"}
                    for k, (status, errs) in items.items() if (status, errs) != ("0", "0")]
        if failures and meta["state"] == "succeeded":
            meta["state"] = "failed"
        result = {**meta, "items_reported": len(items), "failed_items": failures, "log_tail": tail,
                  "log_truncated": size > limit, "elapsed_seconds": (
                    None if meta["state"] == "interrupted" and "finished_at" not in meta
                    else round(meta.get("finished_at", time.time()) - meta["started_at"], 1))}
        if item is not None:
            if item not in items:
                raise ValueError("Unknown item; use a name reported by this gate.")
            checkout = Path(meta["checkout"])
            artifact = self.projects.path(checkout, meta["artifacts"])
            log = self.projects.path(checkout, artifact / (item + ".log"))
            if not log.is_relative_to(artifact):
                raise ValueError("Item log must stay in its recorded artifact directory.")
            with os.fdopen(open_read(log), "rb") as stream:
                if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                    raise ValueError("Gate log is not a regular file.")
                end = stream.seek(0, os.SEEK_END)
                stream.seek(max(0, end - limit))
                result["item_log"] = {"item": item, "path": str(log), "truncated": end > limit,
                                      "tail": stream.read(limit).decode("utf-8", "replace")}
        return result

    def cancel(self, tag, reason="cancelled"):
        with self.lock:
            entry = self.active.get(tag)
            if entry and entry["proc"].poll() is None and entry["reason"] is None:
                entry["reason"] = reason
                stop_session(entry["proc"])
        if entry:
            entry["thread"].join(timeout=5)
        return self.status(tag, 4096)

    def shutdown(self):
        with self.lock:
            active = list(self.active)
        for tag in active:
            self.cancel(tag, "interrupted")


def add_task_tools(mcp, projects, bridge):
    runs = TaskRuns(projects, bridge)
    atexit.register(runs.shutdown)
    change = ToolAnnotations(readOnlyHint=False, destructiveHint=True, openWorldHint=False)

    @mcp.tool(annotations=change)
    async def run_task(task: str, project: str | None = None, worktree: str | None = None) -> dict:
        """Start an owner-registered local project task in the selected checkout (运行本机项目预设任务，如测试或构建), e.g. menu/quick. No shell or extra arguments. Returns immediately with a job_id; call task_status."""
        meta = await asyncio.to_thread(runs.start, task, project, worktree)
        tag = meta["job_id"]
        with runs.lock:
            entry = runs.active.get(tag)
        bind = getattr(getattr(mcp, "permissions", None), "bind_job", None)
        if entry is not None and bind:
            try:
                bind(lambda: asyncio.to_thread(runs.cancel, tag, "interrupted"),
                     lambda: entry["meta"]["state"])
            except Exception:
                await asyncio.to_thread(runs.cancel, tag)
                raise
        elif entry is None:
            meta = await asyncio.to_thread(runs.status, tag, 4096)
        return meta

    @mcp.tool(annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False, openWorldHint=False))
    async def task_status(job_id: str, tail_bytes: Annotated[int, Field(ge=200, le=64000)] = 8000,
                          item: str | None = None) -> dict:
        """Read task state, exit code, failed gate items and console tail. Pass a reported item name for its detailed log tail. Recent completed receipts survive service restarts."""
        return await asyncio.to_thread(runs.status, job_id, tail_bytes, item)

    @mcp.tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=True, openWorldHint=False))
    async def cancel_task(job_id: str) -> dict:
        """Stop this Gemini Bridge project task and its child processes; leave its logs for inspection."""
        return await asyncio.to_thread(runs.cancel, job_id)
    return runs
