"""Owner-requested local power actions. Neither a shell nor a polkit override."""
import asyncio
import atexit
import json
import math
import secrets
import subprocess
import threading
import time

from mcp.types import ToolAnnotations


GRACE = 60
METHOD = {"shutdown": "PowerOff", "suspend": "Suspend"}
LOCK = {"shutdown": "shutdown", "suspend": "sleep"}
DEST = "org.freedesktop.login1"
OBJ = "/org/freedesktop/login1"
IFACE = DEST + ".Manager"


class Logind:
    def __init__(self, bus="--system"):
        self.bus = bus  # Only the offline tests inject a private D-Bus address.

    def _bus(self, op, member, *args):
        result = subprocess.run(
            ["/usr/bin/busctl", self.bus, "--allow-interactive-authorization=no", "--timeout=4s",
             "--json=short", op, DEST, OBJ, IFACE, member, *args],
            env={"PATH": "/usr/bin:/bin", "LC_ALL": "C"}, capture_output=True, text=True, timeout=5)
        if result.returncode:
            raise RuntimeError(result.stderr.strip()[:400] or f"{member}: D-Bus rejected the request")
        return json.loads(result.stdout)["data"] if result.stdout.strip() else None

    def capabilities(self):
        caps = {a: self._bus("call", "Can" + m)[0] for a, m in METHOD.items()}
        blocks = self._bus("get-property", "BlockInhibited").split(":")
        busy = (self._bus("get-property", "PreparingForShutdown") or
                self._bus("get-property", "PreparingForSleep") or self._bus("get-property", "ScheduledShutdown")[0])
        result = {}
        for a, cap in caps.items():
            reason = (f"logind authorization: {cap}" if cap != "yes" else
                      "another system power transition is pending" if busy else
                      f"blocked by a {LOCK[a]} inhibitor" if LOCK[a] in blocks else None)
            result[a] = {"allowed": reason is None, "reason": reason}
        return result

    def submit(self, action):
        self._bus("call", METHOD[action], "b", "false")


def boot_seconds():
    return time.clock_gettime(time.CLOCK_BOOTTIME)


class PowerQueue:
    def __init__(self, backend, grace=GRACE, clock=boot_seconds):
        self.backend, self.grace, self.clock = backend, grace, clock
        self.lock = threading.Lock()
        self.current = self.timer = None
        self.closed = False
        self.owner = self.still_allowed = None

    def _snapshot(self):
        if not self.current:
            return {"state": "idle"}
        result = dict(self.current)
        deadline = result.pop("_deadline")
        if result["state"] == "pending":
            result["seconds_remaining"] = max(0, math.ceil(deadline - self.clock()))
        return result

    def status(self, owner=None):
        try:
            caps = self.backend.capabilities()
        except (OSError, ValueError, RuntimeError, subprocess.TimeoutExpired) as exc:
            caps = {a: {"allowed": False, "reason": "Cannot reach logind: " + str(exc)} for a in METHOD}
        with self.lock:
            request = self._snapshot() if owner == self.owner else {"state": "idle"}
            return {"capabilities": caps, "grace_seconds": self.grace, "request": request}

    def request(self, action, owner=None, still_allowed=None):
        with self.lock:
            if self.closed:
                raise ValueError("Gemini Bridge is stopping.")
            if self.current and self.current["state"] in ("pending", "dispatching"):
                if self.current["action"] == action and owner == self.owner:
                    return self._snapshot()  # Retries do not shorten or restart the countdown.
                raise ValueError("A different power request is pending. Cancel it explicitly first.")
            cap = self.backend.capabilities()[action]
            if not cap["allowed"]:
                raise ValueError(cap["reason"])
            rid = secrets.token_hex(8)
            self.current = {"request_id": rid, "action": action, "state": "pending",
                            "_deadline": self.clock() + self.grace,
                            "scheduled_unix": time.time() + self.grace}
            self.owner, self.still_allowed = owner, still_allowed
            self.timer = threading.Timer(self.grace, self._fire, args=(rid,))
            self.timer.daemon = True
            self.timer.start()
            return self._snapshot()

    def _fire(self, rid):
        with self.lock:
            record = self.current
            if self.closed or not record or record["request_id"] != rid or record["state"] != "pending":
                return
        try:
            cap = self.backend.capabilities()[record["action"]]
            if self.still_allowed and not self.still_allowed():
                cap = {"allowed": False, "reason": "Connection or project permission changed."}
        except (OSError, ValueError, RuntimeError, subprocess.TimeoutExpired) as exc:
            cap = {"allowed": False, "reason": str(exc)}
        with self.lock:
            if self.closed or self.current is not record or record["state"] != "pending":
                return
            if self.clock() > record["_deadline"] + 10:
                record.update(state="expired", reason="Missed the deadline, e.g. while the computer was asleep.")
                return
            if not cap["allowed"]:
                record.update(state="blocked", reason=cap["reason"])
                return
            record["state"] = "dispatching"
        try:
            self.backend.submit(record["action"])
        except (OSError, ValueError, RuntimeError, subprocess.TimeoutExpired) as exc:
            # During poweroff even the reply can disappear. Never retry the transition.
            outcome = {"state": "not_acknowledged", "reason": str(exc)}
        else:
            outcome = {"state": "submitted"}
        with self.lock:
            record.update(outcome)

    def cancel(self, rid, owner=None):
        with self.lock:
            if not self.current or self.current["request_id"] != rid or owner != self.owner:
                raise ValueError("No matching Gemini Bridge power request; check power_status.")
            if self.current["state"] == "pending":
                self.timer.cancel()
                self.current["state"] = "cancelled"
            return self._snapshot()

    def close(self):
        with self.lock:
            self.closed = True
            if self.current and self.current["state"] == "pending":
                self.timer.cancel()
                self.current["state"] = "cancelled"


