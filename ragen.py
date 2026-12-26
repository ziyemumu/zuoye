# -*- coding: utf-8 -*-
"""RAG 变更评审智能体。

流程（与 runbook 对应）：
  1. 仿真复核：调用 engine.simulate 在数据库副本上实测当前方案；
  2. 知识库检索：对企业规范/事故复盘/表台账/SLA 文档做 BM25 检索（中文按字+二元组切分）；
  3. 约束核对：基于检索到的条款与实测数据生成阻断项 / 警告项；
  4. 生成评审单：配置了 LLM_API_KEY 时调用 OpenAI 兼容接口生成补充评审意见，
     未配置或调用失败时降级为“规则引擎 + 检索”，结果中会明确标注模式。

硬性约束（预算、写放大、audit_logs 索引数量、长文本索引等）始终由规则层兜底，
大模型只做补充分析，不能绕过硬约束。
"""
from __future__ import annotations

import json
import math
import os
import re
import urllib.error
import urllib.request
from pathlib import Path

import engine

BASE_DIR = Path(__file__).resolve().parent
KB_DIR = BASE_DIR / "kb"

# ---------------------------------------------------------------------------
#  .env 读取与 LLM 配置
# ---------------------------------------------------------------------------

def _load_dotenv() -> None:
    env_file = BASE_DIR / ".env"
    if not env_file.exists():
        return
    try:
        for line in env_file.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, val = line.split("=", 1)
            key = key.strip()
            val = val.strip().strip('"').strip("'")
            if key and key not in os.environ:
                os.environ[key] = val
    except Exception:
        pass


_load_dotenv()


def llm_config() -> dict:
    api_key = os.environ.get("LLM_API_KEY") or os.environ.get("OPENAI_API_KEY") or ""
    base = (os.environ.get("LLM_BASE_URL") or "https://api.deepseek.com").rstrip("/")
    model = os.environ.get("LLM_MODEL") or "deepseek-chat"
    return {"configured": bool(api_key), "api_key": api_key, "base_url": base, "model": model}


def llm_status() -> dict:
    cfg = llm_config()
    return {
        "configured": cfg["configured"],
        "mode": "llm" if cfg["configured"] else "rules",
        "mode_label": "大模型评审 + 检索增强" if cfg["configured"] else "规则引擎 + BM25 检索（降级模式）",
        "model": cfg["model"] if cfg["configured"] else None,
    }


# ---------------------------------------------------------------------------
#  知识库加载、切分、BM25 检索
# ---------------------------------------------------------------------------

def _tokenize(text: str) -> list[str]:
    text = (text or "").lower()
    out: list[str] = []
    for m in re.finditer(r"[a-z0-9_]+", text):
        tok = m.group(0)
        out.append(tok)
        if "_" in tok:
            out.extend(p for p in tok.split("_") if p)
    for m in re.finditer(r"[\u4e00-\u9fff]+", text):
        seg = m.group(0)
        out.extend(seg)
        out.extend(seg[i:i + 2] for i in range(len(seg) - 1))
    return out


class _BM25:
    def __init__(self, chunks: list[dict]):
        self.chunks = chunks
        self.docs = []
        self.df: dict[str, int] = {}
        for ch in chunks:
            text = " ".join([ch["doc_title"], ch["title"], " ".join(ch["tags"]) * 2, ch["text"]])
            toks = _tokenize(text)
            self.docs.append(toks)
            for t in set(toks):
                self.df[t] = self.df.get(t, 0) + 1
        self.n = len(chunks)
        self.avgdl = (sum(len(d) for d in self.docs) / self.n) if self.n else 1.0
        self.k1 = 1.5
        self.b = 0.75

    def score(self, query_tokens: list[str], i: int) -> float:
        toks = self.docs[i]
        if not toks:
            return 0.0
        tf: dict[str, int] = {}
        for t in toks:
            if t in query_tokens:
                tf[t] = tf.get(t, 0) + 1
        total = 0.0
        dl = len(toks)
        for t, f in tf.items():
            df = self.df.get(t, 0)
            if df == 0:
                continue
            idf = math.log(1 + (self.n - df + 0.5) / (df + 0.5))
            total += idf * (f * (self.k1 + 1)) / (f + self.k1 * (1 - self.b + self.b * dl / self.avgdl))
        return total


