"""网页入口（FastAPI）。启动：uvicorn app.main:app --host 0.0.0.0 --port 8000"""
from __future__ import annotations

import logging
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import quote

from fastapi import FastAPI, File, Form, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.middleware.sessions import SessionMiddleware

from . import ai, asr, auth, db, llm, services
from .config import settings
from .taxonomy import (CHANNELS, DISSATISFY_REASONS, RESOLVED_OPTIONS, ROLES, SEVERITIES, STATUSES,
                       load_parts)

logging.basicConfig(level=logging.DEBUG if settings.debug else logging.INFO,
                    format="%(asctime)s %(levelname)s %(name)s: %(message)s")

HERE = Path(__file__).parent


@asynccontextmanager
async def lifespan(_app):
    db.init_db()
    yield


app = FastAPI(title=settings.app_name, docs_url=None, redoc_url=None, lifespan=lifespan)
app.add_middleware(SessionMiddleware, secret_key=settings.secret_key, max_age=14 * 24 * 3600,
                   same_site="lax")
app.mount("/static", StaticFiles(directory=HERE / "static"), name="static")
templates = Jinja2Templates(directory=HERE / "templates")
templates.env.globals.update(app_name=settings.app_name, ROLES=ROLES, settings=settings)
templates.env.filters["jload"] = lambda v, d=None: db.jload(v, d)

STAFF = {"admin", "aftersales"}          # 可确认、派工、维修
FOLLOWUP_ROLES = {"admin", "aftersales", "sales"}


# ---------------------------------------------------------------- 工具函数

class NeedLogin(Exception):
    pass


class Forbidden(Exception):
    pass


@app.exception_handler(NeedLogin)
async def _need_login(request: Request, exc: NeedLogin):
    return RedirectResponse(f"/login?next={quote(str(request.url.path))}", status_code=303)


@app.exception_handler(Forbidden)
async def _forbidden(request: Request, exc: Forbidden):
    flash(request, "你的账号没有这个操作的权限", "error")
    return RedirectResponse(request.headers.get("referer") or "/", status_code=303)


def user_of(request: Request, roles: set[str] | None = None) -> dict:
    user = auth.current_user(request)
    if not user:
        raise NeedLogin()
    if roles and user["role"] not in roles:
        raise Forbidden()
    return user


def flash(request: Request, msg: str, kind: str = "ok") -> None:
    request.session.setdefault("flash", []).append([kind, msg])


def render(request: Request, name: str, user: dict | None = None, **ctx) -> HTMLResponse:
    messages = request.session.pop("flash", [])
    return templates.TemplateResponse(request, name, {"user": user, "messages": messages,
                                                      "path": request.url.path, **ctx})


def back(url: str) -> RedirectResponse:
    return RedirectResponse(url, status_code=303)


async def read_files(files: list[UploadFile] | None) -> list[tuple[str, bytes]]:
    out = []
    for f in files or []:
        if f and f.filename:
            out.append((f.filename, await f.read()))
    return out


# ---------------------------------------------------------------- 登录

@app.get("/login", response_class=HTMLResponse)
def login_page(request: Request, next: str = "/"):
    return render(request, "login.html", next=next)


@app.post("/login")
def login(request: Request, username: str = Form(...), password: str = Form(...), next: str = Form("/")):
    with db.session() as conn:
        user = auth.authenticate(conn, username.strip(), password)
    if not user:
        flash(request, "用户名或密码错误", "error")
        return back(f"/login?next={quote(next)}")
    request.session["uid"] = user["id"]
    return back(next if next.startswith("/") and not next.startswith("//") else "/")


@app.get("/logout")
def logout(request: Request):
    request.session.clear()
    return back("/login")


@app.get("/healthz")
def healthz():
    return {"ok": True}


# ---------------------------------------------------------------- 工作台

