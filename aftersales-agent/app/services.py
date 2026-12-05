"""业务逻辑：工单全流程、设备追溯、回访闭环、统计与预警、数据导入。"""
from __future__ import annotations

import csv
import io
import logging
import mimetypes
import re
import uuid
from collections import Counter, defaultdict
from datetime import datetime, timedelta
from difflib import SequenceMatcher
from pathlib import Path

from . import ai, asr, db, search
from .config import settings
from .taxonomy import DISSATISFY_REASONS, RESOLVED_OPTIONS, SEVERITIES, module_of, normalize_part

log = logging.getLogger("aftersales.services")

IMAGE_EXT = {".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp"}


class FlowError(ValueError):
    """业务规则不允许的操作。"""


# ================================================================ 附件

def file_kind(filename: str) -> str:
    ext = Path(filename).suffix.lower()
    if ext in IMAGE_EXT:
        return "image"
    if ext in asr.AUDIO_EXT:
        return "audio"
    if ext in {".pdf", ".doc", ".docx", ".txt", ".eml", ".xlsx", ".xls", ".csv"}:
        return "document"
    return "other"


def save_upload(filename: str, content: bytes) -> dict:
    if len(content) > settings.max_upload_mb * 1024 * 1024:
        raise FlowError(f"文件 {filename} 超过 {settings.max_upload_mb} MB")
    safe = re.sub(r"[^\w.\-一-鿿]", "_", Path(filename).name) or "file"
    month = datetime.now().strftime("%Y%m")
    folder = settings.upload_dir / month
    folder.mkdir(parents=True, exist_ok=True)
    stored = folder / f"{uuid.uuid4().hex[:12]}_{safe}"
    stored.write_bytes(content)
    return {
        "filename": Path(filename).name, "stored_path": str(stored.relative_to(settings.upload_dir)),
        "kind": file_kind(filename), "mime": mimetypes.guess_type(filename)[0], "size": len(content),
    }


def attachment_path(att: dict) -> Path:
    path = (settings.upload_dir / att["stored_path"]).resolve()
    if settings.upload_dir.resolve() not in path.parents:
        raise FlowError("非法路径")
    return path


# ================================================================ 设备追溯

def match_device(conn, device_no: str | None, customer: str | None) -> tuple[dict | None, list[dict]]:
    """编号精确命中 → 自动关联；否则给候选列表由人确认。"""
    if device_no:
        dev = db.row(conn, "SELECT * FROM devices WHERE device_no = ?", (device_no,))
        if dev:
            return dev, []
    cands: list[tuple[float, dict]] = []
    if device_no and len(device_no) >= 4:
        # 编号可能报错一两位：找相似编号
        for d in db.rows(conn, "SELECT * FROM devices WHERE length(device_no) BETWEEN ? AND ?",
                         (len(device_no) - 1, len(device_no) + 1)):
            r = SequenceMatcher(None, device_no, d["device_no"]).ratio()
            if r >= 0.8:
                cands.append((r, d))
    if customer:
        for d in db.rows(conn, "SELECT * FROM devices WHERE customer IS NOT NULL"):
            r = SequenceMatcher(None, customer, d["customer"]).ratio()
            if r >= 0.6 or customer in d["customer"] or d["customer"] in customer:
                cands.append((0.5 + r / 2, d))
    seen, out = set(), []
    for _, d in sorted(cands, key=lambda x: x[0], reverse=True):
        if d["id"] not in seen:
            seen.add(d["id"])
            out.append(d)
    return None, out[:10]


# ================================================================ 工单

def next_code(conn, when: str | None = None) -> str:
    year = (when or db.now())[:4]
    last = db.row(conn, "SELECT code FROM tickets WHERE code LIKE ? ORDER BY code DESC LIMIT 1", (f"SH-{year}-%",))
    seq = int(last["code"].rsplit("-", 1)[1]) + 1 if last else 1
    return f"SH-{year}-{seq:04d}"


def get_ticket(conn, ticket_id: int) -> dict:
    t = db.row(conn, """
        SELECT t.*, d.device_no, d.model, d.process, d.customer AS device_customer, d.delivery_date,
               u.display_name AS assignee_name
        FROM tickets t LEFT JOIN devices d ON d.id = t.device_id
        LEFT JOIN users u ON u.id = t.assignee_id WHERE t.id = ?""", (ticket_id,))
    if not t:
        raise FlowError("工单不存在")
    t["missing"] = db.jload(t["missing_info"], [])
    t["suggestion"] = db.jload(t["ai_suggestion"], None)
    return t


