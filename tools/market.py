#!/usr/bin/env python3
"""시장 데이터 — 일봉 CSV 로딩, 지표(MA·ATR·수익률), 국면 게이트, E6 원신호·사이징.

pandas 없이 표준 라이브러리만 쓴다. 공개 저장소를 받은 사람이 곧바로 검증할 수 있게 하기 위해서다.
지표 정의는 `backtest/engine2.py`(MA=단순이동평균, ATR=Wilder)와 동일하다.
"""
from __future__ import annotations

import math
import os
import sys
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import common as C  # noqa: E402


# ------------------------------------------------------------------ 로딩
def load_csv(path: Path) -> list[dict]:
    rows = []
    p = Path(path)
    if not p.exists():
        return rows
    with p.open(encoding="utf-8") as f:
        header = f.readline().strip().split(",")
        idx = {k: i for i, k in enumerate(header)}
        for line in f:
            parts = line.strip().split(",")
            if len(parts) < 5:
                continue
            try:
                rows.append({
                    "date": parts[idx.get("date", 0)],
                    "open": float(parts[idx.get("open", 1)]),
                    "high": float(parts[idx.get("high", 2)]),
                    "low": float(parts[idx.get("low", 3)]),
                    "close": float(parts[idx.get("close", 4)]),
                    "volume": float(parts[idx.get("volume", 5)]) if len(parts) > 5 else 0.0,
                })
            except (ValueError, IndexError):
                continue
    rows.sort(key=lambda r: r["date"])
    return rows


def kospi_path() -> Path:
    return C.DATA / "idx" / "KOSPI.csv"


def kospi_series() -> list[dict]:
    return load_csv(kospi_path())


def symbol_series(symbol: str) -> list[dict]:
    return load_csv(C.DATA / "kr" / f"{symbol}.csv")


# ------------------------------------------------------------------ 지표
def sma(values: list[float], n: int) -> list[float]:
    out = [float("nan")] * len(values)
    if len(values) < n:
        return out
    s = sum(values[:n])
    out[n - 1] = s / n
    for i in range(n, len(values)):
        s += values[i] - values[i - n]
        out[i] = s / n
    return out


def wilder_atr(rows: list[dict], n: int = 14) -> list[float]:
    h = [r["high"] for r in rows]
    l = [r["low"] for r in rows]
    c = [r["close"] for r in rows]
    atr = [float("nan")] * len(c)
    if len(c) <= n:
        return atr
    tr = [h[0] - l[0]]
    for i in range(1, len(c)):
        tr.append(max(h[i] - l[i], abs(h[i] - c[i - 1]), abs(l[i] - c[i - 1])))
    atr[n] = sum(tr[1:n + 1]) / n
    for i in range(n + 1, len(c)):
        atr[i] = (atr[i - 1] * (n - 1) + tr[i]) / n
    return atr


def features(rows: list[dict]) -> dict:
    closes = [r["close"] for r in rows]
    n = len(rows)
    f = {
        "dates": [r["date"] for r in rows],
        "close": closes,
        "index": {r["date"]: i for i, r in enumerate(rows)},
        "ma5": sma(closes, 5),
        "ma20": sma(closes, 20),
        "ma50": sma(closes, 50),
        "ma200": sma(closes, 200),
        "atr14": wilder_atr(rows, 14),
    }
    r = {}
    for k in (1, 2, 60):
        arr = [float("nan")] * n
        for i in range(k, n):
            arr[i] = closes[i] / closes[i - k] - 1
        r[f"r{k}"] = arr
    f.update(r)
    f["atrp"] = [f["atr14"][i] / closes[i] if closes[i] else float("nan") for i in range(n)]
    return f


def _ok(x) -> bool:
    return x is not None and isinstance(x, (int, float)) and math.isfinite(x)


# ------------------------------------------------------------------ 국면 게이트
def gate_state(date: str) -> dict:
    """해당 날짜(또는 그 이전 마지막 거래일)의 KOSPI 종가 vs MA200."""
    rows = kospi_series()
    if not rows:
        raise RuntimeError("data/idx/KOSPI.csv 가 없다 — tools/prices.py 로 시세를 먼저 받아라")
    f = features(rows)
    i = _index_on_or_before(f["dates"], date)
    close, ma200, ma50 = f["close"][i], f["ma200"][i], f["ma50"][i]
    if not _ok(ma200):
        raise RuntimeError(f"{f['dates'][i]} 시점 MA200 계산 불가(행 부족)")
    state = "OPEN" if close >= ma200 else "CLOSED"
    return {
        "date": f["dates"][i],
        "state": state,
        "close": round(close, 2),
        "ma200": round(ma200, 2),
        "ma50": round(ma50, 2) if _ok(ma50) else None,
        "dist": round(close / ma200 - 1, 6),
    }


def _index_on_or_before(dates: list[str], date: str) -> int:
    lo, hi, ans = 0, len(dates) - 1, None
    while lo <= hi:
        mid = (lo + hi) // 2
        if dates[mid] <= date:
            ans, lo = mid, mid + 1
        else:
            hi = mid - 1
    if ans is None:
        raise RuntimeError(f"{date} 이전 거래일이 데이터에 없다")
    return ans


# ------------------------------------------------------------------ E6 신호
def _params(cfg: dict) -> dict:
    return cfg["strategy_params"]


