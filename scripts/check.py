"""Run the core tests and verify both browser extension packages."""
import importlib.util
import os
from pathlib import Path
import re
import subprocess
import sys
import tomllib
from zipfile import ZipFile


ROOT = Path(__file__).resolve().parents[1]
_DEP_RE = re.compile(r"^\s*([A-Za-z0-9_.-]+)(?:\[[^\]]*\])?\s*(.*)$")
_SPEC_RE = re.compile(r"^\s*(===|==|!=|<=|>=|~=|==|<|>)\s*([0-9]+(?:\.[0-9]+)*(?:\.\*)?)\s*$")


def _parse_version(text: str) -> tuple[int, ...]:
    parts = [p for p in text.strip().split(".") if p != "*"]
    if not parts or any(not p.isdigit() for p in parts):
        raise ValueError(f"Unsupported version format: {text!r}")
    return tuple(int(p) for p in parts)


def _pad(a: tuple[int, ...], b: tuple[int, ...]) -> tuple[tuple[int, ...], tuple[int, ...]]:
    size = max(len(a), len(b))
    return a + (0,) * (size - len(a)), b + (0,) * (size - len(b))


def _matches_specifier(version: tuple[int, ...], spec_text: str) -> bool:
    cleaned = spec_text.split(";", 1)[0].strip()
    if not cleaned:
        return True
    for clause in cleaned.split(","):
        clause = clause.strip()
        if not clause:
            continue
        match = _SPEC_RE.fullmatch(clause)
        if not match:
            raise ValueError(f"Unsupported version specifier clause: {clause!r}")
        op, raw_target = match.groups()
        wildcard = raw_target.endswith(".*")
        target = _parse_version(raw_target)
        va, vb = _pad(version, target)
        if op in ("==", "==="):
            ok = (version[:len(target)] == target) if wildcard else (va == vb)
        elif op == "!=":
            ok = (version[:len(target)] != target) if wildcard else (va != vb)
        elif op == "<":
            ok = va < vb
        elif op == "<=":
            ok = va <= vb
        elif op == ">":
            ok = va > vb
        elif op == ">=":
            ok = va >= vb
        elif op == "~=":
            if len(target) < 2:
                raise ValueError(f"Compatible release operator requires at least major.minor: {clause!r}")
            upper = target[:-2] + (target[-2] + 1,)
            va_u, vb_u = _pad(version, upper)
            ok = va >= vb and va_u < vb_u
        else:
            raise ValueError(f"Unsupported operator: {op!r}")
        if not ok:
            return False
    return True


def check_plugin_version_pins(root: Path = ROOT) -> None:
    """Ensure every plugin's gemini-bridge dependency accepts the current backend version."""
    backend_toml = root / "backend" / "pyproject.toml"
    backend_data = tomllib.loads(backend_toml.read_text(encoding="utf-8"))
    backend_version_str = backend_data["project"]["version"]
    backend_version = _parse_version(backend_version_str)
    plugins_dir = root / "plugins"
    if not plugins_dir.is_dir():
        return
    for pyproject in sorted(plugins_dir.glob("*/pyproject.toml")):
        plugin_data = tomllib.loads(pyproject.read_text(encoding="utf-8"))
        deps = plugin_data.get("project", {}).get("dependencies", [])
        found = False
        for dep in deps:
            match = _DEP_RE.match(dep)
            if not match:
                continue
            pkg_name = match.group(1).replace("_", "-").lower()
            if pkg_name != "gemini-bridge":
                continue
            found = True
            spec = match.group(2).strip()
            if not _matches_specifier(backend_version, spec):
                rel = pyproject.relative_to(root)
                raise ValueError(
                    f"{rel} requires {dep!r}, which is incompatible with backend version {backend_version_str!r}"
                )
        if not found:
            rel = pyproject.relative_to(root)
            raise ValueError(f"{rel} is missing a gemini-bridge dependency pin")


def main():
    check_plugin_version_pins(ROOT)
    env = os.environ.copy()
    env["PYTHONPATH"] = os.pathsep.join(filter(None, (str(ROOT / "backend"), env.get("PYTHONPATH"))))
    env["PYTHON"] = sys.executable
    commands = []
    if os.environ.get("GEMINI_BRIDGE_CHECK_SKIP_BACKEND_TESTS") != "1":
        commands.append(([sys.executable, "-m", "unittest", "discover", "-s", "backend/tests", "-v"], env))
    if importlib.util.find_spec("playwright") is not None and (ROOT / "plugins" / "web" / "tests").is_dir():
        web_env = env.copy()
        web_env["PYTHONPATH"] = os.pathsep.join(
            filter(None, (str(ROOT / "plugins" / "web"), web_env.get("PYTHONPATH")))
        )
        commands.append(([sys.executable, "-m", "unittest", "discover", "-s", "plugins/web/tests", "-v"], web_env))
    commands.extend([
        (["node", "extension/test_frontend.mjs"], env),
        (["node", "extension/build.mjs"], env),
    ])
    for cmd, cmd_env in commands:
        subprocess.run(cmd, cwd=ROOT, env=cmd_env, check=True)
    for target in ("firefox", "chromium"):
        manifest = ROOT / "extension" / f"manifest.{target}.json"
        with ZipFile(ROOT / "dist" / f"gemini-bridge-{target}.zip") as package:
            if package.testzip() or package.read("manifest.json") != manifest.read_bytes():
                raise ValueError(f"Invalid {target} extension package")
    print("[check] Backend, plugin pins, frontend and both extension ZIPs passed.")


if __name__ == "__main__":
    main()
