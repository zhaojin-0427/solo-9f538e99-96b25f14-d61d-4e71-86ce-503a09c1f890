"""领域服务：登记、承托安全核对、工单状态机、开拆清单。

所有写操作都在 `Database.write_tx()` 的 `BEGIN IMMEDIATE` 事务内完成，
核对依据是事务内重新读到的最新已入账状态（含本事务刚写入的在办单）。
"""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from typing import Any

from .db import Database
from .errors import APIError
from .schemas import CancelIn, ClaimIn, PieceIn, StandIn

# 件状态
IN_PLACE = "in_place"   # 原位：可领单
ACTIVE = "active"       # 已有在办单：领单后、报拆完前
DISMANTLED = "done"     # 已报拆完：离场

# 单状态
ORDER_ACTIVE = "active"
ORDER_COMPLETED = "completed"
ORDER_CANCELLED = "cancelled"


# ---------------------------------------------------------------------------
# 序列化与读取辅助
# ---------------------------------------------------------------------------

def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _stand_brief(row: sqlite3.Row) -> dict[str, Any]:
    return {"id": row["id"], "code": row["code"], "name": row["name"], "note": row["note"]}


def piece_dict(conn: sqlite3.Connection, row: sqlite3.Row) -> dict[str, Any]:
    supports_rows = conn.execute(
        """
        SELECT s.id AS id, s.code AS code, s.name AS name, s.note AS note,
               (SELECT GROUP_CONCAT(o.order_no, '||')
                  FROM orders o
                 WHERE o.stand_id = s.id AND o.status = 'active') AS committed_orders
          FROM piece_stands ps
          JOIN stands s ON s.id = ps.stand_id
         WHERE ps.piece_id = ?
         ORDER BY s.code
        """,
        (row["id"],),
    ).fetchall()
    supports: list[dict[str, Any]] = []
    for r in supports_rows:
        committed = [x for x in (r["committed_orders"] or "").split("||") if x]
        supports.append(
            {
                "id": r["id"],
                "code": r["code"],
                "name": r["name"],
                "note": r["note"],
                "committed_by_orders": committed,
                "currently_available": not committed,
            }
        )
    active_order = conn.execute(
        "SELECT order_no, worker, claimed_at FROM orders WHERE piece_id=? AND status='active'",
        (row["id"],),
    ).fetchone()
    return {
        "id": row["id"],
        "code": row["code"],
        "name": row["name"],
        "floor": bool(row["floor"]),
        "status": row["status"],
        "status_label": {"in_place": "原位", "active": "在办", "done": "已拆完"}.get(
            row["status"], row["status"]
        ),
        "registered_at": row["registered_at"],
        "updated_at": row["updated_at"],
        "supports": supports,
        "stand_codes": [s["code"] for s in supports],
        "support_count": len(supports),
        "effective_support_count": sum(1 for s in supports if s["currently_available"]),
        "active_order_no": active_order["order_no"] if active_order else None,
        "active_worker": active_order["worker"] if active_order else None,
    }


def order_dict(conn: sqlite3.Connection, row: sqlite3.Row) -> dict[str, Any]:
    piece = conn.execute(
        "SELECT id, code, name, floor, status FROM pieces WHERE id=?", (row["piece_id"],)
    ).fetchone()
    stand = None
    if row["stand_id"] is not None:
        s = conn.execute(
            "SELECT id, code, name, note FROM stands WHERE id=?", (row["stand_id"],)
        ).fetchone()
        stand = _stand_brief(s) if s else None
    return {
        "id": row["id"],
        "order_no": row["order_no"],
        "piece_id": row["piece_id"],
        "piece": dict(piece) if piece else None,
        "stand_id": row["stand_id"],
        "stand": stand,
        "worker": row["worker"],
        "status": row["status"],
        "status_label": {
            "active": "在办",
            "completed": "已报拆完",
            "cancelled": "已撤单",
        }.get(row["status"], row["status"]),
        "claim_note": row["claim_note"],
        "confirmed_in_place": bool(row["confirmed_in_place"]),
        "cancel_reason": row["cancel_reason"],
        "created_at": row["created_at"],
        "claimed_at": row["claimed_at"],
        "closed_at": row["closed_at"],
    }


def _find_piece(conn: sqlite3.Connection, code: str | None, piece_id: int | None) -> sqlite3.Row:
    if code:
        row = conn.execute("SELECT * FROM pieces WHERE code=?", (code,)).fetchone()
    elif piece_id is not None:
        row = conn.execute("SELECT * FROM pieces WHERE id=?", (piece_id,)).fetchone()
    else:
        raise APIError(400, "PIECE_REFERENCE_REQUIRED", "必须提供 piece_code 或 piece_id")
    if row is None:
        ref = code if code is not None else f"id={piece_id}"
        raise APIError(404, "PIECE_NOT_FOUND", f"展品件不存在：{ref}")
    return row


def _find_stand(conn: sqlite3.Connection, code: str | None, stand_id: int | None) -> sqlite3.Row:
    if code:
        row = conn.execute("SELECT * FROM stands WHERE code=?", (code,)).fetchone()
    elif stand_id is not None:
        row = conn.execute("SELECT * FROM stands WHERE id=?", (stand_id,)).fetchone()
    else:
        raise APIError(400, "STAND_REFERENCE_REQUIRED", "必须提供 stand_code 或 stand_id")
    if row is None:
        ref = code if code is not None else f"id={stand_id}"
        raise APIError(404, "STAND_NOT_FOUND", f"支架不存在：{ref}")
    return row


