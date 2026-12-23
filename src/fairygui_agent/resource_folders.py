"""MCP 资源归档。项目的分区规则仅作为数据读取，不执行项目脚本。"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Literal

ResourceKind = Literal["page", "component", "button", "image"]
CONFIG = "fgui-folders.json"


def _module_path(value: str) -> str:
    parts = value.split("/")
    for part in parts:
        if (
            not part
            or part != part.strip()
            or part in {".", ".."}
            or any(c in '\\:*?"<>|' or ord(c) < 32 for c in part)
        ):
            raise ValueError(f"无效的资源分区：{value!r}")
    return value


def _names(values: Any) -> list[str]:
    if not isinstance(values, list) or not all(isinstance(v, str) and v.strip() for v in values):
        raise ValueError(f"{CONFIG} 的页面名和分区前缀必须是非空字符串组成的数组")
    return values


class FolderPolicy:
    def __init__(self, project_dir: Path, package: str):
        path = project_dir / CONFIG
        config = json.loads(path.read_text(encoding="utf-8-sig")) if path.exists() else {}
        if not isinstance(config, dict):
            raise ValueError(f"{CONFIG} 顶层必须是包名到规则的映射")
        rules = config.get(package, {})
        if not isinstance(rules, dict) or set(rules) - {"pages", "modules"}:
            raise ValueError(f"{CONFIG} 的包规则只支持 pages、modules")
        self.pages = _names(rules.get("pages", []))
        self.modules = rules.get("modules", {})
        if not isinstance(self.modules, dict):
            raise ValueError(f"{CONFIG} 的 modules 必须是目录到名称前缀数组的映射")
        prefixes: dict[str, str] = {}
        for folder, names in self.modules.items():
            _module_path(folder)
            for prefix in _names(names):
                key = prefix.casefold()
                if key in prefixes and prefixes[key] != folder:
                    raise ValueError(f"{CONFIG} 的前缀 {prefix} 对应多个分区")
                prefixes[key] = folder
        self.prefixes = sorted(prefixes.items(), key=lambda pair: -len(pair[0]))

    def folder(
        self, kind: ResourceKind, name: str, module: str | None = None, is_page: bool | None = None
    ) -> str:
        name = name.strip()
        if not name:
            raise ValueError("资源名不能为空")
        lower = name.casefold()
        if is_page is None:
            is_page = name in self.pages or lower.endswith(("screen", "page", "页面"))
        if kind == "page" or (kind == "component" and is_page):
            return "/01_页面/"
        if module is None:
            module = next((folder for prefix, folder in self.prefixes if lower.startswith(prefix)), "00_通用")
        root = "03_图片" if kind == "image" else "02_组件"
        return f"/{root}/{_module_path(module)}/"


def plan_moves(listing: dict, policy: FolderPolicy, package: str, *, include_subfolders: bool) -> dict:
    if listing.get("activeBranch") or listing.get("branch"):
        raise ValueError("批量归档只支持主干，请先切回主干")
    items = listing["items"]
    occupied = {(item["path"].casefold(), item["name"].casefold()) for item in items}
    moves, conflicts = [], []
    checked = 0
    for item in items:
        if item["type"] not in {"component", "image"} or item.get("branch"):
            continue
        if not include_subfolders and item["path"] != "/":
            continue
        checked += 1
        target = policy.folder(item["type"], item["name"])
        if target == item["path"]:
            continue
        key = (target.casefold(), item["name"].casefold())
        move = {"url": item["url"], "name": item["name"], "from": item["path"], "to": target}
        if key in occupied:
            conflicts.append(move)
        else:
            moves.append(move)
            occupied.add(key)
    result = {
        "packageName": package,
        "dryRun": True,
        "checkedCount": checked,
        "moves": moves,
        "conflicts": conflicts,
        "movedCount": 0,
        "staleFileNameSlots": [],
    }
    return result