@app.get("/", response_class=HTMLResponse)
def home(request: Request):
    user = user_of(request)
    with db.session() as conn:
        mine = db.rows(conn, """SELECT t.*, d.device_no FROM tickets t LEFT JOIN devices d ON d.id = t.device_id
                                WHERE t.assignee_id = ? AND t.status = '处理中' ORDER BY t.severity = '停线' DESC,
                                t.reported_at""", (user["id"],))
        to_confirm = db.rows(conn, """SELECT t.*, d.device_no FROM tickets t LEFT JOIN devices d ON d.id = t.device_id
                                      WHERE t.status = '待确认' ORDER BY t.severity = '停线' DESC,
                                      t.severity = '紧急' DESC, t.reported_at""")
        to_assign = db.rows(conn, """SELECT t.*, d.device_no FROM tickets t LEFT JOIN devices d ON d.id = t.device_id
                                     WHERE t.status = '待派工' ORDER BY t.reported_at""")
        stats = services.dashboard(conn)
        inquiries = db.rows(conn, "SELECT * FROM inquiries WHERE status = '待回复' ORDER BY reported_at DESC LIMIT 10")
    return render(request, "home.html", user, mine=mine, to_confirm=to_confirm, to_assign=to_assign, stats=stats,
                  inquiries=inquiries)


# ---------------------------------------------------------------- 工单

@app.get("/tickets", response_class=HTMLResponse)
def ticket_list(request: Request, status: str = "", q: str = "", source: str = ""):
    user = user_of(request)
    sql = """SELECT t.*, d.device_no, d.model, u.display_name assignee_name FROM tickets t
             LEFT JOIN devices d ON d.id = t.device_id LEFT JOIN users u ON u.id = t.assignee_id WHERE 1=1"""
    params: list = []
    if status in STATUSES:
        sql += " AND t.status = ?"
        params.append(status)
    if source in {"live", "history"}:
        sql += " AND t.source = ?"
        params.append(source)
    if q.strip():
        like = f"%{q.strip()}%"
        sql += """ AND (t.code LIKE ? OR t.customer LIKE ? OR t.phenomenon LIKE ? OR d.device_no LIKE ?
                   OR t.device_no_reported LIKE ? OR t.part LIKE ? OR t.raw_text LIKE ?)"""
        params += [like] * 7
    sql += " ORDER BY t.reported_at DESC LIMIT 500"
    with db.session() as conn:
        items = db.rows(conn, sql, params)
    return render(request, "tickets.html", user, items=items, status=status, q=q, source=source,
                  STATUSES=STATUSES)


@app.get("/tickets/new", response_class=HTMLResponse)
def ticket_new_page(request: Request):
    user = user_of(request)
    return render(request, "ticket_new.html", user, CHANNELS=CHANNELS, asr_on=asr.enabled())


@app.post("/tickets/new")
async def ticket_new(request: Request, channel: str = Form(...), text: str = Form(""),
                     reporter_name: str = Form(""), reporter_contact: str = Form(""),
                     customer: str = Form(""), reported_at: str = Form(""), force_ticket: str = Form(""),
                     files: list[UploadFile] = File(default=[])):
    user = user_of(request)
    data = await read_files(files)
    if not text.strip() and not data:
        flash(request, "请填写客户消息或上传截图/录音", "error")
        return back("/tickets/new")
    when = services._date(reported_at) if reported_at else None
    try:
        with db.session() as conn:
            kind, rid, tr = services.intake(conn, channel=channel if channel in CHANNELS else "其他",
                                            text=text.strip(), files=data, reporter_name=reporter_name.strip(),
                                            reporter_contact=reporter_contact.strip(), customer=customer.strip(),
                                            reported_at=when, user_id=user["id"], force_ticket=bool(force_ticket))
    except services.FlowError as exc:
        flash(request, str(exc), "error")
        return back("/tickets/new")
    if kind == "inquiry":
        flash(request, f"AI 判断为「{tr['category']}」，不需要报修，已生成回复话术。请核对后发给客户；如判断有误可一键转报修。")
        return back(f"/inquiries/{rid}")
    flash(request, "AI 判断需要报修，已创建工单并完成信息提取，请核对后确认")
    return back(f"/tickets/{rid}")


# ---------------------------------------------------------------- 咨询（分流后不需要报修的消息）

