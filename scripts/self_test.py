#!/usr/bin/env python3
"""交付自测：两组规定场景 + 关键安全核对，全部走真实 HTTP 并发。

分组
----
A. 同时领不同支架：4 个线程在同一屏障后并发领单，各绑定一副互不相同的专用
   支架，预期 4 张单全部 201（验证 SQLite 入账串行化下无锁错误、无丢单）。
   附加：同一件并发双领只成一张；会让在场件失去最后支架的绑定被拒。
B. 撤单后重领：领单 → 确认仍在原位撤单 → 同件重新领单成功且新单号不同；
   旧单号报拆完/撤单均被 409 退回；新单号报拆完成功，重复回报再被退回。

用法
----
    python3 scripts/self_test.py [BASE_URL]
默认 BASE_URL=http://127.0.0.1:8000 ；结果同时写入 test-results/self_test_report.json。
退出码 0 表示全部检查通过。
"""
from __future__ import annotations

import json
import sys
import threading
import time
import urllib.error
import urllib.request
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

BASE = sys.argv[1].rstrip("/") if len(sys.argv) > 1 else "http://127.0.0.1:8000"
REPORT_PATH = Path(__file__).resolve().parent.parent / "test-results" / "self_test_report.json"

checks: list[dict] = []
log_lines: list[str] = []


def log(msg: str) -> None:
    line = f"[{time.strftime('%H:%M:%S')}] {msg}"
    print(line, flush=True)
    log_lines.append(line)


def check(name: str, ok: bool, detail: str = "") -> bool:
    checks.append({"name": name, "ok": bool(ok), "detail": detail})
    print(f"  {'PASS' if ok else 'FAIL'}  {name}" + (f"  -- {detail}" if detail and not ok else ""),
          flush=True)
    return bool(ok)


def request(method: str, path: str, body: dict | None = None, timeout: int = 30):
    url = f"{BASE}{path}"
    data = None
    headers = {"Accept": "application/json"}
    if body is not None:
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8")
            return resp.status, (json.loads(raw) if raw else None)
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", "replace")
        try:
            payload = json.loads(raw)
        except json.JSONDecodeError:
            payload = {"raw": raw}
        return exc.code, payload
    except urllib.error.URLError as exc:
        raise RuntimeError(f"无法连接 {url}: {exc.reason}") from exc


def wait_for_server() -> None:
    for i in range(60):
        try:
            status, _ = request("GET", "/healthz", timeout=5)
            if status == 200:
                log(f"服务已就绪：{BASE}")
                return
        except RuntimeError:
            pass
        time.sleep(1)
    raise SystemExit(f"服务在 60s 内未就绪：{BASE}（请先 docker compose up 或启动 uvicorn）")


def err_code(payload: dict | None) -> str | None:
    if not isinstance(payload, dict):
        return None
    if isinstance(payload.get("error"), dict):
        return payload["error"].get("code")
    return None


