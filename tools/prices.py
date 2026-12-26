#!/usr/bin/env python3
"""일별 시세 수집 — 네이버 siseJson(1차) → CSV 병합, 코스피 종가는 네이버 모바일 API로 교차확인.

    python3 tools/prices.py --days 20          # KOSPI + 유니버스 67종목
    python3 tools/prices.py --index-only
    python3 tools/prices.py --check            # 마지막 거래일 종가 교차확인만

원칙(사용자 지시): 한 소스만 믿지 않는다. 불일치가 0.3%를 넘으면 `crosscheck`에 경고를 남기고
정산 스냅샷에 그대로 적는다(값을 고치지 않는다).

봉인 날짜 보호: 이미 봉인된 날짜(스냅샷·해시 체인·history·seals에 기록된 날짜 — `sealed_dates()`)의
시세 행은 네이버 siseJson으로 다시 쓰지 않는다. siseJson은 최근 거래일 종가에 NXT 시간외 가격을
섞어 돌려주므로, 봉인 뒤에 다시 받으면 그날의 스냅샷·journal 수치와 어긋난다(2026-12-25 덮어쓰기 사고).
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import common as C  # noqa: E402

UA = ("Mozilla/5.0 (Linux; Android 13; SM-G991N) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/120.0.0.0 Mobile Safari/537.36")
NAVER_SISE = ("https://api.finance.naver.com/siseJson.naver?symbol={sym}"
              "&requestType=1&startTime={start}&endTime={end}&timeframe=day")
NAVER_INDEX_BASIC = "https://m.stock.naver.com/api/index/KOSPI/basic"
YAHOO_KS11 = "https://query1.finance.yahoo.com/v8/finance/chart/%5EKS11?range=5d&interval=1d"


def _curl(url: str, timeout: int = 25) -> str:
    try:
        r = subprocess.run(["curl", "-s", "-m", str(timeout), "-H", f"User-Agent: {UA}", url],
                           capture_output=True, text=True)
        return r.stdout or ""
    except Exception:
        return ""


def _get(url: str, timeout: int = 25) -> str:
    text = _curl(url, timeout)
    if text:
        return text
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "*/*"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read().decode("utf-8", "replace")


def parse_sise(text: str) -> list[dict]:
    """siseJson 응답(작은따옴표·줄바꿈 섞인 배열) 파싱."""
    rows = []
    for line in text.replace("'", '"').splitlines():
        line = line.strip().rstrip(",")
        if not line.startswith("["):
            continue
        try:
            a = json.loads(line)
        except Exception:
            continue
        if not a or not isinstance(a[0], str) or len(a[0]) != 8 or not a[0].isdigit():
            continue
        try:
            rows.append({"date": f"{a[0][:4]}-{a[0][4:6]}-{a[0][6:]}",
                         "open": float(a[1]), "high": float(a[2]), "low": float(a[3]),
                         "close": float(a[4]), "volume": float(a[5]) if len(a) > 5 else 0.0})
        except (ValueError, IndexError):
            continue
    return rows


def fetch_daily(symbol: str, days: int = 20) -> list[dict]:
    end = C.now_kst().strftime("%Y%m%d")
    start = (C.now_kst() - dt.timedelta(days=days + 10)).strftime("%Y%m%d")
    return parse_sise(_get(NAVER_SISE.format(sym=symbol, start=start, end=end)))


def _fmt(r: dict) -> str:
    return f"{r['date']},{r['open']:g},{r['high']:g},{r['low']:g},{r['close']:g},{r['volume']:.0f}"


def sealed_dates() -> dict[str, str]:
    """이미 봉인된 날짜 → 근거. 저장소의 봉인 기록(해시 체인·스냅샷·history·seals)에서 동적으로 읽는다.

    봉인된 날짜의 시세는 확정치다 — 여기 있는 날짜는 새 행 추가도, 덮어쓰기도 하지 않는다.
    정정이 필요하면 시세를 고치는 것이 아니라 correction 레코드로 남긴다.
    """
    locked: dict[str, str] = {}
    for rec in C.read_jsonl(C.HASH_CHAIN_PATH):
        date = rec.get("date")
        if date:
            locked.setdefault(date, f"hash_chain seq {rec.get('seq')}")
        rel = rec.get("snapshot")
        if rel:
            snap = C.read_json(C.ROOT / rel, {}) or {}
            pd = snap.get("price_date")
            if pd:
                locked.setdefault(pd, f"snapshot {date} price_date")
    for h in C.read_jsonl(C.HISTORY_PATH):
        if h.get("date"):
            locked.setdefault(h["date"], "history")
        if h.get("price_date"):
            locked.setdefault(h["price_date"], f"history {h['date']} price_date")
    for s in C.read_jsonl(C.SEALS_PATH):
        if s.get("date"):
            locked.setdefault(s["date"], "seals")
    return locked


def merge(path, rows: list[dict], locked: dict | None = None) -> dict:
    """날짜 기준 upsert. 값이 같은 날은 원본 줄을 그대로 두어 커밋 잡음(포맷 변경)을 만들지 않는다.

    `locked`(봉인 날짜 → 근거, 기본값은 `sealed_dates()`)에 든 날짜는 절대 쓰지 않는다.
    반환: {"added": 새 날짜 수, "updated": 값 변경 수, "skipped_locked": 봉인 날짜로 건너뛴 행 수}
    """
    if locked is None:
        locked = sealed_dates()
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    existing: dict[str, str] = {}
    if path.exists():
        with path.open(encoding="utf-8") as f:
            header = f.readline()
            for line in f:
                line = line.rstrip("\n")
                if not line:
                    continue
                p = line.split(",")
                if len(p) >= 5:
                    existing[p[0]] = line
    added = updated = skipped = 0
    for r in rows:
        if r["date"] in locked:
            skipped += 1
            continue
        old = existing.get(r["date"])
        if old is None:
            added += 1
            existing[r["date"]] = _fmt(r)
            continue
        try:
            old_close = float(old.split(",")[4])
        except (ValueError, IndexError):
            existing[r["date"]] = _fmt(r)
            updated += 1
            continue
        if abs(old_close - r["close"]) > 0.001:
            existing[r["date"]] = _fmt(r)
            updated += 1
    with path.open("w", encoding="utf-8") as f:
        f.write("date,open,high,low,close,volume\n")
        for d in sorted(existing):
            f.write(existing[d] + "\n")
    return {"added": added, "updated": updated, "skipped_locked": skipped}


def crosscheck_kospi(close: float) -> dict:
    """코스피 마지막 종가를 네이버 모바일 API(+가능하면 야후)와 대조."""
    out = {"primary": "naver_sise", "close": close, "sources": {}, "ok": None, "max_dev": None}
    try:
        info = json.loads(_get(NAVER_INDEX_BASIC))
        v = float(str(info.get("closePrice", "")).replace(",", ""))
        dev = abs(v / close - 1)
        out["sources"]["naver_mobile"] = {"close": v, "dev": round(dev, 6),
                                          "traded_at": info.get("localTradedAt")}
        out["max_dev"] = round(dev, 6)
        out["ok"] = dev <= 0.003
    except Exception as exc:  # noqa: BLE001
        out["sources"]["naver_mobile"] = {"error": f"{type(exc).__name__}: {exc}"}
    try:
        d = json.loads(_curl(YAHOO_KS11, timeout=15) or "{}")
        res = d.get("chart", {}).get("result")
        if res:
            v = res[0]["indicators"]["quote"][0]["close"][-1]
            if v:
                dev = abs(v / close - 1)
                out["sources"]["yahoo"] = {"close": v, "dev": round(dev, 6)}
                out["max_dev"] = max(out.get("max_dev") or 0, dev)
                out["ok"] = (out.get("max_dev") or 0) <= 0.003
    except Exception as exc:  # noqa: BLE001
        out["sources"]["yahoo"] = {"error": f"{type(exc).__name__}: {exc}"}
    return out


def update(days: int = 20, index_only: bool = False) -> dict:
    res = {"index": {}, "symbols": {}, "crosscheck": None, "locked": []}
    locked = sealed_dates()
    res["locked"] = sorted(locked)
    rows = fetch_daily("KOSPI", days)
    mi = merge(C.DATA / "idx" / "KOSPI.csv", rows, locked)
    res["index"] = {"rows": len(rows), "added": mi["added"], "updated": mi["updated"],
                    "skipped_locked": mi["skipped_locked"],
                    "last": rows[-1]["date"] if rows else None}
    if not index_only:
        universe = C.load_universe()["symbols"]
        added = updated = skipped = 0
        failed = []
        for sym in universe:
            rr = fetch_daily(sym, days)
            if not rr:
                failed.append(sym)
            else:
                ms = merge(C.DATA / "kr" / f"{sym}.csv", rr, locked)
                added += ms["added"]
                updated += ms["updated"]
                skipped += ms["skipped_locked"]
            time.sleep(0.2)
        res["symbols"] = {"count": len(universe), "added": added, "updated": updated,
                          "skipped_locked": skipped, "failed": failed}
    from market import kospi_series  # 순환 임포트 방지
    ks = kospi_series()
    if ks:
        res["crosscheck"] = crosscheck_kospi(ks[-1]["close"])
    return res


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--days", type=int, default=20)
    ap.add_argument("--index-only", action="store_true")
    ap.add_argument("--check", action="store_true", help="교차확인만")
    a = ap.parse_args()
    if a.check:
        from market import kospi_series
        ks = kospi_series()
        print(json.dumps(crosscheck_kospi(ks[-1]["close"]), ensure_ascii=False, indent=2))
        return 0
    r = update(a.days, a.index_only)
    print(json.dumps(r, ensure_ascii=False, indent=2))
    cc = r.get("crosscheck") or {}
    return 0 if cc.get("ok") is not False else 1


if __name__ == "__main__":
    sys.exit(main())