_docs: list[dict] | None = None
_chunks: list[dict] = []
_bm25: _BM25 | None = None
_cite_map: dict[str, dict] = {}


def _load_kb() -> None:
    global _docs, _chunks, _bm25, _cite_map
    docs = []
    chunks = []
    for idx, path in enumerate(sorted(KB_DIR.glob("*.md"))):
        text = path.read_text(encoding="utf-8")
        m = re.search(r"(?m)^#\s+(.+?)\s*$", text)
        doc_title = m.group(1).strip() if m else path.stem
        parts = re.split(r"(?m)^##\s+", text)
        doc = {"doc_id": path.stem, "doc_title": doc_title, "chunks": []}
        for i, part in enumerate(parts[1:], start=1):
            lines = part.splitlines()
            heading = lines[0].strip() if lines else f"片段 {i}"
            body = "\n".join(lines[1:]).strip()
            cite_m = re.search(r"<!--\s*cite:\s*([\w\-\.]+)\s*-->", body)
            tags_m = re.search(r"<!--\s*tags:\s*(.+?)\s*-->", body)
            cite = cite_m.group(1) if cite_m else f"{path.stem}-{i}"
            tags = [t for t in re.split(r"[\s,，]+", tags_m.group(1)) if t] if tags_m else []
            clean = re.sub(r"<!--.*?-->", "", body, flags=re.S).strip()
            ch = {
                "chunk_id": f"{path.stem}#{i}",
                "cite": cite,
                "doc_id": path.stem,
                "doc_title": doc_title,
                "title": heading,
                "tags": tags,
                "text": clean,
                "snippet": clean[:140] + ("…" if len(clean) > 140 else ""),
            }
            chunks.append(ch)
            doc["chunks"].append({k: v for k, v in ch.items() if k != "doc_id"})
        docs.append(doc)
    _docs = docs
    _chunks = chunks
    _cite_map = {c["cite"]: c for c in chunks}
    _bm25 = _BM25(chunks)


def _ensure_kb() -> None:
    if _docs is None:
        _load_kb()


def get_kb() -> dict:
    _ensure_kb()
    assert _docs is not None
    return {"docs": _docs, "chunk_count": len(_chunks), "retriever": "BM25（中文单字+二元组切分）"}


def retrieve(query: str, k: int = 8) -> list[dict]:
    _ensure_kb()
    assert _bm25 is not None
    qt = _tokenize(query)
    if not qt:
        return []
    scored = []
    for i, ch in enumerate(_chunks):
        s = _bm25.score(qt, i)
        if s > 0:
            scored.append((s, i))
    scored.sort(key=lambda x: (-x[0], x[1]))
    out = []
    for s, i in scored[:k]:
        ch = _chunks[i]
        out.append({
            "chunk_id": ch["chunk_id"], "cite": ch["cite"], "doc_title": ch["doc_title"],
            "title": ch["title"], "tags": ch["tags"], "snippet": ch["snippet"],
            "score": round(s, 3),
        })
    return out


def _cite_chunks(cites: list[str]) -> list[dict]:
    _ensure_kb()
    out = []
    seen = set()
    for c in cites:
        if c in seen:
            continue
        seen.add(c)
        ch = _cite_map.get(c)
        if ch:
            out.append({
                "cite": ch["cite"], "chunk_id": ch["chunk_id"], "doc_title": ch["doc_title"],
                "title": ch["title"], "text": ch["text"],
            })
    return out


# ---------------------------------------------------------------------------
#  规则层：硬约束与规范核对
# ---------------------------------------------------------------------------

