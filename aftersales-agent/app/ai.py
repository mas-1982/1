"""智能体的四个 AI 能力：报修信息提取、排查建议、回访话术、回访回复解析。

每个能力都有「在线模型」和「离线规则」两种实现。在线调用失败时自动回落到
离线规则，并在结果里标明来源，保证流程不因模型故障中断。

决策分档（与方案一致）：
- 是否报修、字段提取、回访排期与归类 → AI 自动，人可修改
- 问题部位、紧急度、闭环判断 → AI 建议，工程师确认
- 维修方案、设计改进 → 人决策，AI 只提供依据
"""
from __future__ import annotations

import logging
import re
from pathlib import Path

from . import llm
from .config import settings
from .taxonomy import (DISSATISFY_REASONS, RESOLVED_OPTIONS, SEVERITIES,
                       all_part_labels, load_parts, normalize_part)

log = logging.getLogger("aftersales.ai")

# ---------------------------------------------------------------- 报修信息提取

EXTRACT_SYSTEM = """你是工业自动化设备厂家的售后助理。公司已向客户交付约 1000 台自动化工站，
涉及充磁、测试、组装工序。每台设备铭牌上有唯一的数字编号。
你的任务是从客户的报修信息（微信文字、聊天截图、电话录音转写、邮件）中提取结构化字段。
要求：
1. 只提取信息中明确出现的内容，不要编造。没有提到的字段填 null。
2. 设备编号只取铭牌上的数字编号，不要把手机号、订单号、日期当成设备编号。
3. 问题部位必须从给定的分类表中选一项（格式"模块/部件"）；判断不了填 null。
4. 紧急度：明确说停线/停产/无法生产 → "停线"；影响生产或批量不良 → "紧急"；其他 → "一般"。
5. missing_info 列出维修需要但客户没提供的关键信息（如设备编号、是否停机、故障出现频率、报警代码、照片）。
6. followup_question 写一段发给客户的追问，语气礼貌简洁，只问缺失的信息；信息齐全则为 null。
只输出 JSON。"""

EXTRACT_SCHEMA = """输出 JSON 格式：
{
  "is_repair_request": true/false,      // 是否为报修/客诉（咨询、闲聊为 false）
  "device_no": "铭牌编号或null",
  "customer": "客户公司名或null",
  "reporter_name": "联系人或null",
  "phenomenon": "故障现象，一两句话，保留关键数值",
  "part": "模块/部件 或 null",
  "part_confidence": 0到1之间的小数,
  "severity": "一般/紧急/停线",
  "is_down": true/false/null,           // 设备是否已停机
  "missing_info": ["..."],
  "followup_question": "追问话术或null",
  "summary": "一句话概括本次报修"
}"""


def _parts_table() -> str:
    return "\n".join(f"- {m}：{'、'.join(ps)}" for m, ps in load_parts().items())


def extract_ticket(text: str = "", transcript: str = "", images: list[Path] | None = None,
                   channel: str = "") -> dict:
    """返回标准化后的提取结果，附带 _source（llm / rules）与 _raw。"""
    images = images or []
    if settings.ai_online:
        try:
            user = (f"报修渠道：{channel or '未知'}\n\n"
                    f"问题部位分类表：\n{_parts_table()}\n\n"
                    f"客户文字：\n{text or '（无）'}\n\n"
                    f"电话录音转写：\n{transcript or '（无）'}\n\n"
                    f"{'附带截图/照片 ' + str(len(images)) + ' 张，请一并识别其中的文字和画面。' if images else ''}\n\n"
                    f"{EXTRACT_SCHEMA}")
            data, raw = llm.chat_json(EXTRACT_SYSTEM, user, images[:6])
            result = _normalize(data)
            result["_source"], result["_raw"] = "llm", raw
            return result
        except llm.LLMError as exc:
            log.warning("模型提取失败，回落规则提取：%s", exc)
            result = extract_rules(text, transcript)
            result["_source"], result["_raw"] = "rules", f"模型调用失败：{exc}"
            return result
    result = extract_rules(text, transcript)
    result["_source"], result["_raw"] = "rules", ""
    return result


