# -*- coding: utf-8 -*-
"""SlowQuery Lab - deterministic SQLite dataset, workload and index simulation.

核心设计：
- 业务库由固定随机种子生成，可完全复现；
- 慢查询的"耗时"不是墙钟时间，而是 SQLite 虚拟机指令步数(steps)换算，
  避免批改机器性能差异导致的分数波动，同时又能真实反映索引带来的代价变化；
- 每次仿真都在数据库副本上真实执行 CREATE INDEX + 重跑 workload + 写入压测，
  结果可信、可验证。
"""
from __future__ import annotations

import hashlib
import json
import math
import random
import shutil
import sqlite3
import tempfile
import threading
import uuid
from datetime import datetime, timedelta
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = BASE_DIR / "data"
BASE_DB = DATA_DIR / "base.db"
META_FILE = DATA_DIR / "base.meta.json"
BASELINE_FILE = DATA_DIR / "baseline.json"

SCHEMA_VERSION = "v7"

# 虚拟机指令 -> 合成延迟的换算系数（ms）。仅用于界面展示与评分，保证可复现。
STEPS_PER_MS = 120.0
BASE_OVERHEAD_MS = 2.0
PROGRESS_STEP = 100

# 企业预算约束
BUDGET = {
    "index_max": 7,
    "storage_mb": 11.0,
    "write_amp": 1.8,
}

# 高写入表（知识库约束会引用）
HIGH_WRITE_TABLES = {"orders", "audit_logs"}
LOW_CARDINALITY_COLS = {"status", "region", "action", "level", "category"}
LONG_TEXT_COLS = {"remark", "payload"}

TABLES = {
    "orders": {
        "label": "订单表",
        "rows": 40000,
        "write_qps": 350,
        "owner": "交易域-王工",
        "window": "周三 02:00-04:00",
        "columns": [
            {"name": "id", "type": "INTEGER PK"},
            {"name": "customer_id", "type": "INTEGER"},
            {"name": "status", "type": "TEXT"},
            {"name": "region", "type": "TEXT"},
            {"name": "amount", "type": "REAL"},
            {"name": "created_at", "type": "TEXT"},
            {"name": "remark", "type": "TEXT"},
        ],
    },
    "order_items": {
        "label": "订单明细表",
        "rows": 120000,
        "write_qps": 400,
        "owner": "交易域-王工",
        "window": "周三 02:00-04:00",
        "columns": [
            {"name": "id", "type": "INTEGER PK"},
            {"name": "order_id", "type": "INTEGER"},
            {"name": "product_id", "type": "INTEGER"},
            {"name": "qty", "type": "INTEGER"},
            {"name": "price", "type": "REAL"},
        ],
    },
    "audit_logs": {
        "label": "审计日志表",
        "rows": 80000,
        "write_qps": 900,
        "owner": "平台域-李工",
        "window": "周四 02:00-03:00",
        "columns": [
            {"name": "id", "type": "INTEGER PK"},
            {"name": "order_id", "type": "INTEGER"},
            {"name": "action", "type": "TEXT"},
            {"name": "operator", "type": "TEXT"},
            {"name": "created_at", "type": "TEXT"},
            {"name": "payload", "type": "TEXT"},
        ],
    },
    "products": {
        "label": "商品表",
        "rows": 60000,
        "write_qps": 20,
        "owner": "商品域-赵工",
        "window": "周五 01:00-02:00",
        "columns": [
            {"name": "id", "type": "INTEGER PK"},
            {"name": "name", "type": "TEXT"},
            {"name": "category", "type": "TEXT"},
            {"name": "price", "type": "REAL"},
            {"name": "stock", "type": "INTEGER"},
        ],
    },
    "customers": {
        "label": "客户表",
        "rows": 5000,
        "write_qps": 10,
        "owner": "营销域-孙工",
        "window": "周五 03:00-04:00",
        "columns": [
            {"name": "id", "type": "INTEGER PK"},
            {"name": "name", "type": "TEXT"},
            {"name": "region", "type": "TEXT"},
            {"name": "level", "type": "TEXT"},
            {"name": "created_at", "type": "TEXT"},
        ],
    },
}

# 根因标签词表
CAUSE_TAGS = [
    {"key": "FULL_SCAN", "label": "全表扫描 / 缺索引", "desc": "谓词没有可用索引，优化器只能扫描整张表"},
    {"key": "LOW_SELECTIVITY", "label": "低选择性谓词", "desc": "谓词命中比例过高，走索引收益有限"},
    {"key": "FUNC_ON_COLUMN", "label": "列上使用函数/表达式", "desc": "对列做函数转换后无法使用索引"},
    {"key": "LEADING_WILDCARD", "label": "前缀通配符 LIKE", "desc": "LIKE '%x%' 无法使用 B-Tree 索引"},
    {"key": "MISSING_JOIN_INDEX", "label": "关联列缺索引", "desc": "JOIN 的关联列没有索引导致嵌套循环全表扫描"},
    {"key": "FILESORT", "label": "排序无法利用索引", "desc": "ORDER BY 需要临时排序（USE TEMP B-TREE FOR ORDER BY）"},
    {"key": "SELECT_STAR", "label": "SELECT * 回表/多列", "desc": "返回过多无用列，增加回表和传输成本"},
    {"key": "TEMP_BTREE", "label": "分组/去重临时 B 树", "desc": "GROUP BY / DISTINCT 无法使用索引，产生 TEMP B-TREE"},
]

