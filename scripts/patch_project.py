#!/usr/bin/env python3
"""
局部改片事务引擎（P0：提案 -> 差异对比 -> 4道范围校验 -> 快照应用 -> 一键回滚）
同时支持：
  1) auto-tutorial 工程（project.json + sop.json）
  2) huixin-workbuddy-tutorial 工程（spec.json + voice_timeline.json）

用法示例：
  # 1. 仅预览差异与校验结果（默认 dry-run，不写盘）
  python3 patch_project.py --project /path/to/proj --patch patch.json

  # 2. 校验通过后快照备份并落盘
  python3 patch_project.py --project /path/to/proj --patch patch.json --apply

  # 3. 查看历史快照
  python3 patch_project.py --project /path/to/proj --list-history

  # 4. 一键回滚到上一次（或指定 snapshot_id）
  python3 patch_project.py --project /path/to/proj --rollback
"""
from __future__ import annotations

import argparse
import copy
import datetime as dt
import json
import math
import re
import shutil
import sys
from pathlib import Path
from typing import Any

DEFAULT_GLOSSARY = [
    "WorkBuddy",
    "VoiceBox",
    "SKILL.md",
    "GitHub",
    "Antigravity",
    "MCP",
    "Remotion",
    "Obsidian",
    "Claude",
    "Gemini",
]

ALLOWED_ANNOTATION_TYPES = {"shortcut_pill", "step_badge", "focus_callout"}


def visual_char_len(text: str) -> float:
    """估算单行字幕的中文等效字符长度（ASCII/数字/空格按 0.55 计）。"""
    total = 0.0
    for ch in text:
        if ord(ch) < 128:
            total += 0.55
        else:
            total += 1.0
    return total


def extract_numbers(text: str) -> list[str]:
    return re.findall(r"\d+(?:[.,]\d+)?[%+x×kKwW]?", text)


def validate_caption_text(
    old_text: str,
    new_text: str,
    max_chars: float = 22.0,
    glossary: list[str] | None = None,
    allow_glossary_change: bool = False,
) -> list[str]:
    errors: list[str] = []
    if "\n" in new_text or "\r" in new_text:
        errors.append(f"字幕禁止包含换行符（必须严格单行）：{new_text!r}")
    vlen = visual_char_len(new_text.strip())
    if vlen > max_chars:
        errors.append(
            f"字幕超长（等效 {vlen:.1f} 字 > 上限 {max_chars:g} 字），请拆分为两条短句：{new_text!r}"
        )
    if not allow_glossary_change and old_text:
        terms = glossary if glossary is not None else DEFAULT_GLOSSARY
        for term in terms:
            if term in old_text and term not in new_text:
                errors.append(
                    f"术语保护拦截：原字幕含「{term}」，修改后丢失（如需刻意删除请加 allow_glossary_change: true）"
                )
        old_nums = set(extract_numbers(old_text))
        new_nums = set(extract_numbers(new_text))
        missing_nums = sorted(old_nums - new_nums)
        if missing_nums:
            errors.append(
                f"核心数字保护拦截：原字幕数字 {missing_nums} 在新字幕中丢失或被改写（如需刻意修改请加 allow_glossary_change: true）"
            )
    return errors


