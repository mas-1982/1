"""命令行管理工具。

  python manage.py init                       初始化数据库并创建管理员账号
  python manage.py adduser 用户名 姓名 角色    添加账号（角色：admin/aftersales/design/sales）
  python manage.py resetpw 用户名              重置密码
  python manage.py import-devices 台账.xlsx    导入设备台账
  python manage.py import-history 记录.xlsx    导入历史维修记录表
  python manage.py seed-demo                  生成演示数据（1000 台设备 + 历史案例 + 演示账号）
  python manage.py check-ai                   测试模型连接
"""
from __future__ import annotations

import getpass
import random
import sys
from datetime import datetime, timedelta
from pathlib import Path

from app import ai, auth, db, llm, services
from app.taxonomy import ROLES


def _ask_password() -> str:
    while True:
        p1 = getpass.getpass("密码（至少 6 位）：")
        p2 = getpass.getpass("再输一次：")
        if len(p1) >= 6 and p1 == p2:
            return p1
        print("两次不一致或少于 6 位，请重试")


def cmd_init() -> None:
    db.init_db()
    with db.session() as conn:
        if db.row(conn, "SELECT id FROM users WHERE role = 'admin'"):
            print("数据库已就绪，管理员账号已存在。")
            return
        print("创建管理员账号")
        username = input("用户名 [admin]：").strip() or "admin"
        name = input("姓名 [管理员]：").strip() or "管理员"
        auth.create_user(conn, username, _ask_password(), name, "admin")
    print("完成。启动：uvicorn app.main:app --host 0.0.0.0 --port 8000")


def cmd_adduser(username: str, name: str, role: str) -> None:
    if role not in ROLES:
        sys.exit(f"角色只能是：{', '.join(ROLES)}")
    db.init_db()
    with db.session() as conn:
        auth.create_user(conn, username, _ask_password(), name, role)
    print(f"已添加 {username}（{ROLES[role]}）")


def cmd_resetpw(username: str) -> None:
    with db.session() as conn:
        u = db.row(conn, "SELECT id FROM users WHERE username = ?", (username,))
        if not u:
            sys.exit("没有这个用户")
        db.update(conn, "users", u["id"], {"password_hash": auth.hash_password(_ask_password())})
    print("密码已重置")


def cmd_import(kind: str, path: str) -> None:
    db.init_db()
    p = Path(path)
    records = services.read_table(p.name, p.read_bytes())
    with db.session() as conn:
        r = services.import_devices(conn, records) if kind == "devices" else \
            services.import_history_table(conn, records, None)
    print(r)


def cmd_check_ai() -> None:
    print(llm.health())


# ------------------------------------------------------------------ 演示数据

CUSTOMERS = ["杭州永磁电机", "宁波科瑞磁业", "苏州汇川精密", "东莞日升马达", "常州恒达电器",
             "深圳兆威机电", "无锡金磁科技", "温州宏丰电器", "合肥华耀电机", "佛山顺达电子"]
MODELS = {"充磁": ["MC-200", "MC-350", "MC-500D"], "测试": ["MT-120", "MT-300H"], "组装": ["MA-150", "MA-260R"]}