def _load_order(conn: sqlite3.Connection, order_no: str) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM orders WHERE order_no=?", (order_no,)).fetchone()
    if row is None:
        raise APIError(404, "ORDER_NOT_FOUND", f"工单不存在：{order_no}")
    return row


def _record_event(
    conn: sqlite3.Connection,
    action: str,
    entity_type: str = "",
    entity_code: str = "",
    order_no: str = "",
    detail: dict[str, Any] | None = None,
) -> None:
    conn.execute(
        """
        INSERT INTO audit_events(action, entity_type, entity_code, order_no, detail)
        VALUES (?, ?, ?, ?, ?)
        """,
        (action, entity_type, entity_code, order_no, json.dumps(detail or {}, ensure_ascii=False)),
    )


def _bump_revision(conn: sqlite3.Connection) -> int:
    row = conn.execute(
        "UPDATE counters SET value = value + 1 WHERE key = 'revision' RETURNING value"
    ).fetchone()
    return int(row[0])


def _next_order_no(conn: sqlite3.Connection) -> str:
    row = conn.execute(
        "UPDATE counters SET value = value + 1 WHERE key = 'order_seq' RETURNING value"
    ).fetchone()
    seq = int(row[0])
    day = datetime.now(timezone.utc).strftime("%Y%m%d")
    return f"WO-{day}-{seq:04d}"


def _active_committed_stand_ids(conn: sqlite3.Connection) -> set[int]:
    rows = conn.execute(
        "SELECT DISTINCT stand_id FROM orders WHERE status = 'active' AND stand_id IS NOT NULL"
    ).fetchall()
    return {int(r[0]) for r in rows}


def load_graph(conn: sqlite3.Connection) -> dict[str, list[dict[str, Any]]]:
    """一次性载入支架与件-支架关系（调用方须处于同一快照/事务内）。"""
    stands = [_stand_brief(r) for r in conn.execute("SELECT * FROM stands ORDER BY code")]
    pieces: list[dict[str, Any]] = []
    for p in conn.execute("SELECT * FROM pieces ORDER BY code"):
        supp = [
            _stand_brief(r)
            for r in conn.execute(
                """
                SELECT s.id, s.code, s.name, s.note
                  FROM piece_stands ps JOIN stands s ON s.id = ps.stand_id
                 WHERE ps.piece_id = ? ORDER BY s.code
                """,
                (p["id"],),
            )
        ]
        pieces.append(
            {
                "id": p["id"],
                "code": p["code"],
                "name": p["name"],
                "floor": bool(p["floor"]),
                "status": p["status"],
                "supports": supp,
            }
        )
    return {"stands": stands, "pieces": pieces}


def _own_committed_stand_map(conn: sqlite3.Connection) -> dict[int, int]:
    """件 → 它自己的在办单所绑定支架 id（无绑定/无在办单则不在映射里）。

    自己工单绑定的支架是“本件先行拆除”的对象，不能算成让本件失托的外部占用；
    只有**别的在办单**占用的支架才会让该件失去承托。
    """
    rows = conn.execute(
        """
        SELECT piece_id, stand_id FROM orders
         WHERE status = 'active' AND stand_id IS NOT NULL
        """
    ).fetchall()
    return {int(r["piece_id"]): int(r["stand_id"]) for r in rows}


def _violations_for_graph(
    graph: dict[str, list[dict[str, Any]]],
    blocked_global: set[int],
    own_stand_by_piece: dict[int, int] | None = None,
    self_piece_id: int | None = None,
    self_stand_id: int | None = None,
) -> list[dict[str, Any]]:
    """按“不可用支架”集合列出全部在场非落地件的失托违例（含空承托登记）。

    计算某件的可用支架时，会从 blocked 中剔除该件**自己在办单**绑定的支架。
    `self_piece_id/self_stand_id` 用于领单/清单推演：模拟该件正在开立的新单
    绑定某支架——该支架对本件同样不算外部占用（是它自己先行拆除的支架）。
    """
    own_stand_by_piece = dict(own_stand_by_piece or {})
    violations: list[dict[str, Any]] = []
    for p in graph["pieces"]:
        if p["floor"] or p["status"] == DISMANTLED:
            continue
        registered = p["supports"]
        codes = [s["code"] for s in registered]
        if not registered:
            violations.append(
                {
                    "piece_code": p["code"],
                    "piece_name": p["name"],
                    "reason": "EMPTY_SUPPORT_SET",
                    "message": f"件 {p['code']} 不是落地件却没有登记任何承托支架",
                    "registered_stand_codes": [],
                    "blocked_stand_codes": [],
                }
            )
            continue
        own_stand = own_stand_by_piece.get(p["id"])
        # 自己已有在办单的件：占用自己支架是既成事实，不算失托/外部违例；
        # 只有正在模拟的“新单”（self_piece_id）才做自身最后支架核对。
        is_self_proposal = (
            self_piece_id is not None
            and self_stand_id is not None
            and p["id"] == self_piece_id
        )
        if own_stand is not None and not is_self_proposal:
            continue
        # 模拟新单：本件自己要绑的支架（对本件不算外部占用）。
        self_stand = self_stand_id if is_self_proposal else None
        # 外部占用 = 全局阻塞中、不属于本件自己这张单的支架。
        external_blocked = {
            x for x in blocked_global if x != self_stand
        }
        if is_self_proposal:
            # 自身规则：除自己绑定的这一副外，还须有一副未被别人占用的支架。
            external_remaining = [
                s for s in registered
                if s["id"] != self_stand and s["id"] not in external_blocked
            ]
            if not external_remaining:
                own_code = next(
                    (s["code"] for s in registered if s["id"] == self_stand), ""
                )
                violations.append(
                    {
                        "piece_code": p["code"],
                        "piece_name": p["name"],
                        "reason": "SELF_LAST_STAND_BOUND",
                        "message": (
                            f"件 {p['code']} 不能绑定自己最后一副可用支架 {own_code}："
                            "报拆完前它自身仍须保留至少一副未被占用的承托支架"
                        ),
                        "registered_stand_codes": codes,
                        "blocked_stand_codes": [
                            s["code"] for s in registered if s["id"] in external_blocked
                        ],
                    }
                )
            continue
        remaining = [s for s in registered if s["id"] not in external_blocked]
        if not remaining:
            violations.append(
                {
                    "piece_code": p["code"],
                    "piece_name": p["name"],
                    "reason": "LAST_SUPPORT_LOST",
                    "message": (
                        f"在场件 {p['code']}（{p['name'] or '未命名'}）将失去最后一个支架："
                        f"{', '.join(s['code'] for s in registered)} 均不可用"
                    ),
                    "registered_stand_codes": codes,
                    "blocked_stand_codes": [
                        s["code"] for s in registered if s["id"] in external_blocked
                    ],
                }
            )
    return violations