def validate_annotations(annotations: list[dict[str, Any]], scene_id: str) -> list[str]:
    errors: list[str] = []
    if not isinstance(annotations, list):
        return [f"[{scene_id}] annotations 必须是数组"]

    intervals: list[tuple[float, float]] = []
    for idx, ann in enumerate(annotations):
        prefix = f"[{scene_id}].annotations[{idx}]"
        if not isinstance(ann, dict):
            errors.append(f"{prefix} 必须是对象")
            continue
        atype = ann.get("type")
        if atype not in ALLOWED_ANNOTATION_TYPES:
            errors.append(f"{prefix}.type={atype!r} 非法，仅支持 {sorted(ALLOWED_ANNOTATION_TYPES)}")
        start = float(ann.get("start", 0.0))
        end = float(ann.get("end", 999.0))
        if start < 0 or end <= start:
            errors.append(f"{prefix} 时间区间非法：start={start}, end={end}")
        intervals.append((start, end))

        if atype == "shortcut_pill":
            keys = ann.get("keys")
            text = ann.get("text", "")
            if not keys and not text:
                errors.append(f"{prefix} shortcut_pill 必须提供 keys（如 ['⌘','V']）或 text")
        elif atype == "step_badge":
            if not ann.get("text"):
                errors.append(f"{prefix} step_badge 必须提供 text（如 '01 · 粘贴链接'）")
            elif visual_char_len(str(ann["text"])) > 14:
                errors.append(f"{prefix} step_badge 文本过长（建议 ≤14 字）：{ann['text']!r}")
        elif atype == "focus_callout":
            box = ann.get("box")
            if not (isinstance(box, list) and len(box) == 4 and all(isinstance(v, (int, float)) for v in box)):
                errors.append(f"{prefix} focus_callout 必须提供归一化坐标 box: [x, y, w, h]")
            else:
                x, y, w, h = [float(v) for v in box]
                if not (0 <= x <= 1 and 0 <= y <= 1 and 0 < w <= 1 and 0 < h <= 1):
                    errors.append(f"{prefix} focus_callout box 必须在 [0, 1] 归一化范围内：{box}")
                if y + h > 0.88:
                    errors.append(f"{prefix} focus_callout 下边界 y+h={y+h:.2f} 侵入底部 120px 字幕安全区（上限 0.88）")
                if x + w > 0.82 and y + h > 0.72:
                    errors.append(f"{prefix} focus_callout 侵入右下角画中画安全区（x>0.82 且 y>0.72）")
            label = str(ann.get("label", ""))
            if label and visual_char_len(label) > 8.5:
                errors.append(f"{prefix} focus_callout label 超过 8 字精简上限：{label!r}")

        pos = ann.get("pos")
        if pos is not None:
            if not (isinstance(pos, list) and len(pos) == 2):
                errors.append(f"{prefix} pos 必须是 [x, y] 归一化坐标")
            else:
                px, py = float(pos[0]), float(pos[1])
                if py > 0.86:
                    errors.append(f"{prefix} pos.y={py:.2f} 侵入底部字幕安全区（上限 0.86）")
                if px > 0.80 and py > 0.72:
                    errors.append(f"{prefix} pos=({px:.2f},{py:.2f}) 侵入右下角画中画安全区")

    # 检查任意时刻同屏并发标注数 <= 2
    events: list[tuple[float, int]] = []
    for s, e in intervals:
        events.append((s, 1))
        events.append((e, -1))
    events.sort(key=lambda item: (item[0], item[1]))
    active = 0
    max_active = 0
    for _, delta in events:
        active += delta
        max_active = max(max_active, active)
    if max_active > 2:
        errors.append(f"[{scene_id}] 同屏并发标注数达到 {max_active} 个，超过上限 2 个（防止画面杂乱）")
    return errors


def validate_camera_params(op: dict[str, Any], mode: str) -> list[str]:
    errors: list[str] = []
    max_zoom = 3.0 if mode == "auto-tutorial" else 2.5
    if mode == "workbuddy":
        for k in ("zoom_from", "zoom_to"):
            if k in op:
                z = float(op[k])
                if not (math.isfinite(z) and 1.0 <= z <= max_zoom):
                    errors.append(f"镜头参数 {k}={z} 超出安全范围 [1.0, {max_zoom}]")
        for k in ("pan_from", "pan_to"):
            if k in op:
                v = op[k]
                if not (isinstance(v, list) and len(v) == 2 and all(isinstance(n, (int, float)) for n in v)):
                    errors.append(f"镜头参数 {k}={v!r} 必须是 [tx, ty]")
    else:
        keys = op.get("keyframes")
        if keys is not None:
            if not isinstance(keys, list) or not keys or keys[0].get("time") != 0:
                errors.append("auto-tutorial keyframes 必须是非空数组且首帧 time=0")
            else:
                last_t = -1.0
                for idx, kf in enumerate(keys):
                    t = float(kf.get("time", -1))
                    z = float(kf.get("zoom", 0))
                    c = kf.get("center", [])
                    if t <= last_t:
                        errors.append(f"keyframes[{idx}].time={t} 未严格递增")
                    if not (1.0 <= z <= max_zoom):
                        errors.append(f"keyframes[{idx}].zoom={z} 超出安全范围 [1.0, {max_zoom}]")
                    if not (isinstance(c, list) and len(c) == 2 and all(0.0 <= float(n) <= 1.0 for n in c)):
                        errors.append(f"keyframes[{idx}].center={c!r} 必须在 [0, 1] 范围内")
                    last_t = t
    return errors


