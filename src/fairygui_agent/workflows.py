"""Separate editor capabilities from explicitly configured game-runtime presets."""

from __future__ import annotations

import base64
import json
import re
import struct
import subprocess
import sys
import xml.etree.ElementTree as ET
import zlib
from pathlib import Path

from .project_locator import ProjectContext

CONFIG = "fgui-workflows.local.json"


def engine(ctx: ProjectContext) -> str:
    return ET.parse(ctx.project_file).getroot().get("type") or "unknown"


def local_file(root: Path, value: str) -> Path:
    if not isinstance(value, str) or not value or ":" in value:
        raise ValueError("工作流路径须为相对路径")
    # Local adapter paths may be copied from Windows Explorer. Normalize before validation.
    path = Path(value.replace("\\", "/"))
    if path.anchor or ".." in path.parts or (root / path).resolve() != root / path:
        raise ValueError("工作流文件必须位于受信目录内，且不能包含符号链接")
    return root / path


def adapter(ctx, workspace):
    """Only the server operator can opt into running scripts, never a tool argument."""
    if workspace is None:
        return {}
    config = local_file(workspace, CONFIG)
    if not config.is_file():
        return {}
    data = json.loads(config.read_text(encoding="utf-8-sig"))
    if not isinstance(data, dict) or data.keys() - {"project", "engine", "verify", "design", "bindings"}:
        raise ValueError(f"{CONFIG} 配置字段无效")
    if local_file(workspace, data.get("project")) != ctx.project_file:
        return {}
    declared = engine(ctx)
    if declared.casefold() == "unknown" or declared.casefold() != str(data.get("engine", "")).casefold():
        return {}
    return data


def task_script(workspace, config, task):
    spec = config.get(task)
    if spec is None:
        return None
    keys = {"script", "requires"} | ({"platform", "target"} if task == "verify" else set())
    if not isinstance(spec, dict) or spec.keys() - keys or not isinstance(spec.get("requires", []), list):
        raise ValueError(f"{CONFIG} 的 {task} 字段无效")
    if task == "verify":
        if not all(isinstance(spec.get(k), str) and spec[k].strip() for k in ("target", "platform")):
            raise ValueError("运行适配器需要指定 platform 与 target")
        if spec["platform"] != sys.platform:
            return None
    script = local_file(workspace, spec.get("script"))
    if script.suffix != ".py":
        raise ValueError("仅支持 Python 工作流脚本")
    if script.is_file() and all(local_file(workspace, name).is_file() for name in spec.get("requires", [])):
        return script
    return None


def capabilities(ctx, workspace):
    config = adapter(ctx, workspace)
    declared = engine(ctx)
    runtime = {
        name: dict(implemented=False, configured=False, available=False)
        for name in ("Unity", "Cocos", "CocosCreator", declared)
    }
    if "verify" in config:
        script = task_script(workspace, config, "verify")
        runtime[declared] = dict(
            implemented=True,
            configured=True,
            available=bool(script),
            target=config["verify"]["target"],
            platform=config["verify"]["platform"],
        )
    design = task_script(workspace, config, "design")
    return dict(
        project=ctx.as_dict(),
        projectType=declared,
        shared=[
            "resourceLookup",
            "folderPolicy",
            "organize",
            "repairFileNames",
            "editorLayout",
            "adaptation",
        ],
        runtime=runtime,
        designPreset=ctx.project_file.stem if design else None,
        scope="编辑器预览仅反映当前文档。运行验证仅覆盖结果中明确列出的引擎和目标。",
    )


def bindings(result, ctx, workspace):
    spec = adapter(ctx, workspace).get("bindings")
    if not spec:
        return result
    if not isinstance(spec, dict) or set(spec) != {"file", "package", "page"}:
        raise ValueError("bindings 需要 file、package 和 page")
    script = local_file(workspace, spec["file"])
    if not script.is_file():
        return result
    names = {
        path: i
        for i, line in enumerate(script.read_text(encoding="utf-8-sig").splitlines(), 1)
        for path in re.findall(r'\bPart\("([^"]+)"\)', line)
    }
    for item in result["matches"]:
        for instance in item["instances"]:
            path = instance["instancePath"]
            if (
                instance["package"] == spec["package"]
                and Path(instance["root"]).stem == spec["page"]
                and path in names
            ):
                instance["binding"] = dict(
                    engine=engine(ctx), file=str(script), line=names[path], evidence="Part literal"
                )
    return result


def run_preset(ctx, workspace, task, *args):
    if task not in {"verify", "design"}:
        raise ValueError("未知的工作流")
    config = adapter(ctx, workspace)
    script = task_script(workspace, config, task)
    if not script:
        raise ValueError("当前工程未绑定可用的工作流，请检查本地配置、脚本和平台")
    proc = subprocess.run(
        [sys.executable, str(script), *args],
        cwd=workspace,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
    )
    if proc.returncode:
        raise ValueError(proc.stderr[-1500:] or "工作流异常退出")
    result = json.loads(proc.stdout)
    if not isinstance(result, dict):
        raise ValueError("工作流必须返回 JSON 对象")
    if task == "verify":
        target = config["verify"]["target"]
        if result.get("engine") != engine(ctx) or result.get("target") != target:
            raise ValueError("运行结果中的引擎或目标与当前工程不符")
        executed = type(result.get("exitCode")) is int
        result.update(
            executed=executed, passed=executed and result["exitCode"] == 0 and result.get("passed") is True
        )
    else:
        preview = not args
        if result.get("dryRun") is not preview or not re.fullmatch(
            "[a-f0-9]{64}", str(result.get("planId", ""))
        ):
            raise ValueError("设计适配器必须返回匹配的 dryRun 和 planId")
        if args and result["planId"] != args[-1]:
            raise ValueError("设计适配器返回了不同的计划 ID，请核对写入结果")
    return result


def png(snapshot):
    """Encode bottom-up RGBA from the editor, reject empty captures."""
    width, height = snapshot["canvas"]
    if not all(type(v) is int and 0 < v <= 4096 for v in (width, height)) or width * height > 4194304:
        raise ValueError("超出截图尺寸限制")
    raw = base64.b64decode(snapshot.pop("rgba"), validate=True)
    stride = width * 4
    if len(raw) != stride * height or not any(raw[3::4]):
        raise ValueError("截图为空或长度不匹配")

    def chunk(tag, data):
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data))

    rows = b"".join(b"\0" + raw[i : i + stride] for i in range(len(raw) - stride, -1, -stride))
    header = struct.pack(">IIBBBBB", width, height, 8, 6, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", header)
        + chunk(b"IDAT", zlib.compress(rows, 2))
        + chunk(b"IEND", b"")
    )
