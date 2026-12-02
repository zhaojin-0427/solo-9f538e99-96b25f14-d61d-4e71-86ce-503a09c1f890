"""本次修复回归：承托登记退回、失托件禁领与逐件补正、清单失托/可绑标注。

场景对照任务描述：
- 一副支架被在办单占用后，把另一件改成只靠这副支架 → 登记整笔退回；
- 清单把失托件列为可领、连落地件都领不到单的问题 → 失托件移出可领、
  其他件（含落地件）只要不新增失托即可继续领单；
- 沿用同一 SQLite 卷，旧账失托件可逐件补正，补好前不能领单；
- 清单在同一快照下列失托件与可领件、标明可绑支架，并按支架列拆除新增失托。
"""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from app.main import create_app
from app.seed import LEGACY_HOLDER, LEGACY_STAND, LEGACY_STRANDED


@pytest.fixture()
def client(tmp_path):
    app = create_app(db_path=str(tmp_path / "regression.db"), seed_demo_flag=True)
    with TestClient(app) as c:
        yield c


# --------------------------------------------------------------------------
# 1) 承托登记：入账时按占用核对，至少留一副可用支架，否则整笔退回
# --------------------------------------------------------------------------

def test_new_piece_relying_only_on_occupied_stand_is_rejected(client: TestClient):
    # P-03 = [S-C, S-D]；领单占用 S-C（S-D 仍可托 P-03，安全）。
    r = client.post("/api/orders", json={"piece_code": "P-03", "stand_code": "S-C"})
    assert r.status_code == 201, r.text

    # 新登记一件只靠已被占用的 S-C：必须整笔退回，件与关系都不落账。
    r = client.post("/api/pieces", json={
        "code": "N-ONLY-C", "name": "只靠被占用支架的新件", "stand_codes": ["S-C"],
    })
    assert r.status_code == 409
    body = r.json()
    assert body["error"]["code"] == "NO_AVAILABLE_STAND"
    assert client.get("/api/pieces/N-ONLY-C").status_code == 404

    # 同一支架 + 一副未被占用的支架：登记成功（至少一副可用）。
    r = client.post("/api/pieces", json={
        "code": "N-REDUNDANT", "stand_codes": ["S-C", "S-D"],
    })
    assert r.status_code == 201, r.text
    detail = client.get("/api/pieces/N-REDUNDANT").json()
    assert detail["effective_support_count"] == 1  # 仅 S-D 可用


def test_update_piece_to_only_occupied_stand_rolls_back(client: TestClient):
    # 先安全占用 S-B：P-01 绑 S-B（P-01 另有 S-A，P-05 另有 S-C）。
    r = client.post("/api/orders", json={"piece_code": "P-01", "stand_code": "S-B"})
    assert r.status_code == 201, r.text

    before = client.get("/api/pieces/P-05").json()
    # 把 P-05（原 [S-B, S-C]）改填成只靠已被占用的 S-B → 整笔退回。
    r = client.put("/api/pieces/P-05", json={
        "code": "P-05", "name": "漆木盘", "floor": False, "stand_codes": ["S-B"],
    })
    assert r.status_code == 409 and r.json()["error"]["code"] == "NO_AVAILABLE_STAND"

    # 回滚后原登记保持不变。
    after = client.get("/api/pieces/P-05").json()
    assert after["stand_codes"] == before["stand_codes"] == ["S-B", "S-C"]


def test_non_floor_piece_without_any_stand_rejected(client: TestClient):
    r = client.post("/api/pieces", json={"code": "N-EMPTY", "floor": False, "stand_codes": []})
    assert r.status_code == 409 and r.json()["error"]["code"] == "NO_AVAILABLE_STAND"
    # 落地件留空仍然允许。
    r = client.post("/api/pieces", json={"code": "N-FLOOR", "floor": True, "stand_codes": []})
    assert r.status_code == 201, r.text


# --------------------------------------------------------------------------
# 2) 旧账失托：禁领、逐件补正、补正后恢复；其他件不受波及
# --------------------------------------------------------------------------

def test_legacy_stranded_piece_blocked_then_corrected_piecewise(client: TestClient):
    # 构造旧账：L-OLD 被 L-HOLDER 的在办单占用，L-STRAND 只登记了 L-OLD。
    r = client.post("/api/demo/legacy-stranded")
    assert r.status_code == 200, r.text

    cl = client.get("/api/checklist").json()
    stranded_codes = {p["piece_code"] for p in cl["stranded_pieces"]}
    assert LEGACY_STRANDED in stranded_codes
    # 失托件不得出现在可领清单。
    claimable_codes = {p["piece_code"] for p in cl["claimable_pieces"]}
    assert LEGACY_STRANDED not in claimable_codes
    assert cl["summary"]["stranded_pieces"] >= 1

    # 失托件直接领单（无论是否带支架）都被拒。
    r = client.post("/api/orders", json={"piece_code": LEGACY_STRANDED})
    assert r.status_code == 409 and r.json()["error"]["code"] == "PIECE_STRANDED"
    r = client.post("/api/orders", json={"piece_code": LEGACY_STRANDED, "stand_code": LEGACY_STAND})
    assert r.status_code == 409 and r.json()["error"]["code"] == "PIECE_STRANDED"

    # 其他件只要不新增失托，仍可继续开工（落地件也能领到单）。
    r = client.post("/api/orders", json={"piece_code": "P-04"})
    assert r.status_code == 201, r.text

    # 逐件补正：给失托件加一副未被占用的支架。
    r = client.put("/api/pieces/" + LEGACY_STRANDED, json={
        "code": LEGACY_STRANDED, "name": "旧账失托件（已补正）",
        "floor": False, "stand_codes": [LEGACY_STAND, "L-NEW"],
    })
    assert r.status_code == 200, r.text

    cl2 = client.get("/api/checklist").json()
    assert LEGACY_STRANDED not in {p["piece_code"] for p in cl2["stranded_pieces"]}
    entry = next(p for p in cl2["claimable_pieces"] if p["piece_code"] == LEGACY_STRANDED)
    # L-OLD 仍被别的在办单占用，唯一可用的是新支架 L-NEW。
    assert entry["bindable_stand_codes"] == []  # 唯一可用支架不能被自己绑走（至少留一副）
    assert [s["code"] for s in entry["supports"] if s["currently_available"]] == ["L-NEW"]

    # 绑走唯一可用支架仍被拒（报拆完前自身须保留承托）。
    r = client.post("/api/orders", json={
        "piece_code": LEGACY_STRANDED, "stand_code": "L-NEW", "worker": "补正工",
    })
    assert r.status_code == 409 and r.json()["error"]["code"] == "LAST_SUPPORT_LOST"

    # 不带支架的件级领单可以开工（不新增任何支架占用）。
    r = client.post("/api/orders", json={
        "piece_code": LEGACY_STRANDED, "worker": "补正工",
    })
    assert r.status_code == 201, r.text


