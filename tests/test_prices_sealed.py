#!/usr/bin/env python3
"""tools/prices.py — 봉인 날짜 시세 보호 회귀 테스트 (2026-12-25 덮어쓰기 사고).

    python3 -m unittest discover -s tests -v
    python3 tests/test_prices_sealed.py

검증하는 것
  1. `prices.update()` 는 봉인 기록(hash_chain·스냅샷·history·seals)에 있는 날짜의 시세 행을
     네이버 siseJson 행이 달라도 다시 쓰지 않는다(추가도 덮어쓰기도 안 함).
  2. 봉인되지 않은 새 날짜는 정상적으로 추가된다.
  3. 실제 저장소의 봉인 기록 + 복원된 028050 CSV 로 같은 덮어쓰기(70,900)를 재현해도 CSV 가 그대로다.
  4. `sealed_dates()` 는 파일에서 동적으로 읽는다(체인에 새 봉인이 붙으면 그 날짜도 잠긴다).
  5. `merge(..., locked={})` 는 기존과 같이 값을 갱신한다(보호가 무조건 전면 차단은 아니다).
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


class _FakeClock:
    """time.sleep 을 네트워크 대기 없이 통과시킨다."""

    def __enter__(self):
        self._patch = mock.patch.object(P.time, "sleep", lambda _s: None)
        return self._patch.__enter__()

    def __exit__(self, *exc):
        return self._patch.__exit__(*exc)


def _build_fixture(root: Path) -> None:
    """봉인된 12-24까지의 미니 저장소."""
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
               [("2026-12-22", 177600, 14124846), ("2026-12-23", 180800, 15348948), ("2026-12-24", 183700, 11210688)])
    _write_csv(root / "data" / "idx" / "KOSPI.csv",
               [("2026-12-22", 5173.41, 169452), ("2026-12-23", 5223.44, 207095), ("2026-12-24", 5246.43, 166544)])


class SealedDateProtection(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="e6-prices-sealed-"))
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

    def test_sealed_dates_read_dynamically(self):
        with self._patched():
            locked = P.sealed_dates()
        for d in ("2026-12-23", "2026-12-24"):
            self.assertIn(d, locked)
        self.assertNotIn("2026-12-28", locked)

    def test_update_does_not_overwrite_or_insert_sealed_rows(self):
        # 네이버 siseJson 이 돌려주는 (NXT 섞인) 값 — 봉인된 12-23/12-24 는 달라도 쓰면 안 된다.
        naver = {
            "KOSPI": [_row("2026-12-23", 5223.44), _row("2026-12-24", 5246.43), _row("2026-12-28", 5300.0)],
            "005930": [_row("2026-12-23", 182300, 16117509), _row("2026-12-24", 183900, 11735250),
                       _row("2026-12-28", 185000, 1234567)],
        }

        def fake_daum(symbol, days=20):
            return [dict(r) for r in naver.get(symbol, [])]

        def fake_naver(symbol, days=20):
            return [dict(r) for r in naver.get(symbol, [])]

        with self._patched(), _FakeClock(), \
                mock.patch.object(P, "fetch_daily_daum", side_effect=fake_daum), \
                mock.patch.object(P, "fetch_daily", side_effect=fake_naver), \
                mock.patch.object(P, "crosscheck_kospi", return_value={"ok": True, "max_dev": 0.0}):
            res = P.update(days=10)

        kr = _read_rows(self.tmp / "data" / "kr" / "005930.csv")
        self.assertEqual(float(kr["2026-12-23"][4]), 180800.0, "봉인된 12-23 종가가 덮어써졌다")
        self.assertEqual(float(kr["2026-12-24"][4]), 183700.0, "봉인된 12-24 종가가 덮어써졌다")
        self.assertEqual(kr["2026-12-24"][5], "11210688")
        self.assertEqual(float(kr["2026-12-28"][4]), 185000.0, "봉인 안 된 새 날짜는 추가돼야 한다")

        kospi = _read_rows(self.tmp / "data" / "idx" / "KOSPI.csv")
        self.assertEqual(float(kospi["2026-12-24"][4]), 5246.43)
        self.assertEqual(float(kospi["2026-12-28"][4]), 5300.0)

        self.assertEqual(res["symbols"]["added"], 1)
        self.assertEqual(res["symbols"]["updated"], 0)
        self.assertEqual(res["symbols"]["skipped_locked"], 2)
        self.assertEqual(res["index"]["skipped_locked"], 2)
        self.assertIn("2026-12-24", res["locked"])

    def test_merge_with_empty_locked_still_updates(self):
        path = self.tmp / "data" / "kr" / "005930.csv"
        out = P.merge(path, [_row("2026-12-24", 183900, 11735250)], locked={})
        self.assertEqual(out["updated"], 1)
        self.assertEqual(float(_read_rows(path)["2026-12-24"][4]), 183900.0)

    def test_real_repo_028050_overwrite_reproduction(self):
        """실제 저장소 체인·history·복원 CSV 로 12-25 덮어쓰기(70,900)를 재현해도 CSV 는 불변."""
        for rel in ("audit/hash_chain.jsonl", "forward/history.jsonl", "audit/seals.jsonl",
                    "forward/universe.json", "data/kr/028050.csv", "data/idx/KOSPI.csv"):
            src = ROOT / rel
            if not src.exists():
                self.skipTest(f"실제 저장소 파일 없음: {rel}")
            dst = self.tmp / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dst)
        for snap in (ROOT / "audit" / "snapshots").glob("*.json"):
            shutil.copy2(snap, self.tmp / "audit" / "snapshots" / snap.name)

        csv_path = self.tmp / "data" / "kr" / "028050.csv"
        before = csv_path.read_bytes()
        rows = _read_rows(csv_path)
        self.assertEqual(float(rows["2026-12-24"][4]), 71100.0, "복원된 12-24 종가가 71,100 이 아니다")

        naver_028050 = [
            {"date": "2026-12-23", "open": 71300, "high": 72400, "low": 70600, "close": 71600, "volume": 1164583},
            {"date": "2026-12-24", "open": 71600, "high": 72800, "low": 70300, "close": 70900, "volume": 1088600},
        ]

        def fake_daum(symbol, days=20):
            if symbol == "028050":
                return [dict(r) for r in naver_028050]
            return []

        def fake_naver(symbol, days=20):
            return []

        with self._patched(), _FakeClock(), \
                mock.patch.object(P, "fetch_daily_daum", side_effect=fake_daum), \
                mock.patch.object(P, "fetch_daily", side_effect=fake_naver), \
                mock.patch.object(P, "crosscheck_kospi", return_value={"ok": True}):
            res = P.update(days=10)

        self.assertEqual(csv_path.read_bytes(), before, "봉인된 12-23·12-24 행이 다시 덮어써졌다")
        self.assertEqual(res["symbols"]["skipped_locked"], 2)

        # 12-25~12-26 봉인 날짜도 체인에서 읽혀 잠긴다.
        self.assertIn("2026-12-25", res["locked"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