def _normalize(d: dict) -> dict:
    sev = d.get("severity") if d.get("severity") in SEVERITIES else "一般"
    is_down = d.get("is_down")
    if is_down is True and sev != "停线":
        sev = "停线"
    device_no = d.get("device_no")
    if device_no is not None:
        device_no = re.sub(r"\D", "", str(device_no)) or None
    part = normalize_part(d.get("part"))
    try:
        conf = float(d.get("part_confidence") or 0)
    except (TypeError, ValueError):
        conf = 0.0
    missing = d.get("missing_info") or []
    if not isinstance(missing, list):
        missing = [str(missing)]
    return {
        "is_repair_request": bool(d.get("is_repair_request", True)),
        "device_no": device_no,
        "customer": _clean(d.get("customer")),
        "reporter_name": _clean(d.get("reporter_name")),
        "phenomenon": _clean(d.get("phenomenon")),
        "part": part,
        "part_confidence": max(0.0, min(conf, 1.0)) if part else 0.0,
        "severity": sev,
        "is_down": is_down if isinstance(is_down, bool) else None,
        "missing_info": [str(x) for x in missing if x][:6],
        "followup_question": _clean(d.get("followup_question")),
        "summary": _clean(d.get("summary")),
    }


def _clean(v) -> str | None:
    if v is None:
        return None
    s = str(v).strip()
    return None if s.lower() in {"", "null", "none", "无", "未知"} else s


# 规则提取用的关键词 → 部位
PART_KEYWORDS: list[tuple[str, str]] = [
    ("充磁线圈", "充磁模块/充磁线圈"), ("线圈", "充磁模块/充磁线圈"),
    ("电容", "充磁模块/充磁电源/电容"), ("充磁电源", "充磁模块/充磁电源/电容"),
    ("充不饱", "充磁模块/充磁电源/电容"), ("充磁不足", "充磁模块/充磁电源/电容"),
    ("充磁夹具", "充磁模块/充磁夹具"), ("退磁", "充磁模块/退磁装置"),
    ("探头", "测试模块/检测探头/传感器"), ("霍尔", "测试模块/检测探头/传感器"),
    ("测试工装", "测试模块/测试工装"), ("误判", "测试模块/判定参数"), ("误报", "测试模块/判定参数"),
    ("高斯计", "测试模块/测量仪表"), ("磁通计", "测试模块/测量仪表"),
    ("卡盘", "组装模块/夹爪/卡盘"), ("夹爪", "组装模块/夹爪/卡盘"), ("同心", "组装模块/夹爪/卡盘"),
    ("跳动", "运动与机械/旋转轴/轴承"),
    ("压装", "组装模块/压装机构"), ("压力", "组装模块/压装机构"),
    ("上料", "组装模块/送料/上下料"), ("送料", "组装模块/送料/上下料"), ("卡料", "组装模块/送料/上下料"),
    ("点胶", "组装模块/点胶/铆接"), ("铆", "组装模块/点胶/铆接"),
    ("气缸", "运动与机械/气缸/气动元件"), ("漏气", "运动与机械/气缸/气动元件"), ("气压", "运动与机械/气缸/气动元件"),
    ("伺服", "运动与机械/电机/伺服"), ("电机", "运动与机械/电机/伺服"),
    ("丝杆", "运动与机械/导轨/丝杆"), ("导轨", "运动与机械/导轨/丝杆"), ("轴承", "运动与机械/旋转轴/轴承"),
    ("PLC", "电气控制/PLC/控制器"), ("plc", "电气控制/PLC/控制器"),
    ("感应器", "电气控制/传感器/开关"), ("光电", "电气控制/传感器/开关"), ("限位", "电气控制/传感器/开关"),
    ("接线", "电气控制/线缆/接插件"), ("线缆", "电气控制/线缆/接插件"),
    ("跳闸", "电气控制/电源/配电"), ("断电", "电气控制/电源/配电"),
    ("触摸屏", "电气控制/触摸屏/HMI"), ("黑屏", "电气控制/触摸屏/HMI"),
    ("软件", "软件/上位机软件"), ("闪退", "软件/上位机软件"), ("通讯", "软件/数据通讯"), ("MES", "软件/数据通讯"),
    ("参数", "软件/参数配置"),
]

_DEVICE_NO_CTX = re.compile(r"(?:编号|铭牌|设备号|机号|机台号|序列号|SN|S/N)[^\d]{0,6}(\d{4,12})", re.I)
_LONG_DIGITS = re.compile(r"(?<!\d)(\d{5,10})(?!\d)")
_PHONE = re.compile(r"^1[3-9]\d{9}$")


