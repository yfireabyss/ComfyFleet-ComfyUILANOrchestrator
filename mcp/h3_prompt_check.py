# -*- coding: utf-8 -*-
"""H3 官方提示词结构审核（Ref2VA 六段式 / 基础模式三段式）。

依据：github.com/MiniMax-AI/MiniMax-H3 skills/h3-prompt-writing/references/ref-en.txt
与 base-en.txt（本地只读副本在 35-AIMovies/.dsh/skills-video/h3-prompt-writing/references/）。

用途：在 job-mcp 的 validate_workflow / submit_task 预检阶段，自动识别工作流中
H3 提示词不是官方六段式结构，把具体错误与更正方式一次性反馈给 agent，避免任务入队后
出现多人物、错切点、锁错背景等质量事故。
"""
import re

SECTIONS = [
    "subject_definitions",
    "summary",
    "retention_analysis",
    "detailed_description",
    "overall_soundscape",
    "non_diegetic_music",
]
BASE_SECTIONS = [
    "integrated_multimodal_description",
    "overall_soundscape",
    "non_diegetic_music",
]
TASK_TYPES = {
    "keyframe completion", "reference generation", "video editing",
    "video continuation", "audio reuse", "audio reference",
}
VISIBLE_MARKERS = {
    "fully_preserved", "partially_preserved", "attribute_transfer", "weak_reference",
}
AUDIO_MARKERS = {
    "fully_copy", "partially_copy", "reference", "weak_reference",
}
LABEL_RE = re.compile(r"<(Subject|Picture|Video|Audio)\s+(\d+)\s*>")
SHOT_RE = re.compile(r"\[Shot\s+(\d+)\](?:\s+At\s+(\d{2}:\d{2}\.\d{3}),)?")
PROMPT_KEYS = ("prompt", "text", "positive", "positive_prompt", "caption")


def _extract_prompts(prompt):
    """从 ComfyUI API 工作流里抽出所有可能承载 H3 提示词的文本。

    返回 [(node_id, class_type, field, text), ...]。只检查文本编码/生成类节点，
    避免把 filename_prefix、LoRA 名等误当提示词。
    """
    if not isinstance(prompt, dict):
        return []
    out = []
    for nid, node in prompt.items():
        if not isinstance(node, dict):
            continue
        ct = str(node.get("class_type") or "")
        inputs = node.get("inputs") or {}
        if not isinstance(inputs, dict):
            continue
        # H3 主生成节点、CLIPTextEncode、MiniMax 文本节点等
        is_h3 = ("MiniMaxH3" in ct or "H3" in ct or "CLIPTextEncode" in ct
                 or "TextEncode" in ct or "Prompt" in ct)
        if not is_h3:
            continue
        for field, val in inputs.items():
            if field.lower() not in PROMPT_KEYS:
                continue
            if isinstance(val, str) and len(val.strip()) > 60:
                out.append((str(nid), ct, field, val))
    return out


def _split_sections(text):
    """按行解析 `section:` 顶格字段，返回 [(name, body_lines...)]，保持出现顺序。"""
    found = []
    cur = None
    for line in text.splitlines():
        m = re.match(r"^([a-z][a-z0-9_]*)\s*:\s*(.*)$", line)
        if m and m.group(1) in set(SECTIONS + BASE_SECTIONS):
            found.append([m.group(1), [m.group(2)]])
            cur = found[-1]
        elif cur is not None:
            cur[1].append(line)
    return [(name, "\n".join(lines).strip()) for name, lines in found]


def _is_ref2va_prompt(text):
    """判定该文本是否声称/需要使用 Ref2VA 六段式。"""
    if any(re.search(rf"^{s}\s*:", text, re.M) for s in SECTIONS):
        return True
    # 含参考标签或参考视频/图绑定，且明显是 H3 提示词 → 按六段式审
    if LABEL_RE.search(text) and ("<Video " in text or "<Picture " in text or "<Subject " in text):
        return True
    return False