EXPLANATION_BY_CAUSE = {t["key"]: t["desc"] for t in CAUSE_TAGS}

TICKETS = [
    {
        "id": "Q01", "priority": "P1", "title": "客户订单查询全表扫描", "topic": "orders.customer_id",
        "sql": "SELECT id, amount, created_at FROM orders WHERE customer_id = 10023",
        "required": ["FULL_SCAN"], "optional": [],
        "sla_ms": 120,
        "explanation": "customer_id 上没有索引，优化器只能全表扫描 4 万行订单。为 orders(customer_id) 建索引后可以按客户精确定位，同时也能加速 Q08 的客户分组统计。",
        "fix_hint": "索引：orders(customer_id)",
        "rewrite": None, "simulated": True,
    },
    {
        "id": "Q02", "priority": "P1", "title": "状态+区域筛选并按下单时间排序", "topic": "orders.status,region,created_at",
        "sql": "SELECT id, amount, created_at FROM orders WHERE status = 'PAID' AND region = '华东' ORDER BY created_at DESC LIMIT 20",
        "required": ["LOW_SELECTIVITY", "FILESORT"], "optional": [],
        "sla_ms": 120,
        "explanation": "status 只有 5 个取值且 PAID 占 20%，已有的单列索引命中 8000 行后再过滤、排序；需要 (status, region, created_at) 这样的复合索引同时完成等值过滤与排序。",
        "fix_hint": "索引：orders(status, region, created_at)（等值列在前、排序列在后）",
        "rewrite": None, "simulated": True,
    },
    {
        "id": "Q03", "priority": "P1", "title": "月度订单报表用函数包裹时间列", "topic": "orders.created_at",
        "sql": "SELECT * FROM orders WHERE strftime('%Y-%m', created_at) = '2024-03' AND status = 'PAID' ORDER BY created_at DESC LIMIT 50",
        "required": ["FUNC_ON_COLUMN", "SELECT_STAR"], "optional": ["FILESORT"],
        "sla_ms": 220,
        "explanation": "strftime 把 created_at 包在函数里，任何索引都无法命中；应改写为范围谓词 created_at >= '2024-03-01' AND created_at < '2024-04-01'，再配合 (status, created_at) 复合索引。",
        "fix_hint": "改写：范围谓词 + 索引 orders(status, created_at)",
        "rewrite": {
            "label": "把 strftime 改写为时间范围谓词",
            "sql": "SELECT * FROM orders WHERE created_at >= '2024-03-01 00:00:00' AND created_at < '2024-04-01 00:00:00' AND status = 'PAID' ORDER BY created_at DESC LIMIT 50",
        },
        "simulated": True,
    },
    {
        "id": "Q04", "priority": "P1", "title": "订单-明细-商品三表关联慢", "topic": "orders JOIN order_items JOIN products",
        "sql": "SELECT o.id, o.amount, p.name FROM orders o JOIN order_items i ON i.order_id = o.id JOIN products p ON p.id = i.product_id WHERE o.created_at >= '2024-05-01 00:00:00' AND o.created_at < '2024-06-01 00:00:00' AND o.status = 'PAID' ORDER BY o.created_at DESC LIMIT 100",
        "required": ["MISSING_JOIN_INDEX"], "optional": ["FILESORT", "LOW_SELECTIVITY"],
        "sla_ms": 200,
        "explanation": "order_items.order_id 没有索引，JOIN 只能对明细表做全表扫描（或用自动索引重建临时结构）；需要为关联列建索引 order_items(order_id)，并让 orders 的时间范围条件能被索引覆盖。",
        "fix_hint": "索引：order_items(order_id)；orders(status, created_at) 或 orders(created_at, status)",
        "rewrite": None, "simulated": True,
    },
    {
        "id": "Q05", "priority": "P2", "title": "商品名称模糊搜索", "topic": "products.name",
        "sql": "SELECT * FROM products WHERE name LIKE '%无线%' ORDER BY price DESC LIMIT 50",
        "required": ["LEADING_WILDCARD", "SELECT_STAR"], "optional": ["FULL_SCAN"],
        "sla_ms": None,
        "explanation": "LIKE 以 % 开头无法使用 B-Tree 索引，这是索引无法解决的问题，需要业务改写为前缀匹配/分类过滤，或引入全文检索（FTS）。本工单不纳入索引仿真达标统计，仅作诊断与评审提示。",
        "fix_hint": "无法靠 B-Tree 索引解决：改为前缀 LIKE '无线%'、按 category 过滤或引入 FTS",
        "rewrite": None, "simulated": False,
    },
    {
        "id": "Q06", "priority": "P1", "title": "用 substr 截取月份导致索引失效", "topic": "orders.created_at,region",
        "sql": "SELECT * FROM orders WHERE substr(created_at, 1, 7) = '2024-04' AND region = '华北' ORDER BY created_at DESC LIMIT 50",
        "required": ["FUNC_ON_COLUMN", "SELECT_STAR"], "optional": ["FULL_SCAN", "FILESORT"],
        "sla_ms": 220,
        "explanation": "substr(created_at,1,7) 同样让 created_at 上的索引失效；改写为范围谓词后，再用 (region, created_at) 复合索引即可精确命中。",
        "fix_hint": "改写：范围谓词 + 索引 orders(region, created_at)",
        "rewrite": {
            "label": "把 substr 改写为时间范围谓词",
            "sql": "SELECT * FROM orders WHERE created_at >= '2024-04-01 00:00:00' AND created_at < '2024-05-01 00:00:00' AND region = '华北' ORDER BY created_at DESC LIMIT 50",
        },
        "simulated": True,
    },
    {
        "id": "Q07", "priority": "P2", "title": "订单列表按下单时间倒序导出", "topic": "orders.created_at",
        "sql": "SELECT id, amount, created_at FROM orders ORDER BY created_at DESC LIMIT 50",
        "required": ["FILESORT", "FULL_SCAN"], "optional": [],
        "sla_ms": 150,
        "explanation": "没有可用索引时必须全表扫描并做临时排序；为 orders(created_at) 建索引后可顺着索引倒序取前 50 条。",
        "fix_hint": "索引：orders(created_at)",
        "rewrite": None, "simulated": True,
    },
    {
        "id": "Q08", "priority": "P2", "title": "按客户聚合统计订单数", "topic": "orders.customer_id",
        "sql": "SELECT customer_id, COUNT(*) AS cnt FROM orders GROUP BY customer_id ORDER BY customer_id LIMIT 10",
        "required": ["TEMP_BTREE"], "optional": ["FULL_SCAN", "FILESORT"],
        "sla_ms": 150,
        "explanation": "没有 customer_id 索引时，GROUP BY 需要临时 B 树聚合整表；orders(customer_id) 可让分组直接走索引有序扫描（覆盖索引避免回表），取前 10 个客户即可提前结束。",
        "fix_hint": "索引：orders(customer_id)（与 Q01 共用）",
        "rewrite": None, "simulated": True,
    },
    {
        "id": "Q09", "priority": "P1", "title": "审计日志按订单号查询并排序", "topic": "audit_logs.order_id,created_at",
        "sql": "SELECT * FROM audit_logs WHERE order_id = 8888 ORDER BY created_at DESC LIMIT 20",
        "required": ["FULL_SCAN", "FILESORT"], "optional": ["SELECT_STAR"],
        "sla_ms": 130,
        "explanation": "order_id 没有索引，审计日志表 8 万行需全表扫描后再排序；复合索引 audit_logs(order_id, created_at) 可一次完成过滤与排序。注意该表写入 QPS 最高，新增索引数量受规范限制。",
        "fix_hint": "索引：audit_logs(order_id, created_at)",
        "rewrite": None, "simulated": True,
    },
    {
        "id": "Q10", "priority": "P2", "title": "审计日志按操作类型筛选排序", "topic": "audit_logs.action,created_at",
        "sql": "SELECT * FROM audit_logs WHERE action = 'ROLLBACK' ORDER BY created_at DESC LIMIT 20",
        "required": ["LOW_SELECTIVITY", "FILESORT"], "optional": ["SELECT_STAR"],
        "sla_ms": 160,
        "explanation": "现有 idx_audit_action(action) 选择性低且无法满足排序，命中约 8% 的行后再排序；应改用 (action, created_at) 复合索引承接筛选+排序，并在评审中说明理由。",
        "fix_hint": "索引：audit_logs(action, created_at)",
        "rewrite": None, "simulated": True,
    },
    {
        "id": "Q11", "priority": "P1", "title": "订单明细按商品反查订单", "topic": "order_items.product_id",
        "sql": "SELECT o.id, o.status FROM orders o JOIN order_items i ON i.order_id = o.id WHERE i.product_id = 42 LIMIT 50",
        "required": ["FULL_SCAN"], "optional": ["MISSING_JOIN_INDEX"],
        "sla_ms": 150,
        "explanation": "order_items.product_id 没有索引，需扫描 12 万行明细；建 order_items(product_id, order_id) 覆盖过滤列和关联列，可直接定位再回订单主表。",
        "fix_hint": "索引：order_items(product_id, order_id)",
        "rewrite": None, "simulated": True,
    },
    {
        "id": "Q12", "priority": "P2", "title": "区域+状态+时间范围销售汇总", "topic": "orders.region,status,created_at",
        "sql": "SELECT COUNT(*) AS cnt, SUM(amount) AS total FROM orders WHERE region = '华南' AND status = 'SHIPPED' AND created_at >= '2024-02-01 00:00:00'",
        "required": ["LOW_SELECTIVITY"], "optional": ["FULL_SCAN"],
        "sla_ms": 180,
        "explanation": "现有单列 status 索引命中 25% 的行，再过滤 region 和时间范围，收益有限；复合索引 (region, status, created_at) 可先做等值过滤再走范围扫描，若把 amount 也包含进去还能构成覆盖索引。",
        "fix_hint": "索引：orders(region, status, created_at) 或覆盖索引追加 amount",
        "rewrite": None, "simulated": True,
    },
    {
        "id": "Q13", "priority": "P2", "title": "近半月各状态订单量统计", "topic": "orders.created_at,status",
        "sql": "SELECT status, COUNT(*) AS cnt FROM orders WHERE created_at >= '2024-06-15 00:00:00' GROUP BY status ORDER BY cnt DESC LIMIT 5",
        "required": ["FULL_SCAN", "TEMP_BTREE"], "optional": ["FILESORT"],
        "sla_ms": 250,
        "explanation": "按时间范围过滤后再分组统计，普通单列索引仍要回表；覆盖索引 (created_at, status) 可让过滤、分组和计数都在索引内完成，不必回表读取订单行。",
        "fix_hint": "索引：orders(created_at, status)（覆盖索引，避免回表）",
        "rewrite": None, "simulated": True,
    },
    {
        "id": "Q14", "priority": "P2", "title": "订单备注关键词搜索", "topic": "orders.remark",
        "sql": "SELECT * FROM orders WHERE remark LIKE '%加急%'",
        "required": ["LEADING_WILDCARD", "SELECT_STAR"], "optional": ["FULL_SCAN"],
        "sla_ms": None,
        "explanation": "对长文本列做前后模糊匹配无法使用 B-Tree 索引，且 remark 属于长文本，规范不建议建索引；应引入全文检索或业务侧标签化（如 is_urgent 列）。本工单不纳入索引仿真达标统计。",
        "fix_hint": "无法靠 B-Tree 索引解决：改为标签列/全文检索，不建议对 remark 建索引",
        "rewrite": None, "simulated": False,
    },
    {
        "id": "Q15", "priority": "P2", "title": "大额订单阈值查询并排序", "topic": "orders.amount",
        "sql": "SELECT id, amount FROM orders WHERE amount > 9950 ORDER BY amount DESC LIMIT 50",
        "required": ["FULL_SCAN", "FILESORT"], "optional": [],
        "sla_ms": 150,
        "explanation": "amount 没有索引，全表扫描后临时排序；orders(amount) 可让范围扫描与倒序排序一次完成。",
        "fix_hint": "索引：orders(amount)",
        "rewrite": None, "simulated": True,
    },
]