@app.get("/inquiries", response_class=HTMLResponse)
def inquiries_page(request: Request, status: str = ""):
    user = user_of(request)
    sql = "SELECT * FROM inquiries"
    params: list = []
    if status:
        sql += " WHERE status = ?"
        params.append(status)
    sql += " ORDER BY status = '待回复' DESC, reported_at DESC LIMIT 500"
    with db.session() as conn:
        items = db.rows(conn, sql, params)
        stats = services.triage_stats(conn)
    return render(request, "inquiries.html", user, items=items, status=status, stats=stats)


@app.get("/inquiries/{iid}", response_class=HTMLResponse)
def inquiry_detail(request: Request, iid: int):
    from .guides import guide_by_id
    user = user_of(request)
    with db.session() as conn:
        try:
            q = services.get_inquiry(conn, iid)
        except services.FlowError:
            flash(request, "咨询记录不存在", "error")
            return back("/inquiries")
    return render(request, "inquiry_detail.html", user, q=q, guide=guide_by_id(q["guide_id"]))


@app.post("/inquiries/{iid}/reply")
def inquiry_reply(request: Request, iid: int, reply: str = Form("")):
    user = user_of(request)
    try:
        with db.session() as conn:
            services.reply_inquiry(conn, iid, user["id"], reply)
    except services.FlowError as exc:
        flash(request, str(exc), "error")
        return back(f"/inquiries/{iid}")
    flash(request, "已记录为已回复，没有占用售后工程师")
    return back(f"/inquiries/{iid}")


@app.post("/inquiries/{iid}/convert")
def inquiry_convert(request: Request, iid: int, extra: str = Form("")):
    user = user_of(request)
    with db.session() as conn:
        tid = services.convert_inquiry(conn, iid, user["id"], extra)
    flash(request, "已转为报修工单，AI 已完成信息提取，请核对后确认")
    return back(f"/tickets/{tid}")


@app.get("/tickets/{tid}", response_class=HTMLResponse)
def ticket_detail(request: Request, tid: int):
    user = user_of(request)
    with db.session() as conn:
        try:
            t = services.get_ticket(conn, tid)
        except services.FlowError:
            flash(request, "工单不存在", "error")
            return back("/tickets")
        _, candidates = services.match_device(conn, t["device_no_reported"], t["customer"]) \
            if not t["device_id"] else (None, [])
        atts = db.rows(conn, "SELECT * FROM attachments WHERE ticket_id = ? ORDER BY id", (tid,))
        repairs = db.rows(conn, """SELECT r.*, u.display_name engineer FROM repairs r
                                   LEFT JOIN users u ON u.id = r.engineer_id WHERE ticket_id = ? ORDER BY r.id""", (tid,))
        followups = db.rows(conn, "SELECT * FROM followups WHERE ticket_id = ? ORDER BY id", (tid,))
        events = db.rows(conn, """SELECT e.*, u.display_name actor FROM events e LEFT JOIN users u ON u.id = e.actor_id
                                  WHERE ticket_id = ? ORDER BY e.id""", (tid,))
        engineers = db.rows(conn, "SELECT id, display_name, role FROM users WHERE active = 1 AND role IN ('aftersales','admin') ORDER BY display_name")
        suggested = services.suggest_assignee(conn, t) if t["status"] in {"待确认", "待派工"} else None
        script = next((e["detail"] for e in reversed(events) if e["action"] == "AI回访话术"), None)
    prefill = request.session.pop(f"prefill_{tid}", None)
    return render(request, "ticket_detail.html", user, t=t, atts=atts, repairs=repairs, followups=followups,
                  events=events, candidates=candidates, engineers=engineers, suggested=suggested,
                  parts=load_parts(), SEVERITIES=SEVERITIES, RESOLVED=RESOLVED_OPTIONS,
                  REASONS=DISSATISFY_REASONS, script=script, prefill=prefill,
                  can_staff=user["role"] in STAFF, can_followup=user["role"] in FOLLOWUP_ROLES,
                  ai_info=db.jload(t["ai_raw"], {}))