def check_h3_prompt_structure(prompt, strict=True):
    """审核工作流里的 H3 提示词结构。

    返回 dict：
      ok: bool
      mode: 'ref2va' | 'base' | 'none'
      checked_nodes: int
      errors: [str]        硬错误（拦截提交）
      warnings: [str]      软警告（放行但提示）
      hints: [str]         更正方式（与 errors 一一对应语义）
    """
    res = {"ok": True, "mode": "none", "checked_nodes": 0,
           "errors": [], "warnings": [], "hints": []}
    texts = _extract_prompts(prompt)
    if not texts:
        return res
    res["checked_nodes"] = len(texts)
    for nid, ct, field, text in texts:
        tag = f"节点 {nid} ({ct}.{field})"
        secs = _split_sections(text)
        names = [n for n, _ in secs]
        body = dict(secs)
        if _is_ref2va_prompt(text):
            res["mode"] = "ref2va"
            _check_ref2va(res, tag, text, names, body, strict)
        elif any(n == "integrated_multimodal_description" for n in names):
            res["mode"] = res["mode"] if res["mode"] != "none" else "base"
            _check_base(res, tag, names, body, strict)
        else:
            # 工作流里有 H3 生成节点但提示词是散文 → 按六段式硬拦
            if any("MiniMaxH3" in str(v.get("class_type") or "") for v in prompt.values() if isinstance(v, dict)):
                res["mode"] = "ref2va"
                _err(res, tag + "：H3 提示词不是官方六段式结构（当前是单段散文，缺少字段名与顺序）。",
                     "改为严格按以下顺序的六段式英文结构：\n"
                     "subject_definitions:\n<Subject 1> is ... (identity from <Picture 1>, motion and blocking from <Video 1>).\n"
                     "<Video 1> is the white-model structural reference providing camera movement, cuts, blocking and temporal structure.\n"
                     "<Audio 1> is the synchronized audio track of <Video 1> and is reused in the target video.\n\n"
                     "summary:\n[reference generation + audio reuse] ...\n\n"
                     "retention_analysis:\n<Subject 1> (appears in [Shot 1], ...): fully_preserved - ...\n"
                     "<Audio 1>: fully_copy - ...\n\n"
                     "detailed_description:\nThe target video is ...\n[Shot 1] ...\n[Shot 2] At 00:03.200, ...\n\n"
                     "overall_soundscape: ...\n\n"
                     "non_diegetic_music: N/A",
                     strict)
    res["ok"] = not res["errors"]
    return res


def _err(res, msg, hint, strict=True):
    if strict:
        res["errors"].append(msg)
        res["hints"].append(hint)
    else:
        res["warnings"].append(msg + " 更正：" + hint)