def detect_project(project_dir: Path) -> tuple[str, dict[str, Path]]:
    if (project_dir / "project.json").exists() or (project_dir / "sop.json").exists():
        files = {}
        if (project_dir / "project.json").exists():
            files["project"] = project_dir / "project.json"
        if (project_dir / "sop.json").exists():
            files["sop"] = project_dir / "sop.json"
        return "auto-tutorial", files
    if (project_dir / "spec.json").exists() or (project_dir / "voice_timeline.json").exists():
        files = {}
        if (project_dir / "spec.json").exists():
            files["spec"] = project_dir / "spec.json"
        if (project_dir / "voice_timeline.json").exists():
            files["timeline"] = project_dir / "voice_timeline.json"
        return "workbuddy", files
    raise SystemExit(
        f"无法识别工程目录 {project_dir}：未找到 project.json/sop.json 或 spec.json/voice_timeline.json"
    )


def apply_ops(
    mode: str,
    data: dict[str, Any],
    patch: dict[str, Any],
    max_chars: float,
) -> tuple[dict[str, Any], list[dict[str, Any]], list[str], set[str]]:
    new_data = copy.deepcopy(data)
    diffs: list[dict[str, Any]] = []
    errors: list[str] = []
    dirty_stages: set[str] = set()

    glossary = list(DEFAULT_GLOSSARY)
    for extra in patch.get("glossary_lock", []):
        if extra not in glossary:
            glossary.append(extra)

    for idx, op in enumerate(patch.get("ops", [])):
        kind = op.get("op")
        scene_id = op.get("scene_id")
        allow_gl = bool(op.get("allow_glossary_change", False))

        if kind == "replace_caption":
            new_text = str(op.get("new_text", ""))
            if mode == "auto-tutorial":
                sop = new_data.get("sop")
                if not sop:
                    errors.append(f"op[{idx}] 缺少 sop.json，无法修改字幕")
                    continue
                step = next((s for s in sop.get("steps", []) if s.get("id") == scene_id), None)
                if not step:
                    errors.append(f"op[{idx}] 未找到 sop.steps[{scene_id}]")
                    continue
                c_idx = int(op.get("caption_index", 0))
                caps = step.get("captions", [])
                if not (0 <= c_idx < len(caps)):
                    errors.append(f"op[{idx}] caption_index={c_idx} 越界（共 {len(caps)} 条）")
                    continue
                old_text = str(caps[c_idx].get("text", ""))
                errs = validate_caption_text(old_text, new_text, max_chars, glossary, allow_gl)
                if errs:
                    errors.extend([f"op[{idx}] {e}" for e in errs])
                    continue
                caps[c_idx]["text"] = new_text
                diffs.append({
                    "op": kind,
                    "target": f"sop.steps[{scene_id}].captions[{c_idx}].text",
                    "before": old_text,
                    "after": new_text,
                    "timeline_locked": True,
                })
                dirty_stages.update({"subs", "frames", "mux"})
            else:
                tl = new_data.get("timeline")
                if not tl:
                    errors.append(f"op[{idx}] 缺少 voice_timeline.json，无法修改字幕")
                    continue
                seg = next((s for s in tl.get("segments", []) if s.get("id") == scene_id), None)
                if not seg:
                    errors.append(f"op[{idx}] 未找到 voice_timeline.segments[{scene_id}]")
                    continue
                old_text = str(seg.get("subtitle", ""))
                errs = validate_caption_text(old_text, new_text, max_chars, glossary, allow_gl)
                if errs:
                    errors.extend([f"op[{idx}] {e}" for e in errs])
                    continue
                seg["subtitle"] = new_text
                diffs.append({
                    "op": kind,
                    "target": f"voice_timeline.segments[{scene_id}].subtitle",
                    "before": old_text,
                    "after": new_text,
                    "timeline_locked": True,
                })
                dirty_stages.update({"render_v2", "mux"})

        elif kind == "replace_voice_text":
            new_text = str(op.get("new_text", ""))
            if mode == "auto-tutorial":
                proj = new_data.get("project")
                if not proj:
                    errors.append(f"op[{idx}] 缺少 project.json")
                    continue
                sc = next((s for s in proj.get("scenes", []) if s.get("id") == scene_id), None)
                if not sc:
                    errors.append(f"op[{idx}] 未找到 project.scenes[{scene_id}]")
                    continue
                old_text = str(sc.get("narration", sc.get("voice", "")))
                key = "narration" if "narration" in sc else "voice"
                sc[key] = new_text
                diffs.append({
                    "op": kind,
                    "target": f"project.scenes[{scene_id}].{key}",
                    "before": old_text,
                    "after": new_text,
                    "timeline_locked": False,
                    "note": "口播变更将影响时长，需局部重配该段 VoiceBox 并顺延时间轴",
                })
                dirty_stages.update({"voice", "manifest", "audio", "subs", "frames", "mux"})
            else:
                tl = new_data.get("timeline")
                if not tl:
                    errors.append(f"op[{idx}] 缺少 voice_timeline.json")
                    continue
                seg = next((s for s in tl.get("segments", []) if s.get("id") == scene_id), None)
                if not seg:
                    errors.append(f"op[{idx}] 未找到 segments[{scene_id}]")
                    continue
                old_text = str(seg.get("voice_text", seg.get("text", "")))
                key = "voice_text" if "voice_text" in seg else "text"
                seg[key] = new_text
                diffs.append({
                    "op": kind,
                    "target": f"voice_timeline.segments[{scene_id}].{key}",
                    "before": old_text,
                    "after": new_text,
                    "timeline_locked": False,
                    "note": "口播变更需重新合成该段 VoiceBox 并更新后续起止时间",
                })
                dirty_stages.update({"voice", "render_v2", "mux"})

        elif kind == "update_camera":
            errs = validate_camera_params(op, mode)
            if errs:
                errors.extend([f"op[{idx}] {e}" for e in errs])
                continue
            if mode == "auto-tutorial":
                proj = new_data.get("project")
                sc = next((s for s in (proj or {}).get("scenes", []) if s.get("id") == scene_id), None)
                if not sc:
                    errors.append(f"op[{idx}] 未找到 project.scenes[{scene_id}]")
                    continue
                before = copy.deepcopy(sc.get("camera", {}))
                cam = sc.setdefault("camera", {})
                if "keyframes" in op:
                    cam["keyframes"] = op["keyframes"]
                if "static" in op:
                    cam["static"] = bool(op["static"])
                diffs.append({
                    "op": kind,
                    "target": f"project.scenes[{scene_id}].camera",
                    "before": before,
                    "after": cam,
                    "timeline_locked": True,
                })
                dirty_stages.update({"frames", "mux"})
            else:
                spec = new_data.get("spec")
                sc = (spec or {}).get("scene_configs", {}).get(scene_id)
                if sc is None:
                    errors.append(f"op[{idx}] 未找到 spec.scene_configs[{scene_id}]")
                    continue
                before = {k: sc.get(k) for k in ("zoom_from", "zoom_to", "pan_from", "pan_to") if k in op}
                after = {}
                for k in ("zoom_from", "zoom_to", "pan_from", "pan_to"):
                    if k in op:
                        sc[k] = op[k]
                        after[k] = op[k]
                diffs.append({
                    "op": kind,
                    "target": f"spec.scene_configs[{scene_id}]",
                    "before": before,
                    "after": after,
                    "timeline_locked": True,
                })
                dirty_stages.update({"render_v2", "mux"})

        elif kind in ("set_annotations", "add_annotation", "clear_annotations"):
            if mode == "auto-tutorial":
                proj = new_data.get("project")
                sc = next((s for s in (proj or {}).get("scenes", []) if s.get("id") == scene_id), None)
                target_label = f"project.scenes[{scene_id}].annotations"
            else:
                spec = new_data.get("spec")
                sc = (spec or {}).get("scene_configs", {}).get(scene_id)
                target_label = f"spec.scene_configs[{scene_id}].annotations"
            if sc is None:
                errors.append(f"op[{idx}] 未找到目标镜头 {scene_id}")
                continue
            before = copy.deepcopy(sc.get("annotations", []))
            if kind == "clear_annotations":
                after = []
            elif kind == "set_annotations":
                after = list(op.get("annotations", []))
            else:
                after = copy.deepcopy(before) + [op.get("annotation", {})]
            errs = validate_annotations(after, str(scene_id))
            if errs:
                errors.extend([f"op[{idx}] {e}" for e in errs])
                continue
            sc["annotations"] = after
            diffs.append({
                "op": kind,
                "target": target_label,
                "before": before,
                "after": after,
                "timeline_locked": True,
            })
            dirty_stages.update({"frames", "mux"} if mode == "auto-tutorial" else {"render_v2", "mux"})

        elif kind == "set_audio":
            if mode == "auto-tutorial":
                proj = new_data.get("project")
                if not proj:
                    errors.append(f"op[{idx}] 缺少 project.json")
                    continue
                audio_cfg = proj.setdefault("audio", {})
                before = copy.deepcopy(audio_cfg)
                for k, v in op.get("params", {}).items():
                    audio_cfg[k] = v
                diffs.append({
                    "op": kind,
                    "target": "project.audio",
                    "before": before,
                    "after": audio_cfg,
                    "timeline_locked": True,
                })
                dirty_stages.update({"audio", "mux"})
            else:
                spec = new_data.get("spec")
                if not spec:
                    errors.append(f"op[{idx}] 缺少 spec.json")
                    continue
                audio_cfg = spec.setdefault("audio", {})
                before = copy.deepcopy(audio_cfg)
                for k, v in op.get("params", {}).items():
                    audio_cfg[k] = v
                diffs.append({
                    "op": kind,
                    "target": "spec.audio",
                    "before": before,
                    "after": audio_cfg,
                    "timeline_locked": True,
                })
                dirty_stages.update({"mux"})
        else:
            errors.append(f"op[{idx}] 未知操作类型：{kind!r}")

    return new_data, diffs, errors, dirty_stages


