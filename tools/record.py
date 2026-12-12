#!/usr/bin/env python3
"""체결·판단 기록 — 실제 MTS 체결을 원장에 남긴다. (추정 체결을 만들지 않는다)

    python3 tools/record.py fill --date 2026-12-15 --symbol 028050 --side BUY  --qty 3 --price 65600
    python3 tools/record.py fill --date 2026-12-22 --symbol 028050 --side SELL --qty 3 --price 71000 --reason target
    python3 tools/record.py note --type discretionary --symbol GE --note "NDAA·과열 판단, 정량 검증 대상 아님"
    python3 tools/record.py cancel --order O0001 --note "미체결 소멸"

- BUY: 손절·목표가 없으면 같은 종목의 미체결 주문(orders.jsonl, status=proposed)에서 가져온다.
- 수수료·세금을 주지 않으면 설정값(0.015%·0.18%)으로 계산해 기록한다. MTS 금액을 알면 그 값을 준다.
- 기록은 해시 체인으로 이어지고, 다음 정산에서 그대로 반영된다.
"""
from __future__ import annotations

import argparse
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import book  # noqa: E402
import common as C  # noqa: E402


def _open_orders() -> list[dict]:
    rows = C.read_jsonl(C.ORDERS_PATH)
    filled = {j.get("order", {}).get("order_id") for j in C.read_jsonl(C.JOURNAL_PATH)
              if j.get("type") == "fill" and j.get("order", {}).get("order_id")}
    return [o for o in rows if o.get("order_id") not in filled]


def fill(args) -> dict:
    cfg = C.load_config()
    trades = C.read_trades()
    state = book.build_state(trades, cfg)
    side = args.side.upper()
    qty = int(args.qty)
    price = C.D(args.price)
    gross = C.q2(price * qty)
    fee = C.q2(args.fee) if args.fee is not None else book.fee_for(cfg, gross)
    tax = C.q0(args.tax) if args.tax is not None else (book.tax_for(cfg, gross) if side == "SELL" else C.D(0))
    order = next((o for o in _open_orders() if o.get("symbol") == args.symbol), None)

    stop = target = plan_price = C.D(0)
    risk_krw = C.D(0)
    if side == "BUY":
        stop = C.D(args.stop) if args.stop else C.D((order or {}).get("stop") or 0)
        target = C.D(args.target) if args.target else C.D((order or {}).get("target") or 0)
        plan_price = C.D((order or {}).get("limit") or args.price)
        if stop <= 0:
            raise SystemExit("BUY에는 손절가가 필요하다(--stop 또는 미체결 주문)")
        risk_krw = C.q2((price - stop) * qty)
        if risk_krw <= 0:
            raise SystemExit("손절가가 체결가보다 높다 — 기록할 수 없다")
    else:
        pos = state["positions"].get(args.symbol)
        if not pos:
            raise SystemExit(f"{args.symbol} 보유 없음 — 매도 기록 불가")

    n = len(trades) + 1
    rti = (order or {}).get("round_trip_id") or f"RT-{n:04d}"
    if side == "BUY" and args.symbol in state["positions"]:
        rti = state["positions"][args.symbol].get("round_trip_id", rti)

    rec = {
        "trade_id": f"T{n:04d}", "date": args.date, "time": args.time or C.now_kst().strftime("%H:%M"),
        "seq": n, "system": "E6", "strategy": "E6", "symbol": args.symbol,
        "name": (order or {}).get("name") or args.name or args.symbol, "side": side,
        "qty": qty, "price": float(price), "fee": float(fee), "tax": float(tax),
        "amount_krw": float(gross), "stop": float(stop) if stop else "",
        "target": float(target) if target else "", "plan_price": float(plan_price) if plan_price else "",
        "slip_pct": float(C.q4(price / plan_price - 1)) if plan_price else "",
        "risk_krw": float(risk_krw) if risk_krw else "", "reason_tag": args.reason or "",
        "round_trip_id": rti, "r": "",
    }
    rec["prev_hash"] = str(trades[-1]["hash"]) if trades else C.GENESIS
    rec["hash"] = C.trade_row_hash(rec)
    trades.append(rec)

    if side == "SELL":
        st2 = book.build_state(trades, cfg)
        match = next((c for c in reversed(st2["closed"])
                      if c["symbol"] == args.symbol and c["exit_date"] == args.date), None)
        if match:
            rec["r"] = f"{match['r']:.4f}"
            rec["hash"] = C.trade_row_hash(rec)
    C.write_trades(trades)

    journal = C.read_jsonl(C.JOURNAL_PATH)
    j = C.chain_append(journal, {
        "seq": len(journal), "ts": C.iso_now(), "date": args.date, "type": "fill",
        "strategy": "E6", "trade": {k: rec[k] for k in ("trade_id", "symbol", "name", "side",
                                                        "qty", "price", "fee", "tax", "reason_tag")},
        "order": {"order_id": (order or {}).get("order_id")} if order else {},
        "note": args.note or "",
    })
    C.append_jsonl(C.JOURNAL_PATH, j)
    if order:
        C.append_jsonl(C.ORDERS_PATH, {**order, "status": "filled_on_" + args.date,
                                       "fill_price": float(price), "fill_qty": qty})
    print(f"[fill] {rec['trade_id']} {args.date} {side} {args.symbol} {qty}주 @ {float(price):,.2f} "
          f"수수료 {float(fee):,.2f} 세금 {float(tax):,.0f} → 다음 정산에서 반영")
    return rec


