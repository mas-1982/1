"""问题部位分类与业务枚举。

部位分类按工序模块划分，可以在 data/taxonomy.json 中修改（同结构），
系统启动时优先读取该文件。分类定好后尽量不要频繁改名，否则历史统计会断档。
"""
from __future__ import annotations

import json

from .config import settings

DEFAULT_PARTS: dict[str, list[str]] = {
    "充磁模块": ["充磁线圈", "充磁电源/电容", "充磁夹具", "退磁装置"],
    "测试模块": ["检测探头/传感器", "测试工装", "测量仪表", "判定参数"],
    "组装模块": ["压装机构", "夹爪/卡盘", "送料/上下料", "点胶/铆接"],
    "运动与机械": ["导轨/丝杆", "气缸/气动元件", "电机/伺服", "旋转轴/轴承", "机架/防护"],
    "电气控制": ["PLC/控制器", "传感器/开关", "线缆/接插件", "电源/配电", "触摸屏/HMI"],
    "软件": ["上位机软件", "PLC 程序", "参数配置", "数据通讯"],
    "其他": ["操作使用问题", "来料/工件问题", "其他"],
}

CHANNELS = ["微信", "电话", "邮件", "其他"]
SEVERITIES = ["一般", "紧急", "停线"]
ROLES = {"admin": "管理员", "aftersales": "售后工程师", "design": "设计工程师", "sales": "销售工程师"}

# 工单状态流转
STATUSES = ["待确认", "待派工", "处理中", "待回访", "已关闭"]
RESOLVED_OPTIONS = ["已解决", "部分解决", "未解决"]
DISSATISFY_REASONS = ["问题依然存在", "处理时间过长", "人员态度与专业度"]


def load_parts() -> dict[str, list[str]]:
    path = settings.data_dir / "taxonomy.json"
    if path.exists():
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(data, dict) and data:
                return {str(k): [str(x) for x in v] for k, v in data.items()}
        except (ValueError, TypeError):
            pass
    return DEFAULT_PARTS


def all_part_labels() -> list[str]:
    return [f"{m}/{p}" for m, parts in load_parts().items() for p in parts]


def normalize_part(value: str | None) -> str | None:
    """把模型输出的部位映射到分类表；对不上的返回 None 交给人工。"""
    if not value:
        return None
    value = value.strip().replace(" / ", "/")
    labels = all_part_labels()
    if value in labels:
        return value
    # 只给了部件名
    for label in labels:
        if label.split("/", 1)[1] == value:
            return label
    # 包含关系
    for label in labels:
        module, part = label.split("/", 1)
        if part in value or value in part:
            return label
    # 只给到模块级别：交给人工细分（"其他"除外）
    if value.startswith("其他"):
        return "其他/其他"
    return None


def module_of(part: str | None) -> str | None:
    return part.split("/", 1)[0] if part and "/" in part else None
