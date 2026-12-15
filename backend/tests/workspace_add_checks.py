"""Live registration through native frames, followed by an authenticated MCP read."""
import asyncio
import json
import subprocess
from pathlib import Path
import httpx


async def verify_workspace_add(base, parent, token, native, policy_row, registry, overlay=False):
    previous = native("dashboard.get")
    assert previous["capabilities"]["workspaceAdd"]
    first = next(p for p in previous["projects"] if p["isDefault"])
    directory = parent / "第二工作区"
    directory.mkdir()
    (directory / "note.txt").write_text("第二个项目", encoding="utf-8")
    path = str(directory)
    native("projects.add", "invalid_path", path=".")
    native("projects.add", "invalid_path", path=str(directory / "missing"))
    native("projects.add", "invalid_name", path=path, name="bad/id")
    native("projects.add", "project_conflict", path=path, name=first["id"])
    root = Path(first["path"])
    folder = root / "packages"
    child = folder / "nested-workspace"
    child.mkdir(parents=True)
    note = child / "nested.txt"
    note.write_text("nested-marker", encoding="utf-8")
    sibling = folder / "public.txt"
    sibling.write_text("nested-marker", encoding="utf-8")
    subprocess.run(["git", "-C", root, "add", "--", "packages"], check=True)
    nested = native("projects.add", path=str(child), name="nested")
    assert nested["id"] == "nested" and not nested["isDefault"]
    item, duplicate = await asyncio.gather(*(
        asyncio.to_thread(native, "projects.add", path=path, name="second", makeDefault=True) for _ in range(2)))
    assert item == duplicate == {"id":"second","path":path,"tasks":[],"isDefault":True}
    data = native("dashboard.get")
    assert data["policies"] == previous["policies"]
    assert sum(p["id"] == "second" for p in data["projects"]) == 1
    assert data["pendingCount"] == previous["pendingCount"]
    disk = json.loads(registry.read_text(encoding="utf-8"))
    assert disk["default"] == "second" and disk["projects"]["second"]["root"] == path
    assert (first["id"] in disk["projects"]) != overlay

    async with httpx.AsyncClient(base_url=base, trust_env=False, headers={
        "Authorization":"Bearer "+token, "Accept":"application/json, text/event-stream",
    }) as http:
        assert (await http.post("/projects.add", json={"path":path})).status_code == 404

        async def call(name, *, deny=False, **args):
            r = await http.post("/mcp", json={"jsonrpc": "2.0", "id": name, "method": "tools/call",
                "params": {"name": name, "arguments": args}})
            r.raise_for_status()
            result = r.json()["result"]
            assert result["isError"] == deny, (name, result)
            if not deny and name not in {"write_file", "move_file"}:
                return json.loads(result["content"][0]["text"])

        await call("read_lines", path="note.txt", deny=True)
        policy = dict(policy_row["policy"], read="allow", tasks={})
        native("policy.save", projectId="second", policy=policy, revision=0)
        assert (await call("read_lines", path="note.txt"))["text"] == "第二个项目"

        # The parent can read, write and move files, but may not bypass the child policy.
        full = dict(policy, write="allow", delete="allow", push="allow", power="allow", command="allow")
        native("policy.save", projectId=first["id"], revision=policy_row["revision"],
               policy=dict(full, tasks=policy_row["policy"]["tasks"]))
        relative = note.relative_to(root).as_posix()
        for revision, access in enumerate(("deny", "ask", "allow", "full")):
            grant = full if access == "full" else dict(policy, read=access, write="deny")
            native("policy.save", projectId="nested", policy=grant, revision=revision)
            visible = grant["read"] == "allow"
            entries = (await call("list_directory", path=str(folder)))["entries"]
            assert {e["name"] for e in entries} == ({sibling.name, child.name} if visible else {sibling.name})
            tracked = await call("git_read", repo_path=str(root), action="ls-files")
            assert tracked["exit_code"] == 0 and (relative in tracked["stdout"]) == visible, tracked
            scope = await call("file_access_scope", project=first["id"])
            assert any(relative in change for change in scope["changes"]) == visible, scope
            expected = {sibling.relative_to(root).as_posix()}
            if visible:
                expected.add(relative)
            for ignored in (False, True):
                hits = await call("search_files", project=first["id"], query="nested-marker",
                                  mode="text", include_ignored=ignored)
                assert {m["path"] for m in hits["matches"]} == expected, (access, ignored, hits)
            if access != "ask":
                result = await call("read_lines", project=first["id"], path=relative, deny=not visible)
                if visible:
                    assert result["text"] == "nested-marker"
            if access == "full":
                batch = await call("read_project_files", project=first["id"],
                                   files=[{"path": path} for path in sorted(expected)])
                assert len(batch["results"]) == 2 and all(item["ok"] for item in batch["results"]), batch
                await call("write_file", path=str(note), overwrite=True, content="updated")
                assert note.read_text(encoding="utf-8") == "updated"
                await call("move_file", source=str(sibling), destination=str(child / sibling.name))
                assert (child / sibling.name).is_file()
                await call("move_file", source=str(folder), destination=str(root / "moved"), deny=True)
                assert note.is_file()
            assert native("dashboard.get")["pendingCount"] == previous["pendingCount"], access
        # Use only the temporary marker, never scan the volume. A disabled
        # default must leave separately authorized child projects usable.
        if not previous.get("driveRootsLocked") and not previous.get("driveRootsAllowed"):
            native("projects.add", "drive_root_disabled", path=root.anchor)
            assert native("access.setDriveRoots", allowed=True)["driveRootsAllowed"]
            disk = native("projects.add", path=root.anchor, name="disk", makeDefault=True)
            native("policy.save", projectId=disk["id"], policy=full, revision=0)
            marker = parent / "drive-marker.txt"
            await call("write_file", path=str(marker), content="whole-disk")
            assert (await call("read_file", path=str(marker)))["content"] == "whole-disk"
            assert not native("access.setDriveRoots", allowed=False)["driveRootsAllowed"]
            await call("read_file", path=str(marker), deny=True)
            await call("file_access_scope", project="disk", deny=True)
            catalog = await call("file_access_scope")
            assert catalog["disabled_projects"] == ["disk"] and "disk" not in catalog["registered_projects"]
            assert "nested" in catalog["registered_projects"] and not catalog["drive_roots_allowed"]
            assert (await call("file_access_scope", project="nested"))["project"] == "nested"
            assert (await call("read_file", path=str(note)))["content"] == "updated"
            assert native("dashboard.get")["pendingCount"] == previous["pendingCount"]
    restored = native("projects.add", path=first["path"], makeDefault=True)
    assert restored == first
    print("PASS live workspace add, duplicate, default, persistence, isolated permissions and nested MCP access")