def note(args) -> None:
    journal = C.read_jsonl(C.JOURNAL_PATH)
    j = C.chain_append(journal, {
        "seq": len(journal), "ts": C.iso_now(), "date": args.date or C.today_kst(),
        "type": args.type, "strategy": args.system or "E6",
        "symbol": args.symbol or "", "note": args.note or "",
    })
    C.append_jsonl(C.JOURNAL_PATH, j)
    print(f"[note] {args.type} {args.symbol or ''} — journal seq {j['seq']}")


def cancel(args) -> None:
    rows = C.read_jsonl(C.ORDERS_PATH)
    tgt = next((o for o in rows if o.get("order_id") == args.order), None)
    if not tgt:
        raise SystemExit(f"주문 {args.order} 없음")
    C.append_jsonl(C.ORDERS_PATH, {**tgt, "status": "cancelled", "cancel_note": args.note or ""})
    note(argparse.Namespace(date=C.today_kst(), type="skip", system="E6", symbol=tgt["symbol"],
                            note=f"{args.order} 취소 — {args.note or ''}"))


def main() -> int:
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    f = sub.add_parser("fill")
    f.add_argument("--date", required=True)
    f.add_argument("--symbol", required=True)
    f.add_argument("--side", required=True, choices=["BUY", "buy", "SELL", "sell"])
    f.add_argument("--qty", required=True, type=int)
    f.add_argument("--price", required=True)
    f.add_argument("--fee", default=None)
    f.add_argument("--tax", default=None)
    f.add_argument("--stop", default=None)
    f.add_argument("--target", default=None)
    f.add_argument("--name", default=None)
    f.add_argument("--time", default=None)
    f.add_argument("--reason", default=None)
    f.add_argument("--note", default=None)
    n = sub.add_parser("note")
    n.add_argument("--type", required=True,
                   choices=["discretionary", "rule_change", "rule_violation", "correction", "skip",
                            "market_closed", "note"])
    n.add_argument("--symbol", default=None)
    n.add_argument("--system", default=None)
    n.add_argument("--note", default=None)
    n.add_argument("--date", default=None)
    x = sub.add_parser("cancel")
    x.add_argument("--order", required=True)
    x.add_argument("--note", default=None)
    a = ap.parse_args()
    if a.cmd == "fill":
        fill(a)
    elif a.cmd == "note":
        note(a)
    elif a.cmd == "cancel":
        cancel(a)
    return 0


if __name__ == "__main__":
    sys.exit(main())
