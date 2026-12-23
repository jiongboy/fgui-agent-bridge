"""Guard bulk moves with a project-bound plan, backup and resumable receipt."""

from __future__ import annotations

import json
import os
import re
import shutil
import tempfile
import xml.etree.ElementTree as ET
from contextlib import contextmanager
from hashlib import sha256
from pathlib import Path
from xml.sax.saxutils import escape

from .bridge_client import BridgeCommandError, BridgeError, status_age
from .resource_folders import CONFIG, FolderPolicy, plan_moves
from .resource_index import ResourceIndex, safe_child


def digest(value):
    return sha256(json.dumps(value, ensure_ascii=False, sort_keys=True).encode()).hexdigest()


def atomic(path, data):
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as f:
        temp = Path(f.name)
        f.write(data)
        f.flush()
        os.fsync(f.fileno())
    try:
        if path.exists():
            shutil.copymode(path, temp)
        os.replace(temp, path)
    finally:
        temp.unlink(missing_ok=True)


@contextmanager
def exclusive(ctx):
    folder = safe_child(ctx.project_dir, ".agent/workflows")
    folder.mkdir(parents=True, exist_ok=True)
    with safe_child(folder, "write.lock").open("a+b") as lock:
        if os.name == "nt":
            import msvcrt

            msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield folder


def offline(client):
    status = client.read_status()
    if status_age(status) < 60:
        raise ValueError("离线应用前请先关闭该 FairyGUI 工程并等待心跳过期，避免覆盖编辑器修改")


def revision(ctx, index):
    # Key by URL so an acknowledged move can be reconciled after transport failure.
    config = ctx.project_dir / CONFIG
    return dict(
        project=str(ctx.project_file),
        fairy=sha256(ctx.project_file.read_bytes()).hexdigest(),
        config=sha256(config.read_bytes()).hexdigest() if config.exists() else None,
        packages=index.packages,
        files={
            url: [
                item["package"],
                Path(item["file"]).name,
                sha256(Path(item["path"]).read_bytes()).hexdigest() if Path(item["path"]).is_file() else None,
            ]
            for url, item in index.items.items()
        },
    )


def guard_listing(listing, ctx, index, package):
    info = listing.get("package", {})
    opened = listing.get("openDocuments", {})
    if (
        not info.get("id")
        or info["id"] != index.packages.get(package)
        or Path(info.get("basePath", "")).resolve() != ctx.project_dir / "assets" / package
    ):
        raise ValueError("编辑器包与选中的工程不一致")
    if not opened.get("supported") or any(d["modified"] for d in opened["documents"]):
        raise ValueError("需使用支持文档检查的插件并先处理未保存的文档")
    for item in listing["items"]:
        if item["type"] in ("image", "component") and not item.get("branch"):
            disk = index.items.get(item["url"])
            if (
                not disk
                or disk["name"] != item["name"]
                or "/" + disk["file"] != item["path"] + Path(disk["file"]).name
            ):
                raise ValueError("编辑器与磁盘不一致，请刷新工程")