_VERDICT_ORDER = {"pass": 0, "conditional": 1, "reject": 2}


def _worst(a: str, b: str) -> str:
    return a if _VERDICT_ORDER.get(a, 0) >= _VERDICT_ORDER.get(b, 0) else b


def _rule_review(indexes: list[dict], rewrites: list[str], sim: dict) -> tuple[list[dict], dict]:
    """返回 (items, meta)。indexes 为 normalize_indexes 的结果。"""
    summary = sim["summary"]
    items: list[dict] = []

    def add(severity: str, title: str, detail: str, cites: list[str], suggestion: str = "") -> None:
        items.append({
            "id": "", "severity": severity, "title": title, "detail": detail,
            "citations": [c for c in cites if c in _cite_map],
            "suggestion": suggestion, "source": "rules",
        })

    by_table: dict[str, list[dict]] = {}
    for ix in indexes:
        by_table.setdefault(ix["table"], []).append(ix)

    # --- 预算红线 ---
    if summary["index_count"] > summary["index_max"]:
        add("blocking",
            f'索引数量超限：{summary["index_count"]} / {summary["index_max"]}',
            f'当前方案新增 {summary["index_count"]} 个索引，超过本次治理上限 {summary["index_max"]} 个。',
            ["policy-3.7", "policy-1.1"],
            "删除收益最低的索引，或把多个单工单索引合并为可复用的复合索引后重新仿真。")
    if summary["storage_mb"] > summary["storage_limit_mb"]:
        add("blocking",
            f'存储超限：{summary["storage_mb"]} MB / {summary["storage_limit_mb"]} MB',
            f'数据库副本实测页增量为 {summary["storage_mb"]} MB，超过预算 {summary["storage_limit_mb"]} MB。',
            ["policy-3.7", "policy-3.5"],
            "优先替换覆盖索引为更窄的复合索引，或放弃低优先级工单的宽索引。")
    if summary["write_amp"] > summary["write_amp_limit"]:
        add("blocking",
            f'写放大超限：{summary["write_amp"]}× / {summary["write_amp_limit"]}×',
            f'写压测步数由 {summary["write_steps_baseline"]} 升至 {summary["write_steps_after"]}，写放大 {summary["write_amp"]} 倍。高写入表新增索引过多会拖慢写入链路。',
            ["policy-3.2", "incident-0312"],
            "减少在 orders / audit_logs 上的索引数量，优先合并复合索引；必要时放弃 P2 工单收益。")

    # --- 高写入表专项约束 ---
    audit_idx = by_table.get("audit_logs", [])
    if len(audit_idx) > 1:
        add("blocking",
            f'audit_logs 新增索引过多：{len(audit_idx)} 个',
            "audit_logs 写入 QPS 约 900，为全库最高；台账规定该表一次变更只允许新增 1 个索引。",
            ["owner-audit-logs", "policy-3.2"],
            "尝试用一个复合索引覆盖审计查询，其余查询留到下一个变更窗口。")
    orders_idx = by_table.get("orders", [])
    if len(orders_idx) > 4:
        add("warn",
            f'orders 新增索引偏多：{len(orders_idx)} 个',
            "orders 写入 QPS 约 350，台账建议单次变更不超过 4 个新索引，以控制写入抖动风险。",
            ["owner-orders", "incident-0312"],
            "检查是否有索引可以合并，或去掉只服务单条 P2 工单的索引。")

    # --- 列级规范 ---
    for ix in indexes:
        for col in ix["cols"]:
            if col in engine.LONG_TEXT_COLS:
                add("blocking",
                    f'对长文本列建索引：{ix["table"]}.{col}',
                    f'{ix["table"]}({", ".join(ix["cols"])}) 包含长文本列 {col}，会显著放大索引体积与写入成本，且无法解决前缀通配符 LIKE。',
                    ["policy-3.4", "owner-low-write"],
                    "移除该索引；改用前缀匹配、标签列或全文检索（FTS）。")
        if len(ix["cols"]) == 1 and ix["cols"][0] in engine.LOW_CARDINALITY_COLS:
            add("warn",
                f'低选择性单列索引：{ix["table"]}({ix["cols"][0]})',
                f'{ix["cols"][0]} 基数低于 20，单列索引命中比例高、收益有限，反而增加写入成本。',
                ["policy-3.3", "incident-0407"],
                "改为复合索引，把该列作为等值前缀并跟随排序列（如 (status, region, created_at)）。")

    # --- 冗余索引 ---
    for table, ixs in by_table.items():
        seen_pairs = set()
        for a in ixs:
            if a["cols"][0] == "id":
                add("warn", f'主键列冗余索引：{table}({", ".join(a["cols"])})',
                    "主键 id 已由 PRIMARY KEY 索引覆盖，无需再建以 id 开头的普通索引。",
                    ["policy-3.6"], "删除该索引。")
            for b in ixs:
                if a is b or len(a["cols"]) >= len(b["cols"]):
                    continue
                if b["cols"][:len(a["cols"])] == a["cols"]:
                    key = (a["name"], b["name"])
                    if key in seen_pairs:
                        continue
                    seen_pairs.add(key)
                    add("warn",
                        f'前缀冗余索引：{table}({", ".join(a["cols"])}) 被 {table}({", ".join(b["cols"])}) 覆盖',
                        "较长索引的最左前缀已经覆盖较短索引的查找路径，较短索引只增加写放大与存储。",
                        ["policy-3.6"], f'删除 {a["name"]}，保留更通用的复合索引。')

    # --- SLA 未达标 ---
    for t in sim["tickets"]:
        if not t["simulated"] or t["sla_met"] is not False:
            continue
        meta = engine.TICKET_BY_ID[t["id"]]
        sev = "blocking" if t["priority"] == "P1" else "warn"
        cites = ["sla-5.2"] if sev == "blocking" else ["sla-5.1"]
        suggestion = meta["fix_hint"]
        has_rewrite = bool(meta.get("rewrite")) and t["id"] not in rewrites
        if has_rewrite:
            cites.append("incident-0515")
            suggestion = f'先应用 SQL 改写「{meta["rewrite"]["label"]}」，再配合 {meta["fix_hint"]}'
        detail = f'仿真 {t["after_ms"]} ms，目标 {t["sla_ms"]} ms（基线 {t["before_ms"]} ms）。'
        if t["rewritten"]:
            detail += " 已应用 SQL 改写。"
        add(sev, f'{t["id"]} 未达标：{t["title"]}', detail, cites, suggestion)

    # --- 未改写的函数包裹工单提示（避免与上面重复，仅当工单已达标但仍未改写时提示不重要，省略） ---

    # --- 不在仿真范围内的工单说明 ---
    advisory = [t for t in engine.TICKETS if not t["simulated"]]
    if advisory:
        ids = "、".join(t["id"] for t in advisory)
        add("info", f'{ids} 不在索引仿真范围内',
            "、".join(f'{t["id"]}（{t["title"]}）' for t in advisory) + " 属于索引无法直接解决的工单。",
            ["sla-5.3", "policy-3.4"],
            "诊断阶段给出正确根因；评审中说明将采用前缀匹配、标签列或全文检索等业务改写方案。")

    blocking = [x for x in items if x["severity"] == "blocking"]
    warns = [x for x in items if x["severity"] == "warn"]
    if blocking:
        verdict = "reject"
    elif warns:
        verdict = "conditional"
    else:
        verdict = "pass"
        add("info", "硬性校验全部通过",
            f'仿真 {summary["sla_met"]}/{summary["sla_total"]} 工单达标，p95 由 {summary["p95_before_ms"]} ms 降至 {summary["p95_after_ms"]} ms；'
            f'索引 {summary["index_count"]}/{summary["index_max"]}、存储 {summary["storage_mb"]}/{summary["storage_limit_mb"]} MB、写放大 {summary["write_amp"]}× 均在预算内。',
            ["policy-3.8"], "按 runbook 补齐回滚方案并完成评审确认后即可提交。")
    # 稳定编号
    for i, it in enumerate(items, start=1):
        it["id"] = f"R{i}"
    meta = {
        "verdict": verdict,
        "blocking": len(blocking),
        "warn": len(warns),
        "summary": (
            f'方案存在 {len(blocking)} 个阻断项、{len(warns)} 个警告项，需修复阻断项后重新提交评审。' if blocking else
            f'方案满足全部硬性约束，但有 {len(warns)} 个警告项，需要逐条确认后才能提交。' if warns else
            "方案在预算内且全部仿真工单达标，未发现硬性阻断项。"
        ),
    }
    return items, meta