def extract_rules(text: str = "", transcript: str = "") -> dict:
    """离线规则提取：不依赖模型，精度有限，用于演示和模型故障兜底。"""
    full = "\n".join(x for x in (text, transcript) if x).strip()

    device_no = None
    m = _DEVICE_NO_CTX.search(full)
    if m:
        device_no = m.group(1)
    else:
        for cand in _LONG_DIGITS.findall(full):
            if not _PHONE.match(cand) and not re.match(r"20\d{2}[01]\d", cand):
                device_no = cand
                break

    part = None
    for kw, label in PART_KEYWORDS:
        if kw in full and label in all_part_labels():
            part = label
            break

    if re.search(r"停线|停产|停机|不能生产|无法生产|没法生产|生产不了", full):
        severity, is_down = "停线", True
    elif re.search(r"紧急|尽快|马上|急|批量|大量不良", full):
        severity, is_down = "紧急", None
    else:
        severity, is_down = "一般", None
    if is_down is None and re.search(r"还能(用|生产|跑)|不影响生产|能正常生产", full):
        is_down = False

    first = re.split(r"[。！？!?\n]", full)
    phenomenon = next((s.strip() for s in first if len(s.strip()) >= 4), full[:60]) if full else None
    if phenomenon and len(phenomenon) > 80:
        phenomenon = phenomenon[:80] + "…"

    missing = []
    if not device_no:
        missing.append("设备编号（铭牌照片）")
    if is_down is None:
        missing.append("设备是否已停机")
    if len(full) < 25:
        missing.append("故障现象的详细描述或照片/视频")

    question = None
    if missing:
        asks = []
        if not device_no:
            asks.append("麻烦拍一下设备铭牌，发一下设备编号")
        if is_down is None:
            asks.append("目前设备是否已经停机、还能不能继续生产")
        if len(full) < 25:
            asks.append("方便的话再发一段故障时的视频或照片")
        question = "您好，收到您反馈的问题，我们马上安排处理。为了尽快定位，" + "；".join(asks) + "。谢谢！"

    return {
        "is_repair_request": bool(full),
        "device_no": device_no,
        "customer": None,
        "reporter_name": None,
        "phenomenon": phenomenon,
        "part": part,
        "part_confidence": 0.5 if part else 0.0,
        "severity": severity,
        "is_down": is_down,
        "missing_info": missing,
        "followup_question": question,
        "summary": phenomenon,
    }


# ---------------------------------------------------------------- 排查建议

SUGGEST_SYSTEM = """你是自动化设备的资深售后工程师。根据本次报修和公司历史上相似的维修案例，
给出排查方向建议，供负责的工程师参考（最终方案由工程师决定）。
要求：按可能性从高到低排列 3-5 条；每条说明依据（引用哪个历史案例或什么现象）；
不确定时如实说明；不要编造历史案例中没有的信息。只输出 JSON：
{"directions": [{"item": "排查方向", "basis": "依据"}], "note": "补充说明或null"}"""

GENERIC_CHECKS: dict[str, list[str]] = {
    "充磁模块": ["检查充磁电源电压与电容容量", "检查充磁线圈绝缘和发热情况", "核对充磁夹具定位与工件放置"],
    "测试模块": ["用标准件复测确认探头读数", "检查测试工装定位与磨损", "核对判定参数与产品规格"],
    "组装模块": ["检查夹爪/卡盘磨损与安装面跳动", "检查压装压力与位移曲线", "检查上下料定位"],
    "运动与机械": ["检查气压与气缸动作", "检查伺服报警代码与参数", "检查导轨丝杆润滑与间隙"],
    "电气控制": ["查看 PLC 报警记录", "检查传感器信号与接线", "检查电源与接地"],
    "软件": ["查看软件日志与报错截图", "核对近期参数或程序改动", "检查与上位机/MES 通讯"],
}


