"""Entry point API for installed, trusted local plugins."""
from dataclasses import dataclass
from importlib.metadata import entry_points
import re

from .files import write_bytes_atomic

RESERVED_TOOL_PARAMS = frozenset({"session_id", "session_token"})


@dataclass(frozen=True)
class PluginTool:
    resolve: object
    on_result: object | None
    protects_publish: bool


class PluginContext:
    def __init__(self, mcp, projects, state, auth, *, write_bytes=write_bytes_atomic):
        self.mcp = mcp
        self.projects = projects
        self.state = state
        self.auth = auth
        self.write_bytes = write_bytes
        self.capabilities = {}
        self.tools = {}
        self.download_roots = {}
        self.cleanup = []
        self.shutdown = []
        self.metadata = []

    def current_call(self):
        return self.mcp.permissions.current_call()

    def register_tools(self, tools, resolver, *, on_result=None, protects_publish=()):
        for name in tools:
            tool = self.mcp._tool_manager.get_tool(name)
            if name in self.tools or not tool:
                raise ValueError(f"Invalid or duplicate plugin tool {name!r}.")
            params = (
                set(tool.parameters.get("properties", ()))
                if isinstance(getattr(tool, "parameters", None), dict)
                else set()
            )
            arg_model = getattr(getattr(tool, "fn_metadata", None), "arg_model", None)
            if arg_model is not None and hasattr(arg_model, "model_fields"):
                params.update(arg_model.model_fields.keys())
                for field in arg_model.model_fields.values():
                    if getattr(field, "alias", None):
                        params.add(field.alias)
            conflicts = sorted(params & RESERVED_TOOL_PARAMS)
            if conflicts:
                raise ValueError(
                    f"Plugin tool {name!r} declares reserved parameter(s): {', '.join(conflicts)}."
                )
            self.tools[name] = PluginTool(resolver, on_result, name in protects_publish)

    def generated_downloads(self, permission_key, directory, *, core_permission=None):
        self.download_roots[directory.resolve()] = core_permission or f"plugin:{permission_key}"

    def allows_download(self, path, permissions):
        return self.download_roots.get(path.parent) in permissions

    def load(self, selected=None):
        keys, ids = set(), set()
        installed = sorted(entry_points(group="gemini_bridge.plugins"), key=lambda point: point.name)
        missing = set(selected or ()) - {point.name for point in installed}
        if missing:
            raise ValueError("Install the requested plugins first: " + ", ".join(sorted(missing)))
        for point in installed:
            if selected is not None and point.name not in selected:
                continue
            plugin = point.load()
            if (plugin.id in ids or plugin.permission_key in keys
                or not re.fullmatch(r"[a-z][a-z0-9_-]{0,63}", plugin.permission_key)
                or plugin.risk not in {"normal", "high"}):
                raise ValueError(f"Invalid plugin registration: {point.name}")
            previous = {tool.name for tool in self.mcp._tool_manager.list_tools()}
            previous_scopes = set(self.tools)
            plugin.register_tools(self)
            added = {tool.name for tool in self.mcp._tool_manager.list_tools()} - previous
            if added != (set(self.tools) - previous_scopes):
                raise ValueError(f"All tools of {point.name} need a registered authorization scope.")
            ids.add(plugin.id)
            keys.add(plugin.permission_key)
            self.metadata.append({
                "id": plugin.id, "name": plugin.name, "description": plugin.description,
                "permissionKey": plugin.permission_key, "risk": plugin.risk,
            })
