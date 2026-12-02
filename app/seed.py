"""单场演示场景种子（幂等）。

特意构造了关键教学案例：
- P-02 青瓷莲瓶只由 S-A 独立承托 → 清单会把 S-A 标为“危险支架”；
- P-01 青铜鼎由 S-A、S-B 两副支架各自独立承托（冗余）；
- P-04 铸铜落地雕塑是落地件，承托列表为空也可领单。
"""
from __future__ import annotations

from .db import Database
from .services import (
    _bump_revision,
    _next_order_no,
    _record_event,
    _upsert_stand_in_tx,
)

DEMO_STANDS: list[tuple[str, str, str]] = [
    ("S-A", "主承托架 A", "展厅中央，承重主架"),
    ("S-B", "辅承托架 B", "与 S-A 互为独立冗余"),
    ("S-C", "独立支架 C", "东侧展区"),
    ("S-D", "壁挂/托架 D", "北侧展区"),
]

# code, name, floor, [stand codes]
DEMO_PIECES: list[tuple[str, str, bool, list[str]]] = [
    ("P-01", "青铜鼎", False, ["S-A", "S-B"]),
    ("P-02", "青瓷莲瓶", False, ["S-A"]),
    ("P-03", "石雕坐佛", False, ["S-C", "S-D"]),
    ("P-04", "铸铜落地雕塑", True, []),
    ("P-05", "漆木盘", False, ["S-B", "S-C"]),
]


def seed_demo(db: Database) -> dict[str, int]:
    inserted_stands = 0
    inserted_pieces = 0
    links = 0
    with db.write_tx() as conn:
        stand_ids: dict[str, int] = {}
        for code, name, note in DEMO_STANDS:
            row = conn.execute("SELECT id FROM stands WHERE code=?", (code,)).fetchone()
            if row is None:
                cur = conn.execute(
                    "INSERT INTO stands(code, name, note) VALUES (?, ?, ?)",
                    (code, name, note),
                )
                stand_ids[code] = int(cur.lastrowid)
                inserted_stands += 1
                _record_event(conn, "STAND_REGISTERED", "stand", code,
                               detail={"name": name, "note": note, "seed": True})
            else:
                stand_ids[code] = int(row["id"])

        for code, name, floor, stand_codes in DEMO_PIECES:
            row = conn.execute("SELECT id FROM pieces WHERE code=?", (code,)).fetchone()
            if row is None:
                cur = conn.execute(
                    "INSERT INTO pieces(code, name, floor, status) VALUES (?, ?, ?, 'in_place')",
                    (code, name, 1 if floor else 0),
                )
                piece_id = int(cur.lastrowid)
                inserted_pieces += 1
                _record_event(
                    conn,
                    "PIECE_REGISTERED",
                    "piece",
                    code,
                    detail={"name": name, "floor": floor, "stand_codes": stand_codes, "seed": True},
                )
            else:
                piece_id = int(row["id"])
            for stand_code in stand_codes:
                cur = conn.execute(
                    "INSERT OR IGNORE INTO piece_stands(piece_id, stand_id) VALUES (?, ?)",
                    (piece_id, stand_ids[stand_code]),
                )
                links += cur.rowcount or 0

        if inserted_stands or inserted_pieces:
            _record_event(
                conn,
                "SCENE_SEEDED",
                "scene",
                "DEMO-EXHIBITION-01",
                detail={
                    "stands": len(DEMO_STANDS),
                    "pieces": len(DEMO_PIECES),
                    "note": "单场撤展演示场景已登记",
                },
            )
            _bump_revision(conn)

    return {
        "stands_inserted": inserted_stands,
        "pieces_inserted": inserted_pieces,
        "relations_ensured": links,
    }


# ---------------------------------------------------------------------------
# 旧账失托演示场景
# ---------------------------------------------------------------------------
# 真实旧账里可能存在“支架已被在办单占用、而另一件只登记了这副支架”的失托件。
# 现行登记/领单核对会阻止新数据进入该状态，因此用一个显式的演示入口，
# 在单事务内直接把该历史状态写入沿用的 SQLite 卷，供 /docs 演示：
# 失托件不能领单 → 逐件补正（PUT /api/pieces）→ 恢复可领；
# 期间其他件的领单只要不新增失托就照常开工。