def create_ticket(conn, *, channel: str, text: str = "", files: list[tuple[str, bytes]] | None = None,
                  reporter_name: str = "", reporter_contact: str = "", customer: str = "",
                  reported_at: str | None = None, user_id: int | None = None,
                  source: str = "live") -> int:
    files = files or []
    saved = [save_upload(name, data) for name, data in files if data]

    # ① 录音转写
    transcripts = []
    for att in saved:
        if att["kind"] == "audio" and asr.enabled():
            try:
                transcripts.append(asr.transcribe(settings.upload_dir / att["stored_path"]))
            except asr.ASRError as exc:
                log.warning("转写失败 %s：%s", att["filename"], exc)
                transcripts.append(f"[{att['filename']} 转写失败：{exc}]")
    transcript = "\n".join(transcripts)
    images = [settings.upload_dir / a["stored_path"] for a in saved if a["kind"] == "image"]

    # ② AI 提取（AI 自动）
    ex = ai.extract_ticket(text=text, transcript=transcript, images=images, channel=channel)

    # ③ 设备追溯（编号命中自动关联；否则候选由人确认）
    customer = customer or ex.get("customer") or ""
    device, _cands = match_device(conn, ex.get("device_no"), customer)

    ts = db.now()
    ticket_id = db.insert(conn, "tickets", {
        "code": next_code(conn, reported_at), "source": source, "channel": channel,
        "reporter_name": reporter_name or ex.get("reporter_name"),
        "reporter_contact": reporter_contact, "customer": customer or (device or {}).get("customer"),
        "raw_text": text, "transcript": transcript,
        "device_no_reported": ex.get("device_no"),
        "device_id": device["id"] if device else None, "device_confirmed": 1 if device else 0,
        "phenomenon": ex.get("phenomenon"), "part": ex.get("part"), "part_confirmed": 0,
        "severity": ex.get("severity") or "一般",
        "is_down": None if ex.get("is_down") is None else int(ex["is_down"]),
        "missing_info": db.jdump(ex.get("missing_info") or []),
        "followup_question": ex.get("followup_question"), "ai_summary": ex.get("summary"),
        "ai_raw": db.jdump({"source": ex.get("_source"), "raw": ex.get("_raw"),
                            "part_confidence": ex.get("part_confidence"),
                            "is_repair_request": ex.get("is_repair_request")}),
        "status": "待确认", "created_by": user_id,
        "reported_at": reported_at or ts, "created_at": ts, "updated_at": ts,
    })
    for att in saved:
        db.insert(conn, "attachments", {**att, "ticket_id": ticket_id, "created_at": ts})

    db.log_event(conn, ticket_id, "创建工单", {"渠道": channel, "附件": len(saved)}, user_id)
    db.log_event(conn, ticket_id, "AI提取", {
        "来源": "模型" if ex.get("_source") == "llm" else "规则",
        "设备编号": ex.get("device_no"), "部位": ex.get("part"), "紧急度": ex.get("severity"),
        "是否报修": ex.get("is_repair_request")}, actor_kind="ai")
    if device:
        db.log_event(conn, ticket_id, "AI关联设备", {"设备编号": device["device_no"]}, actor_kind="ai")
    if ex.get("severity") == "停线":
        db.log_event(conn, ticket_id, "自动升级", "识别为停线，已标记最高优先级", actor_kind="ai")

    refresh_suggestion(conn, ticket_id)
    return ticket_id


# ================================================================ 分流