def suggest_directions(ticket: dict, similar: list[dict]) -> dict:
    """similar: [{code, phenomenon, part, cause, action, model}]"""
    if settings.ai_online:
        try:
            cases = "\n".join(
                f"[{c['code']}] 型号:{c.get('model') or '-'} 部位:{c.get('part') or '-'} "
                f"现象:{c.get('phenomenon') or '-'} 原因:{c.get('cause') or '-'} 处理:{c.get('action') or '-'}"
                f"{' 同类共' + str(c['count']) + '例' if c.get('count', 1) > 1 else ''}"
                for c in similar) or "（暂无相似历史案例）"
            user = (f"本次报修：\n设备型号：{ticket.get('model') or '未知'}\n"
                    f"问题部位：{ticket.get('part') or '未确定'}\n故障现象：{ticket.get('phenomenon') or ''}\n"
                    f"原始描述：{(ticket.get('raw_text') or '')[:500]}\n{(ticket.get('transcript') or '')[:800]}\n\n"
                    f"相似历史案例：\n{cases}")
            data, _ = llm.chat_json(SUGGEST_SYSTEM, user)
            dirs = [d for d in data.get("directions", []) if isinstance(d, dict) and d.get("item")]
            if dirs:
                return {"directions": dirs[:5], "note": data.get("note"), "_source": "llm"}
        except llm.LLMError as exc:
            log.warning("排查建议生成失败，回落规则：%s", exc)
    return _suggest_rules(ticket, similar)


def _suggest_rules(ticket: dict, similar: list[dict]) -> dict:
    dirs, seen = [], set()
    for c in similar:
        if c.get("cause") and c["cause"] not in seen:
            seen.add(c["cause"])
            times = f"（同类 {c['count']} 例）" if c.get("count", 1) > 1 else ""
            dirs.append({"item": c["cause"], "basis": f"相似案例 {c['code']}{times}：{c.get('action') or ''}".strip("：")})
        if len(dirs) >= 3:
            break
    module = (ticket.get("part") or "").split("/", 1)[0]
    for item in GENERIC_CHECKS.get(module, []):
        if len(dirs) >= 5:
            break
        dirs.append({"item": item, "basis": f"{module}常规排查项"})
    note = None if similar else "暂无相似历史案例，以下为常规排查项。"
    return {"directions": dirs, "note": note, "_source": "rules"}


# ---------------------------------------------------------------- 回访

FOLLOWUP_SYSTEM = """你是设备厂家的客服。根据维修记录写一段发给客户的微信回访消息，
包含三个问题：问题是否已解决（已解决/部分解决/未解决）、满意度打分（1-5分）、
如果不满意是哪方面（问题依然存在 / 处理时间过长 / 人员态度与专业度）。
语气亲切专业，120 字以内，不要使用表情符号。只输出消息正文。"""


def followup_script(ticket: dict, repair: dict | None) -> str:
    if settings.ai_online:
        try:
            user = (f"客户：{ticket.get('customer') or ''} {ticket.get('reporter_name') or ''}\n"
                    f"设备编号：{ticket.get('device_no') or ''}\n故障：{ticket.get('phenomenon') or ''}\n"
                    f"处理：{(repair or {}).get('action') or ''}")
            text = llm.chat(FOLLOWUP_SYSTEM, user, temperature=0.4, max_tokens=300).strip()
            if text:
                return text
        except llm.LLMError as exc:
            log.warning("回访话术生成失败：%s", exc)
    who = ticket.get("reporter_name") or ""
    dev = f"编号 {ticket['device_no']} 的设备" if ticket.get("device_no") else "贵司设备"
    return (f"{who}您好，前几天{dev}出现的“{(ticket.get('phenomenon') or '故障')[:30]}”问题已处理完成，"
            "想跟您确认一下：1. 问题现在是否已经解决（已解决/部分解决/未解决）？"
            "2. 对这次服务的满意度打几分（1-5分）？"
            "3. 如有不满意，主要是哪方面：问题依然存在、处理时间过长，还是人员态度与专业度？感谢您的反馈！")


PARSE_REPLY_SYSTEM = f"""从客户对回访消息的回复中提取结果。只输出 JSON：
{{"resolved": "{'/'.join(RESOLVED_OPTIONS)} 之一或null", "score": 1-5整数或null,
"reasons": [从 {DISSATISFY_REASONS} 中选，可多选，满意则为空], "comment": "客户的其他意见或null"}}"""


def parse_followup_reply(reply: str) -> dict:
    if settings.ai_online:
        try:
            data, _ = llm.chat_json(PARSE_REPLY_SYSTEM, f"客户回复：{reply}")
            return _norm_reply(data, reply, "llm")
        except llm.LLMError as exc:
            log.warning("回访回复解析失败，回落规则：%s", exc)
    return _reply_rules(reply)