def stranded_pieces(
    graph: dict[str, list[dict[str, Any]]],
    committed_stand_ids: set[int],
    own_stand_by_piece: dict[int, int] | None = None,
) -> list[dict[str, Any]]:
    """按当前已入账占用情况，列出**已失托**的在场非落地件（旧账遗留也会被列出）。

    失托 = 登记的承托支架全部被**其他在办单**占用（或根本没登记承托支架）。
    自己手里有在办单（含绑定了自己支架）的件不属于失托件——它正在被拆除流程处理；
    失托件补正（重新登记出至少一副未被占用的支架）前不能领单。
    """
    own_piece_ids = set((own_stand_by_piece or {}).keys())
    results = _violations_for_graph(
        graph, set(committed_stand_ids), own_stand_by_piece
    )
    return [v for v in results if _piece_id_of(graph, v["piece_code"]) not in own_piece_ids]


def _piece_id_of(
    graph: dict[str, list[dict[str, Any]]], code: str
) -> int | None:
    for p in graph["pieces"]:
        if p["code"] == code:
            return int(p["id"])
    return None


def new_violations(
    graph: dict[str, list[dict[str, Any]]],
    committed_stand_ids: set[int],
    extra_stand_id: int | None = None,
    own_stand_by_piece: dict[int, int] | None = None,
    self_piece_id: int | None = None,
    self_stand_id: int | None = None,
) -> list[dict[str, Any]]:
    """返回“在当前占用之上再占用 `extra_stand_id`”后**新增**的失托件。

    旧账里已经失托的件（例如承托支架早被别的在办单占用）不算本笔新增，
    因而不会阻塞与之无关的领单；只有本笔操作真正让某个此前仍有承托的件
    失去最后一副可用支架时才计入。
    """
    # “之前”：当前真实在办占用下已存在的失托件（不含任何模拟新单）。
    before = {
        v["piece_code"]
        for v in stranded_pieces(graph, committed_stand_ids, own_stand_by_piece)
    }
    # “之后”：在真实占用之上再占用 extra_stand_id，并叠加模拟新单的自身映射。
    blocked_after = set(committed_stand_ids)
    if extra_stand_id is not None:
        blocked_after.add(extra_stand_id)
    after = _violations_for_graph(
        graph,
        blocked_after,
        own_stand_by_piece,
        self_piece_id,
        self_stand_id,
    )
    return [v for v in after if v["piece_code"] not in before]


# ---------------------------------------------------------------------------
# 登记
# ---------------------------------------------------------------------------

def _registration_violations(
    conn: sqlite3.Connection,
    piece_id: int,
    floor: bool,
    linked_codes: list[str],
) -> list[dict[str, Any]]:
    """登记/改填后的入账核对（非落地在场件）：至少留一副未被在办单占用的支架。

    只核对本次登记的这一件——它是本笔事务唯一改动的承托关系；
    其他件的既有失托属于旧账，可逐件补正，不在此拦截。
    """
    if floor:
        return []
    if not linked_codes:
        return [
            {
                "reason": "EMPTY_SUPPORT_SET",
                "message": "非落地件必须登记至少一副承托支架（落地件才可留空）",
                "registered_stand_codes": [],
                "blocked_stand_codes": [],
            }
        ]
    placeholders = ",".join("?" for _ in linked_codes)
    rows = conn.execute(
        f"""
        SELECT s.code AS code,
               (SELECT GROUP_CONCAT(o.order_no, '||')
                  FROM orders o
                 WHERE o.stand_id = s.id AND o.status = 'active') AS committed_orders
          FROM piece_stands ps JOIN stands s ON s.id = ps.stand_id
         WHERE ps.piece_id = ? AND s.code IN ({placeholders})
         ORDER BY s.code
        """,
        (piece_id, *linked_codes),
    ).fetchall()
    blocked = [r["code"] for r in rows if r["committed_orders"]]
    available = [r["code"] for r in rows if not r["committed_orders"]]
    if not available:
        return [
            {
                "reason": "NO_AVAILABLE_STAND",
                "message": (
                    "登记核对未通过：该件登记的支架 "
                    f"{', '.join(r['code'] for r in rows)} 均已被在办单占用，"
                    "至少要留一副当前可用的支架，整笔登记退回"
                ),
                "registered_stand_codes": [r["code"] for r in rows],
                "blocked_stand_codes": blocked,
            }
        ]
    return []