def intake(conn, *, channel: str, text: str = "", files: list[tuple[str, bytes]] | None = None,
           reporter_name: str = "", reporter_contact: str = "", customer: str = "",
           reported_at: str | None = None, user_id: int | None = None,
           force_ticket: bool = False) -> tuple[str, int, dict]:
    """客户来访的第一步：AI 判断是否真的需要报修。

    返回 ("ticket", 工单 id, 分流结果) 或 ("inquiry", 咨询 id, 分流结果)。
    有附件（截图/录音）的消息直接按报修处理，由工程师查看原始材料。
    """
    files = files or []
    if force_ticket:
        tr = {"category": "报修", "confidence": 1.0, "reason": "录入人员指定为报修", "guide_id": None,
              "reply": None, "_source": "manual"}
    elif files:
        tr = {"category": "报修", "confidence": 0.6, "reason": "带有截图或录音，按报修处理由工程师查看",
              "guide_id": None, "reply": None, "_source": "rules"}
    else:
        tr = ai.triage(text=text)
    if tr["category"] == "报修":
        tid = create_ticket(conn, channel=channel, text=text, files=files, reporter_name=reporter_name,
                            reporter_contact=reporter_contact, customer=customer,
                            reported_at=reported_at, user_id=user_id)
        db.log_event(conn, tid, "AI分流", {"结果": "报修", "依据": tr["reason"],
                                          "置信度": round(tr["confidence"], 2)}, actor_kind="ai")
        return "ticket", tid, tr
    iid = create_inquiry(conn, channel=channel, text=text, tr=tr, reporter_name=reporter_name,
                         reporter_contact=reporter_contact, customer=customer,
                         reported_at=reported_at, user_id=user_id)
    return "inquiry", iid, tr


def next_inquiry_code(conn, when: str | None = None) -> str:
    year = (when or db.now())[:4]
    n = db.row(conn, "SELECT COUNT(*) n FROM inquiries WHERE code LIKE ?", (f"ZX-{year}-%",))["n"]
    return f"ZX-{year}-{n + 1:04d}"


def create_inquiry(conn, *, channel: str, text: str, tr: dict, reporter_name: str = "",
                   reporter_contact: str = "", customer: str = "", reported_at: str | None = None,
                   user_id: int | None = None, status: str = "待回复", replied_at: str | None = None) -> int:
    ts = db.now()
    return db.insert(conn, "inquiries", {
        "code": next_inquiry_code(conn, reported_at), "channel": channel, "customer": customer,
        "reporter_name": reporter_name, "reporter_contact": reporter_contact, "raw_text": text,
        "category": tr["category"], "confidence": tr.get("confidence"), "reason": tr.get("reason"),
        "guide_id": tr.get("guide_id"), "reply": tr.get("reply"), "ai_source": tr.get("_source"),
        "status": status, "created_by": user_id, "reported_at": reported_at or ts,
        "replied_at": replied_at, "replied_by": user_id if replied_at else None, "created_at": ts,
    })


def get_inquiry(conn, iid: int) -> dict:
    q = db.row(conn, """SELECT q.*, u.display_name AS creator, r.display_name AS replier, t.code AS ticket_code
                        FROM inquiries q LEFT JOIN users u ON u.id = q.created_by
                        LEFT JOIN users r ON r.id = q.replied_by
                        LEFT JOIN tickets t ON t.id = q.ticket_id WHERE q.id = ?""", (iid,))
    if not q:
        raise FlowError("咨询记录不存在")
    return q


def reply_inquiry(conn, iid: int, user_id: int, reply: str) -> None:
    q = get_inquiry(conn, iid)
    if q["status"] == "已转报修":
        raise FlowError("已转为报修工单")
    db.update(conn, "inquiries", iid, {"reply": reply.strip() or q["reply"], "status": "已回复",
                                       "replied_by": user_id, "replied_at": db.now()})


def convert_inquiry(conn, iid: int, user_id: int, extra: str = "") -> int:
    """客服判断需要报修，或客户按指导操作后仍未解决 → 转为报修工单（人可推翻 AI）。"""
    q = get_inquiry(conn, iid)
    if q["status"] == "已转报修":
        return q["ticket_id"]
    text = q["raw_text"] or ""
    if extra.strip():
        text += f"\n（客户补充：{extra.strip()}）"
    tid = create_ticket(conn, channel=q["channel"], text=text, reporter_name=q["reporter_name"] or "",
                        reporter_contact=q["reporter_contact"] or "", customer=q["customer"] or "",
                        user_id=user_id)
    db.update(conn, "inquiries", iid, {"status": "已转报修", "ticket_id": tid})
    db.log_event(conn, tid, "由咨询转报修", {"咨询单": q["code"], "AI原判断": q["category"],
                                         "客户补充": extra.strip() or None}, user_id)
    db.log_event(conn, None, "AI纠正分流", {"咨询单": q["code"], "原判断": q["category"]}, user_id)
    return tid


