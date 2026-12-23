"""本地轻量检索：分词召回后在清洗过的正文上复核，LIKE 只用于选候选集。"""
from __future__ import annotations

import re


_TOKEN = re.compile(r"[a-zA-Z0-9_]+(?:[./:\\-]+[a-zA-Z0-9_]+)*|[一-鿿]+")
_FILLER = re.compile(r"继续|帮我|请问|一下|如何|为什么|之前|这个|那个|需要|相关|问题|验证|检查|处理|的|了")
_STOP = {"the", "and", "for", "please", "continue", "user", "assistant"}
MAX_TERMS = 12
MAX_CHARS = 2000
MAX_ITEM = 600


def query_terms(query: str) -> dict[str, int]:
    weights = {}
    for token in _TOKEN.findall(query[:4096].lower()):
        if token[0].isascii():
            if token in _STOP or len(token.strip("_")) < 2:
                continue
            if any(c in token for c in "./\\:_-"):
                weights[token] = 12
                for part in re.split(r"[/\\:]", token):
                    if len(part) >= 3 and not part.isdigit():
                        weights.setdefault(part, 4)
            else:
                weights[token] = 10 if any(c.isdigit() for c in token) else 6
        else:
            for phrase in _FILLER.split(token):
                if len(phrase) >= 2:
                    weights[phrase] = 4
                    for i in range(len(phrase) - 1):
                        weights.setdefault(phrase[i:i + 2], 1)
    return {t: weights[t] for t in sorted(weights, key=weights.get, reverse=True)[:MAX_TERMS]}


def rank(rows: list[dict], terms: dict[str, int], limit: int) -> list[str]:
    patterns = {}
    for term in terms:
        expr = re.escape(term)
        if term[0].isascii():
            expr = rf"(?<![a-z0-9_]){expr}(?![a-z0-9_])"
        patterns[term] = re.compile(expr, re.I | re.ASCII)

    candidates = []
    for row in rows:
        text = row["content"]
        hits = [(terms[t], m.start()) for t, p in patterns.items() if (m := p.search(text))]
        if terms and not hits:
            continue
        # 同等匹配程度下优先可信、显式维护的记录，再按更新时间排序。
        score = (sum(weight for weight, _ in hits), row.get("confidence", 0),
                 row.get("scope") != "session", row.get("updated_at", ""))
        focus = max(hits, default=(0, 0))[1]
        candidates.append((score, text, focus))
    if terms:
        candidates.sort(key=lambda item: item[0], reverse=True)

    remaining = MAX_CHARS
    result = []
    seen = set()
    for _, text, focus in candidates:
        size = min(remaining, MAX_ITEM)
        start = max(0, min(focus - size // 3, len(text) - size))
        snippet = text[start:start + size].strip()
        key = " ".join(snippet.lower().split())
        if not key or key in seen:
            continue
        seen.add(key)
        result.append(snippet)
        remaining -= len(snippet) + 3
        if len(result) >= limit or remaining < 80:
            break
    return result