def register_stand(db: Database, payload: StandIn) -> dict[str, Any]:
    with db.write_tx() as conn:
        exists = conn.execute("SELECT id FROM stands WHERE code=?", (payload.code,)).fetchone()
        if exists is not None:
            raise APIError(
                409,
                "STAND_EXISTS",
                f"支架编号已存在：{payload.code}",
                {"stand_code": payload.code, "stand_id": exists["id"]},
            )
        cur = conn.execute(
            "INSERT INTO stands(code, name, note) VALUES (?, ?, ?)",
            (payload.code.strip(), payload.name.strip(), payload.note.strip()),
        )
        _record_event(conn, "STAND_REGISTERED", "stand", payload.code, detail=payload.model_dump())
        _bump_revision(conn)
        row = conn.execute("SELECT * FROM stands WHERE id=?", (cur.lastrowid,)).fetchone()
        return _stand_brief(row)


def _upsert_stand_in_tx(
    conn: sqlite3.Connection, code: str, name: str = ""
) -> sqlite3.Row:
    conn.execute(
        "INSERT INTO stands(code, name) VALUES (?, ?) ON CONFLICT(code) DO NOTHING",
        (code, name or code),
    )
    return conn.execute("SELECT * FROM stands WHERE code=?", (code,)).fetchone()


def register_piece(db: Database, payload: PieceIn) -> dict[str, Any]:
    codes = payload.all_stand_codes()
    with db.write_tx() as conn:
        existing = conn.execute("SELECT id, status FROM pieces WHERE code=?", (payload.code,)).fetchone()
        if existing is not None:
            raise APIError(
                409,
                "PIECE_EXISTS",
                f"展品件编号已登记：{payload.code}（如需修改承托登记请用 PUT /api/pieces/{{code}}）",
                {"piece_code": payload.code, "status": existing["status"]},
            )
        cur = conn.execute(
            "INSERT INTO pieces(code, name, floor, status) VALUES (?, ?, ?, 'in_place')",
            (payload.code.strip(), payload.name.strip(), 1 if payload.floor else 0),
        )
        piece_id = int(cur.lastrowid)
        # 兼容 supports 中附带的支架名称。
        name_by_code: dict[str, str] = {}
        for ref in payload.supports:
            code = ref.ref_code()
            if code and ref.name:
                name_by_code[code] = ref.name.strip()
        linked: list[str] = []
        for code in codes:
            stand = _upsert_stand_in_tx(conn, code, name_by_code.get(code, ""))
            conn.execute(
                "INSERT OR IGNORE INTO piece_stands(piece_id, stand_id) VALUES (?, ?)",
                (piece_id, stand["id"]),
            )
            linked.append(code)
        # 入账时占用核对：非落地件至少留一副当前未被在办单占用的支架，否则整笔回滚。
        violations = _registration_violations(conn, piece_id, payload.floor, linked)
        if violations:
            raise APIError(
                409,
                "NO_AVAILABLE_STAND",
                "登记被退回：按当前已入账的支架占用情况，该件没有任何可用支架",
                {"piece_code": payload.code, "violations": violations},
            )
        _record_event(
            conn,
            "PIECE_REGISTERED",
            "piece",
            payload.code,
            detail={"floor": payload.floor, "stand_codes": linked},
        )
        _bump_revision(conn)
        row = conn.execute("SELECT * FROM pieces WHERE id=?", (piece_id,)).fetchone()
        return piece_dict(conn, row)


def update_piece(db: Database, code: str, payload: PieceIn) -> dict[str, Any]:
    """重新登记一件的就位信息与承托支架集合（替换式）。"""
    codes = payload.all_stand_codes()
    with db.write_tx() as conn:
        piece = _find_piece(conn, code, None)
        if piece["status"] == ACTIVE:
            raise APIError(
                409,
                "PIECE_IN_ACTIVE_ORDER",
                f"件 {code} 已有在办单，领单期间不能变更承托登记；请先报完或撤单",
                {"piece_code": code, "status": piece["status"]},
            )
        conn.execute(
            "UPDATE pieces SET name=?, floor=?, updated_at=datetime('now') WHERE id=?",
            (payload.name.strip(), 1 if payload.floor else 0, piece["id"]),
        )
        conn.execute("DELETE FROM piece_stands WHERE piece_id=?", (piece["id"],))
        linked: list[str] = []
        for stand_code in codes:
            stand = _upsert_stand_in_tx(conn, stand_code)
            conn.execute(
                "INSERT OR IGNORE INTO piece_stands(piece_id, stand_id) VALUES (?, ?)",
                (piece["id"], stand["id"]),
            )
            linked.append(stand_code)
        # 改填同样按入账时占用核对：非落地件改后必须至少有一副可用支架，否则整笔回滚。
        violations = _registration_violations(conn, piece["id"], payload.floor, linked)
        if violations:
            raise APIError(
                409,
                "NO_AVAILABLE_STAND",
                "改填被退回：按当前已入账的支架占用情况，该件将没有任何可用支架",
                {"piece_code": code, "violations": violations},
            )
        _record_event(
            conn,
            "PIECE_UPDATED",
            "piece",
            code,
            detail={"floor": payload.floor, "stand_codes": linked},
        )
        _bump_revision(conn)
        row = conn.execute("SELECT * FROM pieces WHERE id=?", (piece["id"],)).fetchone()
        return piece_dict(conn, row)


# ---------------------------------------------------------------------------
# 工单：领单 / 报拆完 / 撤单
# ---------------------------------------------------------------------------