def add_power_tools(mcp, queue=None, grant=lambda: (None, None), *, ctx=None):
    queue = queue or PowerQueue(Logind())
    shutdown_hooks = getattr(ctx, "shutdown", None) if ctx is not None else None
    if shutdown_hooks is None:
        plugins = getattr(getattr(mcp, "permissions", None), "plugins", None)
        shutdown_hooks = getattr(plugins, "shutdown", None)
    if isinstance(shutdown_hooks, list):
        async def _shutdown():
            await asyncio.to_thread(queue.close)
            atexit.unregister(queue.close)

        shutdown_hooks.append(_shutdown)
    atexit.register(queue.close)
    power = ToolAnnotations(readOnlyHint=False, destructiveHint=True, openWorldHint=False)

    @mcp.tool(annotations=power)
    async def shutdown_pc(project: str | None = None) -> dict:
        """Shut DOWN the connected owner's PC after a fixed 60-second cancellable countdown. Only for an explicit user request, subject to client approval and OS policy. Returns a pending receipt, not proof of shutdown."""
        return await asyncio.to_thread(queue.request, "shutdown", *grant())

    @mcp.tool(annotations=power)
    async def suspend_pc(project: str | None = None) -> dict:
        """Put the connected owner's PC into standby (suspend to RAM) after a fixed 60-second cancellable countdown. Only for an explicit user request, subject to client approval and OS policy. Not hibernation or shutdown."""
        return await asyncio.to_thread(queue.request, "suspend", *grant())

    @mcp.tool(annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False, openWorldHint=False))
    async def power_status(project: str | None = None) -> dict:
        """Read shutdown/suspend availability and the current/last Gemini Bridge request, ID and remaining seconds. Does not schedule any power action."""
        return await asyncio.to_thread(queue.status, grant()[0])

    @mcp.tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, openWorldHint=False))
    async def cancel_power_request(request_id: str, project: str | None = None) -> dict:
        """Cancel only the matching pending Gemini Bridge countdown. A dispatching/submitted request is already too late; never cancel power actions initiated elsewhere."""
        return await asyncio.to_thread(queue.cancel, request_id, grant()[0])
    return queue