CASES = [
    ("充磁", "充磁后磁通量偏低，抽检不合格", "充磁模块/充磁电源/电容", "电容组老化，容量下降约 15%", "更换电容组 4 只，复测磁通恢复", "储能电容 x4", 4),
    ("充磁", "充磁时报过流，设备停机", "充磁模块/充磁线圈", "线圈匝间绝缘击穿", "返厂更换充磁线圈", "充磁线圈", 16),
    ("充磁", "充磁夹具定位销断裂，工件放不进去", "充磁模块/充磁夹具", "定位销材质偏软，长期冲击断裂", "更换淬火定位销", "定位销 x2", 1.5),
    ("充磁", "充磁线圈发热严重，连续生产半小时后报温度高", "充磁模块/充磁线圈", "冷却水流量不足，过滤器堵塞", "清洗冷却水过滤器，调整节拍", "", 2),
    ("测试", "测试数据跳动大，同一个产品测三次结果不一样", "测试模块/检测探头/传感器", "霍尔探头线缆屏蔽层破损受干扰", "更换探头线缆并重新接地", "探头线缆", 3),
    ("测试", "合格品被误判为不良，误判率高", "测试模块/判定参数", "换型后判定上下限未更新", "按新产品规格更新参数", "", 1),
    ("测试", "测试工装磨损，产品放上去晃动", "测试模块/测试工装", "工装定位面磨损", "更换测试工装定位块", "定位块", 2),
    ("组装", "卡盘夹持测规打表，同心跳动超过0.05mm", "组装模块/夹爪/卡盘", "卡爪磨损", "更换卡爪并重新车削", "卡爪 x3", 3),
    ("组装", "压装力不稳定，有的压不到位", "组装模块/压装机构", "压力传感器零点漂移", "重新标定压力传感器", "", 2),
    ("组装", "上料机构经常卡料，需要人工处理", "组装模块/送料/上下料", "振动盘出料口导轨变形", "修整导轨并调整振幅", "", 2.5),
    ("组装", "卡盘松不开，工件取不出来", "组装模块/夹爪/卡盘", "卡盘气缸密封圈老化漏气", "更换气缸密封圈", "密封圈套件", 1.5),
    ("组装", "夹爪夹不紧，工件掉落", "组装模块/夹爪/卡盘", "夹爪气压调节阀松动，气压不足", "重新调整并锁紧调压阀", "", 0.5),
    ("充磁", "触摸屏黑屏，设备无法操作", "电气控制/触摸屏/HMI", "触摸屏电源模块损坏", "更换触摸屏", "触摸屏", 2),
    ("测试", "上位机软件闪退，测试数据没保存", "软件/上位机软件", "日志文件过大导致内存不足", "清理日志并升级软件版本", "", 1),
    ("组装", "伺服报警 AL.16，旋转轴停止", "运动与机械/电机/伺服", "编码器线缆接头松动", "重新插紧并加固编码器线缆", "", 1),
    ("测试", "光电感应器不感应，流水线停住", "电气控制/传感器/开关", "感应器表面油污", "清洁感应器并调整灵敏度", "", 0.5),
    ("组装", "旋转轴转动时有异响，跳动增大", "运动与机械/旋转轴/轴承", "轴承缺油磨损", "更换轴承并补充润滑", "深沟球轴承 x2", 3),
    ("充磁", "MES 收不到充磁数据", "软件/数据通讯", "客户网络改造后 IP 变更", "重新配置通讯地址", "", 1),
]