def claim_order(db: Database, payload: ClaimIn) -> dict[str, Any]:
    with db.write_tx() as conn:
        piece = _find_piece(conn, payload.piece_code, payload.piece_id)

        # 1) 只给原位件发单；在办件直接回应当前单号（并发双领的串行化兜底）。
        if piece["status"] == ACTIVE:
            current = conn.execute(
                "SELECT order_no FROM orders WHERE piece_id=? AND status='active'",
                (piece["id"],),
            ).fetchone()
            raise APIError(
                409,
                "PIECE_ALREADY_HAS_ACTIVE_ORDER",
                f"件 {piece['code']} 已有在办单 {current['order_no'] if current else ''}，"
                "不能重复发单",
                {
                    "piece_code": piece["code"],
                    "current_order_no": current["order_no"] if current else None,
                },
            )
        if piece["status"] == DISMANTLED:
            raise APIError(
                409,
                "PIECE_DISMANTLED",
                f"件 {piece['code']} 已报拆完离场，不能再领单",
                {"piece_code": piece["code"], "status": DISMANTLED},
            )

        # 2) 可选绑定支架：必须是该件登记过的、能独立承托它的支架。
        stand_row = None
        if payload.stand_code or payload.stand_id is not None:
            stand_row = _find_stand(conn, payload.stand_code, payload.stand_id)
            link = conn.execute(
                "SELECT 1 FROM piece_stands WHERE piece_id=? AND stand_id=?",
                (piece["id"], stand_row["id"]),
            ).fetchone()
            if link is None:
                raise APIError(
                    400,
                    "STAND_NOT_IN_SUPPORT_SET",
                    f"支架 {stand_row['code']} 未登记为件 {piece['code']} 的独立承托支架",
                    {
                        "piece_code": piece["code"],
                        "stand_code": stand_row["code"],
                        "registered_stand_codes": [
                            r["code"]
                            for r in conn.execute(
                                """
                                SELECT s.code FROM piece_stands ps
                                JOIN stands s ON s.id = ps.stand_id
                                WHERE ps.piece_id=? ORDER BY s.code
                                """,
                                (piece["id"],),
                            )
                        ],
                    },
                )

        # 3) 失托件补正前不能领单：按入账时的占用情况，该件自己得先有可用支架
        #    （旧账遗留的失托件用 PUT /api/pieces/{code} 逐件补正后才能开工）。
        graph = load_graph(conn)
        committed_before = _active_committed_stand_ids(conn)
        own_map = _own_committed_stand_map(conn)
        already_stranded = {
            v["piece_code"]: v
            for v in stranded_pieces(graph, committed_before, own_map)
        }
        if piece["code"] in already_stranded:
            v = already_stranded[piece["code"]]
            raise APIError(
                409,
                "PIECE_STRANDED",
                f"件 {piece['code']} 当前已失托（{v['message']}），"
                "补正承托登记、留出至少一副可用支架前不能领单",
                {
                    "piece_code": piece["code"],
                    "reason": v["reason"],
                    "registered_stand_codes": v["registered_stand_codes"],
                    "blocked_stand_codes": v["blocked_stand_codes"],
                    "remediation": "PUT /api/pieces/{code} 重新登记未被占用的承托支架",
                },
            )

        # 4) 生成单号并先落账（含部分唯一索引兜底并发同件双发）。
        order_no = _next_order_no(conn)
        try:
            conn.execute(
                """
                INSERT INTO orders(order_no, piece_id, stand_id, worker, status, claim_note)
                VALUES (?, ?, ?, ?, 'active', ?)
                """,
                (
                    order_no,
                    piece["id"],
                    stand_row["id"] if stand_row is not None else None,
                    payload.worker.strip(),
                    payload.note.strip(),
                ),
            )
        except sqlite3.IntegrityError as exc:  # 理论上由状态检查先行拦截，这里是硬兜底
            raise APIError(
                409,
                "DUPLICATE_ACTIVE_ORDER",
                f"并发领单冲突：件 {piece['code']} 已存在在办单",
                {"piece_code": piece["code"]},
            ) from exc

        conn.execute(
            "UPDATE pieces SET status='active', updated_at=datetime('now') WHERE id=?",
            (piece["id"],),
        )

        # 5) 按入账后的最新状态核对：只拒绝“本笔领单新增的失托”。
        #    关系图（件-支架登记）在本事务里没有变化，复用落账前载入的同一份 graph；
        #    基线占用 = 不含本单的 committed_before，本笔影响 = 新绑定的支架。
        #    旧账里已经失托的件不在此拦截——它们走逐件补正流程；
        #    其他件只要本笔之后不新增失托，就可以继续开工。
        bound_stand_id = stand_row["id"] if stand_row is not None else None
        violations = new_violations(
            graph,
            committed_before,
            bound_stand_id,
            own_map,
            self_piece_id=piece["id"],
            self_stand_id=bound_stand_id,
        )
        # 自绑最后一副可用支架与外部失托统一归入 LAST_SUPPORT_LOST 退回。
        for v in violations:
            if v.get("reason") == "SELF_LAST_STAND_BOUND":
                v["reason"] = "LAST_SUPPORT_LOST"
        # 不带支架领单（bound_stand_id 为 None）不会新增任何占用，因此不会新增失托。
        if violations:
            # 抛错会触发 write_tx 回滚，刚写入的工单一并撤销。
            raise APIError(
                409,
                "LAST_SUPPORT_LOST",
                "领单核对未通过：该领单会让在场件失去最后一个支架，工单不予入账",
                {"violations": violations},
            )

        _record_event(
            conn,
            "ORDER_CLAIMED",
            "order",
            order_no,
            order_no=order_no,
            detail={
                "piece_code": piece["code"],
                "piece_id": piece["id"],
                "stand_code": stand_row["code"] if stand_row else None,
                "worker": payload.worker.strip(),
            },
        )
        revision = _bump_revision(conn)
        order_row = _load_order(conn, order_no)
        result = order_dict(conn, order_row)
        result["snapshot_revision"] = revision
        return result


