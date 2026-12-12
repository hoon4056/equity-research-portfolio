#!/usr/bin/env python3
"""북(book) 계산 — 체결 원장에서 현금·보유·실현 R을 도출하고 NAV를 계산한다.

원칙: 여기서 나온 숫자와 verify.py가 원장에서 다시 계산한 숫자가 **완전히 같아야** 한다.
그래서 모든 산수를 Decimal로 하고, 자릿수 규칙을 이 파일 한 곳에 모은다.

현금 흐름
  BUY  : cash -= qty*price + fee
  SELL : cash += qty*price - fee - tax
손익(R)
  cost_basis = (qty*price + fee) / qty            (진입 수수료 포함)
  pnl        = qty_sold*(sell_price - cost_basis) - fee_sell - tax
  r          = pnl / (risk_krw * qty_sold/qty_entry)
"""
from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import common as C  # noqa: E402


def _dec(v) -> C.Decimal:
    return C.D(v)


def fee_for(cfg: dict, gross: C.Decimal) -> C.Decimal:
    pct = C.D(cfg["cost"]["commission_pct"])
    return C.q2(gross * pct / 100)


def tax_for(cfg: dict, gross: C.Decimal) -> C.Decimal:
    pct = C.D(cfg["cost"]["sell_tax_pct"])
    return C.q0(gross * pct / 100)


def build_state(trades: list[dict], cfg: dict) -> dict:
    """체결 원장 → 현재 현금·보유·완결 거래. (verify.py가 같은 함수를 쓴다)"""
    cash = C.q2(C.D(cfg["initial_capital"]))
    positions: dict[str, dict] = {}
    closed: list[dict] = []
    flows: list[dict] = []

    for t in trades:
        side = str(t["side"]).upper()
        qty = int(float(t["qty"]))
        price = _dec(t["price"])
        fee = _dec(t.get("fee") or 0)
        tax = _dec(t.get("tax") or 0)
        gross = C.q2(price * qty)
        sym = str(t["symbol"])
        if side == "BUY":
            cash = C.q2(cash - gross - fee)
            p = positions.get(sym)
            if p is None:
                positions[sym] = {
                    "symbol": sym, "name": t.get("name", ""), "qty": qty,
                    "entry_date": t["date"], "entry_price": price, "cost_basis": gross + fee,
                    "stop": _dec(t.get("stop") or 0), "target": _dec(t.get("target") or 0),
                    "risk_krw": _dec(t.get("risk_krw") or 0), "fee_entry": fee,
                    "round_trip_id": t.get("round_trip_id", ""), "bars_held": 0,
                    "strategy": t.get("strategy", "E6"), "system": t.get("system", "E6"),
                }
            else:
                p["qty"] += qty
                p["cost_basis"] = p["cost_basis"] + gross + fee
                p["entry_price"] = C.q2(p["cost_basis"] / p["qty"])
                p["risk_krw"] = p["risk_krw"] + _dec(t.get("risk_krw") or 0)
        elif side == "SELL":
            cash = C.q2(cash + gross - fee - tax)
            p = positions.get(sym)
            if p is None:
                raise ValueError(f"보유하지 않은 종목 매도: {t['trade_id']} {sym}")
            qty_sold = min(qty, p["qty"])
            basis = C.q2(p["cost_basis"] * C.D(qty_sold) / C.D(p["qty"]))
            proceeds = C.q2(gross * C.D(qty_sold) / C.D(qty))
            pnl = C.q2(proceeds - basis - fee - tax)
            share = C.D(qty_sold) / C.D(p["qty"])
            risk = C.q2(p["risk_krw"] * share)
            r = C.q4(pnl / risk) if risk > 0 else C.q4(0)
            p["qty"] -= qty_sold
            p["cost_basis"] = C.q2(p["cost_basis"] - basis)
            p["risk_krw"] = C.q2(p["risk_krw"] - risk)
            closed.append({
                "round_trip_id": p.get("round_trip_id", ""), "symbol": sym,
                "name": p.get("name", ""), "qty": qty_sold, "entry_date": p["entry_date"],
                "exit_date": t["date"], "entry_price": float(p["entry_price"]),
                "exit_price": float(price), "pnl_krw": float(pnl), "risk_krw": float(risk),
                "r": float(r), "fee": float(_dec(p["fee_entry"]) * share + fee),
                "tax": float(tax), "reason_tag": t.get("reason_tag", ""),
                "strategy": t.get("strategy", "E6"), "system": t.get("system", "E6"),
            })
            if p["qty"] <= 0:
                positions.pop(sym, None)
        else:
            raise ValueError(f"알 수 없는 side: {side}")
        flows.append({"trade_id": t["trade_id"], "date": t["date"], "side": side,
                      "symbol": sym, "qty": qty, "gross": float(gross),
                      "fee": float(fee), "tax": float(tax),
                      "cash_after": float(cash)})

    return {"cash": cash, "positions": positions, "closed": closed, "flows": flows}


def nav(cash: C.Decimal, positions: dict, prices: dict) -> C.Decimal:
    total = _dec(cash)
    for sym, p in positions.items():
        px = prices.get(sym)
        if px is None:
            raise KeyError(f"{p['entry_date']} 진입 {sym} 의 {p.get('close_date','')} 종가가 없다")
        total += _dec(px) * C.D(p["qty"])
    return C.q2(total)


def open_risk_r(positions: dict, prices: dict, r_unit: C.Decimal) -> C.Decimal:
    total = C.D(0)
    for sym, p in positions.items():
        px = _dec(prices.get(sym) or p["entry_price"])
        risk = (px - p["stop"]) * C.D(p["qty"]) if p["stop"] > 0 else C.D(0)
        total += max(C.D(0), risk)
    return C.q4(total / r_unit) if r_unit > 0 else C.q4(0)


def positions_view(positions: dict, prices: dict, date: str) -> list[dict]:
    out = []
    for sym, p in sorted(positions.items()):
        px = _dec(prices.get(sym) or p["entry_price"])
        out.append({
            "symbol": sym, "name": p.get("name", ""), "qty": p["qty"],
            "entry_date": p["entry_date"], "entry_price": float(p["entry_price"]),
            "close": float(px), "stop": float(p["stop"]), "target": float(p["target"]),
            "risk_krw": float(p["risk_krw"]),
            "value_krw": float(C.q2(px * C.D(p["qty"]))),
            "unrealized_krw": float(C.q2((px - _dec(p["entry_price"])) * C.D(p["qty"]))),
            "round_trip_id": p.get("round_trip_id", ""),
            "as_of": date,
        })
    return out