TICKET_BY_ID = {t["id"]: t for t in TICKETS}


def workload_hash() -> str:
    raw = "|".join(t["sql"] + "::" + (t["rewrite"]["sql"] if t.get("rewrite") else "") for t in TICKETS)
    raw += "||WB3"
    return hashlib.md5(raw.encode("utf-8")).hexdigest()[:12]

# ---------------------------------------------------------------------------
#  数据库生成
# ---------------------------------------------------------------------------

SCHEMA_SQL = """
CREATE TABLE customers (
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL,
    region TEXT NOT NULL,
    level TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE TABLE products (
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL,
    category TEXT NOT NULL,
    price REAL NOT NULL,
    stock INTEGER NOT NULL
);
CREATE TABLE orders (
    id INTEGER PRIMARY KEY,
    customer_id INTEGER NOT NULL,
    status TEXT NOT NULL,
    region TEXT NOT NULL,
    amount REAL NOT NULL,
    created_at TEXT NOT NULL,
    remark TEXT NOT NULL
);
CREATE TABLE order_items (
    id INTEGER PRIMARY KEY,
    order_id INTEGER NOT NULL,
    product_id INTEGER NOT NULL,
    qty INTEGER NOT NULL,
    price REAL NOT NULL
);
CREATE TABLE audit_logs (
    id INTEGER PRIMARY KEY,
    order_id INTEGER NOT NULL,
    action TEXT NOT NULL,
    operator TEXT NOT NULL,
    created_at TEXT NOT NULL,
    payload TEXT NOT NULL
);
-- 生产库已经存在的两个低选择性单列索引（用于演示"已有索引不够好"的场景）
CREATE INDEX idx_orders_status ON orders(status);
CREATE INDEX idx_audit_action ON audit_logs(action);
"""

