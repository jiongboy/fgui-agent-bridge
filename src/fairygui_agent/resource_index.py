"""Read the saved trunk. Never resolve a resource by its fileName hint alone."""

from __future__ import annotations

import json
import xml.etree.ElementTree as ET
from collections import defaultdict
from pathlib import Path

from .resource_folders import FolderPolicy


def safe_child(root: Path, relative: str) -> Path:
    # Only forward-slash relative names belong in a FairyGUI package.
    path = root / relative
    if (
        not relative
        or "\\" in relative
        or ":" in relative
        or Path(relative).is_absolute()
        or ".." in Path(relative).parts
        or path.resolve() != path
        or not path.is_relative_to(root)
    ):
        raise ValueError(f"非法路径或符号链接 {relative}")
    return path


class ResourceIndex:
    def __init__(self, root: Path):
        self.root = root.resolve()
        self.items = {}
        self.packages = {}
        self.parents = defaultdict(list)
        self.children = defaultdict(list)
        self.stale = []
        self.missing = []
        config = safe_child(self.root, "fgui-aliases.json")
        aliases = json.loads(config.read_text(encoding="utf-8-sig")) if config.exists() else {}
        for xml in sorted(self.root.glob("assets/*/package.xml")):
            safe_child(self.root, xml.relative_to(self.root).as_posix())
            package = xml.parent.name
            manifest = ET.parse(xml).getroot()
            pid = manifest.attrib["id"]
            if pid in self.packages.values():
                raise ValueError(f"重复包 ID {pid}")
            self.packages[package] = pid
            policy = FolderPolicy(self.root, package)
            for entry in manifest.findall("./resources/*"):
                if entry.tag == "folder" or entry.get("branch"):
                    continue
                uid = entry.attrib["id"]
                url = "ui://" + pid + uid
                if url in self.items:
                    raise ValueError(f"重复资源 ID {url}")
                file = entry.get("path", "/").strip("/")
                file = "/".join(filter(None, [file, entry.attrib["name"]]))
                path = safe_child(xml.parent, file)
                name = path.stem
                page = entry.tag == "component" and (
                    file.startswith("01_页面/") or policy.folder("component", name) == "/01_页面/"
                )
                self.items[url] = dict(
                    package=package,
                    packageId=pid,
                    exported=entry.get("exported") == "true",
                    id=uid,
                    url=url,
                    type="page" if page else entry.tag,
                    name=name,
                    file=file,
                    alias=aliases.get(package, {}).get(name),
                    path=str(path),
                )
                if not path.is_file():
                    self.missing.append(url)
        for url, owner in self.items.items():
            if owner["type"] not in ("page", "component") or url in self.missing:
                continue
            for node in ET.parse(owner["path"]).findall("./displayList/*"):
                target = node.get("url", "")
                if node.get("src"):
                    target = "ui://" + (node.get("pkg") or owner["packageId"]) + node.get("src")
                if target not in self.items:
                    continue
                child = self.items[target]
                edge = dict(
                    owner=url,
                    target=target,
                    nodeId=node.get("id"),
                    name=node.get("name") or node.get("id"),
                    xy=node.get("xy"),
                    component=owner["path"],
                )
                self.parents[target].append(edge)
                self.children[url].append(edge)
                if node.get("src") and node.get("fileName") and node.get("fileName") != child["file"]:
                    self.stale.append(dict(edge, old=node.get("fileName"), new=child["file"]))

    def identical_image(self, package: str, source: Path, exported: bool):
        size = source.stat().st_size
        candidates = []
        for item in self.items.values():
            if item["package"] != package or item["type"] != "image" or (exported and not item["exported"]):
                continue
            path = Path(item["path"])
            if (
                path.is_file()
                and path.suffix.casefold() == source.suffix.casefold()
                and path.stat().st_size == size
                and path.read_bytes() == source.read_bytes()
            ):
                candidates.append(item)
        if len(candidates) > 1:
            raise ValueError(
                "同包存在多份相同文件，请按 URL 选择：" + ", ".join(i["url"] for i in candidates)
            )
        return candidates[0] if candidates else None

    def locate(self, query: str, package: str | None = None, limit: int = 30):
        needle = query.strip().replace("\\", "/").casefold()
        if not needle or not 1 <= limit <= 100:
            raise ValueError("搜索词不能为空，limit 取 1 到 100")
        matches = []
        for item in self.items.values():
            if package and item["package"] != package:
                continue
            fields = [str(item[k] or "").casefold() for k in ("name", "alias", "file", "url", "id")]
            fields.append(Path(item["path"]).as_posix().casefold())
            if any(needle in value for value in fields):
                matches.append((needle not in fields, item))
        matches.sort(key=lambda pair: pair[0])
        results = []
        for _, item in matches[:limit]:
            url = item["url"]
            instances = []
            stack = [(url, [], set())]
            budget = 2000
            while stack and budget and len(instances) < 100:
                here, chain, seen = stack.pop()
                budget -= 1
                if here in seen:
                    continue
                if self.items[here]["type"] == "page" or not self.parents[here]:
                    instances.append(
                        dict(
                            root=self.items[here]["file"],
                            package=self.items[here]["package"],
                            rootType=self.items[here]["type"],
                            instancePath=".".join(chain),
                        )
                    )
                if len(seen) < 64:
                    for edge in self.parents[here]:
                        stack.append((edge["owner"], [edge["name"] or "?"] + chain, seen | {here}))
            results.append(
                dict(
                    item,
                    instances=instances,
                    references=self.parents[url][:100],
                    sources=[self.items[e["target"]] for e in self.children[url][:100]],
                    truncated=bool(stack) or max(len(self.children[url]), len(self.parents[url])) > 100,
                )
            )
        return dict(
            source="saved-trunk",
            matches=results,
            total=len(matches),
            truncated=len(matches) > limit,
            coverage="displayList src / ui:// URL；动态加载和未保存改动需另查",
        )