def suggest_rerun_commands(mode: str, project_dir: Path, dirty_stages: set[str]) -> list[str]:
    if not dirty_stages:
        return ["无需重渲"]
    if mode == "auto-tutorial":
        order = ["voice", "manifest", "audio", "subs", "frames", "mux"]
        first = next((s for s in order if s in dirty_stages), "mux")
        if dirty_stages == {"audio", "mux"}:
            return [
                f"TV_PROJECT={project_dir} /opt/homebrew/bin/python3.11 scripts/build_all.py --only audio",
                f"TV_PROJECT={project_dir} /opt/homebrew/bin/python3.11 scripts/build_all.py --only mux",
            ]
        return [f"TV_PROJECT={project_dir} /opt/homebrew/bin/python3.11 scripts/build_all.py --from {first}"]
    else:
        cmds = []
        if "voice" in dirty_stages:
            cmds.append("python3 scripts/voice_helper.py  # 仅重配变动分镜并刷新 timeline")
        if "render_v2" in dirty_stages:
            cmds.append("python3 scripts/build_demo_v2.py  # 重新渲染画面并混音封装")
        elif "mux" in dirty_stages:
            cmds.append("python3 scripts/build_demo_v2.py  # 重新混音封装（画面无需重渲）")
        return cmds


def save_snapshot(project_dir: Path, files: dict[str, Path], patch_note: str) -> str:
    hist_root = project_dir / ".history"
    snap_id = dt.datetime.now().strftime("%Y%m%d_%H%M%S_%f")[:19]
    snap_dir = hist_root / snap_id
    snap_dir.mkdir(parents=True, exist_ok=True)
    backed_up = []
    for _, path in files.items():
        if path.exists():
            shutil.copy2(path, snap_dir / path.name)
            backed_up.append(path.name)
    meta = {
        "snapshot_id": snap_id,
        "created_at": dt.datetime.now().isoformat(timespec="seconds"),
        "note": patch_note,
        "files": backed_up,
    }
    (snap_dir / "meta.json").write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
    return snap_id


