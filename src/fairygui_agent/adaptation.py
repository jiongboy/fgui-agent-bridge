"""Editor-side full-screen policy. Never resize the active document or infer engine support."""

import json
import tempfile
import xml.etree.ElementTree as ET
from hashlib import sha256
from pathlib import Path

from .bridge_client import BridgeCommandError
from .guarded_writes import atomic, digest, exclusive
from .resource_index import safe_child

# Parent relation, and change in x/y/width/height per extra logical pixel.
RULES = {
    "top": ("center-center,top-top", (0.5, 0, 0, 0)),
    "bottom": ("center-center,bottom-bottom", (0.5, 1, 0, 0)),
    "center": ("center-center,middle-middle", (0.5, 0.5, 0, 0)),
    "top_left": ("left-left,top-top", (0, 0, 0, 0)),
    "top_right": ("right-right,top-top", (1, 0, 0, 0)),
    "bottom_left": ("left-left,bottom-bottom", (0, 1, 0, 0)),
    "bottom_right": ("right-right,bottom-bottom", (1, 1, 0, 0)),
    "fill": ("width-width,height-height", (0, 0, 1, 1)),
    "stretch_y": ("center-center,height-height", (0.5, 0, 0, 1)),
    "top_bar": ("width-width,top-top", (0, 0, 1, 0)),
    "bottom_bar": ("width-width,bottom-bottom", (0, 1, 1, 0)),
}
DEFAULTS = {
    **dict.fromkeys(("header", "topbar", "navbar", "顶部", "顶栏", "标题栏"), "top"),
    **dict.fromkeys(
        ("footer", "controls", "bottom", "bottombar", "ad", "bannerad", "底栏", "操作栏", "广告位"), "bottom"
    ),
    **dict.fromkeys(("background", "bg", "背景", "底色"), "fill"),
    **dict.fromkeys(("center", "中央"), "center"),
}