def complete_order(db: Database, order_no: str, worker: str = "", note: str = "") -> dict[str, Any]:
    with db.write_tx() as conn:
        order = _load_order(conn, order_no)
        if order["status"] != ORDER_ACTIVE:
            current = conn.execute(
                "SELECT order_no FROM orders WHERE piece_id=? AND status='active'",
                (order["piece_id"],),
            ).fetchone()
            raise APIError(
                409,
                "ORDER_NOT_ACTIVE",
                f"单号 {order_no} 当前为「{order['status']}」，不是当前在办单；旧单回报退回",
                {
                    "order_no": order_no,
                    "status": order["status"],
                    "current_order_no": current["order_no"] if current else None,
                },
            )
        conn.execute(
            "UPDATE orders SET status='completed', closed_at=datetime('now'), cancel_reason=? "
            "WHERE id=?",
            (f"reported_complete worker={worker.strip()} {note.strip()}".strip(), order["id"]),
        )
        # 报拆完：件离场；其承托需求消失，绑定支架随工单关闭而释放占用。
        conn.execute(
            "UPDATE pieces SET status='done', updated_at=datetime('now') WHERE id=?",
            (order["piece_id"],),
        )
        piece = conn.execute("SELECT code FROM pieces WHERE id=?", (order["piece_id"],)).fetchone()
        _record_event(
            conn,
            "ORDER_COMPLETED",
            "order",
            order_no,
            order_no=order_no,
            detail={"piece_code": piece["code"] if piece else None, "worker": worker.strip(), "note": note},
        )
        _bump_revision(conn)
        return order_dict(conn, _load_order(conn, order_no))


def cancel_order(db: Database, order_no: str, payload: CancelIn | None = None) -> dict[str, Any]:
    payload = payload or CancelIn()
    with db.write_tx() as conn:
        order = _load_order(conn, order_no)
        if order["status"] != ORDER_ACTIVE:
            current = conn.execute(
                "SELECT order_no FROM orders WHERE piece_id=? AND status='active'",
                (order["piece_id"],),
            ).fetchone()
            raise APIError(
                409,
                "ORDER_NOT_ACTIVE",
                f"单号 {order_no} 当前为「{order['status']}」，无法撤单；旧单回报退回",
                {
                    "order_no": order_no,
                    "status": order["status"],
                    "current_order_no": current["order_no"] if current else None,
                },
            )
        reason = payload.reason.strip() or "工人确认该件仍在原位，撤单"
        conn.execute(
            """
            UPDATE orders
               SET status='cancelled', closed_at=datetime('now'),
                   confirmed_in_place=?, cancel_reason=?
             WHERE id=?
            """,
            (1 if payload.confirm_in_place else 0, reason, order["id"]),
        )
        # 撤单恢复：件回到原位可重新领单；该单绑定的支架不再被占用（资格恢复）。
        conn.execute(
            "UPDATE pieces SET status='in_place', updated_at=datetime('now') WHERE id=?",
            (order["piece_id"],),
        )
        piece = conn.execute("SELECT code FROM pieces WHERE id=?", (order["piece_id"],)).fetchone()
        stand_code = None
        if order["stand_id"] is not None:
            s = conn.execute("SELECT code FROM stands WHERE id=?", (order["stand_id"],)).fetchone()
            stand_code = s["code"] if s else None
        _record_event(
            conn,
            "ORDER_CANCELLED",
            "order",
            order_no,
            order_no=order_no,
            detail={
                "piece_code": piece["code"] if piece else None,
                "released_stand_code": stand_code,
                "worker": payload.worker.strip(),
                "reason": reason,
                "confirmed_in_place": payload.confirm_in_place,
            },
        )
        _bump_revision(conn)
        result = order_dict(conn, _load_order(conn, order_no))
        result["restored_piece_code"] = piece["code"] if piece else None
        result["restored_stand_code"] = stand_code
        return result


# ---------------------------------------------------------------------------
# 查询
# ---------------------------------------------------------------------------

def list_stands(db: Database) -> list[dict[str, Any]]:
    with db.read_snapshot() as conn:
        rows = conn.execute("SELECT * FROM stands ORDER BY code").fetchall()
        out = []
        for r in rows:
            d = _stand_brief(r)
            d["supporting_piece_count"] = conn.execute(
                "SELECT COUNT(*) AS c FROM piece_stands WHERE stand_id=?", (r["id"],)
            ).fetchone()["c"]
            out.append(d)
        return out


def get_stand(db: Database, code: str) -> dict[str, Any]:
    with db.read_snapshot() as conn:
        row = conn.execute("SELECT * FROM stands WHERE code=?", (code,)).fetchone()
        if row is None:
            raise APIError(404, "STAND_NOT_FOUND", f"支架不存在：{code}")
        d = _stand_brief(row)
        d["supporting_piece_count"] = conn.execute(
            "SELECT COUNT(*) AS c FROM piece_stands WHERE stand_id=?", (row["id"],)
        ).fetchone()["c"]
        pieces = [piece_dict(conn, p) for p in conn.execute(
            """
            SELECT p.* FROM pieces p
            JOIN piece_stands ps ON ps.piece_id = p.id
            WHERE ps.stand_id = ? ORDER BY p.code
            """,
            (row["id"],),
        ).fetchall()]
        d["supporting_pieces"] = pieces
        return d


