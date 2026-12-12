#!/usr/bin/env python3
"""북 초기화 — 2026-12-12 기준선(현금 100%, 게이트 CLOSED)과 최초 판단 기록을 만든다.

    python3 tools/init_book.py            # forward/ 파일이 없을 때만
    python3 tools/init_book.py --force    # 기존 기록을 지우고 다시(개발용, 공개 이력에는 쓰지 말 것)

기록 규칙(TRACK_RECORD.md §4)
- history·journal은 해시 체인. 한 줄이라도 고치면 이후 전부 깨진다.
- 잘못된 줄은 고치지 않고 다음 줄에 type=correction으로 남긴다.
"""
from __future__ import annotations

import argparse
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import common as C  # noqa: E402
import market as M  # noqa: E402


def seed(force: bool = False) -> dict:
    if C.HISTORY_PATH.exists() and not force:
        raise SystemExit("forward/history.jsonl 이 이미 있다. 초기화하지 않는다(--force 는 개발용).")

    cfg = C.load_config()
    gate = M.gate_state(cfg["inception_date"])
    scan = M.scan(cfg["inception_date"], cfg)
    base = C.D(cfg["benchmark"]["index_at_inception"])
    now = C.iso_now()

    # ---------------------------------------------------------------- journal
    journal = []
    j0 = C.chain_append(journal, {
        "seq": 0, "ts": now, "date": cfg["inception_date"], "type": "inception",
        "strategy": cfg["strategy_id"], "system": cfg["strategy_version"],
        "book_krw": cfg["initial_capital"], "r_krw": cfg["r_rule"]["first_r_krw"],
        "gate": gate["state"],
        "note": ("모의펀드(현대글로비스 단일종목) 기록을 archive/mock-fund-2026-12 로 보존하고, "
                 f"E6 리더 눌림 지속(국내) 실전 단기 스윙 북으로 전환. 첫 20왕복 1R={int(cfg['r_rule']['first_r_krw']):,}원(1%)."),
    })
    journal.append(j0)
    cands = [{"symbol": s["symbol"], "name": s["name"], "close": s["close"], "atr": s["atr"],
              "r60": s["r60"], "r2": s["r2"], "stop": s["stop"], "target": s["target"]}
             for s in scan["signals"]]
    j1 = C.chain_append(journal, {
        "seq": 1, "ts": now, "date": cfg["inception_date"], "price_date": scan["price_date"],
        "type": "signal_scan", "strategy": cfg["strategy_id"],
        "regime": {"index": "KOSPI", "close": gate["close"], "ma200": gate["ma200"],
                   "ma50": gate["ma50"], "state": gate["state"], "dist": gate["dist"]},
        "candidates": cands,
        "decision": "no_trade",
        "reason": "regime_gate" if gate["state"] == "CLOSED" else "no_cash_alloc",
        "cash": cfg["initial_capital"],
        "note": "게이트 닫힘 — 신규 진입 금지. 후보는 게이트가 열린 뒤 그날 종가로 다시 계산한다.",
    })
    journal.append(j1)
    C.write_jsonl(C.JOURNAL_PATH, journal)

    # ---------------------------------------------------------------- history
    history = []
    h0 = C.chain_append(history, {
        "seq": 0, "date": cfg["inception_date"], "price_date": scan["price_date"],
        "nav": C.jnum(cfg["initial_capital"]), "cash": C.jnum(cfg["initial_capital"]),
        "positions": [], "realized_r": 0.0, "open_risk_r": 0.0,
        "signals": len(cands), "orders": 0, "fills": 0,
        "bench": {"symbol": "KOSPI", "close": gate["close"], "norm": 1000.0, "ret": 0.0},
        "twr": 0.0, "day_ret": 0.0,
        "gate": {"state": gate["state"], "close": gate["close"], "ma200": gate["ma200"],
                 "dist": gate["dist"]},
        "prices": {},
    })
    history.append(h0)
    C.write_jsonl(C.HISTORY_PATH, history)

    # ---------------------------------------------------------------- 나머지
    C.write_trades([])
    C.ORDERS_PATH.write_text("", encoding="utf-8")
    C.write_json(C.POSITIONS_PATH, {"as_of": cfg["inception_date"], "cash": cfg["initial_capital"],
                                    "positions": []})
    return {"date": cfg["inception_date"], "price_date": scan["price_date"], "gate": gate,
            "candidates": cands, "journal": len(journal), "history_hash": h0["hash"]}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--force", action="store_true")
    a = ap.parse_args()
    info = seed(a.force)
    print(f"[init] {info['date']} 기준선 · 시세 {info['price_date']} · 게이트 {info['gate']['state']} "
          f"({info['gate']['close']:,.2f} vs MA200 {info['gate']['ma200']:,.2f}) · "
          f"신호 {len(info['candidates'])}건 · history hash {info['history_hash'][:12]}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