@app.post("/tickets/{tid}/confirm")
def ticket_confirm(request: Request, tid: int, device_no: str = Form(""), part: str = Form(""),
                   severity: str = Form("一般"), phenomenon: str = Form(""), is_down: str = Form(""),
                   customer: str = Form(""), assignee_id: str = Form("")):
    user = user_of(request, STAFF)
    try:
        with db.session() as conn:
            dev = db.row(conn, "SELECT id FROM devices WHERE device_no = ?", (device_no.strip(),)) if device_no.strip() else None
            if device_no.strip() and not dev:
                raise services.FlowError(f"台账中没有编号 {device_no.strip()} 的设备，请核对或先在设备台账中添加")
            services.confirm_ticket(conn, tid, user["id"], device_id=dev["id"] if dev else None, part=part,
                                    severity=severity, phenomenon=phenomenon,
                                    is_down={"1": 1, "0": 0}.get(is_down), customer=customer.strip(),
                                    assignee_id=int(assignee_id) if assignee_id.isdigit() else None)
        flash(request, "已确认" + ("并派工" if assignee_id.isdigit() else "，请派工"))
    except services.FlowError as exc:
        flash(request, str(exc), "error")
    return back(f"/tickets/{tid}")


@app.post("/tickets/{tid}/assign")
def ticket_assign(request: Request, tid: int, assignee_id: int = Form(...)):
    user = user_of(request, STAFF)
    try:
        with db.session() as conn:
            services.assign_ticket(conn, tid, user["id"], assignee_id)
        flash(request, "已派工")
    except services.FlowError as exc:
        flash(request, str(exc), "error")
    return back(f"/tickets/{tid}")


@app.post("/tickets/{tid}/repair")
def ticket_repair(request: Request, tid: int, cause: str = Form(""), action: str = Form(""),
                  parts_replaced: str = Form(""), hours: str = Form(""), onsite: str = Form("")):
    user = user_of(request, STAFF)
    try:
        h = float(hours) if hours.strip() else None
    except ValueError:
        h = None
    try:
        with db.session() as conn:
            services.add_repair(conn, tid, user["id"], cause=cause, action=action,
                                parts_replaced=parts_replaced, hours=h, onsite=onsite == "1")
        flash(request, "维修记录已保存，工单进入待回访")
    except services.FlowError as exc:
        flash(request, str(exc), "error")
    return back(f"/tickets/{tid}")


@app.post("/tickets/{tid}/followup-script")
def ticket_followup_script(request: Request, tid: int):
    user = user_of(request, FOLLOWUP_ROLES)
    with db.session() as conn:
        t = services.get_ticket(conn, tid)
        repair = db.row(conn, "SELECT * FROM repairs WHERE ticket_id = ? ORDER BY id DESC LIMIT 1", (tid,))
        text = ai.followup_script(t, repair)
        db.log_event(conn, tid, "AI回访话术", text, actor_kind="ai")
    return back(f"/tickets/{tid}#followup")


@app.post("/tickets/{tid}/followup-parse")
def ticket_followup_parse(request: Request, tid: int, reply: str = Form("")):
    user_of(request, FOLLOWUP_ROLES)
    if reply.strip():
        parsed = ai.parse_followup_reply(reply.strip())
        request.session[f"prefill_{tid}"] = parsed
        flash(request, "已根据客户回复预填回访结果，请核对后提交")
    return back(f"/tickets/{tid}#followup")


@app.post("/tickets/{tid}/followup")
async def ticket_followup(request: Request, tid: int):
    user = user_of(request, FOLLOWUP_ROLES)
    form = await request.form()
    score = form.get("score")
    try:
        with db.session() as conn:
            result = services.add_followup(
                conn, tid, user["id"], resolved=str(form.get("resolved", "")),
                score=int(score) if score and str(score).isdigit() else None,
                reasons=[str(r) for r in form.getlist("reasons")], comment=str(form.get("comment", "")),
                partial_decision=str(form.get("partial_decision", "reopen")))
        flash(request, "回访已记录，工单已关闭" if result == "closed"
              else "回访未解决，工单已自动重开并回到报修环节", "ok" if result == "closed" else "warn")
    except services.FlowError as exc:
        flash(request, str(exc), "error")
    return back(f"/tickets/{tid}")