def evaluate_symbol(symbol: str, date: str, cfg: dict) -> dict | None:
    """E6 조건 평가 — 자료가 모자라면 None."""
    rows = symbol_series(symbol)
    if len(rows) < cfg["strategy_params"]["min_bars_for_signal"]:
        return None
    f = features(rows)
    if date not in f["index"]:
        return None
    i = f["index"][date]
    p = _params(cfg)
    vals = dict(close=f["close"][i], ma5=f["ma5"][i], ma20=f["ma20"][i], ma50=f["ma50"][i],
                ma200=f["ma200"][i], atr14=f["atr14"][i], atrp=f["atrp"][i],
                r2=f["r2"][i], r60=f["r60"][i])
    if not all(_ok(vals[k]) for k in ("ma5", "ma20", "ma50", "ma200", "atr14", "atrp", "r2", "r60")):
        return None
    if vals["atr14"] <= 0:
        return None
    conds = {
        "c_gt_ma50": vals["close"] > vals["ma50"],
        "ma50_gt_ma200": vals["ma50"] > vals["ma200"],
        "r60_ge_min": vals["r60"] >= p["min_r60"],
        "r2_lt_zero": vals["r2"] < 0,
        "c_lt_ma5": vals["close"] < vals["ma5"],
        "c_ge_ma20_dip": vals["close"] >= vals["ma20"] * (1 - p["max_dip_from_ma20"]),
        "atrp_le_max": vals["atrp"] <= p["max_atr_pct"],
    }
    hit = all(conds.values())
    stop = round(vals["close"] - p["stop_atr"] * vals["atr14"], 2)
    target = round(vals["close"] + p["target_r"] * (vals["close"] - stop), 2)
    return {
        "symbol": symbol,
        "date": date,
        "close": round(vals["close"], 2),
        "atr": round(vals["atr14"], 2),
        "atrp": round(vals["atrp"], 6),
        "r2": round(vals["r2"], 6),
        "r60": round(vals["r60"], 6),
        "ma5": round(vals["ma5"], 2),
        "ma20": round(vals["ma20"], 2),
        "ma50": round(vals["ma50"], 2),
        "ma200": round(vals["ma200"], 2),
        "stop": stop,
        "target": target,
        "conditions": conds,
        "signal": hit,
    }


def scan(date: str, cfg: dict, min_hits: int = 0) -> dict:
    """전 종목 E6 스캔. signal=True 후보와, 조건 근접(참고) 후보를 나눠 돌려준다."""
    universe = C.load_universe()["symbols"]
    signals, near = [], []
    stale = []
    f = features(kospi_series())
    ki = _index_on_or_before(f["dates"], date)
    price_date = f["dates"][ki]
    for symbol, meta in universe.items():
        rows = symbol_series(symbol)
        if not rows:
            continue
        if rows[-1]["date"] < price_date:
            stale.append(symbol)
            continue
        ev = evaluate_symbol(symbol, price_date, cfg)
        if ev is None:
            continue
        ev["name"] = meta["name"]
        if ev["signal"]:
            signals.append(ev)
        else:
            hits = sum(1 for v in ev["conditions"].values() if v)
            if hits >= len(ev["conditions"]) - 1:
                ev["hits"] = hits
                near.append(ev)
    signals.sort(key=lambda x: -x["r60"])
    near.sort(key=lambda x: (-x["hits"], -x["r60"]))
    return {"price_date": price_date, "signals": signals, "near": near,
            "stale_symbols": stale, "scanned": len(universe) - len(stale)}


# ------------------------------------------------------------------ 사이징
def r_krw(cfg: dict, closed_round_trips: int, nav) -> "C.Decimal":
    r = cfg["r_rule"]
    if closed_round_trips < r["first_n_round_trips"]:
        return C.D(r["first_r_krw"])
    return C.D(r["then_r_krw"])


def size_position(cfg: dict, cand: dict, cash, nav, risk_budget) -> dict | None:
    """1R·종목 노출 50%·1주 단가 25%·현금 한도로 정수 주수를 정한다. 불가하면 None."""
    risk_per_share = C.D(cand["close"]) - C.D(cand["stop"])
    if risk_per_share <= 0:
        return None
    qty = int((risk_budget / risk_per_share).to_integral_value(rounding="ROUND_FLOOR"))
    price = C.D(cand["close"])
    if qty <= 0:
        return None
    if price > nav * C.D(cfg["risk"]["max_unit_price_pct_of_nav"]):
        return {"skip": "unit_price_over_25pct"}
    max_by_exposure = int((nav * C.D(cfg["risk"]["max_symbol_exposure_pct"]) / price)
                          .to_integral_value(rounding="ROUND_FLOOR"))
    max_by_cash = int((cash / price).to_integral_value(rounding="ROUND_FLOOR"))
    qty = min(qty, max_by_exposure, max_by_cash)
    if qty <= 0:
        return {"skip": "no_cash_or_exposure"}
    cost = C.q2(price * qty)
    fee = C.q2(cost * C.D(cfg["cost"]["commission_pct"]) / 100)
    if cost + fee > cash:
        qty -= 1
        if qty <= 0:
            return {"skip": "no_cash"}
        cost = C.q2(price * qty)
        fee = C.q2(cost * C.D(cfg["cost"]["commission_pct"]) / 100)
    return {
        "qty": qty,
        "price": float(price),
        "stop": cand["stop"],
        "target": cand["target"],
        "cost": C.jnum(cost),
        "fee_est": C.jnum(fee),
        "max_loss": C.jnum(C.q2(risk_per_share * qty)),
        "risk_r": float(C.q4(C.q2(risk_per_share * qty) / risk_budget)),
    }
