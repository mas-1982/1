"""端到端测试：python -m pytest -q"""
from __future__ import annotations

import io
import json
import re

import httpx
import pytest
from fastapi.testclient import TestClient

from app import ai, auth, db, llm, services
from app.config import settings


@pytest.fixture()
def env(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "data_dir", tmp_path)
    monkeypatch.setattr(settings, "upload_dir", tmp_path / "uploads")
    monkeypatch.setattr(settings, "db_path", tmp_path / "t.db")
    monkeypatch.setattr(settings, "llm_provider", "mock")
    (tmp_path / "uploads").mkdir()
    db.init_db()
    with db.session() as c:
        auth.create_user(c, "admin", "pass123", "管理员", "admin")
        auth.create_user(c, "liu", "pass123", "刘工", "aftersales")
        auth.create_user(c, "yan", "pass123", "闫工", "design")
        auth.create_user(c, "gu", "pass123", "谷经理", "sales")
        services.import_devices(c, [
            {"设备编号": "10023", "客户": "杭州永磁电机", "型号": "MA-260R", "工序": "组装"},
            {"设备编号": 10024.0, "客户": "宁波科瑞磁业", "型号": "MC-200", "工序": "充磁"},
        ])
    return tmp_path


def login(client: TestClient, user: str) -> None:
    r = client.post("/login", data={"username": user, "password": "pass123", "next": "/"}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/"


def tid_from(resp) -> int:
    return int(re.search(r"/tickets/(\d+)", resp.headers["location"]).group(1))


# ------------------------------------------------------------------ 规则提取

def test_rules_extraction():
    r = ai.extract_rules("机号 10023 卡盘打表同心跳动超过0.05mm，整条线停产了，联系电话13812345678")
    assert r["device_no"] == "10023"
    assert r["part"] == "组装模块/夹爪/卡盘"
    assert r["severity"] == "停线" and r["is_down"] is True
    assert "设备编号（铭牌照片）" not in r["missing_info"]

    r = ai.extract_rules("充磁机充不饱，13812345678")
    assert r["device_no"] is None                       # 手机号不能当编号
    assert r["part"] == "充磁模块/充磁电源/电容"
    assert r["followup_question"] and "铭牌" in r["followup_question"]


def test_reply_rules():
    r = ai._reply_rules("还是不行，又坏了，等了好久，2分")
    assert r["resolved"] == "未解决" and r["score"] == 2
    assert set(r["reasons"]) == {"问题依然存在", "处理时间过长"}
    r = ai._reply_rules("已经好了，5分")
    assert r["resolved"] == "已解决" and r["score"] == 5 and r["reasons"] == []


# ------------------------------------------------------------------ 在线模型（模拟 OpenAI 兼容接口）

def _mock_llm(monkeypatch, handler):
    monkeypatch.setattr(settings, "llm_provider", "openai")
    monkeypatch.setattr(settings, "llm_base_url", "http://llm.local/v1")
    real = httpx.Client
    monkeypatch.setattr(llm.httpx, "Client", lambda **kw: real(transport=httpx.MockTransport(handler), **kw))


def test_llm_extraction(env, monkeypatch, tmp_path):
    seen = {}

    def handler(req: httpx.Request):
        body = json.loads(req.content)
        seen["model"] = body["model"]
        seen["has_image"] = isinstance(body["messages"][1]["content"], list)
        content = "```json\n" + json.dumps({
            "is_repair_request": True, "device_no": "No.10023", "customer": "杭州永磁电机",
            "reporter_name": "王工", "phenomenon": "卡盘同心跳动 >0.05mm", "part": "卡盘",
            "part_confidence": 0.9, "severity": "紧急", "is_down": False,
            "missing_info": [], "followup_question": None, "summary": "卡盘跳动超差"}, ensure_ascii=False) + "\n```"
        return httpx.Response(200, json={"choices": [{"message": {"content": content}}]})

    _mock_llm(monkeypatch, handler)
    img = tmp_path / "a.png"
    img.write_bytes(b"\x89PNG fake")
    r = ai.extract_ticket(text="看视频", images=[img], channel="微信")
    assert r["_source"] == "llm"
    assert r["device_no"] == "10023"                    # 非数字字符被清理
    assert r["part"] == "组装模块/夹爪/卡盘"            # 映射到分类表
    assert r["severity"] == "紧急" and r["is_down"] is False
    assert seen["has_image"] and seen["model"] == settings.vision_model


def test_llm_failure_falls_back(env, monkeypatch):
    _mock_llm(monkeypatch, lambda req: httpx.Response(500, text="boom"))
    r = ai.extract_ticket(text="编号10024 充磁电容鼓包，停机了")
    assert r["_source"] == "rules" and "500" in r["_raw"]
    assert r["device_no"] == "10024" and r["severity"] == "停线"


# ------------------------------------------------------------------ 全流程

def test_full_loop(env):
    from app.main import app
    with TestClient(app) as client:
        login(client, "gu")   # 销售收到微信报修并录入
        r = client.post("/tickets/new", data={"channel": "微信", "text": "设备编号10023，卡盘夹持测规打表，同心跳动超过0.05mm"},
                        files=[("files", ("shot.png", io.BytesIO(b"\x89PNG"), "image/png"))], follow_redirects=False)
        tid = tid_from(r)
        page = client.get(f"/tickets/{tid}")
        assert page.status_code == 200 and "AI 已关联台账" in page.text and "夹爪/卡盘" in page.text

        # 销售无权确认
        r = client.post(f"/tickets/{tid}/confirm", data={"device_no": "10023", "part": "组装模块/夹爪/卡盘",
                                                         "severity": "一般", "phenomenon": "x"}, follow_redirects=False)
        with db.session() as c:
            assert services.get_ticket(c, tid)["status"] == "待确认"

        client.get("/logout")
        login(client, "liu")
        liu = 2
        # 工程师把紧急度从「一般」改成「紧急」→ 记为 AI 纠正样本；同时派工
        client.post(f"/tickets/{tid}/confirm", data={"device_no": "10023", "part": "组装模块/夹爪/卡盘",
                                                     "severity": "紧急", "phenomenon": "卡盘同心跳动超差",
                                                     "is_down": "0", "assignee_id": str(liu)})
        with db.session() as c:
            t = services.get_ticket(c, tid)
            assert t["status"] == "处理中" and t["assignee_id"] == liu and t["part_confirmed"] == 1
            assert db.row(c, "SELECT COUNT(*) n FROM events WHERE action='AI纠正' AND ticket_id=?", (tid,))["n"] == 1

        client.post(f"/tickets/{tid}/repair", data={"cause": "卡爪磨损", "action": "更换卡爪并重新车削",
                                                    "parts_replaced": "卡爪x3", "hours": "3", "onsite": "1"})
        client.post(f"/tickets/{tid}/followup-script")
        assert "满意度" in client.get(f"/tickets/{tid}").text

        # 客户说没解决 → 自动重开，紧急度升级
        client.post(f"/tickets/{tid}/followup-parse", data={"reply": "还是不行，跳动依然很大，2分"},
                    follow_redirects=False)
        assert 'value="未解决" required checked' in client.get(f"/tickets/{tid}").text
        client.post(f"/tickets/{tid}/followup", data={"resolved": "未解决", "score": "2", "reasons": ["问题依然存在"]})
        with db.session() as c:
            t = services.get_ticket(c, tid)
            assert t["status"] == "待确认" and t["reopen_count"] == 1 and t["severity"] == "停线"

        # 第二轮：修好后回访满意 → 关闭
        client.post(f"/tickets/{tid}/confirm", data={"device_no": "10023", "part": "运动与机械/旋转轴/轴承",
                                                     "severity": "停线", "phenomenon": "跳动仍超差", "assignee_id": str(liu)})
        client.post(f"/tickets/{tid}/repair", data={"cause": "主轴轴承磨损", "action": "更换主轴轴承"})
        client.post(f"/tickets/{tid}/followup", data={"resolved": "已解决", "score": "4",
                                                      "reasons": ["处理时间过长", "人员态度与专业度"]})
        with db.session() as c:
            t = services.get_ticket(c, tid)
            assert t["status"] == "已关闭" and t["closed_at"]
            assert db.row(c, "SELECT COUNT(*) n FROM events WHERE action='服务投诉提醒'")["n"] == 1

        # 所有页面能正常打开
        for url in ["/", "/tickets", "/tickets?status=已关闭&q=10023", "/devices", "/devices/1", "/dashboard",
                    "/import", "/tickets/new", "/password", "/import/template/devices"]:
            assert client.get(url).status_code == 200, url
        assert client.get("/settings").status_code in (200, 303)   # 售后无设置权限
        assert client.get(f"/api/devices/lookup?no=10023").json()["found"]


def test_partial_resolved_close(env):
    with db.session() as c:
        tid = services.create_ticket(c, channel="电话", text="编号10024 充磁不足", user_id=2)
        services.confirm_ticket(c, tid, 2, device_id=2, part="充磁模块/充磁电源/电容", severity="一般",
                                phenomenon="充磁不足", is_down=0, assignee_id=2)
        services.add_repair(c, tid, 2, cause="电容老化", action="更换电容")
        assert services.add_followup(c, tid, 2, resolved="部分解决", score=3, reasons=[],
                                     partial_decision="close") == "closed"


def test_flow_guards(env):
    with db.session() as c:
        tid = services.create_ticket(c, channel="微信", text="设备坏了", user_id=2)
        with pytest.raises(services.FlowError):
            services.add_repair(c, tid, 2, cause="x", action="y")          # 未确认不能维修
        with pytest.raises(services.FlowError):
            services.confirm_ticket(c, tid, 2, device_id=None, part="组装模块/夹爪/卡盘", severity="一般",
                                    phenomenon="", is_down=None)            # 必须关联设备


def test_common_issue_alert(env):
    with db.session() as c:
        for _ in range(3):
            tid = services.create_ticket(c, channel="微信", text="编号10023 卡盘跳动大", user_id=2)
            services.confirm_ticket(c, tid, 2, device_id=1, part="组装模块/夹爪/卡盘", severity="一般",
                                    phenomenon="卡盘跳动", is_down=0)
        alerts = services.common_issue_alerts(c)
        assert alerts and alerts[0]["model"] == "MA-260R" and alerts[0]["n"] == 3


def test_history_import_and_search(env):
    from openpyxl import Workbook
    wb = Workbook()
    ws = wb.active
    ws.append(["报修日期", "设备编号", "客户", "故障现象", "问题部位", "原因", "处理方式", "更换备件", "耗时"])
    ws.append(["2025/3/2", 10024, "宁波科瑞磁业", "充磁后磁通偏低", "", "电容老化容量下降", "更换电容组", "电容x4", 3])
    ws.append(["2025-06-11", "10023", "", "卡盘同心跳动超差", "夹爪/卡盘", "卡爪磨损", "更换卡爪", "", ""])
    ws.append([None, None, None, None, None, None, None, None, None])
    buf = io.BytesIO()
    wb.save(buf)
    with db.session() as c:
        res = services.import_history_table(c, services.read_table("h.xlsx", buf.getvalue()), 1)
        assert res == {"added": 2, "skipped": 0}
        t = db.row(c, "SELECT * FROM tickets WHERE device_no_reported='10024'")
        assert t["status"] == "已关闭" and t["part"] == "充磁模块/充磁电源/电容" and t["reported_at"].startswith("2025-03-02")
        sims = services.search.similar_cases(c, {"phenomenon": "充磁完磁通量不够", "part": "充磁模块/充磁电源/电容"})
        assert sims and sims[0]["cause"] == "电容老化容量下降"

    csv_bytes = "设备编号,客户,型号\n20001,测试客户,MT-120\n,缺编号,\n".encode("gbk")
    with db.session() as c:
        assert services.import_devices(c, services.read_table("d.csv", csv_bytes)) == {"added": 1, "updated": 0, "skipped": 1}


def test_device_number_fuzzy_candidates(env):
    with db.session() as c:
        dev, cands = services.match_device(c, "10025", None)   # 报错一位
        assert dev is None and {d["device_no"] for d in cands} >= {"10023", "10024"}
        dev, cands = services.match_device(c, None, "杭州永磁")
        assert cands and cands[0]["device_no"] == "10023"


# ------------------------------------------------------------------ AI 分流

@pytest.mark.parametrize("text,cat", [
    ("设备编号10023，卡盘夹持测规打表，同心跳动超过0.05mm", "报修"),
    ("充磁机报过流停机了，整条线停产", "报修"),
    ("报警复位了还是一直报警，怎么办", "报修"),          # 按步骤仍不行 → 报修
    ("设备有点问题", "报修"),                            # 拿不准 → 报修
    ("我们换了新产品，测试机怎么调用新的配方？", "操作咨询"),
    ("拍了急停之后启动不了，怎么恢复", "操作咨询"),
    ("测试数据怎么导出到U盘", "操作咨询"),
    ("卡爪备件价格多少钱", "其他"),
])
def test_triage_rules(text, cat):
    r = ai.triage(text=text)
    assert r["category"] == cat
    if cat == "操作咨询":
        assert r["guide_id"] and "如果按步骤操作后仍有问题" in r["reply"]


def test_triage_llm_and_fallback(env, monkeypatch):
    monkeypatch.setattr(settings, "llm_provider", "openai")
    resp = {}
    _mock_llm(monkeypatch, lambda req: resp["r"])
    ok = lambda d: httpx.Response(200, json={"choices": [{"message": {"content": json.dumps(d)}}]})
    resp["r"] = ok({"category": "操作咨询", "confidence": 0.9, "reason": "问换型", "guide_id": "G01", "reply": None})
    r = ai.triage(text="怎么换型")
    assert r["category"] == "操作咨询" and r["guide_id"] == "G01" and "配方管理" in r["reply"] and r["_source"] == "llm"
    resp["r"] = ok({"category": "不知道", "guide_id": "G99"})      # 模型乱给类别 → 按报修
    assert ai.triage(text="xx")["category"] == "报修"
    resp["r"] = httpx.Response(500, text="boom")                     # 模型故障 → 回落规则
    assert ai.triage(text="测试数据怎么导出到U盘")["category"] == "操作咨询"


def test_inquiry_flow(env):
    from app.main import app
    with TestClient(app) as client:
        login(client, "gu")
        r = client.post("/tickets/new", data={"channel": "微信", "text": "拍了急停之后启动不了，怎么恢复"}, follow_redirects=False)
        assert r.status_code == 303 and r.headers["location"].startswith("/inquiries/")
        iid = int(r.headers["location"].rsplit("/", 1)[1])
        with db.session() as c:
            assert db.row(c, "SELECT COUNT(*) n FROM tickets")["n"] == 0      # 没有占用报修
        page = client.get(f"/inquiries/{iid}")
        assert "操作咨询" in page.text and "急停后恢复" in page.text
        client.post(f"/inquiries/{iid}/reply", data={"reply": "按步骤操作即可"})
        with db.session() as c:
            q = services.get_inquiry(c, iid)
            assert q["status"] == "已回复" and q["reply"] == "按步骤操作即可"
        # 客户按步骤操作后仍不行 → 转报修
        r = client.post(f"/inquiries/{iid}/convert", data={"extra": "按步骤操作后还是不行"}, follow_redirects=False)
        tid = tid_from(r)
        with db.session() as c:
            t = services.get_ticket(c, tid)
            assert t["status"] == "待确认" and "按步骤操作后还是不行" in t["raw_text"]
            assert services.get_inquiry(c, iid)["status"] == "已转报修"
            st = services.triage_stats(c)
            assert st["converted"] == 1 and st["filtered"] == 0
        # 强制报修 & 带附件 → 跳过分流
        r = client.post("/tickets/new", data={"channel": "微信", "text": "怎么导出数据", "force_ticket": "1"}, follow_redirects=False)
        assert r.headers["location"].startswith("/tickets/")
        r = client.post("/tickets/new", data={"channel": "微信", "text": "怎么导出数据"},
                        files=[("files", ("a.png", io.BytesIO(b"\x89PNG"), "image/png"))], follow_redirects=False)
        assert r.headers["location"].startswith("/tickets/")
        for path in ["/inquiries", "/dashboard", "/"]:
            assert client.get(path).status_code == 200
