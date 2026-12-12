#!/usr/bin/env python3
"""E6 스윙 북 — 제3자 검증 (한 번에 전부 재현).

    git clone https://github.com/hoon4056/equity-research-portfolio.git
    cd equity-research-portfolio
    python3 verify.py                 # 원장→정산→화면→봉인 전 구간 대조
    python3 verify.py --prices        # 마지막 종가를 공개 시세와 교차확인(네트워크)
    python3 verify.py --json          # 결과를 JSON으로

검증 항목 (하나라도 어긋나면 종료코드 1)
  1. 재현   : 체결 원장(trades.csv)만으로 매 정산일의 현금·보유·NAV를 다시 계산해 history.jsonl과 대조 (오차 0)
  2. 수익률 : 일별 수익률을 다시 이어 TWR을 재계산, 벤치마크(코스피/기준지수)도 원자료에서 재계산
  3. 체인   : journal · history · trades · audit/hash_chain 의 해시 체인 연속성
  4. 봉인   : audit/snapshots/*.json 의 SHA-256이 체인·seals.jsonl 과 일치하고, .ots 증명이 그 파일과 맞는지
  5. 표기   : index.html · site/index.html · site/data/summary.json · factsheet.md 의 수치가 재계산 값과 일치
  6. 시세   : --prices 일 때만. 마지막 코스피 종가를 네이버 모바일 API·야후와 대조.

종료코드: 0 = 전체 통과 / 1 = 불일치 / 2 = 검증 불가(파일 누락)
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from decimal import Decimal
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT / "tools"))

import book  # noqa: E402
import common as C  # noqa: E402
import market as M  # noqa: E402
import render as R  # noqa: E402

TOL = Decimal("0.000000000001")


class Report:
    def __init__(self):
        self.sections: list[dict] = []
        self.max_dev = Decimal(0)
        self.max_dev_where = ""

    def section(self, name: str) -> dict:
        s = {"name": name, "ok": True, "errors": [], "details": {}}
        self.sections.append(s)
        return s

    @staticmethod
    def fail(s: dict, msg: str) -> None:
        s["ok"] = False
        s["errors"].append(msg)

    def dev(self, calc, saved, where: str, tol=TOL) -> bool:
        d = abs(C.D(calc) - C.D(saved))
        if d > self.max_dev:
            self.max_dev, self.max_dev_where = d, where
        return d <= tol

    @property
    def ok(self) -> bool:
        return all(s["ok"] for s in self.sections)

    def as_dict(self) -> dict:
        return {"ok": self.ok, "sections": self.sections,
                "max_deviation": str(self.max_dev), "max_deviation_where": self.max_dev_where,
                "passed": sum(1 for s in self.sections if s["ok"]), "total": len(self.sections)}

    def render(self) -> str:
        out = []
        for s in self.sections:
            out.append(f"[{'PASS' if s['ok'] else 'FAIL'}] {s['name']}")
            for k, v in s["details"].items():
                out.append(f"       · {k}: {v}")
            for e in s["errors"]:
                out.append(f"       ! {e}")
        out.append("")
        out.append(f"{'PASS' if self.ok else 'FAIL'} — 검사 {len(self.sections)}개 중 "
                   f"{sum(1 for s in self.sections if s['ok'])}개 통과 · 최대 오차 {self.max_dev} "
                   f"({self.max_dev_where or '없음'})")
        return "\n".join(out)


# ------------------------------------------------------------------ 1·2 재현
def check_reproduce(rep: Report, cfg: dict, trades: list[dict], history: list[dict]) -> None:
    s = rep.section("1. 재현 — 원장에서 NAV·현금·보유 재계산")
    if not history:
        rep.fail(s, "history.jsonl 이 비었다")
        return
    for h in history:
        upto = [t for t in trades if t["date"] <= h["date"]]
        st = book.build_state(upto, cfg)
        prices = h.get("prices", {})
        for sym in st["positions"]:
            rows = M.symbol_series(sym)
            closes = {r["date"]: r["close"] for r in rows}
            if h["price_date"] not in closes:
                rep.fail(s, f"{h['date']}: {sym} 의 {h['price_date']} 종가가 데이터에 없다")
                continue
            if sym in prices and abs(closes[h["price_date"]] - float(prices[sym])) > 0.011:
                rep.fail(s, f"{h['date']}: {sym} 기록 종가 {prices[sym]} vs 데이터 "
                            f"{closes[h['price_date']]} 불일치")
        nav = book.nav(st["cash"], st["positions"], prices)
        if not rep.dev(nav, h["nav"], f"{h['date']} NAV"):
            rep.fail(s, f"{h['date']} NAV {h['nav']} vs 재계산 {nav}")
        if not rep.dev(C.q2(st["cash"]), h["cash"], f"{h['date']} 현금"):
            rep.fail(s, f"{h['date']} 현금 {h['cash']} vs 재계산 {st['cash']}")
        qty_saved = {p["symbol"]: p["qty"] for p in h["positions"]}
        qty_calc = {k: v["qty"] for k, v in st["positions"].items()}
        if qty_saved != qty_calc:
            rep.fail(s, f"{h['date']} 보유 수량 {qty_saved} vs 재계산 {qty_calc}")
    s["details"]["정산일"] = f"{len(history)}일"
    s["details"]["마지막 NAV"] = f"{history[-1]['nav']:,.2f}원"


def check_returns(rep: Report, cfg: dict, history: list[dict]) -> None:
    s = rep.section("2. 수익률 — TWR·벤치마크 재계산")
    base_idx = C.D(cfg["benchmark"]["index_at_inception"])
    prev_nav, prev_twr = None, C.D(0)
    ks = M.features(M.kospi_series())
    for h in history:
        if prev_nav is not None and prev_nav > 0:
            day = C.q12(C.D(h["nav"]) / prev_nav - 1)
            if not rep.dev(day, h["day_ret"], f"{h['date']} 일별수익률"):
                rep.fail(s, f"{h['date']} 일별 {h['day_ret']} vs 재계산 {day}")
            twr = C.q12((1 + prev_twr) * (1 + day) - 1)
            if not rep.dev(twr, h["twr"], f"{h['date']} TWR"):
                rep.fail(s, f"{h['date']} TWR {h['twr']} vs 재계산 {twr}")
            prev_twr = twr
        i = ks["index"].get(h["price_date"])
        if i is None:
            rep.fail(s, f"{h['price_date']} 가 KOSPI 데이터에 없다")
        else:
            close = C.D(ks["close"][i])
            if abs(close - C.D(h["bench"]["close"])) > C.D("0.011"):
                rep.fail(s, f"{h['price_date']} 코스피 종가 {h['bench']['close']} vs 데이터 {close}")
            norm = C.q2(C.D(1000) * close / base_idx)
            if not rep.dev(norm, h["bench"]["norm"], f"{h['date']} 벤치마크"):
                rep.fail(s, f"{h['date']} 벤치 {h['bench']['norm']} vs 재계산 {norm}")
            ret = C.q12(norm / C.D(1000) - 1)
            if not rep.dev(ret, h["bench"]["ret"], f"{h['date']} 벤치수익률"):
                rep.fail(s, f"{h['date']} 벤치수익 {h['bench']['ret']} vs 재계산 {ret}")
        prev_nav = C.D(h["nav"])
    s["details"]["누적 TWR"] = f"{float(history[-1]['twr'])*100:+.2f}%"
    s["details"]["코스피"] = f"{float(history[-1]['bench']['ret'])*100:+.2f}%"


# ------------------------------------------------------------------ 3 체인
def check_chains(rep: Report) -> None:
    s = rep.section("3. 체인 — journal·history·trades·hash_chain")
    for name, path, fn in (
        ("journal.jsonl", C.JOURNAL_PATH, C.chain_check),
        ("history.jsonl", C.HISTORY_PATH, C.chain_check),
        ("trades.csv", C.TRADES_PATH, C.trade_chain_check),
        ("hash_chain", C.HASH_CHAIN_PATH, C.chain_check),
    ):
        if name == "trades.csv" and not path.exists():
            continue
        rows = C.read_trades() if name == "trades.csv" else C.read_jsonl(path)
        errs = fn(rows) if rows else []
        for e in errs:
            rep.fail(s, f"{name}: {e}")
        s["details"][name] = f"{len(rows)}건 · {'정상' if not errs else f'{len(errs)}건 오류'}"
    j = C.read_jsonl(C.JOURNAL_PATH)
    if j and j[-1]["type"] == "correction":
        s["details"]["마지막 정정"] = j[-1].get("note", "")[:80]


# ------------------------------------------------------------------ 4 봉인
def check_seals(rep: Report) -> None:
    s = rep.section("4. 봉인 — 스냅샷 SHA-256 · OpenTimestamps")
    import timestamp as OTS
    chain = C.read_jsonl(C.HASH_CHAIN_PATH)
    seals = {x["date"]: x for x in C.read_jsonl(C.SEALS_PATH)}
    for rec in chain:
        path = ROOT / rec["snapshot"]
        if not path.exists():
            rep.fail(s, f"{rec['snapshot']} 파일 없음")
            continue
        digest = C.file_sha256(path)
        if digest != rec["sha256"]:
            rep.fail(s, f"{rec['snapshot']} sha256 {digest[:12]}… != 체인 {rec['sha256'][:12]}…")
        seal = seals.get(rec["date"])
        if not seal:
            rep.fail(s, f"{rec['date']} seals.jsonl 기록 없음")
            continue
        if seal.get("sha256") != digest:
            rep.fail(s, f"{rec['date']} seals.jsonl sha256 불일치")
        ots_rel = seal.get("ot")
        if not ots_rel:
            s["details"]["OTS"] = "제출 기록 없음(봉인 미시도)"
            continue
        ots_path = ROOT / ots_rel
        if not ots_path.exists():
            rep.fail(s, f"{rec['date']} .ots 파일 없음: {ots_rel}")
            continue
        res = OTS.verify_file(path, ots_path)
        if not res.get("ok"):
            rep.fail(s, f"{rec['date']} OTS 검증 실패: {res.get('errors')}")
    s["details"]["스냅샷"] = f"{len(chain)}개"
    s["details"]["비트코인 확정"] = f"{sum(1 for x in seals.values() if x.get('bitcoin_blocks'))}개"


# ------------------------------------------------------------------ 5 표기
def check_presentation(rep: Report, cfg: dict) -> None:
    s = rep.section("5. 표기 — 화면·데이터·팩트시트 일치")
    g = R.gather()
    summ = R.summary(g)
    hist = g["history"][-1]
    page_root = (ROOT / "index.html").read_text(encoding="utf-8")
    page_site = (ROOT / "site" / "index.html").read_text(encoding="utf-8")
    if page_root != page_site:
        rep.fail(s, "index.html 과 site/index.html 이 다르다")
    data = json.loads((ROOT / "site" / "data" / "summary.json").read_text(encoding="utf-8"))
    for k in ("nav", "twr", "cash"):
        if C.D(data[k]) != C.D(summ[k]):
            rep.fail(s, f"summary.json {k} {data[k]} != 재계산 {summ[k]}")
    for k in ("as_of", "price_date"):
        if data[k] != summ[k]:
            rep.fail(s, f"summary.json {k} {data[k]} != 재계산 {summ[k]}")
    if C.D(data["nav"]) != C.D(hist["nav"]) or C.D(data["twr"]) != C.D(hist["twr"]):
        rep.fail(s, "summary.json NAV/TWR 이 history 마지막 줄과 다르다")
    for text, label in ((f"{float(hist['nav']):,.0f}", "NAV"), (f"{float(hist['twr'])*100:+.2f}%", "TWR"),
                        (f"{float(hist['bench']['ret'])*100:+.2f}%", "코스피")):
        if text not in page_root:
            rep.fail(s, f"화면에 {label} 표기 '{text}' 가 없다")
    gate_txt = "매수 가능" if hist["gate"]["state"] == "OPEN" else "신규 매수 정지"
    if gate_txt not in page_root:
        rep.fail(s, f"화면에 게이트 상태 '{gate_txt}' 가 없다")
    snap = C.read_json(C.SNAPSHOTS / f"{hist['date']}.json", {}) or {}
    if not snap:
        rep.fail(s, f"스냅샷 {hist['date']} 없음")
    else:
        for k in ("nav", "twr"):
            if C.D(snap[k]) != C.D(hist[k]):
                rep.fail(s, f"스냅샷 {k} {snap[k]} != history {hist[k]}")
        if snap.get("heads", {}).get("history") != hist["hash"]:
            rep.fail(s, "스냅샷 heads.history 가 history 마지막 해시와 다르다")
        if snap.get("heads", {}).get("journal") != C.read_jsonl(C.JOURNAL_PATH)[-1]["hash"]:
            rep.fail(s, "스냅샷 heads.journal 이 journal 마지막 해시와 다르다")
    fact = (ROOT / "factsheet.md").read_text(encoding="utf-8")
    if f"{float(hist['nav']):,.0f}원" not in fact:
        rep.fail(s, "factsheet.md 에 NAV 표기가 없다")
    if f"{float(hist['twr'])*100:+.2f}%" not in fact:
        rep.fail(s, "factsheet.md 에 TWR 표기가 없다")
    s["details"]["화면"] = f"{len(page_root):,}B · summary 키 {len(data)}개"
    s["details"]["기준일"] = f"{hist['date']} (시세 {hist['price_date']})"


# ------------------------------------------------------------------ 6 시세
def check_prices(rep: Report) -> None:
    s = rep.section("6. 시세 — 마지막 코스피 종가 교차확인")
    import prices as P
    ks = M.kospi_series()
    if not ks:
        rep.fail(s, "KOSPI 데이터 없음")
        return
    cc = P.crosscheck_kospi(ks[-1]["close"])
    for k, v in (cc.get("sources") or {}).items():
        s["details"][k] = v
    if cc.get("ok") is False:
        rep.fail(s, f"교차확인 괴리 {cc.get('max_dev')} (기준 0.3%)")
    s["details"]["기준값"] = f"{ks[-1]['date']} {ks[-1]['close']:,.2f}"


# ------------------------------------------------------------------ main
def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--prices", action="store_true")
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args()
    try:
        cfg = C.load_config()
        history = C.read_jsonl(C.HISTORY_PATH)
        trades = C.read_trades()
    except FileNotFoundError as exc:
        print(f"verify: 검증 불가 — {exc}", file=sys.stderr)
        return 2
    if not history:
        print("verify: 검증 불가 — history.jsonl 이 비었다", file=sys.stderr)
        return 2
    rep = Report()
    check_reproduce(rep, cfg, trades, history)
    check_returns(rep, cfg, history)
    check_chains(rep)
    check_seals(rep)
    check_presentation(rep, cfg)
    if a.prices:
        check_prices(rep)
    if a.json:
        print(json.dumps(rep.as_dict(), ensure_ascii=False, indent=2))
    else:
        print(rep.render())
    return 0 if rep.ok else 1


if __name__ == "__main__":
    sys.exit(main())