def organize(client, ctx, package, dry_run, include_subfolders, plan_id, request_id, resume):
    root = ctx.project_dir
    if not dry_run and (not plan_id or not request_id or len(request_id) > 128):
        raise ValueError("请先预览，再提供 plan_id 和唯一 request_id")
    with exclusive(ctx) as folder:
        receipt = safe_child(folder, digest(request_id) + ".json")
        prior = None
        if not dry_run and receipt.exists():
            prior = json.loads(receipt.read_text())
            if (
                prior["planId"] != plan_id
                or prior["packageName"] != package
                or prior["includeSubfolders"] != include_subfolders
            ):
                raise ValueError("request_id 已用于其他计划")
            if prior.get("completed"):
                return dict(prior["result"], replay=True)
            if not resume:
                raise ValueError("上次未完成，请核对后用相同参数加 resume=True 续跑")
        status = client.read_status()
        if (
            status_age(status) > 15
            or status.get("publishInProgress")
            or Path(status.get("project", {}).get("basePath", "")).resolve() != root
        ):
            raise ValueError("目标工程离线、正在发布或不匹配，请先打开目标工程并检查心跳")
        listing = client.call("list_items", {"packageName": package, "includeOpenDocuments": True})
        result = plan_moves(
            listing, FolderPolicy(root, package), package, include_subfolders=include_subfolders
        )
        index = ResourceIndex(root)
        state = revision(ctx, index)
        paths = {u: i["file"] for u, i in index.items.items()}
        urls = {m["url"] for m in result["moves"]}
        result["affectedReferences"] = [e for u in sorted(urls) for e in index.parents[u]]
        plan = dict(
            packageName=package,
            includeSubfolders=include_subfolders,
            state=state,
            paths=paths,
            moves=result["moves"],
            conflicts=result["conflicts"],
            manifests={
                p: sha256((root / "assets" / p / "package.xml").read_bytes()).hexdigest()
                for p in index.packages
            },
        )
        result["planId"] = digest(plan)
        result["openDocuments"] = listing.get("openDocuments")
        if dry_run:
            return result
        if result["conflicts"]:
            raise BridgeCommandError("organize_package", "目标目录存在同名资源", "conflict", result)
        if not prior and plan_id != result["planId"]:
            raise BridgeCommandError("organize_package", "预览已过期，请重新预览", "stale_plan", result)
        guard_listing(listing, ctx, index, package)
        if prior:
            plan = prior["plan"]
            expected = dict(plan["paths"])
            if digest(plan) != plan_id or state != plan["state"]:
                raise ValueError("源文件或规则已变，拒绝续跑")
            done = prior["result"]["movedCount"]
            for i, m in enumerate(plan["moves"]):
                url = m["url"]
                target = m["to"].lstrip("/") + Path(expected[url]).name
                if i < done or (i == done and paths[url] == target):
                    expected[url] = target
            if expected != paths:
                raise ValueError("中断后路径发生其他变动，拒绝续跑")
            remaining = {m["url"]: m for m in result["moves"]}
            result = prior["result"]
            result["movedCount"] = len(plan["moves"]) - len(remaining)
            if result["movedCount"] not in (done, done + 1):
                raise ValueError("移动进度与日志不一致")
            if remaining != {m["url"]: m for m in plan["moves"][result["movedCount"] :]}:
                raise ValueError("待移动清单不一致")
        else:
            backup = safe_child(folder, digest(request_id) + ".backup")
            backup.mkdir()
            files = {root / "assets" / package / "package.xml"}
            files.update(Path(index.items[u]["path"]) for u in urls)
            files.update(Path(e["component"]) for e in result["affectedReferences"])
            for path in files:
                target = backup / path.relative_to(root)
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(path, target)
            result.update(dryRun=False, backup=str(backup), requestId=request_id)

        def save(completed=False):
            record = dict(
                planId=plan_id,
                plan=plan,
                result=result,
                packageName=package,
                includeSubfolders=include_subfolders,
                completed=completed,
            )
            atomic(receipt, json.dumps(record, ensure_ascii=False).encode())

        save()
        for move in plan["moves"][result["movedCount"] :]:
            try:
                response = client.call(
                    "move_package_item",
                    dict(
                        url=move["url"],
                        folderPath=move["to"],
                        createFolders=True,
                        save=True,
                        verify=True,
                        expectedFolder=move["from"],
                        expectedProject=str(root),
                    ),
                )
            except (BridgeError, TimeoutError, OSError) as exc:
                raise BridgeCommandError(
                    "organize_package",
                    f"移动中断，先回读再续跑：{exc}",
                    getattr(exc, "code", None) or "move_failed",
                    dict(result, failedMove=move),
                ) from exc
            result["movedCount"] += 1
            result["staleFileNameSlots"].extend(response.get("staleFileNameSlots", []))
            save()
        after = ResourceIndex(root)
        if revision(ctx, after) != plan["state"]:
            raise ValueError("归档期间资源内容发生变化，请核对备份")
        for m in plan["moves"]:
            if after.items[m["url"]]["file"] != m["to"].lstrip("/") + Path(plan["paths"][m["url"]]).name:
                raise ValueError("移动后磁盘回读不一致，请检查日志")
        result["staleFileNameSlots"] = [
            s for s in after.stale if s["target"] in {m["url"] for m in plan["moves"]}
        ]
        save(True)
        return result


def repair(client, ctx, dry_run, plan_id):
    """Patch only unambiguous displayList attributes. Preserve comments and otherwise untouched XML."""
    root = ctx.project_dir
    with exclusive(ctx) as folder:
        index = ResourceIndex(root)
        edits = {}
        for slot in index.stale:
            path = Path(slot["component"])
            node_id = slot["nodeId"]
            if not node_id or slot["target"] in index.missing:
                raise ValueError(f"目标丢失或节点无法唯一定位 {path}")
            original = edits.get(path, path.read_bytes())
            matches = []
            # Work only on a single matching element, verified against the parsed XML below.
            for tag in re.finditer(rb"<[\w.:-]+\s[^<>]*>", original):
                if re.search(rb'\sid="' + re.escape(node_id.encode()) + rb'"', tag[0]):
                    matches.append(tag)
            if len(matches) != 1:
                raise ValueError(f"无法唯一定位 {path} {node_id}")
            tag = matches[0]
            src = ET.fromstring(tag[0] if tag[0].endswith(b"/>") else tag[0][:-1] + b"/>")
            if src.get("fileName") != slot["old"] or src.get("src") != index.items[slot["target"]]["id"]:
                raise ValueError("引用已变化")
            value = escape(slot["new"], {'"': "&quot;"}).encode()
            patched = re.sub(rb'\sfileName="[^"]*"', lambda _: b' fileName="' + value + b'"', tag[0])
            new = original[: tag.start()] + patched + original[tag.end() :]
            parsed = ET.fromstring(new)
            if not any(
                e.get("id") == node_id and e.get("fileName") == slot["new"]
                for e in parsed.findall("./displayList/*")
            ):
                raise ValueError("不支持的 XML 属性格式")
            edits[path] = new
        result = dict(
            planId=digest([revision(ctx, index), index.stale]),
            slots=index.stale,
            dryRun=dry_run,
            documents=len(edits),
        )
        if dry_run:
            return result
        if plan_id != result["planId"]:
            raise ValueError("修复清单已变化，请重新预览")
        offline(client)
        backup = Path(tempfile.mkdtemp(prefix="repair-", dir=folder))
        result["backup"] = str(backup)
        for path in edits:
            dest = backup / path.relative_to(root)
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(path, dest)
        if digest([revision(ctx, ResourceIndex(root)), index.stale]) != plan_id:
            raise ValueError("备份期间文件已变化")
        for path, data in edits.items():
            if path.read_bytes() != (backup / path.relative_to(root)).read_bytes():
                raise ValueError("文档已经变化")
            atomic(path, data)
        if ResourceIndex(root).stale:
            raise ValueError("路径修复回读失败，备份位于 " + str(backup))
        return result