def _norm_reply(d: dict, reply: str, source: str) -> dict:
    resolved = d.get("resolved") if d.get("resolved") in RESOLVED_OPTIONS else None
    try:
        score = int(d.get("score")) if d.get("score") is not None else None
        score = score if score and 1 <= score <= 5 else None
    except (TypeError, ValueError):
        score = None
    reasons = [r for r in (d.get("reasons") or []) if r in DISSATISFY_REASONS]
    return {"resolved": resolved, "score": score, "reasons": reasons,
            "comment": _clean(d.get("comment")) or reply, "_source": source}


def _reply_rules(reply: str) -> dict:
    t = reply or ""
    if re.search(r"未解决|没解决|没有解决|还是不行|又坏|还有问题|依然|仍然", t):
        resolved = "未解决"
    elif re.search(r"部分|基本|好一些|偶尔", t):
        resolved = "部分解决"
    elif re.search(r"解决了|已解决|好了|正常了|没问题", t):
        resolved = "已解决"
    else:
        resolved = None
    m = re.search(r"([1-5])\s*分", t) or re.search(r"(?<!\d)([1-5])(?!\d)", t)
    score = int(m.group(1)) if m else None
    reasons = []
    if resolved in {"未解决", "部分解决"} or re.search(r"依然|仍然|还是", t):
        reasons.append("问题依然存在")
    if re.search(r"太慢|时间长|等了|拖|久", t):
        reasons.append("处理时间过长")
    if re.search(r"态度|不专业|专业度|不耐烦", t):
        reasons.append("人员态度与专业度")
    return {"resolved": resolved, "score": score, "reasons": reasons, "comment": t, "_source": "rules"}


# ---------------------------------------------------------------- 报修分流（第一步）
#
# 很多客户联系售后只是因为不会操作或操作不当。分流先判断：
#   报修     → 进入报修工单流程（AI 提取 → 工程师确认 → 派工……）
#   操作咨询 → 匹配操作指导，生成回复由客服发给客户，不占用售后工程师
#   其他     → 咨询、催货、闲聊等，由客服处理
# 原则：拿不准就当报修。宁可多进一张工单，也不能把真故障挡在门外。

TRIAGE_CATEGORIES = ["报修", "操作咨询", "其他"]

TRIAGE_SYSTEM = """你是工业自动化设备厂家的售后客服助理。客户发来的消息中，很多只是不会操作或操作不当，
并不是设备故障。你的任务是判断这条消息是否真的需要报修：
- "报修"：设备出现故障、损坏、精度异常、频繁报警、按正确操作仍无法解决的问题；
- "操作咨询"：客户不知道怎么操作、操作步骤不对、参数不会设置，按操作指导就能自己解决；
- "其他"：价格、交期、发票、培训预约、闲聊等与设备使用无关的事项。
规则：
1. 拿不准时一律判为"报修"，不能把真故障挡在门外。
2. 判为"操作咨询"时，从给定的操作指导中选最相关的一条（guide_id），并据此写一段发给客户的回复：
   礼貌、分步骤、简洁，结尾提醒“如果按步骤操作后仍有问题，请回复我们，我们马上安排工程师”。
3. 不要编造操作指导里没有的步骤或参数；没有合适的条目时 guide_id 填 null，reply 写“已转技术人员解答”的过渡回复。
只输出 JSON：
{"category": "报修/操作咨询/其他", "confidence": 0到1, "reason": "一句话说明判断依据",
 "guide_id": "G01等或null", "reply": "发给客户的回复或null"}"""

_FAULT = re.compile(
    r"坏|故障|异响|冒烟|烧|断了|断裂|漏气|漏油|漏液|跳动|超差|超过0|误判|不良|卡料|卡住|停机|停线|停产|"
    r"不转|不动作|不动了|过流|过压|过热|损坏|磨损|松动|精度|偏差|不准|变形|裂|鼓包|异常|"
    r"(报警|报错).{0,6}(频繁|一直|反复|还是|又)|(还是|仍然|依然).{0,4}(不行|报警|不好)|"
    r"(复位|重启).{0,4}(没用|无效|不行|不了)|维修|修一下|上门")
_USAGE = re.compile(
    r"怎么|如何|怎样|咋|在哪|哪里|不会|不知道|教一下|教教|步骤|操作|设置|调用|切换|导出|清零|"
    r"是不是要|需要先|能不能|可不可以|可以.{0,8}吗|什么意思|说明书|手册")