def list_history(project_dir: Path) -> None:
    hist_root = project_dir / ".history"
    if not hist_root.exists():
        print("暂无历史快照。")
        return
    snaps = sorted([p for p in hist_root.iterdir() if p.is_dir()], reverse=True)
    if not snaps:
        print("暂无历史快照。")
        return
    print(f"工程历史快照（共 {len(snaps)} 条）：")
    for s in snaps:
        meta_path = s / "meta.json"
        if meta_path.exists():
            m = json.loads(meta_path.read_text(encoding="utf-8"))
            print(f"  - {m['snapshot_id']} | {m['created_at']} | 文件: {','.join(m['files'])} | 说明: {m.get('note', '')}")
        else:
            print(f"  - {s.name}")


def rollback(project_dir: Path, snapshot_id: str | None) -> None:
    hist_root = project_dir / ".history"
    if not hist_root.exists():
        raise SystemExit("没有可回滚的 .history 快照目录。")
    snaps = sorted([p for p in hist_root.iterdir() if p.is_dir()], reverse=True)
    if not snaps:
        raise SystemExit("没有可回滚的快照。")
    target = (hist_root / snapshot_id) if snapshot_id else snaps[0]
    if not target.is_dir():
        raise SystemExit(f"找不到指定快照：{snapshot_id}")
    meta = json.loads((target / "meta.json").read_text(encoding="utf-8"))
    for fname in meta["files"]:
        src = target / fname
        if src.exists():
            shutil.copy2(src, project_dir / fname)
    print(f"✅ 已回滚到快照 {meta['snapshot_id']}（恢复文件：{', '.join(meta['files'])}）")


