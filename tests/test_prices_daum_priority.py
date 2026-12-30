#!/usr/bin/env python3
"""tools/prices.py — Daum KRX 확정치 우선 수집 + 폴백/실패 정책 테스트 (2026-12-26).

    python3 -m unittest discover -s tests -v
    python3 tests/test_prices_daum_priority.py

검증하는 것
  1. 종목은 Daum 일별시세(api/quote)를 1순위로 부르고, 성공하면 네이버 siseJson(종목)은 부르지 않는다.
  2. Daum 확정치와 네이버 siseJson(NXT 혼입)이 다르면 Daum 값이 CSV 에 채택된다.
  3. Daum 조회가 실패하면 '최근 2거래일 중 미봉인 날짜'의 네이버 값은 쓰지 않고 PricesSourceError 로 멈춘다
     (CSV·지수 CSV 를 한 바이트도 쓰지 않는다 — 부분 쓰기 없음).
  4. Daum 실패 시 최근 2거래일이 이미 봉인돼 있으면 '이전 날짜'만 네이버 폴백으로 허용하고 source 를 남긴다.
  5. Daum 이 봉인 날짜에 다른 값을 줘도 sealed_dates() 보호로 CSV 가 바뀌지 않는다.
  6. fetch_daily_daum 이 quote 엔드포인트·A{코드}·Referer 를 올바르게 쓴다(charts 엔드포인트가 아님).
"""
from __future__ import annotations

import hashlib
import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
import common as C  # noqa: E402
import prices as P  # noqa: E402


def _row(date: str, close: float, volume: int = 1000) -> dict:
    return {"date": date, "open": close, "high": close, "low": close, "close": close, "volume": volume}