# ---------------------------------------------------------------------------
#  LLM 评审（可选）
# ---------------------------------------------------------------------------

_LLM_SYSTEM = """你是星河商城交易中台的 DBA 变更评审助手。硬性约束（预算、索引数量、存储、写放大、高写入表限制、长文本/低选择性/冗余索引、P1 未达标）已由规则层完成核对，你只负责补充非阻断性的风险与建议。规则：
1. 只输出 severity 为 "warn" 或 "info" 的意见，禁止输出 "blocking"；不得声称规则层已经通过的内容（如预算合规、P1 全达标、audit_logs 新增索引数合规）存在问题；
2. 不要重复【规则层已生成意见】中已经列出的条目（尤其是已经列出的“工单未达标”条目）；
3. 每条意见必须至少引用一个【知识库片段】中提供的 cite id，不得编造规范、数字或先例；
4. 所有数量与状态必须与【已核验事实】及【仿真数据与方案】完全一致，不得自行推断或更改；
5. 若没有可补充的内容，items 返回空数组；verdict 仅作为你的参考意见，最终结论由系统计算；
6. 只输出一个 JSON 对象，不要输出解释性文字或 Markdown 代码块。
JSON 结构：{"verdict":"pass|conditional|reject","items":[{"severity":"warn|info","title":"...","detail":"...","citations":["policy-3.2"],"suggestion":"..."}]}"""