def triage_stats(conn) -> dict:
    qs = db.rows(conn, "SELECT category, status FROM inquiries")
    tickets = db.row(conn, "SELECT COUNT(*) n FROM tickets WHERE source = 'live' OR source = 'history'")["n"]
    filtered = sum(1 for q in qs if q["status"] != "已转报修")
    converted = sum(1 for q in qs if q["status"] == "已转报修")
    total = tickets + filtered
    by_cat = Counter(q["category"] for q in qs if q["status"] != "已转报修")
    guides = Counter(r["guide_id"] for r in db.rows(conn, "SELECT guide_id FROM inquiries WHERE guide_id IS NOT NULL AND status != '已转报修'"))
    from .guides import guide_by_id
    top = [((guide_by_id(g) or {}).get("title", g), n) for g, n in guides.most_common(6)]
    return {"total_contacts": total, "filtered": filtered, "converted": converted,
            "filter_rate": filtered / total if total else None,
            "misjudge_rate": converted / len(qs) if qs else None,
            "pending": sum(1 for q in qs if q["status"] == "待回复"),
            "by_category": by_cat.most_common(), "top_guides": top}


def refresh_suggestion(conn, ticket_id: int) -> None:
    """④ 相似案例检索 + 排查建议（AI 建议，供工程师参考）。"""
    t = get_ticket(conn, ticket_id)
    sims = search.similar_cases(conn, t, k=5, exclude_ticket=ticket_id)
    sug = ai.suggest_directions(t, sims)
    sug["cases"] = [{k: c.get(k) for k in ("id", "code", "phenomenon", "part", "cause", "action", "model", "score", "count")}
                    for c in sims]
    db.update(conn, "tickets", ticket_id, {"ai_suggestion": db.jdump(sug), "updated_at": db.now()})


def confirm_ticket(conn, ticket_id: int, user_id: int, *, device_id: int | None, part: str | None,
                   severity: str, phenomenon: str, is_down: int | None, customer: str = "",
                   assignee_id: int | None = None) -> None:
    """工程师确认 AI 的提取结果。每处修改都记为一条「AI 纠正」样本。"""
    t = get_ticket(conn, ticket_id)
    if t["status"] not in {"待确认", "待派工"}:
        raise FlowError("工单已在处理，不能再修改基础信息")
    if severity not in SEVERITIES:
        raise FlowError("紧急度不合法")
    part = normalize_part(part) if part else None
    if not part:
        raise FlowError("请选择问题部位")
    if not device_id:
        raise FlowError("请关联设备（设备编号）")
    if not db.row(conn, "SELECT id FROM devices WHERE id = ?", (device_id,)):
        raise FlowError("设备不存在")

    corrections = {}
    for field, new in (("device_id", device_id), ("part", part), ("severity", severity), ("is_down", is_down)):
        if t[field] != new and t[field] is not None:
            corrections[field] = {"AI": t[field], "人工": new}
    if corrections:
        db.log_event(conn, ticket_id, "AI纠正", corrections, user_id)

    data = {"device_id": device_id, "device_confirmed": 1, "part": part, "part_confirmed": 1,
            "severity": severity, "phenomenon": phenomenon.strip() or t["phenomenon"],
            "is_down": is_down, "status": "待派工", "updated_at": db.now()}
    if customer:
        data["customer"] = customer
    db.update(conn, "tickets", ticket_id, data)
    db.log_event(conn, ticket_id, "确认工单", {"部位": part, "紧急度": severity}, user_id)
    if t["part"] != part:
        refresh_suggestion(conn, ticket_id)
    if assignee_id:
        assign_ticket(conn, ticket_id, user_id, assignee_id)


def suggest_assignee(conn, ticket: dict) -> dict | None:
    """⑤ 派工建议：优先处理过同部位问题、且手上未结工单少的售后工程师。"""
    engineers = db.rows(conn, "SELECT id, display_name FROM users WHERE role IN ('aftersales','admin') AND active = 1")
    if not engineers:
        return None
    module = module_of(ticket.get("part"))
    best, best_score = None, -1e9
    for e in engineers:
        load = db.row(conn, "SELECT COUNT(*) n FROM tickets WHERE assignee_id = ? AND status = '处理中'", (e["id"],))["n"]
        exp = db.row(conn, """SELECT COUNT(*) n FROM repairs r JOIN tickets t ON t.id = r.ticket_id
                              WHERE r.engineer_id = ? AND t.part LIKE ?""", (e["id"], f"{module}/%"))["n"] if module else 0
        score = exp * 1.0 - load * 1.5
        if score > best_score:
            best, best_score = {**e, "load": load, "experience": exp}, score
    return best