def _write_csv(path: Path, rows: list[tuple[str, float, int]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as f:
        f.write("date,open,high,low,close,volume\n")
        for date, close, vol in rows:
            f.write(f"{date},{close:g},{close:g},{close:g},{close:g},{vol}\n")


def _read_rows(path: Path) -> dict[str, list[str]]:
    out = {}
    with path.open(encoding="utf-8") as f:
        f.readline()
        for line in f:
            p = line.strip().split(",")
            if len(p) >= 6:
                out[p[0]] = p
    return out


class _NoSleep:
    def __enter__(self):
        self._patch = mock.patch.object(P.time, "sleep", lambda _s: None)
        return self._patch.__enter__()

    def __exit__(self, *exc):
        return self._patch.__exit__(*exc)


def _build_fixture(root: Path) -> None:
    """봉인된 12-24까지의 미니 저장소(12-23·12-24 봉인, 12-22 이전 미봉인)."""
    (root / "audit" / "snapshots").mkdir(parents=True, exist_ok=True)
    (root / "forward").mkdir(parents=True, exist_ok=True)
    snap = {"date": "2026-12-24", "price_date": "2026-12-24", "seq": 10}
    snap_path = root / "audit" / "snapshots" / "2026-12-24.json"
    snap_path.write_text(json.dumps(snap, ensure_ascii=False, sort_keys=True, indent=2) + "\n", encoding="utf-8")
    digest = hashlib.sha256(snap_path.read_bytes()).hexdigest()
    (root / "audit" / "hash_chain.jsonl").write_text(
        json.dumps({"seq": 10, "date": "2026-12-24", "snapshot": "audit/snapshots/2026-12-24.json",
                    "sha256": digest}) + "\n", encoding="utf-8")
    history = [
        {"seq": 9, "date": "2026-12-23", "price_date": "2026-12-23"},
        {"seq": 10, "date": "2026-12-24", "price_date": "2026-12-24"},
    ]
    (root / "forward" / "history.jsonl").write_text(
        "".join(json.dumps(h) + "\n" for h in history), encoding="utf-8")
    (root / "audit" / "seals.jsonl").write_text(
        json.dumps({"date": "2026-12-24", "sha256": digest}) + "\n", encoding="utf-8")
    (root / "forward" / "universe.json").write_text(
        json.dumps({"symbols": {"005930": {"name": "삼성전자", "csv": "data/kr/005930.csv"}}}),
        encoding="utf-8")
    _write_csv(root / "data" / "kr" / "005930.csv",
               [("2026-12-22", 177600, 14124846), ("2026-12-23", 180800, 15348948),
                ("2026-12-24", 183700, 11210688)])
    _write_csv(root / "data" / "idx" / "KOSPI.csv",
               [("2026-12-22", 5173.41, 169452), ("2026-12-23", 5223.44, 207095),
                ("2026-12-24", 5246.43, 166544)])


KOSPI_OK = [_row("2026-12-23", 5223.44, 207095), _row("2026-12-24", 5246.43, 166544),
            _row("2026-12-28", 5300.0, 180000)]

DAUM_CONFIRMED = [_row("2026-12-23", 180800, 15348948), _row("2026-12-24", 183700, 11210688),
                  _row("2026-12-28", 185000, 1234567)]

# 네이버 siseJson 이 최근 거래일에 NXT 시간외를 섞어 돌려주는 값(12-23 61/67·12-24 56/67 불일치 재현)
NAVER_NXT = [_row("2026-12-22", 177600, 14124846), _row("2026-12-23", 182300, 16117509),
             _row("2026-12-24", 183900, 11735250), _row("2026-12-28", 187100, 2000000)]


class DaumPriority(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="e6-prices-daum-"))
        _build_fixture(self.tmp)
        self.addCleanup(lambda: shutil.rmtree(self.tmp, ignore_errors=True))

    def _patched(self):
        return mock.patch.multiple(
            C,
            ROOT=self.tmp,
            DATA=self.tmp / "data",
            HASH_CHAIN_PATH=self.tmp / "audit" / "hash_chain.jsonl",
            HISTORY_PATH=self.tmp / "forward" / "history.jsonl",
            SEALS_PATH=self.tmp / "audit" / "seals.jsonl",
            UNIVERSE_PATH=self.tmp / "forward" / "universe.json",
        )

    def test_daum_first_adopts_confirmed_close_not_naver_nxt(self):
        """① Daum 우선 호출 ② Daum 확정치 vs 네이버 NXT 혼입 → Daum 값 채택."""
        calls = {"daum": [], "naver": []}

        def fake_daum(symbol, days=20):
            calls["daum"].append(symbol)
            return [dict(r) for r in DAUM_CONFIRMED] if symbol == "005930" else []

        def fake_naver(symbol, days=20):
            calls["naver"].append(symbol)
            if symbol == "KOSPI":
                return [dict(r) for r in KOSPI_OK]
            if symbol == "005930":
                return [dict(r) for r in NAVER_NXT]
            return []

        with self._patched(), _NoSleep(), \
                mock.patch.object(P, "fetch_daily_daum", side_effect=fake_daum), \
                mock.patch.object(P, "fetch_daily", side_effect=fake_naver), \
                mock.patch.object(P, "crosscheck_kospi", return_value={"ok": True, "max_dev": 0.0}):
            res = P.update(days=10)

        self.assertEqual(calls["daum"], ["005930"], "종목은 Daum 을 1순위로 불러야 한다")
        self.assertNotIn("005930", calls["naver"], "Daum 성공 종목은 네이버로 폴백하지 않는다")
        self.assertIn("KOSPI", calls["naver"], "지수는 네이버 siseJson 으로 받는다")

        kr = _read_rows(self.tmp / "data" / "kr" / "005930.csv")
        self.assertEqual(float(kr["2026-12-28"][4]), 185000.0, "네이버 NXT 값(187100)이 아니라 Daum 확정치여야 한다")
        self.assertEqual(kr["2026-12-28"][5], "1234567")
        kospi = _read_rows(self.tmp / "data" / "idx" / "KOSPI.csv")
        self.assertEqual(float(kospi["2026-12-28"][4]), 5300.0)

        self.assertEqual(res["symbols"]["sources"]["daum"], 1)
        self.assertEqual(res["symbols"]["source_tags"]["005930"], "daum")
        self.assertEqual(res["symbols"]["added"], 1)
        self.assertEqual(res["index"]["source"], "naver_sise")
        self.assertEqual(res["index"]["added"], 1)

    def test_daum_still_respects_sealed_dates(self):
        """④ Daum 이 봉인 날짜에 다른 값을 줘도 sealed_dates() 보호로 CSV 는 그대로."""
        bogus = [_row("2026-12-23", 999999), _row("2026-12-24", 888888), _row("2026-12-28", 185000)]

        def fake_daum(symbol, days=20):
            return [dict(r) for r in bogus] if symbol == "005930" else []

        def fake_naver(symbol, days=20):
            return [dict(r) for r in KOSPI_OK] if symbol == "KOSPI" else []

        with self._patched(), _NoSleep(), \
                mock.patch.object(P, "fetch_daily_daum", side_effect=fake_daum), \
                mock.patch.object(P, "fetch_daily", side_effect=fake_naver), \
                mock.patch.object(P, "crosscheck_kospi", return_value={"ok": True}):
            res = P.update(days=10)
            locked = P.sealed_dates()

        kr = _read_rows(self.tmp / "data" / "kr" / "005930.csv")
        self.assertEqual(float(kr["2026-12-23"][4]), 180800.0, "봉인된 12-23 이 덮어써졌다")
        self.assertEqual(float(kr["2026-12-24"][4]), 183700.0, "봉인된 12-24 가 덮어써졌다")
        self.assertEqual(float(kr["2026-12-28"][4]), 185000.0)
        self.assertEqual(res["symbols"]["skipped_locked"], 2)
        self.assertIn("2026-12-23", locked)
        self.assertIn("2026-12-24", locked)
        self.assertNotIn("2026-12-28", locked)

    def test_daum_failure_blocks_recent_unsealed_naver_close(self):
        """③ Daum 실패 시 최근 미봉인 날짜(12-28)는 네이버 값으로 쓰지 않고 멈춘다·아무것도 안 쓴다."""
        kr_path = self.tmp / "data" / "kr" / "005930.csv"
        idx_path = self.tmp / "data" / "idx" / "KOSPI.csv"
        kr_before, idx_before = kr_path.read_bytes(), idx_path.read_bytes()

        def fake_daum(symbol, days=20):
            return []

        def fake_naver(symbol, days=20):
            if symbol == "KOSPI":
                return [dict(r) for r in KOSPI_OK]
            if symbol == "005930":
                return [dict(r) for r in NAVER_NXT]
            return []

        with self._patched(), _NoSleep(), \
                mock.patch.object(P, "fetch_daily_daum", side_effect=fake_daum), \
                mock.patch.object(P, "fetch_daily", side_effect=fake_naver), \
                mock.patch.object(P, "crosscheck_kospi", return_value={"ok": True}):
            with self.assertRaises(P.PricesSourceError) as ctx:
                P.update(days=10)

        self.assertIn("2026-12-28", str(ctx.exception))
        self.assertEqual(kr_path.read_bytes(), kr_before, "실패 시 종목 CSV 를 쓰면 안 된다")
        self.assertEqual(idx_path.read_bytes(), idx_before, "실패 시 지수 CSV 도 쓰지 않는다(부분 쓰기 없음)")
        self.assertNotIn("2026-12-28", _read_rows(kr_path), "미봉인 최근 날짜가 네이버 값으로 추가됐다")

    def test_daum_failure_allows_only_older_naver_fallback(self):
        """③ Daum 실패여도 최근 2거래일이 봉인돼 있으면 멈추지 않고, 이전 날짜 폴백은 시도하되
        마지막 봉인일 이하의 이력 행은 재작성하지 않는다 + source 태그·경고."""
        naver_rows = [_row("2026-12-22", 176500, 14000000),  # 이전 날짜(고정 이력) → 덮어쓰지 않음
                      _row("2026-12-23", 182300, 16117509),  # 최근 2거래일(봉인) → 쓰지 않음
                      _row("2026-12-24", 183900, 11735250)]

        def fake_daum(symbol, days=20):
            return []

        def fake_naver(symbol, days=20):
            if symbol == "KOSPI":
                return [dict(r) for r in KOSPI_OK]
            if symbol == "005930":
                return [dict(r) for r in naver_rows]
            return []

        with self._patched(), _NoSleep(), \
                mock.patch.object(P, "fetch_daily_daum", side_effect=fake_daum), \
                mock.patch.object(P, "fetch_daily", side_effect=fake_naver), \
                mock.patch.object(P, "crosscheck_kospi", return_value={"ok": True}):
            res = P.update(days=10)

        kr = _read_rows(self.tmp / "data" / "kr" / "005930.csv")
        self.assertEqual(float(kr["2026-12-22"][4]), 177600.0, "봉인 전 이력 행을 새 소스로 덮으면 안 된다")
        self.assertEqual(float(kr["2026-12-23"][4]), 180800.0, "최근 거래일은 네이버 값으로 덮이지 않는다")
        self.assertEqual(float(kr["2026-12-24"][4]), 183700.0)
        self.assertNotIn("2026-12-28", kr)
        self.assertEqual(res["symbols"]["naver_fallback_older"], ["005930"])
        self.assertEqual(res["symbols"]["source_tags"]["005930"], "naver_fallback_older")
        self.assertEqual(res["symbols"]["sources"]["naver_fallback_older"], 1)
        self.assertEqual(res["symbols"]["added"], 0)
        self.assertEqual(res["symbols"]["updated"], 0)
        self.assertTrue(any("Daum 실패" in w for w in res["warnings"]))

    def test_merge_does_not_rewrite_pre_seal_history(self):
        """④ 마지막 봉인일 이하의 봉인 전 시드 이력(미봉인 행)도 새 소스로 덮지 않는다."""
        kr_path = self.tmp / "data" / "kr" / "005930.csv"
        _write_csv(kr_path, [("2026-12-10", 185500, 15127698), ("2026-12-22", 177600, 14124846),
                             ("2026-12-23", 180800, 15348948), ("2026-12-24", 183700, 11210688)])
        daum_rows = [_row("2026-12-10", 186000, 15000000), _row("2026-12-23", 180800, 15348948),
                     _row("2026-12-24", 183700, 11210688), _row("2026-12-28", 185000, 1234567)]

        def fake_daum(symbol, days=20):
            return [dict(r) for r in daum_rows] if symbol == "005930" else []

        def fake_naver(symbol, days=20):
            return [dict(r) for r in KOSPI_OK] if symbol == "KOSPI" else []

        with self._patched(), _NoSleep(), \
                mock.patch.object(P, "fetch_daily_daum", side_effect=fake_daum), \
                mock.patch.object(P, "fetch_daily", side_effect=fake_naver), \
                mock.patch.object(P, "crosscheck_kospi", return_value={"ok": True}):
            res = P.update(days=10)

        kr = _read_rows(kr_path)
        self.assertEqual(float(kr["2026-12-10"][4]), 185500.0, "봉인 전 시드 이력이 새 소스로 덮어써졌다")
        self.assertEqual(float(kr["2026-12-28"][4]), 185000.0, "마지막 봉인일 뒤의 새 날짜는 추가돼야 한다")
        self.assertEqual(res["symbols"]["added"], 1)
        self.assertEqual(res["symbols"]["updated"], 0)
        self.assertEqual(res["symbols"]["skipped_locked"], 3)

    def test_fetch_daily_daum_uses_quote_endpoint_and_referer(self):
        """⑥ quote 엔드포인트·A{코드}·Referer·파싱(tradePrice/accTradeVolume)."""
        sample = json.dumps({"code": 200, "message": "OK", "data": [
            {"date": "2026-12-24 00:00:00", "tradePrice": 183700.0, "openingPrice": 184100.0,
             "highPrice": 185000.0, "lowPrice": 181600.0, "accTradeVolume": 11210688},
            {"date": "2026-12-23 00:00:00", "tradePrice": 180800.0, "openingPrice": 180600.0,
             "highPrice": 185700.0, "lowPrice": 179100.0, "accTradeVolume": 15348948},
        ]}, ensure_ascii=False)
        calls = []

        def fake_get(url, timeout=25, referer=None):
            calls.append((url, referer))
            return sample

        with mock.patch.object(P, "_get", side_effect=fake_get):
            rows = P.fetch_daily_daum("005930", days=5)

        self.assertEqual(len(calls), 1)
        url, referer = calls[0]
        self.assertIn("finance.daum.net/api/quote/A005930/days", url)
        self.assertIn("perPage=60", url)
        self.assertNotIn("/api/charts/", url, "charts 엔드포인트는 NXT 혼입 계열이라 쓰지 않는다")
        self.assertEqual(referer, "https://finance.daum.net/quotes/A005930")
        self.assertEqual([r["date"] for r in rows], ["2026-12-23", "2026-12-24"])
        self.assertEqual(rows[-1]["close"], 183700.0)
        self.assertEqual(rows[-1]["volume"], 11210688.0)
        self.assertEqual(P.parse_daum_quote("not json"), [])
        self.assertEqual(P.parse_daum_quote('{"code": 403}'), [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