def list_pieces(db: Database, status: str | None = None) -> list[dict[str, Any]]:
    with db.read_snapshot() as conn:
        if status:
            rows = conn.execute(
                "SELECT * FROM pieces WHERE status=? ORDER BY code", (status,)
            ).fetchall()
        else:
            rows = conn.execute("SELECT * FROM pieces ORDER BY code").fetchall()
        return [piece_dict(conn, r) for r in rows]


def get_piece(db: Database, code: str) -> dict[str, Any]:
    with db.read_snapshot() as conn:
        row = conn.execute("SELECT * FROM pieces WHERE code=?", (code,)).fetchone()
        if row is None:
            raise APIError(404, "PIECE_NOT_FOUND", f"展品件不存在：{code}")
        return piece_dict(conn, row)


def list_orders(db: Database, status: str | None = None, piece_code: str | None = None) -> list[dict[str, Any]]:
    with db.read_snapshot() as conn:
        sql = "SELECT o.* FROM orders o"
        where: list[str] = []
        args: list[Any] = []
        if status:
            where.append("o.status = ?")
            args.append(status)
        if piece_code:
            where.append("EXISTS (SELECT 1 FROM pieces p WHERE p.id=o.piece_id AND p.code=?)")
            args.append(piece_code)
        if where:
            sql += " WHERE " + " AND ".join(where)
        sql += " ORDER BY o.id DESC"
        rows = conn.execute(sql, args).fetchall()
        return [order_dict(conn, r) for r in rows]


def get_order(db: Database, order_no: str) -> dict[str, Any]:
    with db.read_snapshot() as conn:
        return order_dict(conn, _load_order(conn, order_no))


def list_audit(db: Database, limit: int = 100) -> list[dict[str, Any]]:
    limit = max(1, min(int(limit), 500))
    with db.read_snapshot() as conn:
        rows = conn.execute(
            "SELECT * FROM audit_events ORDER BY id DESC LIMIT ?", (limit,)
        ).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            try:
                d["detail"] = json.loads(r["detail"] or "{}")
            except json.JSONDecodeError:
                d["detail"] = {"raw": r["detail"]}
            out.append(d)
        return out


def ledger_revision(conn: sqlite3.Connection) -> int:
    row = conn.execute("SELECT value FROM counters WHERE key='revision'").fetchone()
    return int(row["value"]) if row else 0


# ---------------------------------------------------------------------------
# 开拆清单（单快照一致性读）
# ---------------------------------------------------------------------------