def _check_ref2va(res, tag, text, names, body, strict):
    # 1) 六段字段名与顺序
    expected = SECTIONS
    if names != expected:
        missing = [s for s in expected if s not in names]
        extra = [s for s in names if s not in expected]
        order_bad = (names == sorted(expected, key=expected.index) and names != expected)
        parts = []
        if missing: parts.append("缺少 " + ", ".join(missing))
        if extra: parts.append("多余/拼写错误 " + ", ".join(extra))
        if order_bad: parts.append("顺序错误")
        if not parts: parts.append("字段名或顺序不符")
        _err(res, f"{tag}：Ref2VA 六段式不完整（{'；'.join(parts)}；实际顺序 {names}）。",
             "必须严格按序使用六个字段，顶格写 `字段:`：\n"
             "subject_definitions → summary → retention_analysis → detailed_description → overall_soundscape → non_diegetic_music。\n"
             "注意：integrated_multimodal_description 是 T2VA/I2VA/FL2VA/L2VA 三段式字段，Ref2VA 不使用。",
             strict)

    # 2) summary 任务类型前缀
    summ = body.get("summary", "")
    pm = re.match(r"^\s*\[([^\]]+)\]", summ)
    if not pm:
        _err(res, f"{tag}：summary 缺少方括号任务类型前缀。",
             "summary 首行必须以 `[task_type]` 开头，如 `[reference generation + audio reuse]`；"
             "白模视频只提供相机/走位/切点结构时用 `reference generation`，不直接用 `video editing`/`video continuation`；"
             "同源音轨复用叠加 `audio reuse`（仅参考口型/节奏用 `audio reference`）。",
             strict)
    else:
        types = [t.strip() for t in pm.group(1).split("+")]
        bad = [t for t in types if t not in TASK_TYPES]
        if bad:
            _err(res, f"{tag}：summary 任务类型非法 {bad}。",
                 "只允许：keyframe completion / reference generation / video editing / video continuation / "
                 "audio reuse / audio reference；多类型用 ` + ` 连接且不重复。",
                 strict)
        if len(types) != len(set(types)):
            _err(res, f"{tag}：summary 任务类型重复。", "同一任务类型不要重复写。", strict)

    # 3) subject_definitions：标签来源与角色图归属
    subj = body.get("subject_definitions", "")
    defined = set()
    for line in subj.splitlines():
        for kind, num in LABEL_RE.findall(line):
            defined.add(f"<{kind} {num}>")
    used = {f"<{k} {n}>" for k, n in LABEL_RE.findall(text)}
    undef = sorted(used - defined)
    if undef:
        _err(res, f"{tag}：引用了未定义标签 {undef}（只在 subject_definitions 中定义标签）。",
             "在 subject_definitions 中为每个 <Subject N>/<Picture N>/<Video N>/<Audio N> 各写一行定义；"
             "角色/场景/服装/风格来源图不要单列 <Picture N>，应写进对应 <Subject N> 定义句。"
             "只有真正充当首帧/关键帧/构图锚点的图才单列 <Picture N>。",
             strict)
    if "<Subject " not in subj:
        _err(res, f"{tag}：subject_definitions 没有定义任何 <Subject N>。",
             "每个可复用人物/物体/场景都定义 <Subject N>，并说明身份来源图与动作/走位来源视频："
             "`<Subject 1> is the ... in <Picture 1>, with ... (identity from <Picture 1>, motion and blocking from <Video 1>).`",
             strict)
    if "<Video " not in subj and "ref_videos" in str(text):
        _err(res, f"{tag}：subject_definitions 未定义 <Video N> 结构来源。",
             "白模视频作为相机/走位/切点/时间结构条件时，必须写 "
             "`<Video 1> is the white-model structural reference providing camera movement, cuts, blocking and temporal structure; its visual appearance is not copied.`",
             strict)

    # 4) retention_analysis 固定标记 + 不出现 (Sx)
    ret = body.get("retention_analysis", "")
    ret_lines = [l for l in ret.splitlines() if l.strip()]
    if ret_lines:
        for l in ret_lines:
            if re.search(r"\(S\d+\)", l):
                _err(res, f"{tag}：retention_analysis 中不应出现说话人编号 (Sx)。",
                     "(Sx) 只在 subject_definitions 的 <Audio N> 绑定和 detailed_description 的说话人处使用；"
                     "retention_analysis 只写标签与保留标记。", strict)
            if re.match(r"^\s*<(Subject|Picture|Video)\s+\d+>", l):
                if not any(m in l for m in VISIBLE_MARKERS):
                    _err(res, f"{tag}：retention_analysis 可见内容行缺少固定英文标记：{l[:80]}",
                         "可见内容四选一：fully_preserved / partially_preserved / attribute_transfer / weak_reference，"
                         "格式 `<Subject 1> (appears in [Shot 1], [Shot 2]): fully_preserved - ...`。",
                         strict)
            if re.match(r"^\s*<Audio\s+\d+>", l):
                if not any(m in l for m in AUDIO_MARKERS):
                    _err(res, f"{tag}：retention_analysis 音频行缺少固定英文标记：{l[:80]}",
                         "音频四选一：fully_copy / partially_copy / reference / weak_reference，"
                         "格式 `<Audio 1>: fully_copy - ...`。",
                         strict)
    else:
        _err(res, f"{tag}：retention_analysis 为空。",
             "每个 <Subject N>/<Picture N>/<Video N>/<Audio N> 写一行，标注固定英文保留标记与出现的 [Shot N]。",
             strict)

    # 5) detailed_description 逐镜格式、切点、词数、台词与 (Sx)
    det = body.get("detailed_description", "")
    shots = SHOT_RE.findall(det)
    if not shots:
        _err(res, f"{tag}：detailed_description 缺少 [Shot N] 逐镜结构。",
             "按播放顺序逐镜写：[Shot 1] 开头无时间戳；后续 `[Shot N] At MM:SS.mmm, ...` 标切点。"
             "把多景别/多机位用分号并列在同一段会让模型把多镜塞进一个画面，必须拆成独立 [Shot N]。",
             strict)
    else:
        nums = [int(n) for n, _ in shots]
        if nums[0] != 1 or nums != list(range(1, len(nums) + 1)):
            _err(res, f"{tag}：[Shot N] 编号不连续或未从 1 开始：{nums}。",
                 "从 [Shot 1] 开始连续编号，不得跳号。", strict)
        for idx in range(1, len(shots)):
            if not shots[idx][1]:
                _err(res, f"{tag}：[Shot {shots[idx][0]}] 缺少切点时间戳。",
                     "首镜 `[Shot 1]` 无时间戳，后续每镜必须写 `[Shot N] At MM:SS.mmm, ...`。", strict)
        if shots[0][1]:
            _err(res, f"{tag}：[Shot 1] 不应带时间戳。", "首镜写成 `[Shot 1] ...`，不要加 At MM:SS.mmm。", strict)
        # 风格开场应在 [Shot 1] 之前
        before = det.split("[Shot 1]")[0].strip()
        if not before:
            res["warnings"].append(f"{tag}：[Shot 1] 之前建议用 1~2 句英文建立整体风格与光影，而不是塞进每镜。")
        words = len(re.findall(r"[A-Za-z0-9'-]+", det))
        if words < 350 and not re.search(r"<d>", det):
            _err(res, f"{tag}：detailed_description 仅 {words} 英文词（官方生成任务通常 350–500 词）。",
                 "对每镜写清构图、主体位置与外观、环境光线、动作与状态变化、相机运动、当前声音、"
                 "以及参考内容实际出现/生效的时间点；不要写成剧情摘要或参考关系清单。", strict)
        elif words < 250:
            res["warnings"].append(f"{tag}：detailed_description 仅 {words} 英文词，偏简略（台词密集时优先放完整口播时间线）。")

    # 台词格式与说话人
    if "<d>" in det and not re.search(r"<d>\[[A-Za-z-]+\]", det):
        _err(res, f"{tag}：<d> 台词缺少语言标记。",
             "台词写 `<d>[Chinese] ...</d>`；说话人用稳定 `(S1)` `(S2)`，格式 `<Subject 1> (S1) says, <d>[Chinese] ...</d>`。",
             strict)
    if "Lip sync to the audio" in text or "lip sync to the audio" in text:
        _err(res, f"{tag}：把台词堆在末尾一句 `Lip sync to the audio:` 属于禁用写法。",
             "完整台词必须按时间线写进 detailed_description 对应镜头的 `<d>[Language] ...</d>` 中，并给说话人稳定 (Sx)。",
             strict)
    # 反向提醒告警
    if re.search(r"(?i)\b(no third person|exactly two people|only two people|do not add|avoid adding)\b", text):
        res["warnings"].append(
            f"{tag}：含反向提醒（如 no third person / EXACTLY TWO PEOPLE），实测反向提醒反而容易加重重复现；"
            "建议改为正向明确描述每个 <Subject N> 的画面位置与数量。")

    # 6) 声音两段：不重复台词，格式 `section: value`
    for s in ("overall_soundscape", "non_diegetic_music"):
        if s in body and "<d>" in body[s]:
            _err(res, f"{tag}：{s} 中不得重复完整台词。",
                 "完整台词只写在 detailed_description 的 `<d>` 里；overall_soundscape 写环境音与物理音效，"
                 "non_diegetic_music 写观众可闻配乐（无则 N/A）。",
                 strict)
    if "non_diegetic_music" in body and not body["non_diegetic_music"]:
        res["warnings"].append(f"{tag}：non_diegetic_music 为空，无配乐请写 `N/A`。")


def _check_base(res, tag, names, body, strict):
    expected = BASE_SECTIONS
    if names != expected:
        _err(res, f"{tag}：基础模式三段式字段名或顺序不符（实际 {names}）。",
             "I2VA/FL2VA/L2VA 按序写：integrated_multimodal_description → overall_soundscape → non_diegetic_music。",
             strict)
    det = body.get("integrated_multimodal_description", "")
    if not re.search(r"\[Shot\s+1\]", det):
        _err(res, f"{tag}：integrated_multimodal_description 缺少 [Shot 1]。",
             "按播放顺序逐镜写 [Shot 1] / [Shot N] At MM:SS.mmm，并在首行给首末帧对齐指令。", strict)