@app.post("/tickets/{tid}/refresh-ai")
def ticket_refresh_ai(request: Request, tid: int):
    user_of(request, STAFF)
    with db.session() as conn:
        services.refresh_suggestion(conn, tid)
    flash(request, "已重新检索相似案例并生成排查建议")
    return back(f"/tickets/{tid}#suggest")


@app.get("/files/{att_id}")
def get_file(request: Request, att_id: int):
    user_of(request)
    with db.session() as conn:
        att = db.row(conn, "SELECT * FROM attachments WHERE id = ?", (att_id,))
    if not att:
        return Response(status_code=404)
    path = services.attachment_path(att)
    if not path.exists():
        return Response(status_code=404)
    return FileResponse(path, media_type=att["mime"] or "application/octet-stream",
                        filename=att["filename"], content_disposition_type="inline")


# ---------------------------------------------------------------- 设备

@app.get("/devices", response_class=HTMLResponse)
def device_list(request: Request, q: str = ""):
    user = user_of(request)
    sql = """SELECT d.*, (SELECT COUNT(*) FROM tickets t WHERE t.device_id = d.id) n_tickets
             FROM devices d WHERE 1=1"""
    params: list = []
    if q.strip():
        like = f"%{q.strip()}%"
        sql += " AND (d.device_no LIKE ? OR d.customer LIKE ? OR d.model LIKE ? OR d.project LIKE ?)"
        params = [like] * 4
    sql += " ORDER BY n_tickets DESC, d.device_no LIMIT 300"
    with db.session() as conn:
        items = db.rows(conn, sql, params)
        total = db.row(conn, "SELECT COUNT(*) n FROM devices")["n"]
    return render(request, "devices.html", user, items=items, q=q, total=total)


@app.get("/devices/{did}", response_class=HTMLResponse)
def device_page(request: Request, did: int):
    user = user_of(request)
    with db.session() as conn:
        try:
            dev = services.device_detail(conn, did)
        except services.FlowError:
            return back("/devices")
    return render(request, "device_detail.html", user, dev=dev)


@app.get("/api/devices/lookup")
def device_lookup(request: Request, no: str = ""):
    user_of(request)
    with db.session() as conn:
        dev = db.row(conn, "SELECT id, device_no, customer, model, process FROM devices WHERE device_no = ?", (no.strip(),))
    return {"found": bool(dev), "device": dev}


# ---------------------------------------------------------------- 看板

@app.get("/dashboard", response_class=HTMLResponse)
def dashboard_page(request: Request):
    user = user_of(request)
    with db.session() as conn:
        stats = services.dashboard(conn)
    return render(request, "dashboard.html", user, s=stats)


# ---------------------------------------------------------------- 导入

@app.get("/import", response_class=HTMLResponse)
def import_page(request: Request):
    user = user_of(request, STAFF)
    return render(request, "import.html", user, CHANNELS=CHANNELS)


@app.post("/import/devices")
async def import_devices(request: Request, file: UploadFile = File(...)):
    user_of(request, STAFF)
    try:
        records = services.read_table(file.filename or "", await file.read())
        with db.session() as conn:
            r = services.import_devices(conn, records)
        flash(request, f"设备台账导入完成：新增 {r['added']}，更新 {r['updated']}，跳过 {r['skipped']}（缺设备编号）")
    except services.FlowError as exc:
        flash(request, str(exc), "error")
    return back("/import")


@app.post("/import/history-table")
async def import_history_table(request: Request, file: UploadFile = File(...)):
    user = user_of(request, STAFF)
    try:
        records = services.read_table(file.filename or "", await file.read())
        with db.session() as conn:
            r = services.import_history_table(conn, records, user["id"])
        flash(request, f"历史维修记录导入完成：新增 {r['added']} 条，跳过 {r['skipped']} 条（缺故障现象）")
    except services.FlowError as exc:
        flash(request, str(exc), "error")
    return back("/import")