def main() -> int:
    wait_for_server()
    tag = uuid.uuid4().hex[:8]
    log(f"本次自测场景标记 tag={tag}，目标 {BASE}")
    started = time.time()

    # ===============================================================
    # A 组：同时领不同支架
    # ===============================================================
    log("=" * 72)
    log("A 组：并发领单 —— 同时领不同支架（4 线程 / 屏障对齐）")
    log("=" * 72)

    specs: list[tuple[str, str, str]] = []
    for i in range(1, 5):
        pc = f"GA-{tag}-{i}"
        s_a, s_b = f"GAS{tag}{i}A", f"GAS{tag}{i}B"
        st, body = request("POST", "/api/pieces", {
            "code": pc, "name": f"A组并发件{i}", "floor": False,
            "stand_codes": [s_a, s_b],
        })
        check(f"A.setup 登记 {pc}（支架 {s_a}/{s_b}）", st == 201, f"status={st} body={body}")
        specs.append((pc, s_a, s_b))

    barrier = threading.Barrier(len(specs))

    def concurrent_claim(spec: tuple[str, str, str]):
        pc, s_a, _ = spec
        barrier.wait()  # 尽量让 4 个请求在同一时刻进入
        return request("POST", "/api/orders", {
            "piece_code": pc, "stand_code": s_a, "worker": f"A组工人-{pc}",
        })

    with ThreadPoolExecutor(max_workers=len(specs)) as pool:
        outcomes = list(pool.map(concurrent_claim, specs))

    statuses = [st for st, _ in outcomes]
    check("A.1 四张并发领单（各绑不同支架）全部成功 201",
          statuses == [201] * 4, f"statuses={statuses}")
    order_nos = [body.get("order_no") for _, body in outcomes if isinstance(body, dict)]
    check("A.2 四个单号各不相同", len(set(order_nos)) == 4 and all(order_nos),
          f"order_nos={order_nos}")
    for (pc, s_a, _), (st, body) in zip(specs, outcomes):
        ok = (
            st == 201 and isinstance(body, dict)
            and body.get("status") == "active"
            and (body.get("stand") or {}).get("code") == s_a
            and (body.get("piece") or {}).get("code") == pc
        )
        check(f"A.3 工单 {body.get('order_no') if isinstance(body, dict) else '?'} "
              f"正确绑定 {pc} ↔ {s_a} 且状态在办", ok, f"resp={body}")

    # A 附加 1：同一件并发双领，只能成一张
    log("-" * 72)
    pc_dup = f"GD-{tag}"
    st, body = request("POST", "/api/pieces", {
        "code": pc_dup, "name": "A组同件双领", "stand_codes": [f"GDS{tag}"],
    })
    check(f"A.setup 登记同件双领对象 {pc_dup}", st == 201, f"status={st}")
    dup_barrier = threading.Barrier(2)

    def double_claim(_idx: int):
        dup_barrier.wait()
        return request("POST", "/api/orders", {"piece_code": pc_dup, "worker": "双领工人"})

    with ThreadPoolExecutor(max_workers=2) as pool:
        dup_outcomes = list(pool.map(double_claim, range(2)))
    dup_statuses = sorted(st for st, _ in dup_outcomes)
    dup_codes = [err_code(b) for _, b in dup_outcomes if err_code(b)]
    check("A.4 同一件并发两张领单：恰好一张 201、一张 409",
          dup_statuses == [201, 409], f"statuses={[s for s,_ in dup_outcomes]} codes={dup_codes}")
    check("A.5 失败方错误码为同件在办单冲突",
          any(c in ("PIECE_ALREADY_HAS_ACTIVE_ORDER", "DUPLICATE_ACTIVE_ORDER") for c in dup_codes),
          f"codes={dup_codes}")
    st, active = request("GET", f"/api/orders?piece_code={pc_dup}&status=active")
    check("A.6 服务端该件在办单恰有一张",
          st == 200 and len(active.get("orders", [])) == 1, f"resp={active}")

    # A 附加 2：危险绑定——候选件绑共享的“最后支架”会让见证件失托
    log("-" * 72)
    g_shared, g_backup = f"GGL{tag}", f"GGLB{tag}"
    w_code, c_code = f"GW-{tag}", f"GC-{tag}"
    st, _ = request("POST", "/api/pieces", {
        "code": w_code, "name": "仅靠共享支架G的见证件", "stand_codes": [g_shared],
    })
    check(f"A.setup 登记见证件 {w_code}（仅 {g_shared}）", st == 201)
    st, _ = request("POST", "/api/pieces", {
        "code": c_code, "name": "有备份但要绑共享G的候选件", "stand_codes": [g_shared, g_backup],
    })
    check(f"A.setup 登记候选件 {c_code}（{g_shared}+{g_backup}）", st == 201)

    st, body = request("POST", "/api/orders", {"piece_code": c_code, "stand_code": g_shared})
    check("A.7 绑定共享最后支架的领单被拒 409 LAST_SUPPORT_LOST",
          st == 409 and err_code(body) == "LAST_SUPPORT_LOST",
          f"status={st} code={err_code(body)} body={json.dumps(body, ensure_ascii=False)[:400]}")
    detail_pieces = []
    try:
        detail_pieces = [v.get("piece_code") for v in body["error"]["details"]["violations"]]
    except Exception:
        pass
    check("A.8 拒绝明细点名将失托的见证件", w_code in detail_pieces, f"violations={detail_pieces}")

    st, body = request("POST", "/api/orders", {"piece_code": w_code, "stand_code": g_shared})
    check("A.9 领单即绑自身唯一支架也被拒（报拆完前自己仍须有承托）",
          st == 409 and err_code(body) == "LAST_SUPPORT_LOST",
          f"status={st} code={err_code(body)}")

    danger_barrier = threading.Barrier(3)

    def dangerous_race(_idx: int):
        danger_barrier.wait()
        return request("POST", "/api/orders", {"piece_code": c_code, "stand_code": g_shared})

    with ThreadPoolExecutor(max_workers=3) as pool:
        danger_outcomes = list(pool.map(dangerous_race, range(3)))
    check("A.10 三个并发危险领单全部被拒（无一张入账破坏承托）",
          all(st == 409 and err_code(b) == "LAST_SUPPORT_LOST" for st, b in danger_outcomes),
          f"outcomes={[(s, err_code(b)) for s, b in danger_outcomes]}")

    st, cl = request("GET", "/api/checklist")
    check("A.11 开拆清单在并发后仍可单快照读取", st == 200 and "claimable_pieces" in cl,
          f"status={st}")

    # ===============================================================
    # B 组：撤单后重领
    # ===============================================================
    log("=" * 72)
    log("B 组：撤单后重领 + 旧单回报退回")
    log("=" * 72)

    rb_piece = f"RB-{tag}"
    rb_s1, rb_s2 = f"RBS1{tag}", f"RBS2{tag}"
    st, body = request("POST", "/api/pieces", {
        "code": rb_piece, "name": "B组撤单重领件", "stand_codes": [rb_s1, rb_s2],
    })
    check(f"B.setup 登记 {rb_piece}（{rb_s1}/{rb_s2} 双冗余）", st == 201, f"status={st}")

    st, first = request("POST", "/api/orders", {
        "piece_code": rb_piece, "stand_code": rb_s1, "worker": "撤单测试-甲",
    })
    no1 = first.get("order_no") if isinstance(first, dict) else None
    check("B.1 第一次领单成功", st == 201 and bool(no1), f"status={st} order={no1}")

    st, cancelled = request("POST", f"/api/orders/{no1}/cancel", {
        "confirm_in_place": True, "worker": "撤单测试-乙", "reason": "现场确认仍在原位",
    })
    check("B.2 确认仍在原位后撤单成功",
          st == 200 and isinstance(cancelled, dict) and cancelled.get("status") == "cancelled"
          and cancelled.get("confirmed_in_place") is True,
          f"status={st} body={cancelled}")
    check("B.3 撤单返回恢复的支架资格",
          isinstance(cancelled, dict) and cancelled.get("restored_stand_code") == rb_s1
          and cancelled.get("restored_piece_code") == rb_piece,
          f"body={cancelled}")

    st, p_after_cancel = request("GET", f"/api/pieces/{rb_piece}")
    check("B.4 撤单后件恢复原位、无在办单号",
          st == 200 and p_after_cancel.get("status") == "in_place"
          and p_after_cancel.get("active_order_no") is None,
          f"piece={p_after_cancel}")

    st, cl2 = request("GET", "/api/checklist")
    impact = next((x for x in cl2.get("stand_impacts", []) if x["stand_code"] == rb_s1), None)
    check("B.5 清单中该支架的在办占用已释放（恢复支架资格）",
          impact is not None and impact.get("committed_by_orders") == [],
          f"impact={impact}")
    claimable = next((x for x in cl2.get("claimable_pieces", []) if x["piece_code"] == rb_piece), None)
    check("B.6 该件重新出现在可领单清单中", claimable is not None and claimable.get("claimable") is True)

    st, second = request("POST", "/api/orders", {
        "piece_code": rb_piece, "stand_code": rb_s1, "worker": "撤单测试-丙",
    })
    no2 = second.get("order_no") if isinstance(second, dict) else None
    check("B.7 撤单后同件重新领单成功", st == 201 and bool(no2), f"status={st} order={no2}")
    check("B.8 新单号与旧单号不同", bool(no1) and bool(no2) and no1 != no2, f"{no1} -> {no2}")

    st, old_complete = request("POST", f"/api/orders/{no1}/complete", {"worker": "旧单回报"})
    check("B.9 用旧单号报拆完被退回 409 ORDER_NOT_ACTIVE",
          st == 409 and err_code(old_complete) == "ORDER_NOT_ACTIVE",
          f"status={st} code={err_code(old_complete)}")

    st, old_cancel = request("POST", f"/api/orders/{no1}/cancel", {})
    check("B.10 对旧单号再次撤单被退回 409",
          st == 409 and err_code(old_cancel) == "ORDER_NOT_ACTIVE",
          f"status={st} code={err_code(old_cancel)}")

    st, new_complete = request("POST", f"/api/orders/{no2}/complete", {"worker": "撤单测试-丁"})
    check("B.11 凭当前新单号报拆完成功",
          st == 200 and isinstance(new_complete, dict) and new_complete.get("status") == "completed",
          f"status={st} body={new_complete}")

    st, again = request("POST", f"/api/orders/{no2}/complete", {"worker": "重复回报"})
    check("B.12 已完工单号重复回报被退回 409",
          st == 409 and err_code(again) == "ORDER_NOT_ACTIVE", f"status={st}")

    st, p_done = request("GET", f"/api/pieces/{rb_piece}")
    check("B.13 件状态为已拆完离场", st == 200 and p_done.get("status") == "done", f"piece={p_done}")

    st, body_report = request("POST", "/api/orders/report-complete", {"order_no": no1})
    check("B.14 body 方式用旧单号回报同样被退回",
          st == 409 and err_code(body_report) == "ORDER_NOT_ACTIVE", f"status={st}")

    # ===============================================================
    # C 组：承托登记退回 + 旧账失托件逐件补正
    # ===============================================================
    log("=" * 72)
    log("C 组：登记占用核对（退回）与旧账失托补正")
    log("=" * 72)

    # C.1 一副支架被在办单占用后，新件只靠这副支架 → 登记整笔退回。
    holder = f"CH-{tag}"
    shared = f"CS-{tag}"
    backup = f"CSB-{tag}"
    st, _ = request("POST", "/api/pieces", {
        "code": holder, "name": "C组占用支架的件", "stand_codes": [shared, backup],
    })
    check(f"C.setup 登记 {holder}（{shared}/{backup}）", st == 201, f"status={st}")
    st, order = request("POST", "/api/orders", {
        "piece_code": holder, "stand_code": shared, "worker": "C组工人",
    })
    check("C.1 占用支架的领单成功", st == 201 and bool(order), f"status={st}")

    only_code = f"CO-{tag}"
    st, body = request("POST", "/api/pieces", {
        "code": only_code, "name": "只靠被占用支架的新件", "stand_codes": [shared],
    })
    check("C.2 新登记只靠被占用支架 → 409 NO_AVAILABLE_STAND 整笔退回",
          st == 409 and err_code(body) == "NO_AVAILABLE_STAND",
          f"status={st} code={err_code(body)}")
    st, _ = request("GET", f"/api/pieces/{only_code}")
    check("C.3 退回后该件没有落账（404）", st == 404, f"status={st}")

    # 同副被占用支架 + 一副空闲支架 → 登记成功（至少一副可用）。
    red_code = f"CR-{tag}"
    st, body = request("POST", "/api/pieces", {
        "code": red_code, "stand_codes": [shared, backup],
    })
    check("C.4 带一副空闲支架的登记成功", st == 201, f"status={st} body={body}")

    # 非落地件空承托登记拒绝；落地件留空允许。
    st, body = request("POST", "/api/pieces", {"code": f"CE-{tag}", "floor": False, "stand_codes": []})
    check("C.5 非落地件空承托登记被拒", st == 409 and err_code(body) == "NO_AVAILABLE_STAND",
          f"status={st} code={err_code(body)}")
    st, _ = request("POST", "/api/pieces", {"code": f"CF-{tag}", "floor": True, "stand_codes": []})
    check("C.6 落地件空承托登记允许", st == 201, f"status={st}")

    # C.7 复刻“旧账失托”：占用先入账、失托登记后到（现行登记核对会拦这种新数据，
    #     故历史状态由演示端点直接写入沿用的 SQLite 卷）。
    l_stand = f"LS-{tag}"
    l_backup = f"LB-{tag}"
    l_holder = f"LH-{tag}"
    l_strand = f"LW-{tag}"
    # 占用件：共享支架 + 自己的备份支架，领单绑共享支架（自身留备份，安全）。
    st, _ = request("POST", "/api/pieces", {
        "code": l_holder, "name": "占用共享支架的在办件", "stand_codes": [l_stand, l_backup],
    })
    check(f"C.setup 登记占用件 {l_holder}（{l_stand}/{l_backup}）", st == 201, f"status={st}")
    st, holder_order = request("POST", "/api/orders", {
        "piece_code": l_holder, "stand_code": l_stand, "worker": "旧账在办",
    })
    check("C.setup 占用件领单绑定共享支架", st == 201 and bool(holder_order), f"status={st}")
    # 直接写入历史失托件：只登记已被占用的共享支架（现行 API 会退回，故走演示端点）。
    # reset=true 保证本自测可对同一环境反复运行。
    st, legacy = request("POST", "/api/demo/legacy-stranded?reset=true", {})
    check("C.7 旧账失托演示场景写入成功", st == 200 and isinstance(legacy, dict), f"body={legacy}")
    # 演示端点使用固定编号；本自测只验证其失托/补正语义，与 tag 件并存互不影响。
    l_stand = legacy["legacy"]["stand_code"]
    l_strand = legacy["legacy"]["stranded_piece"]

    st, cl3 = request("GET", "/api/checklist")
    stranded_set = {p["piece_code"] for p in cl3.get("stranded_pieces", [])}
    claimable_set = {p["piece_code"] for p in cl3.get("claimable_pieces", [])}
    check("C.8 清单在同快照列出失托件", l_strand in stranded_set, f"stranded={stranded_set}")
    check("C.9 失托件不再被列为可领", l_strand not in claimable_set, f"claimable={claimable_set}")

    st, body = request("POST", "/api/orders", {"piece_code": l_strand})
    check("C.10 失托件补正前领单被拒 409 PIECE_STRANDED",
          st == 409 and err_code(body) == "PIECE_STRANDED",
          f"status={st} code={err_code(body)}")

    # 失托存在期间，不新增失托的其他件仍可开工（含落地件）。
    floor_code = f"CFL-{tag}"
    st, _ = request("POST", "/api/pieces", {"code": floor_code, "floor": True, "stand_codes": []})
    st, floor_order = request("POST", "/api/orders", {"piece_code": floor_code})
    check("C.11 失托存在期间落地件仍可领单", st == 201 and bool(floor_order), f"status={st}")

    # 逐件补正：登记一副未被占用的新支架。
    new_stand = f"CLN-{tag}"
    st, body = request("PUT", f"/api/pieces/{l_strand}", {
        "code": l_strand, "name": "旧账失托件（已补正）", "floor": False,
        "stand_codes": [l_stand, new_stand],
    })
    check("C.12 失托件补正登记成功", st == 200, f"status={st} body={body}")
    st, cl4 = request("GET", "/api/checklist")
    stranded_after = {p["piece_code"] for p in cl4.get("stranded_pieces", [])}
    check("C.13 补正后失托清单不再含该件", l_strand not in stranded_after, f"stranded={stranded_after}")
    entry = next((p for p in cl4.get("claimable_pieces", []) if p["piece_code"] == l_strand), None)
    check("C.14 补正后该件回到可领清单", entry is not None and entry.get("claimable") is True)

    # 补正后不带支架可立即领单（不新增占用）。
    st, fixed_order = request("POST", "/api/orders", {"piece_code": l_strand, "worker": "补正工"})
    check("C.15 补正后件级领单成功", st == 201 and bool(fixed_order), f"status={st}")

    # 清单按支架列“拆除后新增失托”：旧账已失托不计入新增。
    impact_old = next((x for x in cl3.get("stand_impacts", []) if x["stand_code"] == l_stand), None)
    check("C.16 旧账支架拆除不重复计新增失托（danger=false）",
          impact_old is not None and impact_old.get("danger") is False
          and impact_old.get("would_strand") == [],
          f"impact={impact_old}")

    # ===============================================================
    # 汇总
    # ===============================================================
    elapsed = time.time() - started
    passed = sum(1 for c in checks if c["ok"])
    total = len(checks)
    summary = {
        "base_url": BASE,
        "tag": tag,
        "elapsed_seconds": round(elapsed, 2),
        "passed": passed,
        "total": total,
        "all_passed": passed == total,
        "checks": checks,
        "log": log_lines,
        "finished_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
    }
    REPORT_PATH.parent.mkdir(parents=True, exist_ok=True)
    REPORT_PATH.write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")

    log("=" * 72)
    log(f"自测结果：{passed}/{total} 通过，耗时 {elapsed:.1f}s；报告：{REPORT_PATH}")
    log("=" * 72)
    return 0 if passed == total else 1


if __name__ == "__main__":
    raise SystemExit(main())