REGIONS = ["华东", "华北", "华南", "西南", "东北", "西北"]
STATUS_POOL = ["PAID", "SHIPPED", "DELIVERED", "CANCELLED", "REFUNDED"]
STATUS_WEIGHTS = [20, 25, 35, 12, 8]
LEVELS = ["普通", "银牌", "金牌", "钻石"]
LEVEL_WEIGHTS = [55, 25, 15, 5]
CATEGORIES = ["音频设备", "网络设备", "存储设备", "智能硬件", "电源配件", "工业电子", "安防监控", "线材耗材"]
BRANDS = ["无线", "智能", "工业", "便携", "迷你", "高清"]
PRODUCT_WORDS = ["蓝牙耳机", "机械键盘", "光模块", "路由器", "摄像头", "网关", "传感器", "电源适配器", "扩展坞", "交换机"]
ACTIONS = ["CREATE", "PAY", "SHIP", "REFUND", "ROLLBACK", "CANCEL"]
ACTION_WEIGHTS = [30, 25, 20, 10, 8, 7]
PAYLOAD_WORDS = ["normal", "retry", "timeout", "manual-rollback", "system-check", "export", "batch-job"]
ORDER_REMARK_NORMAL = "普通订单：正常履约"
ORDER_REMARK_URGENT = "加急订单：客户要求优先发货"
START_DT = datetime(2024, 1, 1)