@app.post("/import/history-files")
async def import_history_files(request: Request, channel: str = Form("微信"),
                               files: list[UploadFile] = File(default=[])):
    """一个文件生成一张历史工单（截图、录音、邮件导出），由 AI 提取后人工补充维修结果。"""
    user = user_of(request, STAFF)
    data = await read_files(files)
    n = 0
    try:
        with db.session() as conn:
            for name, content in data:
                services.create_ticket(conn, channel=channel if channel in CHANNELS else "其他",
                                       files=[(name, content)], user_id=user["id"], source="history")
                n += 1
        flash(request, f"已生成 {n} 张历史工单，请在工单列表（来源：历史补录）中逐条确认并补充维修结果")
    except services.FlowError as exc:
        flash(request, str(exc), "error")
    return back("/import")


@app.get("/import/template/{kind}")
def import_template(request: Request, kind: str):
    user_of(request)
    if kind == "devices":
        header = "设备编号,客户,型号,工序,项目,交付日期,地点,备注\n10023,示例客户,MC-200,充磁,示例项目,2024-05-10,宁波,\n"
        name = "设备台账模板.csv"
    else:
        header = ("报修日期,设备编号,客户,渠道,故障现象,问题部位,原因,处理方式,更换备件,耗时,是否解决\n"
                  "2025-03-02,10023,示例客户,微信,充磁后磁通偏低,充磁模块/充磁电源/电容,电容老化容量下降,更换电容组,电容x4,3,已解决\n")
        name = "历史维修记录模板.csv"
    return Response("﻿" + header, media_type="text/csv; charset=utf-8",
                    headers={"Content-Disposition": f"attachment; filename*=UTF-8''{quote(name)}"})


# ---------------------------------------------------------------- 设置

@app.get("/settings", response_class=HTMLResponse)
def settings_page(request: Request, check: int = 0):
    user = user_of(request, {"admin"})
    with db.session() as conn:
        users = db.rows(conn, "SELECT id, username, display_name, role, active, created_at FROM users ORDER BY id")
    health = llm.health() if check else None
    return render(request, "settings.html", user, users=users, health=health, asr_on=asr.enabled())


@app.post("/settings/users")
def settings_add_user(request: Request, username: str = Form(...), display_name: str = Form(...),
                      role: str = Form(...), password: str = Form(...)):
    user_of(request, {"admin"})
    if role not in ROLES or len(password) < 6 or not username.strip():
        flash(request, "请填写完整，密码至少 6 位", "error")
        return back("/settings")
    try:
        with db.session() as conn:
            auth.create_user(conn, username.strip(), password, display_name.strip(), role)
        flash(request, f"已添加账号 {username}")
    except Exception:
        flash(request, "用户名已存在", "error")
    return back("/settings")


@app.post("/settings/users/{uid}/toggle")
def settings_toggle_user(request: Request, uid: int):
    me = user_of(request, {"admin"})
    if uid == me["id"]:
        flash(request, "不能停用自己的账号", "error")
        return back("/settings")
    with db.session() as conn:
        conn.execute("UPDATE users SET active = 1 - active WHERE id = ?", (uid,))
    return back("/settings")


@app.get("/password", response_class=HTMLResponse)
def password_page(request: Request):
    return render(request, "password.html", user_of(request))


@app.post("/settings/password")
def settings_password(request: Request, old: str = Form(...), new: str = Form(...)):
    me = user_of(request)
    with db.session() as conn:
        full = db.row(conn, "SELECT * FROM users WHERE id = ?", (me["id"],))
        if not auth.verify_password(old, full["password_hash"]) or len(new) < 6:
            flash(request, "原密码错误，或新密码少于 6 位", "error")
        else:
            db.update(conn, "users", me["id"], {"password_hash": auth.hash_password(new)})
            flash(request, "密码已修改")
    return back(request.headers.get("referer") or "/")


@app.get("/export/corrections.csv")
def export_corrections(request: Request):
    user_of(request, {"admin"})
    with db.session() as conn:
        data = services.export_corrections(conn)
    return Response(data, media_type="text/csv; charset=utf-8",
                    headers={"Content-Disposition": f"attachment; filename*=UTF-8''{quote('AI纠正样本.csv')}"})
