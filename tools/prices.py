#!/usr/bin/env python3
"""일별 시세 수집 — 종목은 Daum(KRX 정규장 확정치) 우선, 지수(KOSPI)는 네이버 siseJson + 교차확인.

    python3 tools/prices.py --days 20          # KOSPI + 유니버스 67종목
    python3 tools/prices.py --index-only
    python3 tools/prices.py --check            # 마지막 거래일 종가 교차확인만

소스 정책 (2026-12-26 확정)
  - 종목 일별시세 1순위: **Daum 증권 일별시세**(`finance.daum.net/api/quote/A{코드}/days`) —
    KRX 정규장 종가(`tradePrice`)·거래량(`accTradeVolume`)을 돌려준다. 2026-12-25 대조에서
    12-23·12-24 65종목 130행이 이 값과 모두 일치했고, 야후 파이낸스(005930.KS 등) 종가와도 같다.
  - 네이버 siseJson 은 최근 거래일 종가에 NXT 시간외 가격을 섞어 돌려준다(12-23 61/67·12-24 56/67
    불일치). 그래서 폴백은 **최근 2거래일을 제외한 이전 날짜**에만 허용한다(`RECENT_TRUST_BLOCK`).
  - Daum 이 실패한 종목의 **최근 2거래일 중 미봉인 날짜**는 네이버 값으로 대체하지 않는다.
    하나라도 있으면 CSV 를 한 행도 쓰지 않고 `PricesSourceError` 로 멈춘다(정산 보류 — 오염 봉인 차단).
    최근 2거래일이 이미 봉인돼 있으면 이전 날짜 폴백만 쓰고 경고를 남긴다.
  - 지수(KOSPI): NXT 시간외가 없는 KRX 지수 — 네이버 siseJson 이 확정치와 일치한다(KOSPI 12-23
    5,223.44 / 12-24 5,246.43 확인). 마지막 종가는 네이버 모바일 API·야후와 교차확인한다.
  - 요청은 직렬로 보내고 사이에 `REQUEST_DELAY` 초를 쉰다(Daum 과부하 방지).

원칙(사용자 지시): 한 소스만 믿지 않는다. 불일치가 0.3%를 넘으면 `crosscheck`에 경고를 남기고
정산 스냅샷에 그대로 적는다(값을 고치지 않는다).

봉인 날짜 보호: 이미 봉인된 날짜(스냅샷·해시 체인·history·seals에 기록된 날짜 — `sealed_dates()`)의
시세 행은 어떤 소스로도 다시 쓰지 않는다. 여기에 더해 **마지막 봉인일 이하의 날짜**(봉인 전 시드 이력
포함)는 쓰지 않는다 — 봉인 뒤에 다시 받으면 그날의 스냅샷·journal 수치와 어긋난다(2026-12-25 덮어쓰기
사고). Daum 확정치 계열은 시드 때 쓴 네이버 계열과 옛 날짜에서 미세하게 다르므로, 이 고정이 없으면
이력을 거꾸로 바꿔 `verify.py`의 스캔 재계산이 깨진다. 새 거래일(> 마지막 봉인일)만 추가·갱신한다.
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
# 야후 파이낸스는 모바일 UA 를 429 로 막는다 — 지수 교차확인용으로만 데스크톱 UA 를 쓴다.
DESKTOP_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/120.0 Safari/537.36")
NAVER_SISE = ("https://api.finance.naver.com/siseJson.naver?symbol={sym}"
              "&requestType=1&startTime={start}&endTime={end}&timeframe=day")
NAVER_INDEX_BASIC = "https://m.stock.naver.com/api/index/KOSPI/basic"
YAHOO_KS11 = "https://query1.finance.yahoo.com/v8/finance/chart/%5EKS11?range=5d&interval=1d"
# Daum 증권 일별시세(정규장 확정치). `api/charts/...` 는 NXT 혼입(차트) 계열이라 쓰지 않는다.
DAUM_QUOTE = ("https://finance.daum.net/api/quote/{sym}/days?"
              "symbol={sym}&page={page}&perPage=60&pagination=true")
DAUM_REFERER = "https://finance.daum.net/quotes/{sym}"
DAUM_PER_PAGE = 60
RECENT_TRUST_BLOCK = 2   # 네이버 siseJson 은 응답의 최근 2거래일 종가에 NXT 시간외를 섞는다
REQUEST_DELAY = 0.2      # 직렬 요청 사이 대기(초)


class PricesSourceError(RuntimeError):
    """확정치(Daum)를 받지 못한 최근 미봉인 거래일이 있어 시세를 쓰지 않는다 — 정산 보류."""


def _curl(url: str, timeout: int = 25, referer: str | None = None, ua: str = UA) -> str:
    try:
        cmd = ["curl", "-s", "-m", str(timeout), "-H", f"User-Agent: {ua}"]
        if referer:
            cmd += ["-H", f"Referer: {referer}", "-H", "Accept: application/json, text/plain, */*"]
        cmd.append(url)
        r = subprocess.run(cmd, capture_output=True, text=True)
        return r.stdout or ""
    except Exception:
        return ""


def _get(url: str, timeout: int = 25, referer: str | None = None) -> str:
    text = _curl(url, timeout, referer=referer)
    if text:
        return text
    headers = {"User-Agent": UA, "Accept": "*/*"}
    if referer:
        headers["Referer"] = referer
    req = urllib.request.Request(url, headers=headers)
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


def parse_daum_quote(text: str) -> list[dict]:
    """Daum `api/quote/{sym}/days` 응답 파싱 — 정규장 확정 종가(tradePrice)·거래량(accTradeVolume)."""
    try:
        data = json.loads(text)
    except Exception:
        return []
    if not isinstance(data, dict):
        return []
    out: dict[str, dict] = {}
    for x in data.get("data") or []:
        if not isinstance(x, dict):
            continue
        try:
            date = str(x["date"])[:10]
            close = float(x["tradePrice"])
        except (KeyError, TypeError, ValueError):
            continue
        if len(date) != 10 or close <= 0:
            continue
        try:
            vol = x.get("accTradeVolume")
            if vol is None:
                vol = x.get("periodTradeVolume")
            vol = float(vol or 0)
        except (TypeError, ValueError):
            vol = 0.0
        try:
            o = float(x.get("openingPrice") or close)
            h = float(x.get("highPrice") or close)
            low = float(x.get("lowPrice") or close)
        except (TypeError, ValueError):
            o = h = low = close
        out[date] = {"date": date, "open": o, "high": h, "low": low, "close": close, "volume": vol}
    return [out[d] for d in sorted(out)]


def fetch_daily(symbol: str, days: int = 20) -> list[dict]:
    """네이버 siseJson 일별시세 — 지수(KOSPI)용·Daum 실패 시 '이전 날짜' 폴백용."""
    end = C.now_kst().strftime("%Y%m%d")
    start = (C.now_kst() - dt.timedelta(days=days + 10)).strftime("%Y%m%d")
    return parse_sise(_get(NAVER_SISE.format(sym=symbol, start=start, end=end)))


def fetch_daily_daum(symbol: str, days: int = 20) -> list[dict]:
    """Daum 증권 일별시세(정규장 확정치) 1순위 fetcher. 실패하면 빈 리스트."""
    sym = symbol if symbol.startswith("A") else f"A{symbol}"
    pages = max(1, (days + 10 + DAUM_PER_PAGE - 1) // DAUM_PER_PAGE)
    cutoff = (C.now_kst() - dt.timedelta(days=days + 10)).strftime("%Y-%m-%d")
    out: dict[str, dict] = {}
    for page in range(1, pages + 1):
        url = DAUM_QUOTE.format(sym=sym, page=page)
        text = ""
        for attempt in range(2):
            try:
                text = _get(url, referer=DAUM_REFERER.format(sym=sym))
            except Exception:  # noqa: BLE001 — 네트워크 오류는 한 번 재시도 후 실패 처리
                text = ""
            if text:
                break
            time.sleep(0.7 * (attempt + 1))
        rows = parse_daum_quote(text)
        if not rows:
            break
        for r in rows:
            if r["date"] >= cutoff:
                out[r["date"]] = r
        if len(rows) < DAUM_PER_PAGE:
            break
        if page < pages:
            time.sleep(0.15)
    return [out[d] for d in sorted(out)]


def _split_naver_fallback(rows: list[dict], locked: dict) -> tuple[list[dict], list[str]]:
    """네이버 폴백 행 → (허용할 이전 날짜 행, 막은 최근 미봉인 날짜).

    네이버 siseJson 은 응답의 최근 2거래일 종가에 NXT 시간외 가격을 섞는다. 그 2거래일 중
    아직 봉인되지 않은 날짜는 값을 쓰지 않고 막는다.
    """
    ordered = sorted(rows, key=lambda r: r["date"])
    recent = {r["date"] for r in ordered[-RECENT_TRUST_BLOCK:]}
    older = [r for r in ordered if r["date"] not in recent]
    blocked = [r["date"] for r in ordered if r["date"] in recent and r["date"] not in locked]
    return older, blocked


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

    `locked`(봉인 날짜 → 근거, 기본값은 `sealed_dates()`)에 든 날짜는 절대 쓰지 않는다. 여기에 더해
    마지막 봉인일(=`max(locked)`) 이하의 날짜는 봉인 전 시드 이력까지 포함해 고정한다 — 새 소스가
    옛 이력을 거꾸로 덮어써 journal·verify 재계산을 깨지 않게 한다. 쓰기는 마지막 봉인일보다 뒤의
    날짜(새 거래일·미봉인 활성 날짜)에만 일어난다.
    반환: {"added": 새 날짜 수, "updated": 값 변경 수, "skipped_locked": 봉인·고정 날짜로 건너뛴 행 수}
    """
    if locked is None:
        locked = sealed_dates()
    floor = max(locked) if locked else ""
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
        if r["date"] in locked or (floor and r["date"] <= floor):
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
        d = json.loads(_curl(YAHOO_KS11, timeout=15, ua=DESKTOP_UA) or "{}")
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