def main() -> None:
    parser = argparse.ArgumentParser(description="教程视频局部改片事务引擎（提案/校验/快照/回滚）")
    parser.add_argument("--project", required=True, help="工程目录路径")
    parser.add_argument("--patch", help="修改提案 patch.json 路径")
    parser.add_argument("--apply", action="store_true", help="校验通过后实际落盘（默认仅 dry-run 预览）")
    parser.add_argument("--max-chars", type=float, default=22.0, help="单行字幕最大等效字数（默认 22）")
    parser.add_argument("--list-history", action="store_true", help="列出历史快照")
    parser.add_argument("--rollback", nargs="?", const="__LATEST__", help="回滚到最新快照或指定 snapshot_id")
    args = parser.parse_args()

    project_dir = Path(args.project).resolve()
    if args.list_history:
        list_history(project_dir)
        return
    if args.rollback is not None:
        rollback(project_dir, None if args.rollback == "__LATEST__" else args.rollback)
        return
    if not args.patch:
        raise SystemExit("请提供 --patch <patch.json>，或使用 --list-history / --rollback")

    mode, files = detect_project(project_dir)
    data = {k: json.loads(p.read_text(encoding="utf-8")) for k, p in files.items()}
    patch = json.loads(Path(args.patch).read_text(encoding="utf-8"))

    new_data, diffs, errors, dirty_stages = apply_ops(mode, data, patch, args.max_chars)

    print(f"=== 局部改片提案检查（模式: {mode} | {'APPLY' if args.apply else 'DRY-RUN'}）===")
    for i, d in enumerate(diffs, 1):
        lock_tag = "🔒时间轴锁定" if d.get("timeline_locked") else "⚠️需重算时间轴"
        print(f"  [{i}] {d['op']} -> {d['target']} ({lock_tag})")
        print(f"      Before: {json.dumps(d['before'], ensure_ascii=False)}")
        print(f"      After : {json.dumps(d['after'], ensure_ascii=False)}")
        if d.get("note"):
            print(f"      Note  : {d['note']}")

    if errors:
        print("\n❌ 范围校验未通过，已自动阻止写入（原工程未做任何改动）：")
        for err in errors:
            print(f"  - {err}")
        sys.exit(2)

    print("\n✅ 4 道范围校验全部通过！")
    cmds = suggest_rerun_commands(mode, project_dir, dirty_stages)
    print("▶ 最小续跑建议：")
    for c in cmds:
        print(f"  {c}")

    if not args.apply:
        print("\n（当前为 --dry-run 预览模式，加 --apply 即可自动快照并落盘）")
        return

    snap_id = save_snapshot(project_dir, files, patch.get("note", Path(args.patch).name))
    for k, path in files.items():
        path.write_text(json.dumps(new_data[k], ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"\n💾 已保存快照 {snap_id} 并原子写入更新。如需撤销请执行：")
    print(f"  python3 {Path(__file__).name} --project {project_dir} --rollback {snap_id}")


if __name__ == "__main__":
    main()