def assign_ticket(conn, ticket_id: int, user_id: int, assignee_id: int) -> None:
    t = get_ticket(conn, ticket_id)
    if t["status"] not in {"待派工", "处理中"}:
        raise FlowError("请先确认工单信息")
    who = db.row(conn, "SELECT display_name FROM users WHERE id = ? AND active = 1", (assignee_id,))
    if not who:
        raise FlowError("处理人不存在")
    db.update(conn, "tickets", ticket_id, {"assignee_id": assignee_id, "status": "处理中",
                                            "assigned_at": t["assigned_at"] or db.now(), "updated_at": db.now()})
    db.log_event(conn, ticket_id, "派工", {"处理人": who["display_name"]}, user_id)


def add_repair(conn, ticket_id: int, user_id: int, *, cause: str, action: str,
               parts_replaced: str = "", hours: float | None = None, onsite: bool = False) -> None:
    """⑥ 维修方案由工程师决定并记录。"""
    t = get_ticket(conn, ticket_id)
    if t["status"] != "处理中":
        raise FlowError("工单不在处理中，不能填写维修记录")
    if not cause.strip() or not action.strip():
        raise FlowError("请填写实际原因和处理方式")
    db.insert(conn, "repairs", {"ticket_id": ticket_id, "cause": cause.strip(), "action": action.strip(),
                                "parts_replaced": parts_replaced.strip(), "hours": hours,
                                "onsite": 1 if onsite else 0, "engineer_id": user_id, "created_at": db.now()})
    db.update(conn, "tickets", ticket_id, {"status": "待回访", "repaired_at": db.now(), "updated_at": db.now()})
    db.log_event(conn, ticket_id, "完成维修", {"原因": cause[:40], "上门": bool(onsite)}, user_id)


def add_followup(conn, ticket_id: int, user_id: int | None, *, resolved: str, score: int | None,
                 reasons: list[str], comment: str = "", partial_decision: str = "reopen") -> str:
    """⑦⑧ 回访与闭环判断。返回结果状态。
    - 未解决 / 原因含"问题依然存在" → 自动重开，回到待确认，紧急度升一级（AI 自动）
    - 已解决 → 关单
    - 部分解决 → 由回访人决定关单还是重开（AI 建议重开）
    - 涉及人员态度与专业度 → 记录并提醒售后负责人
    """
    t = get_ticket(conn, ticket_id)
    if t["status"] != "待回访":
        raise FlowError("工单不在待回访状态")
    if resolved not in RESOLVED_OPTIONS:
        raise FlowError("请选择是否解决")
    reasons = [r for r in reasons if r in DISSATISFY_REASONS]
    if score is not None and not 1 <= score <= 5:
        raise FlowError("满意度应为 1-5 分")
    db.insert(conn, "followups", {"ticket_id": ticket_id, "resolved": resolved, "score": score,
                                  "reasons": db.jdump(reasons), "comment": comment,
                                  "created_by": user_id, "created_at": db.now()})
    db.log_event(conn, ticket_id, "回访", {"结果": resolved, "满意度": score, "不满意": reasons}, user_id)

    reopen = resolved == "未解决" or "问题依然存在" in reasons or \
        (resolved == "部分解决" and partial_decision != "close")
    if "人员态度与专业度" in reasons:
        db.log_event(conn, ticket_id, "服务投诉提醒", "客户对人员态度或专业度不满意，已提醒售后负责人", actor_kind="system")
    if reopen:
        sev_idx = min(SEVERITIES.index(t["severity"]) + 1, len(SEVERITIES) - 1)
        db.update(conn, "tickets", ticket_id, {
            "status": "待确认", "reopen_count": t["reopen_count"] + 1, "severity": SEVERITIES[sev_idx],
            "repaired_at": None, "updated_at": db.now()})
        db.log_event(conn, ticket_id, "自动重开", f"回访{resolved}，回到报修环节，紧急度升为{SEVERITIES[sev_idx]}",
                     actor_kind="ai" if resolved == "未解决" else "user", actor_id=None if resolved == "未解决" else user_id)
        return "reopened"
    db.update(conn, "tickets", ticket_id, {"status": "已关闭", "closed_at": db.now(), "updated_at": db.now()})
    db.log_event(conn, ticket_id, "关闭工单", None, user_id)
    return "closed"


# ================================================================ 统计与共性预警

def _days(a: str | None, b: str | None) -> float | None:
    if not a or not b:
        return None
    fmt = "%Y-%m-%d %H:%M:%S"
    try:
        return (datetime.strptime(b[:19], fmt) - datetime.strptime(a[:19], fmt)).total_seconds() / 86400
    except ValueError:
        return None


