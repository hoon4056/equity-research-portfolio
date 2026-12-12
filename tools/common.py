#!/usr/bin/env python3
"""공통 유틸 — 경로·머니(Decimal)·정규 JSON·해시 체인·JSONL 입출력.

트랙 레코드의 모든 산수는 **Decimal**로 한다. float 오차가 원 단위에서 1원이라도
어긋나면 verify.py가 FAIL을 내도록 만들었기 때문이다(사용자 원칙: 오차 0).
"""
from __future__ import annotations

import csv
import datetime as dt
import hashlib
import json
import os
from decimal import Decimal, ROUND_HALF_UP
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
FORWARD = ROOT / "forward"
AUDIT = ROOT / "audit"
SNAPSHOTS = AUDIT / "snapshots"
OTS_DIR = AUDIT / "ots"
DATA = ROOT / "data"

CONFIG_PATH = FORWARD / "config.json"
JOURNAL_PATH = FORWARD / "journal.jsonl"
HISTORY_PATH = FORWARD / "history.jsonl"
ORDERS_PATH = FORWARD / "orders.jsonl"
TRADES_PATH = FORWARD / "trades.csv"
POSITIONS_PATH = FORWARD / "positions.json"
UNIVERSE_PATH = FORWARD / "universe.json"
HASH_CHAIN_PATH = AUDIT / "hash_chain.jsonl"
SEALS_PATH = AUDIT / "seals.jsonl"
MANIFEST_PATH = AUDIT / "manifest.json"

GENESIS = "GENESIS"
KST = dt.timezone(dt.timedelta(hours=9))

TRADE_FIELDS = [
    "trade_id", "date", "time", "seq", "system", "strategy", "symbol", "name", "side",
    "qty", "price", "fee", "tax", "amount_krw", "stop", "target", "plan_price", "slip_pct",
    "risk_krw", "reason_tag", "round_trip_id", "r", "prev_hash", "hash",
]


# ------------------------------------------------------------------ 시간
def now_kst() -> dt.datetime:
    return dt.datetime.now(KST)


def iso_now() -> str:
    return now_kst().replace(microsecond=0).isoformat()


def today_kst() -> str:
    return now_kst().strftime("%Y-%m-%d")


# ------------------------------------------------------------------ 머니
def D(x) -> Decimal:
    if isinstance(x, Decimal):
        return x
    if x is None or x == "":
        return Decimal(0)
    return Decimal(str(x))


def q2(x) -> Decimal:
    """원화 금액 — 소수 둘째 자리(ROUND_HALF_UP)."""
    return D(x).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def q0(x) -> Decimal:
    """원 단위(거래세·표시 금액)."""
    return D(x).quantize(Decimal("1"), rounding=ROUND_HALF_UP)


def q4(x) -> Decimal:
    return D(x).quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP)


def q12(x) -> Decimal:
    return D(x).quantize(Decimal("0.000000000001"), rounding=ROUND_HALF_UP)


def jnum(x) -> float:
    """Decimal → JSON 숫자(2자리). 저장 후 다시 Decimal(str(v))로 정확히 복원된다."""
    return float(q2(x))


def jnum4(x) -> float:
    return float(q4(x))


# ------------------------------------------------------------------ JSON
def canonical(obj) -> str:
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str)


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def file_sha256(path: Path) -> str:
    return sha256_hex(Path(path).read_bytes())


def rec_hash(prev_hash: str, rec: dict) -> str:
    body = {k: v for k, v in rec.items() if k != "hash"}
    return sha256_hex((prev_hash + canonical(body)).encode("utf-8"))


def read_json(path: Path, default=None):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return default


def write_json(path: Path, obj) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(obj, ensure_ascii=False, indent=2, sort_keys=False, default=str) + "\n",
                    encoding="utf-8")


def read_jsonl(path: Path) -> list[dict]:
    out = []
    p = Path(path)
    if not p.exists():
        return out
    for line in p.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line:
            out.append(json.loads(line))
    return out


def write_jsonl(path: Path, rows: list[dict]) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(r, ensure_ascii=False, sort_keys=True) + "\n" for r in rows),
                    encoding="utf-8")


def append_jsonl(path: Path, rec: dict) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as f:
        f.write(json.dumps(rec, ensure_ascii=False, sort_keys=True) + "\n")


def chain_append(rows: list[dict], rec: dict) -> dict:
    """체인 규칙: hash = sha256(prev_hash + canonical(레코드에서 hash 제외))."""
    prev = rows[-1]["hash"] if rows else GENESIS
    rec = {k: v for k, v in rec.items() if k != "hash"}
    rec["prev_hash"] = prev
    rec["hash"] = rec_hash(prev, rec)
    return rec


def chain_check(rows: list[dict]) -> list[str]:
    """체인 연속성 검사. 문제 목록(빈 리스트 = 정상)을 돌려준다."""
    errs = []
    prev = GENESIS
    for i, r in enumerate(rows):
        if r.get("prev_hash") != prev:
            errs.append(f"{i}번째 레코드 prev_hash 불일치: {r.get('prev_hash')} != {prev}")
        calc = rec_hash(r.get("prev_hash", ""), r)
        if r.get("hash") != calc:
            errs.append(f"{i}번째 레코드 hash 불일치: {r.get('hash')} != {calc}")
        prev = r.get("hash")
    return errs


# ------------------------------------------------------------------ 설정
def load_config() -> dict:
    return json.loads(CONFIG_PATH.read_text(encoding="utf-8"))


def load_universe() -> dict:
    return json.loads(UNIVERSE_PATH.read_text(encoding="utf-8"))


# ------------------------------------------------------------------ 체결 원장
def read_trades() -> list[dict]:
    p = TRADES_PATH
    if not p.exists():
        return []
    with p.open(encoding="utf-8", newline="") as f:
        return list(csv.DictReader(f))


def write_trades(rows: list[dict]) -> None:
    TRADES_PATH.parent.mkdir(parents=True, exist_ok=True)
    with TRADES_PATH.open("w", encoding="utf-8", newline="") as f:
        w = csv.DictWriter(f, fieldnames=TRADE_FIELDS)
        w.writeheader()
        for r in rows:
            w.writerow({k: r.get(k, "") for k in TRADE_FIELDS})


def trade_row_hash(rec: dict) -> str:
    body = {k: str(rec.get(k, "")) for k in TRADE_FIELDS if k != "hash"}
    return sha256_hex((str(rec.get("prev_hash", GENESIS)) + canonical(body)).encode("utf-8"))


def trade_chain_check(rows: list[dict]) -> list[str]:
    errs = []
    prev = GENESIS
    for i, r in enumerate(rows):
        if str(r.get("prev_hash", "")) != prev:
            errs.append(f"trades {i+1}행 prev_hash 불일치")
        calc = trade_row_hash(r)
        if str(r.get("hash", "")) != calc:
            errs.append(f"trades {i+1}행 hash 불일치")
        prev = str(r.get("hash", ""))
    return errs