def _rand_dt(rnd: random.Random, days: int = 182) -> str:
    sec = rnd.randrange(0, days * 86400)
    return (START_DT + timedelta(seconds=sec)).strftime("%Y-%m-%d %H:%M:%S")


def generate_base_db() -> None:
    """由固定种子生成 base.db（幂等，版本变化时重建）。"""
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    if BASE_DB.exists() and META_FILE.exists():
        try:
            meta = json.loads(META_FILE.read_text(encoding="utf-8"))
            if meta.get("schema_version") == SCHEMA_VERSION and BASE_DB.stat().st_size > 0:
                return
        except Exception:
            pass
    for f in (BASE_DB, META_FILE, BASELINE_FILE):
        if f.exists():
            f.unlink()
    tmp = DATA_DIR / f"base_{uuid.uuid4().hex}.building.db"
    conn = sqlite3.connect(tmp)
    conn.executescript(SCHEMA_SQL)
    rnd = random.Random(20240601)

    customers = []
    for i in range(1, 5001):
        customers.append((
            i, f"客户{i:05d}", rnd.choice(REGIONS),
            rnd.choices(LEVELS, weights=LEVEL_WEIGHTS)[0], _rand_dt(rnd),
        ))
    conn.executemany("INSERT INTO customers VALUES (?,?,?,?,?)", customers)

    products = []
    for i in range(1, 60001):
        name = f"{rnd.choice(BRANDS)}{rnd.choice(PRODUCT_WORDS)} 型号-{i % 997:03d}"
        products.append((
            i, name, rnd.choice(CATEGORIES),
            round(rnd.uniform(29.0, 1999.0), 2), rnd.randint(0, 500),
        ))
    conn.executemany("INSERT INTO products VALUES (?,?,?,?,?)", products)

    orders = []
    for i in range(1, 40001):
        customer_id = rnd.randint(1, 5000)
        status = rnd.choices(STATUS_POOL, weights=STATUS_WEIGHTS)[0]
        orders.append((
            i, customer_id, status, rnd.choice(REGIONS),
            round(rnd.uniform(20.0, 10000.0), 2), _rand_dt(rnd),
            ORDER_REMARK_URGENT if rnd.random() < 0.10 else ORDER_REMARK_NORMAL,
        ))
    conn.executemany("INSERT INTO orders VALUES (?,?,?,?,?,?,?)", orders)

    items = []
    for i in range(120000):
        order_id = i // 3 + 1
        items.append((
            i + 1, order_id, rnd.randint(1, 60000),
            rnd.randint(1, 5), round(rnd.uniform(29.0, 1999.0), 2),
        ))
    conn.executemany("INSERT INTO order_items VALUES (?,?,?,?,?)", items)

    logs = []
    for i in range(1, 80001):
        logs.append((
            i, rnd.randint(1, 40000),
            rnd.choices(ACTIONS, weights=ACTION_WEIGHTS)[0],
            f"ops_{rnd.randint(1, 40)}", _rand_dt(rnd),
            "-".join(rnd.choices(PAYLOAD_WORDS, k=rnd.randint(1, 2))),
        ))
    conn.executemany("INSERT INTO audit_logs VALUES (?,?,?,?,?,?)", logs)

    conn.commit()
    conn.execute("PRAGMA optimize")
    conn.close()
    tmp.replace(BASE_DB)
    META_FILE.write_text(
        json.dumps({"schema_version": SCHEMA_VERSION, "generated_at": datetime.now().isoformat(timespec="seconds")}, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )


# ---------------------------------------------------------------------------
#  度量与执行
# ---------------------------------------------------------------------------

def _connect(path: Path | str, readonly: bool = False) -> sqlite3.Connection:
    if readonly:
        conn = sqlite3.connect(f"file:{Path(path).as_posix()}?mode=ro", uri=True, isolation_level=None)
    else:
        conn = sqlite3.connect(str(path), isolation_level=None)
    conn.row_factory = sqlite3.Row
    return conn


def measure_steps(conn: sqlite3.Connection, fn) -> int:
    """用 SQLite 进度回调统计虚拟机指令步数（确定性代价指标）。"""
    counter = [0]

    def handler() -> int:
        counter[0] += 1
        return 0

    conn.set_progress_handler(handler, PROGRESS_STEP)
    try:
        fn()
    finally:
        conn.set_progress_handler(None, 0)
    return counter[0] * PROGRESS_STEP


def query_steps(conn: sqlite3.Connection, sql: str, runs: int = 2) -> int:
    best = None
    for _ in range(runs):
        def run():
            conn.execute(sql).fetchall()
        s = measure_steps(conn, run)
        if best is None or s < best:
            best = s
    return best or 0


def explain_plan(conn: sqlite3.Connection, sql: str) -> list[str]:
    rows = conn.execute("EXPLAIN QUERY PLAN " + sql).fetchall()
    out = []
    for r in rows:
        detail = r[3] if len(r) > 3 else r[-1]
        out.append(str(detail))
    return out


def steps_to_ms(steps: int) -> float:
    return round(BASE_OVERHEAD_MS + steps / STEPS_PER_MS, 1)


def _write_batch(conn: sqlite3.Connection) -> None:
    """在事务中做一批写操作，用于测量索引维护成本（写放大）。"""
    conn.execute("BEGIN")
    try:
        base_id = 900001
        for i in range(400):
            conn.execute(
                "INSERT INTO orders(id, customer_id, status, region, amount, created_at, remark) VALUES (?,?,?,?,?,?,?)",
                (base_id + i, 1000 + i % 200, STATUS_POOL[i % len(STATUS_POOL)],
                 REGIONS[i % len(REGIONS)], 99.5 + i, "2024-06-30 12:00:00", ORDER_REMARK_NORMAL),
            )
        for i in range(800):
            conn.execute(
                "INSERT INTO order_items(id, order_id, product_id, qty, price) VALUES (?,?,?,?,?)",
                (base_id + i, base_id + (i % 400), 1 + i % 500, 1 + i % 3, 10.5 + i),
            )
        for i in range(400):
            conn.execute("UPDATE orders SET amount = amount + 1 WHERE id = ?", (base_id + i,))
        for i in range(300):
            conn.execute(
                "INSERT INTO audit_logs(id, order_id, action, operator, created_at, payload) VALUES (?,?,?,?,?,?)",
                (base_id + i, 2000 + i, ACTIONS[i % len(ACTIONS)], "ops_1", "2024-06-30 12:00:00", "batch-job"),
            )
    finally:
        conn.execute("ROLLBACK")


def write_steps(conn: sqlite3.Connection) -> int:
    def run():
        _write_batch(conn)
    return measure_steps(conn, run)


# ---------------------------------------------------------------------------
#  基线（无新增索引、无改写）
# ---------------------------------------------------------------------------

_baseline_lock = threading.Lock()
_baseline_cache: dict | None = None


def get_baseline() -> dict:
    global _baseline_cache
    with _baseline_lock:
        if _baseline_cache is not None:
            return _baseline_cache
        if BASELINE_FILE.exists():
            try:
                data = json.loads(BASELINE_FILE.read_text(encoding="utf-8"))
                if data.get("schema_version") == SCHEMA_VERSION and data.get("workload_hash") == workload_hash():
                    _baseline_cache = data
                    return data
            except Exception:
                pass
        conn = _connect(BASE_DB, readonly=True)
        try:
            tickets = {}
            for t in TICKETS:
                steps = query_steps(conn, t["sql"])
                tickets[t["id"]] = {
                    "steps": steps,
                    "ms": steps_to_ms(steps),
                    "plan": explain_plan(conn, t["sql"]),
                }
            conn.close()
            conn = None
            # 写压测需要在可写副本上执行（最后 ROLLBACK，不留下数据）
            tmp = DATA_DIR / f"_base_write_{uuid.uuid4().hex}.db"
            shutil.copyfile(BASE_DB, tmp)
            wconn = _connect(tmp)
            try:
                wsteps = write_steps(wconn)
            finally:
                wconn.close()
                if tmp.exists():
                    tmp.unlink()
            data = {
                "schema_version": SCHEMA_VERSION,
                "workload_hash": workload_hash(),
                "tickets": tickets,
                "write_steps": wsteps,
                "db_bytes": BASE_DB.stat().st_size,
            }
        finally:
            if conn is not None:
                conn.close()
        BASELINE_FILE.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        _baseline_cache = data
        return data


# ---------------------------------------------------------------------------
#  索引校验与仿真
# ---------------------------------------------------------------------------

def _index_name(table: str, cols: list[str], seq: int) -> str:
    raw = f"idx_c{seq}_{table}_{'_'.join(cols)}"
    return raw[:60]


def normalize_indexes(raw) -> list[dict]:
    """校验并规范化前端提交的索引定义。"""
    if raw is None:
        raw = []
    if not isinstance(raw, list):
        raise ValueError("indexes 必须是数组")
    if len(raw) > 12:
        raise ValueError("一次最多提交 12 个索引")
    out = []
    seen = set()
    for i, item in enumerate(raw):
        if not isinstance(item, dict):
            raise ValueError("索引定义格式不正确")
        table = str(item.get("table", "")).strip()
        if table not in TABLES:
            raise ValueError(f"不支持的表：{table or '(空)'}")
        cols = item.get("cols")
        if not isinstance(cols, list) or not cols:
            raise ValueError(f"表 {table} 的索引至少需要 1 列")
        if len(cols) > 4:
            raise ValueError(f"表 {table} 的索引最多 4 列")
        allowed = [c["name"] for c in TABLES[table]["columns"]]
        clean_cols = []
        for c in cols:
            c = str(c).strip()
            if c not in allowed:
                raise ValueError(f"表 {table} 不存在列 {c or '(空)'}")
            if c in clean_cols:
                raise ValueError(f"索引列重复：{table}.{c}")
            clean_cols.append(c)
        key = (table, tuple(clean_cols))
        if key in seen:
            raise ValueError(f"重复的索引定义：{table}({', '.join(clean_cols)})")
        seen.add(key)
        out.append({
            "table": table,
            "cols": clean_cols,
            "name": _index_name(table, clean_cols, i + 1),
        })
    return out


def normalize_rewrites(raw) -> list[str]:
    if raw is None:
        raw = []
    if not isinstance(raw, list):
        raise ValueError("rewrites 必须是数组")
    valid = {t["id"] for t in TICKETS if t.get("rewrite")}
    out = []
    for r in raw:
        r = str(r)
        if r not in valid:
            raise ValueError(f"工单 {r} 没有可用的改写项")
        if r not in out:
            out.append(r)
    return out


def p95(values: list[float]) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    idx = max(0, math.ceil(0.95 * len(ordered)) - 1)
    return ordered[idx]


def grade_of(score: float) -> str:
    if score >= 85:
        return "A"
    if score >= 70:
        return "B"
    if score >= 55:
        return "C"
    return "D"


_sim_lock = threading.Lock()
_sim_cache: dict[str, dict] = {}


def simulate(indexes_raw, rewrites_raw=None) -> dict:
    """在数据库副本上真实建索引并重跑 workload，返回仿真结果（带缓存）。"""
    indexes = normalize_indexes(indexes_raw)
    rewrites = normalize_rewrites(rewrites_raw)
    key = json.dumps({"i": [(x["table"], x["cols"]) for x in indexes], "r": rewrites}, ensure_ascii=False, sort_keys=True)
    with _sim_lock:
        if key in _sim_cache:
            return _sim_cache[key]
        result = _simulate_uncached(indexes, rewrites)
        if len(_sim_cache) > 200:
            _sim_cache.clear()
        _sim_cache[key] = result
        return result


def _simulate_uncached(indexes: list[dict], rewrites: list[str]) -> dict:
    baseline = get_baseline()
    rewrite_set = set(rewrites)
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    tmp = DATA_DIR / f"_sim_{uuid.uuid4().hex}.db"
    shutil.copyfile(BASE_DB, tmp)
    conn = None
    try:
        conn = _connect(tmp)
        errors = []
        sizes = []
        base_bytes = tmp.stat().st_size
        for idx in indexes:
            sql = f'CREATE INDEX "{idx["name"]}" ON "{idx["table"]}" ({", ".join(idx["cols"])})'
            try:
                conn.execute(sql)
            except Exception as e:  # pragma: no cover
                errors.append(f'{idx["table"]}({", ".join(idx["cols"])}): {e}')
        conn.execute("ANALYZE")
        after_bytes = tmp.stat().st_size
        total_index_bytes = max(0, after_bytes - base_bytes)
        # 每个索引单独估算大小：实际总增量按列数/行数近似分摊，仅用于展示
        total_weight = 0.0
        weights = []
        for idx in indexes:
            row_count = TABLES[idx["table"]]["rows"]
            w = row_count * (8 + 6 * len(idx["cols"]))
            weights.append(w)
            total_weight += w
        for idx, w in zip(indexes, weights):
            mb = round((total_index_bytes / (1024 * 1024)) * (w / total_weight), 3) if total_weight else 0.0
            sizes.append({
                "table": idx["table"], "cols": idx["cols"], "name": idx["name"],
                "size_mb": mb, "rows": TABLES[idx["table"]]["rows"],
            })
        storage_mb = round(total_index_bytes / (1024 * 1024), 2)

        ticket_rows = []
        simulated_tickets = [t for t in TICKETS if t["simulated"]]
        for t in TICKETS:
            base = baseline["tickets"][t["id"]]
            rewritten = bool(t["id"] in rewrite_set and t.get("rewrite"))
            sql = t["rewrite"]["sql"] if rewritten else t["sql"]
            steps_after = query_steps(conn, sql)
            ms_after = steps_to_ms(steps_after)
            plan_after = explain_plan(conn, sql)
            sla_ms = t["sla_ms"]
            sla_met = None
            if t["simulated"] and sla_ms is not None:
                sla_met = ms_after <= sla_ms
            ticket_rows.append({
                "id": t["id"], "title": t["title"], "priority": t["priority"],
                "simulated": t["simulated"], "rewritten": rewritten,
                "before_ms": base["ms"], "after_ms": ms_after,
                "steps_before": base["steps"], "steps_after": steps_after,
                "plan_before": base["plan"], "plan_after": plan_after,
                "sla_ms": sla_ms, "sla_met": sla_met,
                "sql_before": t["sql"], "sql_after": sql,
                "fix_hint": t["fix_hint"],
            })

        sim_rows = [r for r in ticket_rows if r["simulated"]]
        sla_total = len(sim_rows)
        sla_met = sum(1 for r in sim_rows if r["sla_met"])
        p95_before = p95([r["before_ms"] for r in sim_rows])
        p95_after = p95([r["after_ms"] for r in sim_rows])
        improvement_pct = round(max(0.0, (p95_before - p95_after) / p95_before * 100.0), 1) if p95_before else 0.0

        w_steps = write_steps(conn)
        base_w = baseline["write_steps"] or 1
        write_amp = round(w_steps / base_w, 2)

        violations = []
        if len(indexes) > BUDGET["index_max"]:
            violations.append(f'索引数量 {len(indexes)} 个，超过上限 {BUDGET["index_max"]} 个')
        if storage_mb > BUDGET["storage_mb"]:
            violations.append(f'索引存储 {storage_mb} MB，超过预算 {BUDGET["storage_mb"]} MB')
        if write_amp > BUDGET["write_amp"]:
            violations.append(f'写放大 {write_amp}×，超过上限 {BUDGET["write_amp"]}×')
        budget_ok = not violations

        sla_ratio = sla_met / sla_total if sla_total else 0.0
        score = 60.0 * sla_ratio + 25.0 * min(improvement_pct, 100.0) / 100.0 + (15.0 if budget_ok else 0.0)
        if not budget_ok:
            score = min(score, 59.0)
        score = round(score, 1)
        grade = grade_of(score)

        result = {
            "indexes": sizes,
            "tickets": ticket_rows,
            "rewrites": rewrites,
            "summary": {
                "p95_before_ms": p95_before,
                "p95_after_ms": p95_after,
                "improvement_pct": improvement_pct,
                "sla_met": sla_met,
                "sla_total": sla_total,
                "sla_ratio": round(sla_ratio, 3),
                "index_count": len(indexes),
                "index_max": BUDGET["index_max"],
                "storage_mb": storage_mb,
                "storage_limit_mb": BUDGET["storage_mb"],
                "write_amp": write_amp,
                "write_amp_limit": BUDGET["write_amp"],
                "write_steps_baseline": base_w,
                "write_steps_after": w_steps,
                "budget_ok": budget_ok,
                "violations": violations,
                "score": score,
                "grade": grade,
                "errors": errors,
            },
        }
        return result
    finally:
        if conn is not None:
            conn.close()
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass


# ---------------------------------------------------------------------------
#  对外数据
# ---------------------------------------------------------------------------

def get_overview() -> dict:
    baseline = get_baseline()
    tickets = []
    for t in TICKETS:
        base = baseline["tickets"][t["id"]]
        tickets.append({
            "id": t["id"], "title": t["title"], "priority": t["priority"], "topic": t["topic"],
            "sql": t["sql"], "required": t["required"], "optional": t["optional"],
            "sla_ms": t["sla_ms"], "simulated": t["simulated"],
            "rewrite": t["rewrite"], "fix_hint": t["fix_hint"],
            "baseline_ms": base["ms"], "baseline_steps": base["steps"], "baseline_plan": base["plan"],
        })
    tables = []
    for name, meta in TABLES.items():
        tables.append({
            "name": name, "label": meta["label"], "rows": meta["rows"],
            "write_qps": meta["write_qps"], "owner": meta["owner"], "window": meta["window"],
            "columns": meta["columns"],
        })
    return {
        "company": "星河商城 · 交易中台",
        "scenario": "订单库慢查询治理与索引方案评审",
        "budget": BUDGET,
        "tables": tables,
        "tickets": tickets,
        "cause_tags": CAUSE_TAGS,
        "high_write_tables": sorted(HIGH_WRITE_TABLES),
        "low_cardinality_cols": sorted(LOW_CARDINALITY_COLS),
        "long_text_cols": sorted(LONG_TEXT_COLS),
        "ticket_count": len(TICKETS),
        "simulated_count": sum(1 for t in TICKETS if t["simulated"]),
    }


def diagnose(ticket_id: str, tags, note: str = "") -> dict:
    if ticket_id not in TICKET_BY_ID:
        raise ValueError(f"未知工单：{ticket_id}")
    t = TICKET_BY_ID[ticket_id]
    if not isinstance(tags, list):
        raise ValueError("tags 必须是数组")
    valid = {c["key"] for c in CAUSE_TAGS}
    clean = []
    for tag in tags:
        tag = str(tag)
        if tag not in valid:
            raise ValueError(f"未知根因标签：{tag}")
        if tag not in clean:
            clean.append(tag)
    required = set(t["required"])
    optional = set(t["optional"])
    selected = set(clean)
    matched = sorted(selected & required)
    missed = sorted(required - selected)
    wrong = sorted(selected - required - optional)
    if required <= selected <= (required | optional):
        correct = True
        score = 100
        verdict = "正确"
    elif not wrong and matched:
        correct = False
        score = int(100 * len(matched) / max(1, len(required)))
        verdict = "部分正确"
    else:
        correct = False
        score = 0
        verdict = "不正确"
    return {
        "ticket_id": ticket_id,
        "correct": correct,
        "score": score,
        "verdict": verdict,
        "matched": matched,
        "missed": missed,
        "wrong": wrong,
        "explanation": t["explanation"],
        "fix_hint": t["fix_hint"],
        "required": t["required"],
        "optional": t["optional"],
        "note": (note or "")[:500],
    }
