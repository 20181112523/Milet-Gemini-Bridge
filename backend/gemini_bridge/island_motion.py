"""Run the extension's pure animation functions in a per-thread JS context."""

import json
import threading
from pathlib import Path

_local = threading.local()


def motion(name, *args):
    if not hasattr(_local, "functions"):
        import quickjs

        package = Path(__file__).resolve().parent
        source = package / "ui_assets" / "island_motion.js"
        if not source.is_file():
            source = package.parents[1] / "extension" / "src" / "island_motion.js"
        ctx = quickjs.Context()
        ctx.eval(source.read_text(encoding="utf-8").replace("export function ", "function "))
        _local.functions = {
            key: ctx.get(key)
            for key in ("slideFrame", "liquidFrame", "flightAxis", "flightScale", "capsuleOutline",
                        "orbitStops", "orbitDuration")
        }
    value = _local.functions[name](*args)
    return value if isinstance(value, (float, int)) else json.loads(value.json())