def cmd_seed_demo() -> None:
    db.init_db()
    rnd = random.Random(42)
    with db.session() as conn:
        if db.row(conn, "SELECT COUNT(*) n FROM devices")["n"]:
            sys.exit("数据库中已有设备数据，演示数据只能在空库中生成（可删除 data/aftersales.db 后重试）")
        # 账号
        accounts = [("admin", "管理员", "admin"), ("liu", "刘工", "aftersales"), ("zang", "臧工", "aftersales"),
                    ("yan", "闫工", "design"), ("gu", "谷经理", "sales")]
        for u, n, r in accounts:
            if not db.row(conn, "SELECT id FROM users WHERE username = ?", (u,)):
                auth.create_user(conn, u, "demo123", n, r)
        # 1000 台设备
        start = datetime(2019, 3, 1)
        devices = []
        for i in range(1000):
            process = rnd.choices(["充磁", "测试", "组装"], [4, 3, 3])[0]
            model = rnd.choice(MODELS[process])
            no = str(10001 + i * 3 + rnd.randint(0, 2))
            cust = rnd.choice(CUSTOMERS)
            d = start + timedelta(days=rnd.randint(0, 2400))
            did = db.insert(conn, "devices", {"device_no": no, "customer": cust, "model": model, "process": process,
                                              "project": f"{cust[:2]}{model}项目", "delivery_date": d.strftime("%Y-%m-%d"),
                                              "location": "", "notes": "", "created_at": db.now()})
            devices.append({"id": did, "device_no": no, "customer": cust, "model": model, "process": process})
        # 约 90 条历史维修记录（覆盖近 18 个月）
        engineers = [r["id"] for r in db.rows(conn, "SELECT id FROM users WHERE role = 'aftersales'")]
        now = datetime.now()
        for k in range(90):
            case = rnd.choice(CASES)
            # 制造一个共性问题：MA-260R 的卡盘近期集中出问题
            if k % 9 == 0:
                case = CASES[7]
                pool = [d for d in devices if d["model"] == "MA-260R"]
                when = now - timedelta(days=rnd.randint(5, 150))
            else:
                pool = [d for d in devices if d["process"] == case[0]]
                when = now - timedelta(days=rnd.randint(20, 540))
            dev = rnd.choice(pool)
            reported = when.strftime("%Y-%m-%d %H:%M:%S")
            assigned = (when + timedelta(hours=rnd.randint(1, 30))).strftime("%Y-%m-%d %H:%M:%S")
            repaired = (when + timedelta(days=rnd.randint(1, 6))).strftime("%Y-%m-%d %H:%M:%S")
            reopened = rnd.random() < 0.12
            closed = (when + timedelta(days=rnd.randint(7, 20 if reopened else 9))).strftime("%Y-%m-%d %H:%M:%S")
            eng = rnd.choice(engineers)
            tid = db.insert(conn, "tickets", {
                "code": services.next_code(conn, reported), "source": "history",
                "channel": rnd.choice(["微信", "微信", "电话", "邮件"]), "customer": dev["customer"],
                "raw_text": case[1], "device_no_reported": dev["device_no"], "device_id": dev["id"],
                "device_confirmed": 1, "phenomenon": case[1], "part": case[2], "part_confirmed": 1,
                "severity": rnd.choice(["一般", "一般", "紧急", "停线"]), "missing_info": "[]",
                "status": "已关闭", "assignee_id": eng, "reopen_count": 1 if reopened else 0,
                "reported_at": reported, "assigned_at": assigned, "repaired_at": repaired, "closed_at": closed,
                "created_at": reported, "updated_at": closed})
            db.insert(conn, "repairs", {"ticket_id": tid, "cause": case[3], "action": case[4], "parts_replaced": case[5],
                                        "hours": case[6], "onsite": int(rnd.random() < 0.5), "engineer_id": eng,
                                        "created_at": repaired})
            score = rnd.choices([5, 4, 3, 2], [5, 3, 1, 1])[0]
            reasons = []
            if score <= 3:
                reasons = rnd.sample(["处理时间过长", "问题依然存在", "人员态度与专业度"], 1)
            db.insert(conn, "followups", {"ticket_id": tid, "resolved": "已解决", "score": score,
                                          "reasons": db.jdump(reasons), "comment": "", "created_by": eng,
                                          "created_at": closed})
            db.log_event(conn, tid, "演示数据", None)
    # 约 120 条历史客户咨询（AI 分流为操作问题，客服直接回复，未进入报修）
    from app.guides import DEFAULT_GUIDES
    asks = {
        "G01": ["换了新产品，怎么调用新的配方？", "新料号要怎么切换型号", "换型以后是不是要重新调用配方"],
        "G02": ["屏幕上一直红灯报警，怎么复位", "机器报错了，复位按钮在哪"],
        "G03": ["拍了急停之后启动不了，怎么恢复", "急停按下去以后怎么重新开机"],
        "G04": ["按启动没反应，是不是要先做什么？", "设备不启动，门都关了吗要怎么检查"],
        "G05": ["早上开机以后需要先回原点吗", "上电后怎么回原点"],
        "G06": ["产量计数怎么清零", "在哪里看当班良品数"],
        "G07": ["测试数据怎么导出到U盘", "想要上个月的测试记录，怎么导出报表"],
        "G08": ["判定上下限在哪里改", "合格范围要怎么设置"],
        "G09": ["充磁电压在哪里设置", "新产品充磁参数怎么改"],
        "G10": ["工程师密码忘了，登录不进去怎么办", "班长权限账号是多少"],
        "G11": ["每天开机点检怎么做", "标准件校准步骤是什么"],
        "G12": ["气压低报警怎么调", "压力表要调到多少"],
    }
    weights = {"G01": 9, "G02": 8, "G04": 7, "G07": 6, "G03": 5, "G08": 5, "G05": 4, "G10": 4, "G12": 3, "G06": 3, "G11": 2, "G09": 2}
    gids = list(weights)
    with db.session() as conn:
        uid_gu = db.row(conn, "SELECT id FROM users WHERE username = 'gu'")["id"]
        for k in range(120):
            when = now - timedelta(days=rnd.randint(3, 360), hours=rnd.randint(0, 9))
            reported = when.strftime("%Y-%m-%d %H:%M:%S")
            if rnd.random() < 0.12:
                text = rnd.choice(["你好，卡爪备件价格多少钱", "上次那批设备什么时候发货", "想预约一次操作培训", "发票还没收到"])
                tr = {"category": "其他", "confidence": 0.7, "reason": "与设备使用无关（商务、交期等）",
                      "guide_id": None, "reply": "您好，收到您的消息，我们已转给对应的同事，会尽快联系您。", "_source": "rules"}
            else:
                gid = rnd.choices(gids, [weights[g] for g in gids])[0]
                text = rnd.choice(asks[gid])
                g = next(x for x in DEFAULT_GUIDES if x["id"] == gid)
                tr = {"category": "操作咨询", "confidence": 0.75, "reason": f"客户在问操作方法，匹配到操作指导「{g['title']}」",
                      "guide_id": gid, "reply": ai._guide_reply(g), "_source": "rules"}
            iid = services.create_inquiry(conn, channel=rnd.choice(["微信", "微信", "电话"]), text=text, tr=tr,
                                          customer=rnd.choice(CUSTOMERS), reported_at=reported, user_id=uid_gu,
                                          status="已回复", replied_at=reported)
            if k % 17 == 0:   # 少数被人工改判为报修（作为分流的纠正样本）
                db.update(conn, "inquiries", iid, {"status": "已转报修"})

    # 几条进行中的实时报修（走真实的 AI 提取流程）
    live = [
        ("微信", "设备编号 {no}，卡盘夹持测规用杠杆表打表，转动时同心跳动超过0.05mm，麻烦看下", "MA-260R"),
        ("电话", "客户来电：充磁机报过流停机了，整条线停产，很急。编号没说。", None),
        ("微信", "你好，测试机最近误判比较多，合格品经常判成不良，机号 {no}", "MT-300H"),
        ("邮件", "我司一台组装设备上料经常卡料，需要人工处理，影响效率，请安排工程师。", None),
    ]
    with db.session() as conn:
        uid = db.row(conn, "SELECT id FROM users WHERE username = 'gu'")["id"]
        for ch, text, model in live:
            no = ""
            if model:
                no = rnd.choice([d for d in devices if d["model"] == model])["device_no"]
            services.intake(conn, channel=ch, text=text.format(no=no), user_id=uid,
                            customer="" if model else rnd.choice(CUSTOMERS))
        # 两条待回复的客户消息：AI 分流为操作问题
        for ch, text in [("微信", "你好，我们今天换了新产品，测试机怎么调用新的配方？"),
                         ("电话", "客户来电：拍了急停之后机器启动不了，问怎么恢复")]:
            services.intake(conn, channel=ch, text=text, user_id=uid, customer=rnd.choice(CUSTOMERS))
    print("演示数据已生成：1000 台设备、90 条历史维修案例、120 条已分流的客户咨询、4 条待处理报修、2 条待回复咨询")
    print("演示账号（密码均为 demo123）：admin 管理员 / liu 刘工（售后）/ zang 臧工（售后）/ yan 闫工（设计）/ gu 谷经理（销售）")


def main(argv: list[str]) -> None:
    if not argv:
        print(__doc__)
        return
    cmd, args = argv[0], argv[1:]
    if cmd == "init":
        cmd_init()
    elif cmd == "adduser" and len(args) == 3:
        cmd_adduser(*args)
    elif cmd == "resetpw" and len(args) == 1:
        cmd_resetpw(args[0])
    elif cmd == "import-devices" and len(args) == 1:
        cmd_import("devices", args[0])
    elif cmd == "import-history" and len(args) == 1:
        cmd_import("history", args[0])
    elif cmd == "seed-demo":
        cmd_seed_demo()
    elif cmd == "check-ai":
        cmd_check_ai()
    else:
        print(__doc__)


if __name__ == "__main__":
    main(sys.argv[1:])