LEGACY_STAND = "L-OLD"
LEGACY_HOLDER = "L-HOLDER"
LEGACY_STRANDED = "L-STRAND"


def seed_legacy_stranded(db: Database, reset: bool = False) -> dict[str, str]:
    """写入一个旧账失托场景（默认幂等；reset=True 时先清掉该场景再重建）。"""
    with db.write_tx() as conn:
        if reset:
            # 仅清理本演示场景相关的件/支架/工单，不动其他台账数据。
            old = conn.execute(
                "SELECT id FROM pieces WHERE code IN (?, ?)",
                (LEGACY_HOLDER, LEGACY_STRANDED),
            ).fetchall()
            old_ids = [int(r["id"]) for r in old]
            if old_ids:
                ph = ",".join("?" for _ in old_ids)
                conn.execute(
                    f"DELETE FROM orders WHERE piece_id IN ({ph})", old_ids
                )
                conn.execute(
                    f"DELETE FROM piece_stands WHERE piece_id IN ({ph})", old_ids
                )
                conn.execute(
                    f"DELETE FROM pieces WHERE id IN ({ph})", old_ids
                )
            conn.execute("DELETE FROM stands WHERE code=?", (LEGACY_STAND,))
        stand = _upsert_stand_in_tx(conn, LEGACY_STAND, "旧账支架（已被在办单占用）")
        stand_id = int(stand["id"])

        holder = conn.execute(
            "SELECT id FROM pieces WHERE code=?", (LEGACY_HOLDER,)
        ).fetchone()
        if holder is None:
            cur = conn.execute(
                "INSERT INTO pieces(code, name, floor, status) VALUES (?, ?, 0, 'in_place')",
                (LEGACY_HOLDER, "旧账在办件（占用支架的件）"),
            )
            holder_id = int(cur.lastrowid)
            conn.execute(
                "INSERT OR IGNORE INTO piece_stands(piece_id, stand_id) VALUES (?, ?)",
                (holder_id, stand_id),
            )
        else:
            holder_id = int(holder["id"])

        stranded = conn.execute(
            "SELECT id FROM pieces WHERE code=?", (LEGACY_STRANDED,)
        ).fetchone()
        if stranded is None:
            cur = conn.execute(
                "INSERT INTO pieces(code, name, floor, status) VALUES (?, ?, 0, 'in_place')",
                (LEGACY_STRANDED, "旧账失托件（只登记已被占用的支架）"),
            )
            stranded_id = int(cur.lastrowid)
            conn.execute(
                "INSERT OR IGNORE INTO piece_stands(piece_id, stand_id) VALUES (?, ?)",
                (stranded_id, stand_id),
            )
        else:
            stranded_id = int(stranded["id"])

        # 占用支架的在办单：已存在则沿用，保持幂等。
        active = conn.execute(
            "SELECT order_no FROM orders WHERE piece_id=? AND status='active'",
            (holder_id,),
        ).fetchone()
        if active is None:
            order_no = _next_order_no(conn)
            conn.execute(
                "INSERT INTO orders(order_no, piece_id, stand_id, worker, status, claim_note) "
                "VALUES (?, ?, ?, '旧账迁移', 'active', '历史在办单，占用唯一共享支架')",
                (order_no, holder_id, stand_id),
            )
            conn.execute(
                "UPDATE pieces SET status='active', updated_at=datetime('now') WHERE id=?",
                (holder_id,),
            )
            _record_event(
                conn,
                "LEGACY_STRANDED_SCENE",
                "scene",
                LEGACY_STRANDED,
                detail={
                    "stand_code": LEGACY_STAND,
                    "holder_piece": LEGACY_HOLDER,
                    "stranded_piece": LEGACY_STRANDED,
                    "note": "演示旧账：支架已被在办单占用，失托件只剩这副支架",
                },
            )
            _bump_revision(conn)

    return {
        "stand_code": LEGACY_STAND,
        "holder_piece": LEGACY_HOLDER,
        "stranded_piece": LEGACY_STRANDED,
    }