def update(days: int = 20, index_only: bool = False, delay: float = REQUEST_DELAY) -> dict:
    """시세 갱신 — 종목은 Daum 확정치 우선. 확정치를 못 받은 '최근 미봉인 거래일'이 있으면
    CSV 를 한 행도 쓰지 않고 `PricesSourceError` 를 낸다(오염된 값의 봉인 차단)."""
    res: dict = {"policy": "daum_krx_confirmed_first", "index": {}, "symbols": {},
                 "warnings": [], "crosscheck": None, "locked": []}
    locked = sealed_dates()
    res["locked"] = sorted(locked)

    # 지수(KOSPI): NXT 시간외가 없는 KRX 지수 — 네이버 siseJson 이 확정치와 일치.
    index_rows = fetch_daily("KOSPI", days)
    res["index"] = {"source": "naver_sise", "rows": len(index_rows),
                    "last": index_rows[-1]["date"] if index_rows else None}
    if not index_rows:
        res["warnings"].append("KOSPI 지수 일별시세를 받지 못했다(네이버 siseJson).")

    plan: list[tuple[str, list[dict], str]] = []
    failed: list[str] = []
    fallback: list[str] = []
    blocked_recent: list[dict] = []
    stale: list[dict] = []
    source_tags: dict[str, str] = {}
    universe = [] if index_only else list(C.load_universe()["symbols"])
    index_last = index_rows[-1]["date"] if index_rows else None

    if not index_only:
        for sym in universe:
            rr = fetch_daily_daum(sym, days)
            if rr:
                plan.append((sym, rr, "daum"))
                source_tags[sym] = "daum"
                if index_last and rr[-1]["date"] < index_last:
                    stale.append({"symbol": sym, "daum_last": rr[-1]["date"], "index_last": index_last})
            else:
                nv = fetch_daily(sym, days)
                if not nv:
                    failed.append(sym)
                    source_tags[sym] = "none"
                    res["warnings"].append(f"{sym}: Daum 확정치·네이버 폴백 모두 실패")
                else:
                    older, blocked = _split_naver_fallback(nv, locked)
                    if blocked:
                        blocked_recent.append({"symbol": sym, "dates": blocked})
                    if older:
                        plan.append((sym, older, "naver_fallback_older"))
                    fallback.append(sym)
                    source_tags[sym] = "naver_fallback_older" if older else "naver_recent_blocked"
            if delay:
                time.sleep(delay)

        if blocked_recent:
            dates = sorted({d for b in blocked_recent for d in b["dates"]})
            rows_n = sum(len(b["dates"]) for b in blocked_recent)
            raise PricesSourceError(
                f"Daum(KRX 확정치) 조회 실패 {len(blocked_recent)}종목 — 최근 미봉인 거래일 "
                f"{', '.join(dates)}({rows_n}행)은 네이버 siseJson(NXT 혼입) 값으로 대체하지 않는다. "
                f"CSV 를 한 행도 쓰지 않고 정산을 보류한다.")

    # ── 확보가 모두 끝난 뒤에만 CSV 에 쓴다(실패 시 부분 쓰기 없음)
    if index_rows:
        mi = merge(C.DATA / "idx" / "KOSPI.csv", index_rows, locked)
        res["index"].update({"added": mi["added"], "updated": mi["updated"],
                             "skipped_locked": mi["skipped_locked"]})
    else:
        res["index"].update({"added": 0, "updated": 0, "skipped_locked": 0})

    if not index_only:
        added = updated = skipped = 0
        by_source = {"daum": 0, "naver_fallback_older": 0}
        for sym, rr, src in plan:
            ms = merge(C.DATA / "kr" / f"{sym}.csv", rr, locked)
            added += ms["added"]
            updated += ms["updated"]
            skipped += ms["skipped_locked"]
            by_source[src] = by_source.get(src, 0) + 1
        res["symbols"] = {"count": len(universe), "added": added, "updated": updated,
                          "skipped_locked": skipped, "failed": failed,
                          "sources": by_source, "naver_fallback_older": fallback,
                          "blocked_recent": blocked_recent, "stale_vs_index": stale,
                          "source_tags": source_tags}
        if fallback:
            res["warnings"].append(
                f"Daum 실패 {len(fallback)}종목 — 최근 2거래일을 뺀 이전 날짜만 네이버 폴백 적용: "
                f"{', '.join(fallback[:8])}{' …' if len(fallback) > 8 else ''}")
        if stale:
            res["warnings"].append(
                f"Daum 마지막 날짜가 지수보다 이른 종목 {len(stale)}개(거래정지 등일 수 있음): "
                f"{', '.join(x['symbol'] for x in stale[:8])}")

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
    try:
        r = update(a.days, a.index_only)
    except PricesSourceError as exc:
        print(json.dumps({"error": "prices_source_error", "message": str(exc)},
                         ensure_ascii=False, indent=2))
        return 1
    print(json.dumps(r, ensure_ascii=False, indent=2))
    cc = r.get("crosscheck") or {}
    return 0 if cc.get("ok") is not False else 1


if __name__ == "__main__":
    sys.exit(main())