def test_correction_that_leaves_no_available_stand_is_rejected(client: TestClient):
    client.post("/api/demo/legacy-stranded")
    # 补正时仍只登记被占用的支架：继续退回，失托状态保持。
    r = client.put("/api/pieces/" + LEGACY_STRANDED, json={
        "code": LEGACY_STRANDED, "floor": False, "stand_codes": [LEGACY_STAND],
    })
    assert r.status_code == 409 and r.json()["error"]["code"] == "NO_AVAILABLE_STAND"
    cl = client.get("/api/checklist").json()
    assert LEGACY_STRANDED in {p["piece_code"] for p in cl["stranded_pieces"]}


def test_correction_with_two_free_stands_allows_binding(client: TestClient):
    client.post("/api/demo/legacy-stranded")
    # 补出两副都未被占用的新支架：补正后可绑其中一副（另一副留作自身承托）。
    r = client.put("/api/pieces/" + LEGACY_STRANDED, json={
        "code": LEGACY_STRANDED, "floor": False,
        "stand_codes": [LEGACY_STAND, "L-FREE-1", "L-FREE-2"],
    })
    assert r.status_code == 200, r.text
    cl = client.get("/api/checklist").json()
    entry = next(p for p in cl["claimable_pieces"] if p["piece_code"] == LEGACY_STRANDED)
    assert set(entry["bindable_stand_codes"]) == {"L-FREE-1", "L-FREE-2"}
    r = client.post("/api/orders", json={
        "piece_code": LEGACY_STRANDED, "stand_code": "L-FREE-1",
    })
    assert r.status_code == 201, r.text
    assert r.json()["stand"]["code"] == "L-FREE-1"


# --------------------------------------------------------------------------
# 3) 清单：同快照失托/可领分区、可绑支架、按支架列拆除新增失托
# --------------------------------------------------------------------------

def test_checklist_marks_bindable_stands_and_new_stranding(client: TestClient):
    client.post("/api/demo/legacy-stranded")
    cl = client.get("/api/checklist").json()

    # L-OLD 的拆除影响：L-STRAND 是“当前已失托”，拆除 L-OLD 不会“新增”失托，
    # 因此 L-OLD 不算危险支架（danger 只统计新增失托）。
    impacts = {x["stand_code"]: x for x in cl["stand_impacts"]}
    assert impacts[LEGACY_STAND]["danger"] is False
    assert impacts[LEGACY_STAND]["would_strand"] == []
    direct = {p["piece_code"]: p for p in impacts[LEGACY_STAND]["directly_supports"]}
    assert direct[LEGACY_STRANDED]["stranded"] is True

    # S-A 仍是危险支架：拆掉它会让当前有承托的 P-02 新增失托。
    assert impacts["S-A"]["danger"] is True
    assert impacts["S-A"]["would_strand"][0]["piece_code"] == "P-02"

    # 可领件的绑定选项：被占用支架不可绑；会新增失托的支架不可绑。
    p01 = next(p for p in cl["claimable_pieces"] if p["piece_code"] == "P-01")
    by_stand = {o["stand_code"]: o for o in p01["bind_options"]}
    assert by_stand["S-A"]["bindable"] is False   # 会使 P-02 新增失托
    assert by_stand["S-B"]["bindable"] is True
    assert "S-B" in p01["bindable_stand_codes"]


def test_other_claims_continue_while_legacy_strand_exists(client: TestClient):
    client.post("/api/demo/legacy-stranded")
    # 失托存在期间，P-03 绑 S-C（不新增失托）正常入账并可完工。
    r = client.post("/api/orders", json={"piece_code": "P-03", "stand_code": "S-C"})
    assert r.status_code == 201, r.text
    no = r.json()["order_no"]
    r = client.post(f"/api/orders/{no}/complete", json={})
    assert r.status_code == 200 and r.json()["status"] == "completed"
    # 失托件依旧禁领。
    r = client.post("/api/orders", json={"piece_code": LEGACY_STRANDED})
    assert r.status_code == 409 and r.json()["error"]["code"] == "PIECE_STRANDED"
    # 占用支架的旧账在办件本身也不能重复领单。
    r = client.post("/api/orders", json={"piece_code": LEGACY_HOLDER})
    assert r.status_code == 409