def build_checklist(db: Database) -> dict[str, Any]:
    with db.read_snapshot() as conn:
        revision = ledger_revision(conn)
        graph = load_graph(conn)
        committed = _active_committed_stand_ids(conn)
        orders_active = [
            order_dict(conn, r)
            for r in conn.execute(
                "SELECT * FROM orders WHERE status='active' ORDER BY id"
            ).fetchall()
        ]
        generated_at = _now_iso()

        own_map = _own_committed_stand_map(conn)

        # 当前已失托的在场非落地件（含旧账遗留）；补正前不能领单。
        stranded_now = stranded_pieces(graph, committed, own_map)
        stranded_codes = {v["piece_code"] for v in stranded_now}

        # 每副支架的“假如拆除”影响分析（基于当前已入账状态 + 该支架被移除）。
        stand_impacts: list[dict[str, Any]] = []
        for s in graph["stands"]:
            direct = [
                p
                for p in graph["pieces"]
                if p["status"] != DISMANTLED
                and any(x["id"] == s["id"] for x in p["supports"])
            ]
            # 模拟拆掉该支架后，相对当前已入账状态“新增”的失托件。
            added = new_violations(graph, committed, extra_stand_id=s["id"],
                                   own_stand_by_piece=own_map)
            added_here = [v for v in added if s["code"] in v["blocked_stand_codes"]]
            committed_orders = [
                o["order_no"] for o in orders_active if o.get("stand") and o["stand"]["id"] == s["id"]
            ]
            stand_impacts.append(
                {
                    "stand_code": s["code"],
                    "stand_name": s["name"],
                    "note": s["note"],
                    "committed_by_orders": committed_orders,
                    "in_dismantling": bool(committed_orders),
                    "currently_available": s["id"] not in committed,
                    "directly_supports": [
                        {
                            "piece_code": p["code"],
                            "piece_name": p["name"],
                            "status": p["status"],
                            "floor": p["floor"],
                            "stranded": p["code"] in stranded_codes,
                        }
                        for p in direct
                    ],
                    "would_lose_support": [p["code"] for p in direct],
                    # 拆除后会“新增”的失托件（已经失托的旧账件不计入）。
                    "would_strand": [
                        {
                            "piece_code": v["piece_code"],
                            "piece_name": v["piece_name"],
                            "reason": v["reason"],
                            "message": v["message"],
                        }
                        for v in added_here
                    ],
                    "danger": bool(added_here),
                    "headline": (
                        f"拆 {s['code']} 会使 {', '.join(v['piece_code'] for v in added_here)} "
                        f"失去最后一个支架"
                        if added_here
                        else f"拆 {s['code']} 不会新增失托件"
                    ),
                }
            )

        # 失托件清单（与可领件同一份快照）：补正承托登记前不能领单。
        stranded_items: list[dict[str, Any]] = []
        for v in stranded_now:
            p_detail = piece_dict(
                conn,
                conn.execute(
                    "SELECT * FROM pieces WHERE code=?", (v["piece_code"],)
                ).fetchone(),
            )
            stranded_items.append(
                {
                    "piece_code": v["piece_code"],
                    "piece_name": v["piece_name"],
                    "reason": v["reason"],
                    "message": v["message"],
                    "claimable": False,
                    "blocked_reason": "STRANDED_PIECE",
                    "registered_stand_codes": v["registered_stand_codes"],
                    "blocked_stand_codes": v["blocked_stand_codes"],
                    "available_stand_codes": [
                        s["code"]
                        for s in p_detail["supports"]
                        if s["currently_available"]
                    ],
                    "remediation": "PUT /api/pieces/{code} 补正登记，留出至少一副可用支架",
                }
            )

        # 可领单的件（原位、无在办单、当前未失托），并给出每个绑定支架选项的安全推演。
        claimable: list[dict[str, Any]] = []
        for p in graph["pieces"]:
            if p["status"] != IN_PLACE:
                continue
            if p["code"] in stranded_codes:
                # 失托件只出现在 stranded_pieces，不能再被列为可领。
                continue
            p_detail = piece_dict(
                conn,
                conn.execute("SELECT * FROM pieces WHERE id=?", (p["id"],)).fetchone(),
            )
            options = []
            for s in p["supports"]:
                # 清单只推演外部影响：把本件作为“模拟新单”的自己传入，
                # 本件自身的最后支架规则由 claim_order 统一拦截，这里只评估
                # 绑该支架会不会让“别的件”新增失托。
                added = new_violations(
                    graph,
                    committed,
                    extra_stand_id=s["id"],
                    own_stand_by_piece=own_map,
                    self_piece_id=p["id"],
                    self_stand_id=s["id"],
                )
                is_committed = s["id"] in committed
                options.append(
                    {
                        "stand_code": s["code"],
                        "stand_name": s["name"],
                        "committed_by_orders": [
                            o["order_no"]
                            for o in orders_active
                            if o.get("stand") and o["stand"]["id"] == s["id"]
                        ],
                        # 可绑 = 当前未被在办单占用，且绑了不会新增任何失托件。
                        "bindable": (not is_committed) and (not added),
                        "safe_to_bind": (not is_committed) and (not added),
                        # 绑定该支架后全局会新增的失托件
                        "would_strand": [
                            {
                                "piece_code": v["piece_code"],
                                "message": v["message"],
                            }
                            for v in added
                        ],
                        "self_remaining_supports": [
                            x["code"]
                            for x in p["supports"]
                            if x["id"] != s["id"] and x["id"] not in committed
                        ],
                    }
                )
            bindable_codes = [o["stand_code"] for o in options if o["bindable"]]
            claimable.append(
                {
                    "piece_code": p["code"],
                    "piece_name": p["name"],
                    "floor": p["floor"],
                    "claimable": True,
                    "claim_endpoint": "POST /api/orders",
                    "claim_body_example": {
                        "piece_code": p["code"],
                        **({"stand_code": bindable_codes[0]} if bindable_codes else {}),
                        "worker": "工人姓名",
                    },
                    "supports": p_detail["supports"],
                    "support_count": p_detail["support_count"],
                    "effective_support_count": p_detail["effective_support_count"],
                    "bindable_stand_codes": bindable_codes,
                    "single_last_stand": (
                        not p["floor"]
                        and len([s for s in p["supports"] if s["id"] not in committed]) == 1
                    ),
                    "bind_options": options,
                }
            )

        counts = {
            "stands": len(graph["stands"]),
            "available_stands": sum(1 for s in graph["stands"] if s["id"] not in committed),
            "pieces_total": len(graph["pieces"]),
            "pieces_in_place": sum(1 for p in graph["pieces"] if p["status"] == IN_PLACE),
            "pieces_active": sum(1 for p in graph["pieces"] if p["status"] == ACTIVE),
            "pieces_dismantled": sum(1 for p in graph["pieces"] if p["status"] == DISMANTLED),
            "floor_pieces": sum(1 for p in graph["pieces"] if p["floor"]),
            "stranded_pieces": len(stranded_items),
            "claimable_pieces": len(claimable),
            "active_orders": len(orders_active),
            "danger_stands": sum(1 for s in stand_impacts if s["danger"]),
        }
        return {
            "title": "开拆清单（单场撤展）",
            "generated_at": generated_at,
            "snapshot": {
                "revision": revision,
                "mode": "single_sqlite_read_snapshot_transaction",
                "note": "本清单全部条目来自同一个只读事务快照；计算期间的领单/完工不影响本份结果",
            },
            "summary": counts,
            "stranded_pieces": stranded_items,
            "claimable_pieces": claimable,
            "stand_impacts": stand_impacts,
            "active_orders": orders_active,
            "rules": [
                "只给原位件发单；同一件至多一张在办单。",
                "失托件（可用支架为零）补正承托登记前不能领单；其他件领单后只要不新增失托即可继续开工。",
                "领单绑定支架后，不得让任何此前仍有承托的在场件失去最后一副可用支架。",
                "工人凭当前单号报拆完；旧单号/已关闭单回报退回。",
                "确认件仍在原位可撤单，撤单恢复支架资格并允许重新领单。",
            ],
        }


def full_state(db: Database) -> dict[str, Any]:
    """一次性全量快照，便于演示与核对。"""
    return {
        "generated_at": _now_iso(),
        "stands": list_stands(db),
        "pieces": list_pieces(db),
        "orders": list_orders(db),
        "audit_recent": list_audit(db, limit=50),
    }