def common_issue_alerts(conn) -> list[dict]:
    """⑨ 共性问题发现：同型号 + 同部位在时间窗内反复出现。设计是否改进由人决定。"""
    since = (datetime.now() - timedelta(days=settings.alert_window_days)).strftime("%Y-%m-%d")
    data = db.rows(conn, """
        SELECT d.model, t.part, COUNT(*) n, COUNT(DISTINCT t.device_id) devices,
               GROUP_CONCAT(t.code, '、') codes, MAX(t.reported_at) last_at
        FROM tickets t JOIN devices d ON d.id = t.device_id
        WHERE t.part IS NOT NULL AND t.part_confirmed = 1 AND t.reported_at >= ?
        GROUP BY d.model, t.part HAVING COUNT(*) >= ?
        ORDER BY n DESC""", (since, settings.alert_threshold))
    for a in data:
        causes = db.rows(conn, """
            SELECT r.cause, COUNT(*) n FROM repairs r JOIN tickets t ON t.id = r.ticket_id
            JOIN devices d ON d.id = t.device_id
            WHERE d.model = ? AND t.part = ? AND t.reported_at >= ?
            GROUP BY r.cause ORDER BY n DESC LIMIT 3""", (a["model"], a["part"], since))
        a["top_causes"] = causes
        a["model_total"] = db.row(conn, "SELECT COUNT(*) n FROM devices WHERE model = ?", (a["model"],))["n"]
    return data


def dashboard(conn) -> dict:
    tickets = db.rows(conn, """SELECT t.*, d.model FROM tickets t LEFT JOIN devices d ON d.id = t.device_id""")
    live = [t for t in tickets]
    closed = [t for t in live if t["status"] == "已关闭"]
    status_counts = Counter(t["status"] for t in live)

    first_fix = None
    if closed:
        first_fix = sum(1 for t in closed if t["reopen_count"] == 0) / len(closed)
    durations = [d for d in (_days(t["reported_at"], t["closed_at"]) for t in closed) if d is not None]
    response = [d for d in (_days(t["reported_at"], t["assigned_at"]) for t in live) if d is not None]

    fus = db.rows(conn, "SELECT * FROM followups")
    scores = [f["score"] for f in fus if f["score"]]
    reason_counts = Counter(r for f in fus for r in db.jload(f["reasons"], []))

    by_module = Counter(module_of(t["part"]) or "未确定" for t in live)
    by_part = Counter(t["part"] for t in live if t["part"])
    by_model = Counter(t["model"] or "未关联设备" for t in live)

    months = []
    today = datetime.now().replace(day=1)
    for i in range(11, -1, -1):
        y, m = today.year, today.month - i
        while m <= 0:
            y, m = y - 1, m + 12
        months.append(f"{y}-{m:02d}")
    per_month = Counter(t["reported_at"][:7] for t in live)

    overdue_cut = (datetime.now() - timedelta(days=settings.followup_after_days)).strftime("%Y-%m-%d %H:%M:%S")
    due_followups = db.rows(conn, """SELECT id, code, customer, repaired_at FROM tickets
                                     WHERE status = '待回访' AND repaired_at <= ? ORDER BY repaired_at""", (overdue_cut,))
    complaints = db.rows(conn, """SELECT e.created_at, t.id, t.code, t.customer FROM events e
                                  JOIN tickets t ON t.id = e.ticket_id WHERE e.action = '服务投诉提醒'
                                  ORDER BY e.id DESC LIMIT 10""")
    corrections = db.row(conn, "SELECT COUNT(*) n FROM events WHERE action = 'AI纠正'")["n"]
    confirmed = db.row(conn, "SELECT COUNT(*) n FROM events WHERE action = '确认工单'")["n"]

    return {
        "total": len(live), "open": len(live) - len(closed), "closed": len(closed),
        "status_counts": status_counts,
        "first_fix_rate": first_fix,
        "avg_close_days": sum(durations) / len(durations) if durations else None,
        "avg_response_hours": sum(response) / len(response) * 24 if response else None,
        "avg_score": sum(scores) / len(scores) if scores else None,
        "followup_count": len(fus),
        "reason_counts": [(r, reason_counts.get(r, 0)) for r in DISSATISFY_REASONS],
        "by_module": by_module.most_common(),
        "by_part": by_part.most_common(10),
        "by_model": by_model.most_common(10),
        "months": [(m, per_month.get(m, 0)) for m in months],
        "alerts": common_issue_alerts(conn),
        "due_followups": due_followups,
        "complaints": complaints,
        "ai_accuracy": (1 - corrections / confirmed) if confirmed else None,
        "devices": db.row(conn, "SELECT COUNT(*) n FROM devices")["n"],
        "triage": triage_stats(conn),
    }