_OTHER = re.compile(r"报价|价格|多少钱|发票|合同|交期|发货|付款|培训|参观|采购|订购|备件价格")


def _match_guide(text: str) -> tuple[dict | None, int]:
    from .guides import load_guides
    best, score = None, 0
    for g in load_guides():
        s = sum(len(k) for k in g["keywords"] if k.lower() in text.lower())
        if s > score:
            best, score = g, s
    return best, score


def _guide_reply(g: dict) -> str:
    return (f"您好，这个问题可以按以下步骤操作：{g['answer']}"
            "如果按步骤操作后仍有问题，请回复我们，我们马上安排工程师处理。")


def triage(text: str = "", transcript: str = "", has_files: bool = False) -> dict:
    """返回 {category, confidence, reason, guide_id, reply, _source}。"""
    full = "\n".join(x for x in (text, transcript) if x).strip()
    if not full:
        return {"category": "报修", "confidence": 0.5, "reason": "只有截图或录音、没有文字，按报修处理由工程师查看",
                "guide_id": None, "reply": None, "_source": "rules"}
    if settings.ai_online:
        try:
            from .guides import load_guides
            guides = "\n".join(f"- {g['id']} {g['title']}（{g['process']}）：{g['answer']}" for g in load_guides())
            user = (f"操作指导：\n{guides}\n\n客户消息：\n{text or '（无）'}\n\n"
                    f"电话录音转写：\n{transcript or '（无）'}\n"
                    f"{'客户还附带了截图/照片。' if has_files else ''}")
            data, raw = llm.chat_json(TRIAGE_SYSTEM, user)
            return _norm_triage(data, "llm")
        except llm.LLMError as exc:
            log.warning("模型分流失败，回落规则：%s", exc)
    return triage_rules(full)


def _norm_triage(d: dict, source: str) -> dict:
    from .guides import guide_by_id
    cat = d.get("category") if d.get("category") in TRIAGE_CATEGORIES else "报修"
    try:
        conf = max(0.0, min(1.0, float(d.get("confidence") or 0.5)))
    except (TypeError, ValueError):
        conf = 0.5
    g = guide_by_id(d.get("guide_id"))
    reply = _clean(d.get("reply"))
    if cat == "操作咨询" and not reply and g:
        reply = _guide_reply(g)
    return {"category": cat, "confidence": conf, "reason": _clean(d.get("reason")) or "",
            "guide_id": g["id"] if g else None, "reply": reply if cat != "报修" else None, "_source": source}


def triage_rules(full: str) -> dict:
    fault_words = [m.group(0) for m in _FAULT.finditer(full)]
    fault = len(fault_words)
    usage = len(list(_USAGE.finditer(full)))
    guide, gscore = _match_guide(full)
    if fault and fault >= usage:
        return {"category": "报修", "confidence": 0.8 if fault >= 2 else 0.65,
                "reason": f"描述了故障现象（{'、'.join(dict.fromkeys(fault_words))[:30]}），需要工程师处理",
                "guide_id": None, "reply": None, "_source": "rules"}
    if usage and guide:
        reason = f"客户在问操作方法，匹配到操作指导「{guide['title']}」"
        if fault:
            reason += "；同时提到了异常，若按步骤仍未解决应转报修"
        return {"category": "操作咨询", "confidence": 0.75 if not fault else 0.55, "reason": reason,
                "guide_id": guide["id"], "reply": _guide_reply(guide), "_source": "rules"}
    if _OTHER.search(full) and not fault:
        return {"category": "其他", "confidence": 0.7, "reason": "与设备使用无关（商务、交期等），由客服或销售处理",
                "guide_id": None, "reply": "您好，收到您的消息，我们已转给对应的同事，会尽快联系您。", "_source": "rules"}
    if usage and not fault:
        return {"category": "操作咨询", "confidence": 0.5, "reason": "客户在问操作方法，但知识库里没有对应的操作指导",
                "guide_id": None, "reply": "您好，收到您的问题，我们正在确认具体操作步骤，稍后由技术人员回复您。",
                "_source": "rules"}
    return {"category": "报修", "confidence": 0.5, "reason": "无法确定是否为操作问题，按报修处理（宁可多进一单，不漏真故障）",
            "guide_id": None, "reply": None, "_source": "rules"}