def settings_plan(state):
    w, h = state["width"], state["height"]
    current = state["settings"]
    target = {
        "scaleMode": "ScaleWithScreenSize",
        "screenMathMode": "MatchWidthOrHeight",
        "designResolutionX": w,
        "designResolutionY": h,
    }
    missing = {key: value for key, value in target.items() if current[key] != value}
    devices = current["devices"]
    sizes = {(d["resolutionX"], d["resolutionY"]) for d in devices}
    additions = []
    names = {d["name"] for d in devices}
    for label, x, y in [("设计", w, h), ("加高", w, (h * 5 + 3) // 4), ("加宽", (w * 4 + 2) // 3, h)]:
        if (x, y) in sizes:
            continue
        name = f"{label} {x}×{y}"
        while name in names:
            name += "+"
        additions.append({"name": name, "resolutionX": x, "resolutionY": y})
    return missing, additions


def check_bounds(views, objects):
    """Compare actual detached instance bounds to design margins, with one pixel rounding tolerance."""
    baseline = {uid: box for uid, *box in views[0]["bounds"]}
    if set(objects) != set(baseline) or not objects:
        raise ValueError("页面为空或预览对象与磁盘不一致，请保存并重新打开")
    w, h = views[0]["size"]
    # Adjacent full-width sections must still meet after redistributing extra height.
    # Exclude overlays and narrow controls that may intentionally move independently.
    bands = [
        (uid, top, top + bh)
        for uid, (x, top, bw, bh) in baseline.items()
        if objects[uid][2] and abs(x) <= 1 and abs(w - bw) <= 1 and 1 < bh < h
    ]
    tops = {}
    for uid, top, _ in bands:
        tops.setdefault(round(top), []).append(uid)
    seams = [(uid, other) for uid, _, bottom in bands for other in tops.get(round(bottom), [])]
    results = []
    for index, view in enumerate(views):
        width, height = view["size"]
        dx, dy = width - w, height - h
        errors = []
        reset = index == len(views) - 1
        bounds = {uid: box for uid, *box in view["bounds"]}
        if bounds.keys() != baseline.keys() or (reset and (dx or dy)):
            raise ValueError("预览对象或复原尺寸不一致")
        for above, below in seams:
            gap = bounds[below][1] - bounds[above][1] - bounds[above][3]
            if abs(gap) > 1:
                errors.append(
                    {
                        "code": "sectionGap" if gap > 0 else "sectionOverlap",
                        "above": above,
                        "below": below,
                        "pixels": abs(gap),
                    }
                )
        for uid, x, y, bw, bh in view["bounds"]:
            name, role, visible = objects[uid]
            if not visible:
                continue
            left, top, sw, sh = baseline[uid]
            if role == "fill" and (x > 1 or y > 1 or x + bw < width - 1 or y + bh < height - 1):
                errors.append({"id": uid, "name": name, "code": "uncoveredBackground"})
            if role or reset:
                factors = RULES[role][1] if role else (0, 0, 0, 0)
                expected = [a + b * c for a, b, c in zip(baseline[uid], factors, [dx, dy, dx, dy])]
                if any(abs(a - b) > 1 for a, b in zip(expected, [x, y, bw, bh])):
                    errors.append(
                        {
                            "id": uid,
                            "name": name,
                            "code": "resetDrift" if reset else "anchorMismatch",
                            "expected": expected,
                            "actual": [x, y, bw, bh],
                        }
                    )
            if (sw > 0 and bw <= 0) or (sh > 0 and bh <= 0):
                errors.append({"id": uid, "name": name, "code": "collapsed"})
            if (
                x < min(0, left) - 1
                or y < min(0, top) - 1
                or x + bw - width > max(0, left + sw - w) + 1
                or y + bh - height > max(0, top + sh - h) + 1
            ):
                errors.append({"id": uid, "name": name, "code": "newOverflow"})
        results.append(
            {"device": view["device"], "logicalSize": view["size"], "roundTrip": reset, "issues": errors}
        )
    return results


def analyze(snapshot, xml, roles):
    state = snapshot["state"]
    root = ET.fromstring(xml)
    if root.get("size") != f"{state['width']},{state['height']}":
        raise ValueError("页面设计尺寸与磁盘不一致，请重新打开")
    nodes = {node.attrib["id"]: node for node in root.findall("./displayList/*")}
    unknown = set(roles) - nodes.keys()
    if unknown or set(roles.values()) - RULES.keys():
        raise ValueError(
            f"roles 需要使用直接子节点 ID 和已知角色，未知 ID {sorted(unknown)}，可用角色 {list(RULES)}"
        )
    changes, issues, objects = [], [], {}
    for uid, node in nodes.items():
        name = node.get("name") or uid
        visible = node.get("visible") != "false" and float(node.get("alpha", "1")) > 0 and node.tag != "group"
        role = roles.get(uid) or (DEFAULTS.get(name.casefold()) if visible else None)
        objects[uid] = (name, role, visible or uid in roles)
        relations = [r for r in node.findall("relation") if r.get("sidePair", "").strip(" ,")]
        for r in relations:
            target = r.get("target")
            if target and (target == uid or target not in nodes):
                issues.append({"code": "invalidTarget", "id": uid, "name": name, "target": target})
        if relations or not objects[uid][2]:
            continue
        if not role:
            issues.append({"code": "chooseRole", "id": uid, "name": name})
        elif (
            role in {"fill", "stretch_y", "top_bar", "bottom_bar"}
            and node.tag != "graph"
            and uid not in roles
        ):
            issues.append({"code": "confirmStretch", "id": uid, "name": name, "role": role})
        else:
            changes.append({"id": uid, "name": name, "role": role, "sidePair": RULES[role][0]})
    missing, devices = settings_plan(state)
    previews = snapshot["views"]
    design = [state["width"], state["height"]]
    if (
        len(previews) < 4
        or previews[0]["size"] != design
        or not any(v["size"][0] > design[0] for v in previews)
        or not any(v["size"][1] > design[1] for v in previews)
    ):
        raise ValueError("设计、加高、加宽或复原预览不完整")
    views = check_bounds(previews, objects)
    return {
        "url": state["url"],
        "design": design,
        "runtimeVerified": False,
        "settings": state["settings"],
        "changeSettings": missing,
        "addDevices": devices,
        "bindings": changes,
        "issues": issues,
        "previews": views,
        "passed": not (missing or devices or changes or issues or any(v["issues"] for v in views)),
    }


def inspect(ctx, snapshot, roles):
    state = snapshot["state"]
    if state["modified"] or state["branch"]:
        raise ValueError("仅支持已保存的主干页面")
    path = Path(state["file"])
    page = safe_child(ctx.project_dir / "assets", path.relative_to(ctx.project_dir / "assets").as_posix())
    settings = safe_child(ctx.project_dir, "settings/Adaptation.json")
    xml = page.read_bytes()
    data = settings.read_bytes() if settings.exists() else None
    if data is not None:
        saved = json.loads(data.decode("utf-8-sig"))
        if any(saved.get(k) != v for k, v in state["settings"].items()):
            raise ValueError("编辑器与磁盘适配设置不同，请先核对设置并重新打开工程")
    elif state["settingsStamp"] is not None or state["settings"]["designResolutionX"]:
        raise ValueError("工程适配设置未落盘")
    report = analyze(snapshot, xml, roles)
    report["planHash"] = digest(
        [
            str(ctx.project_file),
            state,
            roles,
            sha256(xml).hexdigest(),
            sha256(data).hexdigest() if data else None,
            report,
        ]
    )
    return report, xml, data


def check(ctx, client, roles=None):
    return inspect(ctx, client.call("get_adaptation"), roles or {})[0]


def configure(ctx, client, roles, plan_hash):
    with exclusive(ctx) as folder:
        snapshot = client.call("get_adaptation")
        plan, xml, data = inspect(ctx, snapshot, roles)
        if not plan_hash or plan_hash != plan["planHash"]:
            raise ValueError("适配计划不匹配，请用相同 roles 重新预览并传入 plan_hash")
        settings_change = bool(plan["changeSettings"] or plan["addDevices"])
        if not settings_change and not plan["bindings"]:
            return dict(**plan, applied=False)
        backup = Path(tempfile.mkdtemp(dir=folder, prefix="adaptation-"))
        atomic(backup / "page.xml", xml)
        if data is not None:
            atomic(backup / "Adaptation.json", data)
        atomic(
            backup / "plan.json",
            json.dumps({"file": snapshot["state"]["file"], "plan": plan}, ensure_ascii=False).encode(),
        )
        try:
            result = client.call(
                "apply_adaptation",
                {
                    "expected": snapshot["state"],
                    "configure": settings_change,
                    "devices": plan["addDevices"],
                    "bindings": plan["bindings"],
                },
            )
            verified, saved_xml, _ = inspect(ctx, result, roles)
            saved_nodes = {n.attrib["id"]: n for n in ET.fromstring(saved_xml).findall("./displayList/*")}
            for binding in plan["bindings"]:
                pairs = {
                    pair
                    for r in saved_nodes[binding["id"]].findall("relation")
                    if not r.get("target")
                    for pair in r.get("sidePair", "").split(",")
                    if pair
                }
                if pairs != set(binding["sidePair"].split(",")):
                    raise ValueError(f"关联未正确保存 {binding['id']}")
            if (
                verified["url"] != plan["url"]
                or verified["changeSettings"]
                or verified["addDevices"]
                or verified["settings"]["devices"] != plan["settings"]["devices"] + plan["addDevices"]
                or verified["bindings"]
            ):
                raise ValueError("设置或关联回读不符")
        except Exception as exc:
            raise BridgeCommandError(
                "apply_adaptation",
                f"写入或验证失败，可能已部分保存，请核对备份。{exc}",
                "adaptation_failed",
                {"backup": str(backup)},
            ) from exc
        return dict(**verified, applied=True, backup=str(backup))