# ================================================================ 导入

DEVICE_COLUMNS = {
    "device_no": ["设备编号", "编号", "铭牌编号", "机号", "序列号", "device_no", "SN"],
    "customer": ["客户", "客户名称", "客户名", "customer"],
    "model": ["型号", "设备型号", "机型", "model"],
    "process": ["工序", "设备类型", "类型", "process"],
    "project": ["项目", "项目名称", "订单", "project"],
    "delivery_date": ["交付日期", "发货日期", "验收日期", "delivery_date"],
    "location": ["地点", "安装地点", "地址", "location"],
    "notes": ["备注", "notes"],
}

HISTORY_COLUMNS = {
    "reported_at": ["报修日期", "日期", "报修时间", "时间"],
    "device_no": ["设备编号", "编号", "机号"],
    "customer": ["客户", "客户名称"],
    "channel": ["渠道", "报修渠道"],
    "phenomenon": ["故障现象", "现象", "问题描述", "问题"],
    "part": ["问题部位", "部位", "故障部位"],
    "cause": ["原因", "故障原因", "实际原因"],
    "action": ["处理", "处理方式", "维修措施", "解决方法"],
    "parts_replaced": ["更换备件", "备件", "更换配件"],
    "hours": ["耗时", "工时"],
    "resolved": ["是否解决", "结果"],
}


def read_table(filename: str, content: bytes) -> list[dict]:
    """读取 CSV 或 Excel，返回 [{表头: 值}]。"""
    suffix = Path(filename).suffix.lower()
    if suffix in {".xlsx", ".xlsm"}:
        from openpyxl import load_workbook
        wb = load_workbook(io.BytesIO(content), read_only=True, data_only=True)
        ws = wb.active
        it = ws.iter_rows(values_only=True)
        header = [str(h).strip() if h is not None else "" for h in next(it, [])]
        out = []
        for r in it:
            if r and any(v not in (None, "") for v in r):
                out.append({header[i]: r[i] for i in range(min(len(header), len(r))) if header[i]})
        return out
    if suffix == ".csv":
        for enc in ("utf-8-sig", "gbk"):
            try:
                text = content.decode(enc)
                break
            except UnicodeDecodeError:
                continue
        else:
            raise FlowError("无法识别 CSV 编码，请另存为 UTF-8")
        return [dict(r) for r in csv.DictReader(io.StringIO(text))]
    raise FlowError("只支持 .xlsx 或 .csv")


def _pick(record: dict, names: list[str]):
    for n in names:
        for k, v in record.items():
            if k and k.strip().lower() == n.lower() and v not in (None, ""):
                return v
    return None


def _date(v) -> str | None:
    if v is None or v == "":
        return None
    if isinstance(v, datetime):
        return v.strftime("%Y-%m-%d %H:%M:%S")
    s = str(v).strip().replace("/", "-").replace(".", "-")
    m = re.match(r"(\d{4})-(\d{1,2})-(\d{1,2})", s) or re.match(r"(\d{4})年(\d{1,2})月(\d{1,2})", s)
    if m:
        return f"{int(m.group(1)):04d}-{int(m.group(2)):02d}-{int(m.group(3)):02d} 00:00:00"
    return None


def import_devices(conn, records: list[dict]) -> dict:
    added = updated = skipped = 0
    for rec in records:
        no = _pick(rec, DEVICE_COLUMNS["device_no"])
        if no is None:
            skipped += 1
            continue
        no = str(no).strip()
        if no.endswith(".0"):
            no = no[:-2]
        data = {k: (str(v).strip() if v is not None else None)
                for k in DEVICE_COLUMNS if k != "device_no" for v in [_pick(rec, DEVICE_COLUMNS[k])]}
        if data.get("delivery_date"):
            data["delivery_date"] = (_date(data["delivery_date"]) or data["delivery_date"])[:10]
        existing = db.row(conn, "SELECT id FROM devices WHERE device_no = ?", (no,))
        if existing:
            db.update(conn, "devices", existing["id"], {k: v for k, v in data.items() if v})
            updated += 1
        else:
            db.insert(conn, "devices", {"device_no": no, **data, "created_at": db.now()})
            added += 1
    return {"added": added, "updated": updated, "skipped": skipped}


