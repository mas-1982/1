"""相似维修案例检索。

用中文字符二元组 + TF-IDF 余弦相似度，不依赖分词库和向量模型，纯本地运行。
几千条案例以内毫秒级。数据量大了以后可以换成向量检索（接口不变）。
同部位、同型号的案例会额外加权。
"""
from __future__ import annotations

import math
import re
from collections import Counter

from . import db

_KEEP = re.compile(r"[一-鿿A-Za-z0-9.]+")
_STOP = {"您好", "你好", "麻烦", "谢谢", "一下", "我们", "设备", "这个", "那个", "现在", "出现", "问题"}


def tokens(text: str) -> list[str]:
    out: list[str] = []
    for chunk in _KEEP.findall(text or ""):
        if re.fullmatch(r"[A-Za-z0-9.]+", chunk):
            out.append(chunk.lower())
            continue
        out.extend(chunk[i:i + 2] for i in range(len(chunk) - 1))
        if len(chunk) == 1:
            out.append(chunk)
    return [t for t in out if t not in _STOP]


def _case_text(c: dict) -> str:
    return " ".join(filter(None, [c.get("phenomenon"), c.get("part"), c.get("cause"),
                                  c.get("action"), c.get("raw_text"), c.get("transcript")]))


def load_cases(conn, exclude_ticket: int | None = None) -> list[dict]:
    """有维修记录的工单才算案例（含历史补录）。"""
    return db.rows(conn, """
        SELECT t.id, t.code, t.phenomenon, t.part, t.raw_text, t.transcript,
               d.model, d.device_no,
               r.cause, r.action, r.parts_replaced
        FROM tickets t
        JOIN repairs r ON r.id = (SELECT id FROM repairs WHERE ticket_id = t.id ORDER BY id DESC LIMIT 1)
        LEFT JOIN devices d ON d.id = t.device_id
        WHERE t.id != ?
    """, (exclude_ticket or -1,))


def similar_cases(conn, query: dict, k: int = 5, exclude_ticket: int | None = None) -> list[dict]:
    """query: {phenomenon, part, model, raw_text, transcript}"""
    cases = load_cases(conn, exclude_ticket)
    if not cases:
        return []
    docs = [Counter(tokens(_case_text(c))) for c in cases]
    n = len(docs)
    df: Counter = Counter()
    for d in docs:
        df.update(d.keys())
    idf = {t: math.log((n + 1) / (c + 1)) + 1 for t, c in df.items()}

    def vec(cnt: Counter) -> dict[str, float]:
        return {t: (1 + math.log(f)) * idf.get(t, math.log(n + 1) + 1) for t, f in cnt.items()}

    q = vec(Counter(tokens(_case_text(query))))
    qn = math.sqrt(sum(v * v for v in q.values())) or 1.0

    scored = []
    for c, d in zip(cases, docs):
        v = vec(d)
        dot = sum(w * v.get(t, 0.0) for t, w in q.items())
        vn = math.sqrt(sum(x * x for x in v.values())) or 1.0
        score = dot / (qn * vn)
        if query.get("part") and c.get("part") == query["part"]:
            score += 0.15
        elif query.get("part") and c.get("part") and c["part"].split("/")[0] == query["part"].split("/")[0]:
            score += 0.05
        if query.get("model") and c.get("model") == query["model"]:
            score += 0.05
        if score > 0.08:
            scored.append((score, c))
    scored.sort(key=lambda x: x[0], reverse=True)
    # 原因和处理方式相同的案例合并为一条，并记录同类次数
    merged: dict[tuple, dict] = {}
    for s, c in scored:
        key = ((c.get("cause") or "").strip(), (c.get("action") or "").strip())
        if key in merged:
            merged[key]["count"] += 1
        elif len(merged) < k:
            merged[key] = {**c, "score": round(s, 3), "count": 1}
    return list(merged.values())