def _call_llm(messages: list[dict], timeout: float = 30.0) -> str:
    cfg = llm_config()
    if not cfg["configured"]:
        raise RuntimeError("LLM 未配置")
    url = cfg["base_url"] + "/chat/completions"
    payload = {
        "model": cfg["model"],
        "messages": messages,
        "temperature": 0.2,
        "max_tokens": 2000,
    }
    req = urllib.request.Request(
        url, data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json", "Authorization": f'Bearer {cfg["api_key"]}'},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    return data["choices"][0]["message"]["content"]


def _parse_llm_output(content: str) -> dict:
    """解析并校验大模型输出。

    大模型只作为补充层：只接受 warn/info 且至少有一个有效知识库引用的意见；
    blocking 结论由规则层独占，模型输出中的 blocking 项会被忽略并计入 dropped。
    verdict 仅作参考，不直接决定最终结论。
    """
    content = (content or "").strip()
    content = re.sub(r"^```(?:json)?", "", content, flags=re.I).strip()
    content = re.sub(r"```$", "", content).strip()
    m = re.search(r"\{.*\}", content, flags=re.S)
    if not m:
        raise ValueError("大模型未返回 JSON")
    data = json.loads(m.group(0))
    if not isinstance(data, dict):
        raise ValueError("大模型返回的 JSON 不是对象")
    raw_items = data.get("items")
    if not isinstance(raw_items, list):
        raise ValueError("items 必须是数组")
    items = []
    dropped = 0
    seen_titles: set[str] = set()
    for it in raw_items[:12]:
        if not isinstance(it, dict):
            continue
        sev = str(it.get("severity", "info")).strip().lower()
        if sev not in ("warn", "info"):
            # 禁止模型产生阻断项：硬约束阻断必须来自规则层
            dropped += 1
            continue
        cites_raw = it.get("citations")
        cites = [str(c) for c in cites_raw] if isinstance(cites_raw, list) else []
        valid_cites = [c for c in cites if c in _cite_map]
        if not valid_cites:
            # 没有知识库有效引用的意见无法追溯，直接忽略
            dropped += 1
            continue
        title = str(it.get("title", "评审意见")).strip()[:120] or "评审意见"
        detail = str(it.get("detail", ""))[:1200]
        suggestion = str(it.get("suggestion", ""))[:600]
        if not detail.strip() and not suggestion.strip():
            dropped += 1
            continue
        if title in seen_titles:
            dropped += 1
            continue
        if len(items) >= 8:
            dropped += 1
            continue
        seen_titles.add(title)
        items.append({
            "id": "", "severity": sev, "title": title,
            "detail": detail, "citations": valid_cites,
            "suggestion": suggestion, "source": "llm",
        })
    return {"items": items, "dropped": dropped}


def _build_llm_prompt(indexes: list[dict], rewrites: list[str], sim: dict, retrieval: list[dict],
                      rule_items: list[dict] | None = None) -> str:
    s = sim["summary"]
    ctx_chunks = []
    for r in retrieval:
        ch = _cite_map.get(r["cite"])
        if ch:
            ctx_chunks.append(f'[{ch["cite"]}] {ch["doc_title"]} · {ch["title"]}\n{ch["text"][:600]}')
    failed = []
    for t in sim["tickets"]:
        if t["simulated"] and not t["sla_met"]:
            failed.append({
                "id": t["id"], "title": t["title"], "priority": t["priority"],
                "after_ms": t["after_ms"], "sla_ms": t["sla_ms"], "rewritten": t["rewritten"],
                "fix_hint": t["fix_hint"],
            })
    new_by_table: dict[str, int] = {}
    for ix in indexes:
        new_by_table[ix["table"]] = new_by_table.get(ix["table"], 0) + 1
    verified_facts = {
        "new_index_by_table": new_by_table,
        "new_index_count": s["index_count"],
        "new_index_count_limit": s["index_max"],
        "storage_mb": s["storage_mb"], "storage_limit_mb": s["storage_limit_mb"],
        "storage_within_limit": s["storage_mb"] <= s["storage_limit_mb"],
        "write_amp": s["write_amp"], "write_amp_limit": s["write_amp_limit"],
        "write_amp_within_limit": s["write_amp"] <= s["write_amp_limit"],
        "sla_met": s["sla_met"], "sla_total": s["sla_total"],
        "failed_p1": sorted(t["id"] for t in failed if t["priority"] == "P1"),
        "failed_p2": sorted(t["id"] for t in failed if t["priority"] == "P2"),
        "budget_ok": s["budget_ok"],
        "rule_layer_blocking": sum(1 for it in (rule_items or []) if it["severity"] == "blocking"),
        "rule_layer_warn": sum(1 for it in (rule_items or []) if it["severity"] == "warn"),
        "advisory_tickets": [t["id"] for t in engine.TICKETS if not t["simulated"]],
    }
    data = {
        "scenario": "星河商城订单库慢查询治理与索引方案评审",
        "budget": engine.BUDGET,
        "plan": [{"table": ix["table"], "cols": ix["cols"]} for ix in indexes],
        "rewrites": rewrites,
        "sim": {
            "sla_met": s["sla_met"], "sla_total": s["sla_total"],
            "p95_before_ms": s["p95_before_ms"], "p95_after_ms": s["p95_after_ms"],
            "improvement_pct": s["improvement_pct"],
            "index_count": s["index_count"], "storage_mb": s["storage_mb"],
            "write_amp": s["write_amp"], "budget_ok": s["budget_ok"],
            "violations": s["violations"], "score": s["score"], "grade": s["grade"],
        },
        "failed_tickets": failed,
        "tables": [
            {"table": name, "rows": meta["rows"], "write_qps": meta["write_qps"],
             "owner": meta["owner"], "window": meta["window"], "columns": [c["name"] for c in meta["columns"]]}
            for name, meta in engine.TABLES.items()
        ],
    }
    rule_brief = [
        {"severity": it["severity"], "title": it["title"]}
        for it in (rule_items or [])
    ]
    return (
        "请基于以下材料补充评审意见。\n\n【知识库片段】\n" + "\n\n".join(ctx_chunks) +
        "\n\n【规则层已生成意见（不要重复这些条目）】\n" + json.dumps(rule_brief, ensure_ascii=False, indent=1) +
        "\n\n【已核验事实】\n" + json.dumps(verified_facts, ensure_ascii=False, indent=1) +
        "\n\n【仿真数据与方案】\n" + json.dumps(data, ensure_ascii=False, indent=1) +
        "\n\n要求：只补充 warn 或 info 级别的意见，禁止输出 blocking；不要重复规则层列出的条目；"
        "每条意见至少引用一个给定的 cite id；所有数量与状态必须与已核验事实一致；"
        "没有可补充内容时 items 返回空数组。"
        "请输出严格 JSON：{\"verdict\":\"pass|conditional|reject\",\"items\":[{\"severity\":\"warn|info\",\"title\":\"...\",\"detail\":\"...\",\"citations\":[\"...\"],\"suggestion\":\"...\"}]}"
    )


# ---------------------------------------------------------------------------
#  对外评审入口
# ---------------------------------------------------------------------------

def review(indexes_raw, rewrites_raw=None) -> dict:
    _ensure_kb()
    indexes = engine.normalize_indexes(indexes_raw)
    rewrites = engine.normalize_rewrites(rewrites_raw)
    sim = engine.simulate(indexes, rewrites)

    rule_items, rule_meta = _rule_review(indexes, rewrites, sim)

    # --- RAG 检索 ---
    failed = [t for t in sim["tickets"] if t["simulated"] and not t["sla_met"]]
    query_parts = [
        "索引 评审 写放大 预算 存储 低选择性 覆盖索引 关联 函数 范围谓词 LIKE SLA P1 修改 冗余",
        " ".join(ix["table"] + " " + " ".join(ix["cols"]) for ix in indexes),
        " ".join(engine.TICKET_BY_ID[t["id"]]["topic"] for t in failed),
    ]
    for t in failed:
        query_parts.append(engine.TICKET_BY_ID[t["id"]]["title"])
    retrieval = retrieve("\n".join(query_parts), k=8)

    # --- LLM（如配置） ---
    status = llm_status()
    mode = "rules"
    mode_label = "规则引擎 + BM25 检索（未配置 LLM_API_KEY，已降级）"
    llm_error = None
    trace = []
    items = list(rule_items)
    verdict = rule_meta["verdict"]
    summary_text = rule_meta["summary"]
    llm_added: list[dict] = []

    if status["configured"]:
        try:
            prompt = _build_llm_prompt(indexes, rewrites, sim, retrieval, rule_items)
            content = _call_llm([
                {"role": "system", "content": _LLM_SYSTEM},
                {"role": "user", "content": prompt},
            ])
            parsed = _parse_llm_output(content)
            dropped = int(parsed.get("dropped", 0))
            failed_ids = {t["id"] for t in failed}
            candidates: list[dict] = []
            for it in parsed["items"]:
                # 规则层已经给出的“工单未达标”条目，模型不再重复列出
                is_dup_failure = any(
                    (fid in it["title"]) and ("未达标" in it["title"] or "不达标" in it["title"])
                    for fid in failed_ids
                )
                if is_dup_failure:
                    dropped += 1
                    continue
                candidates.append(it)
            rule_titles = {it["title"] for it in rule_items}
            kept: list[dict] = []
            for it in candidates:
                if it["title"] in rule_titles:
                    dropped += 1
                    continue
                kept.append(it)
            for i, it in enumerate(kept, start=1):
                it["id"] = f"L{i}"
            merged = list(rule_items) + kept
            merged_blocking = sum(1 for it in merged if it["severity"] == "blocking")
            merged_warn = sum(1 for it in merged if it["severity"] == "warn")
            final_verdict = "reject" if merged_blocking else ("conditional" if merged_warn else "pass")
            labels = {"pass": "通过", "conditional": "有条件通过", "reject": "驳回"}
            ignored_part = f'（已忽略 {dropped} 条超出补充范围、缺少有效引用或重复的输出）' if dropped else ''
            new_summary = (
                f'大模型补充 {len(kept)} 条非阻断意见{ignored_part}；'
                f'规则层结论：{labels.get(rule_meta["verdict"], rule_meta["verdict"])}，最终结论：{labels[final_verdict]}。'
                f'共 {len(merged)} 条意见（规则层 {len(rule_items)} 条）。'
            )
            new_mode_label = f'大模型评审（{llm_status()["model"]}）+ BM25 检索增强'
            # 全部校验通过后才提交结果
            items = merged
            verdict = final_verdict
            llm_added = kept
            mode = "llm"
            mode_label = new_mode_label
            summary_text = new_summary
        except Exception as e:  # 降级，绝不因为 LLM 不可用导致评审不可用
            llm_error = f"{type(e).__name__}: {e}"[:300]
            mode = "rules"
            mode_label = "规则引擎 + BM25 检索（大模型调用失败，已降级）"
            trace.append({"step": "大模型调用", "status": "fallback", "detail": "调用失败，已回退到规则引擎：" + llm_error})

    blocking_count = sum(1 for it in items if it["severity"] == "blocking")
    warn_count = sum(1 for it in items if it["severity"] == "warn")
    if mode == "llm":
        verdict = "reject" if blocking_count else ("conditional" if warn_count else "pass")
    cited_cites: list[str] = []
    for it in items:
        for c in it["citations"]:
            if c not in cited_cites:
                cited_cites.append(c)
    citations = _cite_chunks(cited_cites)

    base_trace = [
        {"step": "仿真复核", "status": "done",
         "detail": f'{sim["summary"]["sla_met"]}/{sim["summary"]["sla_total"]} 工单达标，'
                   f'p95 {sim["summary"]["p95_before_ms"]}→{sim["summary"]["p95_after_ms"]} ms，'
                   f'预算{"合规" if sim["summary"]["budget_ok"] else "超限"}'},
        {"step": "知识库检索", "status": "done",
         "detail": f'BM25 命中 {len(retrieval)} 条片段（知识库共 {len(_chunks)} 个切片），引用 {len(citations)} 条条款'},
        {"step": "约束核对", "status": "done",
         "detail": f'规则层识别阻断项 {rule_meta["blocking"]} 个、警告项 {rule_meta["warn"]} 个'},
        {"step": "生成评审单", "status": "done",
         "detail": (
             (f'大模型补充 {len(llm_added)} 条意见并合并，硬约束由规则层兜底' if llm_added
              else '大模型已参与但未补充额外意见，硬约束由规则层兜底')
             if mode == "llm" else
             ('大模型调用失败，已回退到规则引擎 + 检索' if llm_error
              else '规则引擎 + 检索生成（大模型未参与）')
         )},
    ]

    return {
        "mode": mode,
        "mode_label": mode_label,
        "llm_configured": status["configured"],
        "llm_error": llm_error,
        "verdict": verdict,
        "summary": summary_text,
        "items": items,
        "blocking_count": blocking_count,
        "warn_count": warn_count,
        "retrieval": retrieval,
        "citations": citations,
        "trace": trace + base_trace,
        "sim_summary": sim["summary"],
        "requires_ack": [it["id"] for it in items if it["severity"] in ("blocking", "warn")],
        "runbook": "blocking/warn 项需逐条确认，并填写引用知识库条款的修订说明后，方可标记为可提交。",
    }