def import_history_table(conn, records: list[dict], user_id: int | None) -> dict:
    """历史维修记录表（Excel/CSV）→ 已关闭的历史工单 + 维修记录，用于案例检索和统计。"""
    added = skipped = 0
    for rec in records:
        phen = _pick(rec, HISTORY_COLUMNS["phenomenon"])
        cause = _pick(rec, HISTORY_COLUMNS["cause"])
        action = _pick(rec, HISTORY_COLUMNS["action"])
        if not phen:
            skipped += 1
            continue
        no = _pick(rec, HISTORY_COLUMNS["device_no"])
        no = str(no).strip().removesuffix(".0") if no is not None else None
        customer = str(_pick(rec, HISTORY_COLUMNS["customer"]) or "").strip()
        device, _ = match_device(conn, no, None)
        part_raw = _pick(rec, HISTORY_COLUMNS["part"])
        part = normalize_part(str(part_raw)) if part_raw else None
        if not part:
            part = ai.extract_rules(str(phen) + " " + str(cause or "")).get("part")
        when = _date(_pick(rec, HISTORY_COLUMNS["reported_at"])) or db.now()
        resolved_raw = str(_pick(rec, HISTORY_COLUMNS["resolved"]) or "")
        closed = not re.search(r"未解决|否|没", resolved_raw)
        ts = db.now()
        tid = db.insert(conn, "tickets", {
            "code": next_code(conn, when), "source": "history",
            "channel": str(_pick(rec, HISTORY_COLUMNS["channel"]) or "其他"),
            "customer": customer or (device or {}).get("customer"), "raw_text": str(phen),
            "device_no_reported": no, "device_id": device["id"] if device else None,
            "device_confirmed": 1 if device else 0, "phenomenon": str(phen)[:200],
            "part": part, "part_confirmed": 1 if part else 0, "severity": "一般",
            "missing_info": "[]", "status": "已关闭" if (cause and closed) else "待确认",
            "created_by": user_id, "reported_at": when, "closed_at": when if (cause and closed) else None,
            "created_at": ts, "updated_at": ts,
        })
        if cause or action:
            hours = _pick(rec, HISTORY_COLUMNS["hours"])
            try:
                hours = float(hours) if hours not in (None, "") else None
            except (TypeError, ValueError):
                hours = None
            db.insert(conn, "repairs", {"ticket_id": tid, "cause": str(cause or "未记录"),
                                        "action": str(action or "未记录"),
                                        "parts_replaced": str(_pick(rec, HISTORY_COLUMNS["parts_replaced"]) or ""),
                                        "hours": hours, "onsite": 0, "engineer_id": None, "created_at": when})
        db.log_event(conn, tid, "历史补录", {"设备编号": no}, user_id)
        added += 1
    return {"added": added, "skipped": skipped}


def device_detail(conn, device_id: int) -> dict:
    dev = db.row(conn, "SELECT * FROM devices WHERE id = ?", (device_id,))
    if not dev:
        raise FlowError("设备不存在")
    dev["tickets"] = db.rows(conn, """
        SELECT t.id, t.code, t.status, t.part, t.phenomenon, t.reported_at, t.reopen_count,
               (SELECT cause FROM repairs WHERE ticket_id = t.id ORDER BY id DESC LIMIT 1) cause
        FROM tickets t WHERE t.device_id = ? ORDER BY t.reported_at DESC""", (device_id,))
    return dev


def export_corrections(conn) -> str:
    """导出 AI 纠正样本（CSV），用于后续调整提示词或微调本地模型。"""
    data = db.rows(conn, """
        SELECT e.created_at, t.code, t.channel, t.raw_text, t.transcript, e.detail
        FROM events e JOIN tickets t ON t.id = e.ticket_id
        WHERE e.action = 'AI纠正' ORDER BY e.id""")
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["时间", "工单号", "渠道", "客户原文", "录音转写", "修正内容"])
    for r in data:
        w.writerow([r["created_at"], r["code"], r["channel"], r["raw_text"], r["transcript"], r["detail"]])
    return "﻿" + buf.getvalue()


def group_by(items, key):
    out = defaultdict(list)
    for it in items:
        out[key(it)].append(it)
    return out
