#!/usr/bin/env python3
"""일일 정산 — 게이트 판정 → E6 신호 스캔 → NAV/TWR/벤치 정산 → 스냅샷·해시체인·OTS → 문서/화면.

    python3 tools/settle.py                      # 오늘 날짜로 정산
    python3 tools/settle.py --date 2026-12-14    # 특정 날짜
    python3 tools/settle.py --offline --no-ots   # 시세 수집·봉인 생략(개발/검증용)
    python3 tools/settle.py --push               # 정산 후 git commit & push (main)

종료코드: 0 = 정산 완료 / 1 = 시세 미확정(그날 아무것도 쓰지 않음) / 2 = 무결성 충돌(봉인하지 않음)

규칙
- 신호는 그날 종가 확정 후. 체결은 다음 거래일이므로 settle은 **주문 제안까지만** 남긴다.
  실제 체결은 `tools/record.py fill`로 기록한다(추정 체결을 만들지 않는다).
- 이미 있는 날짜의 스냅샷과 계산 결과가 다르면 덮어쓰지 않고 exit 2.
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import book  # noqa: E402
import common as C  # noqa: E402
import market as M  # noqa: E402
import prices as P  # noqa: E402
import timestamp as OTS  # noqa: E402


class SettleError(RuntimeError):
    pass


class PriceError(SettleError):
    """그날 종가가 아직 확정되지 않았을 때 — 그날 원장에 아무것도 쓰지 않는다."""


def _next_trading_day(date: str) -> str:
    d = dt.date.fromisoformat(date)
    d += dt.timedelta(days=1)
    while d.weekday() >= 5:
        d += dt.timedelta(days=1)
    return d.isoformat()


def _closes(symbols, price_date: str) -> dict:
    out = {}
    for sym in symbols:
        rows = M.symbol_series(sym)
        closes = {r["date"]: r["close"] for r in rows}
        if price_date not in closes:
            raise PriceError(f"{sym}의 {price_date} 종가가 없다 — 시세를 갱신해라")
        out[sym] = closes[price_date]
    return out


def build_snapshot(date: str, cfg: dict, history: list[dict], journal: list[dict],
                   trades: list[dict], state: dict, gate: dict, nav, twr, day_ret,
                   bench: dict, prices_now: dict, positions: list[dict],
                   realized_r, orisk_r, signals: int, orders: int) -> dict:
    existing = C.read_json(C.SNAPSHOTS / f"{date}.json", {}) or {}
    chain_len = len(C.read_jsonl(C.HASH_CHAIN_PATH))
    seq = existing.get("seq", chain_len)
    return {
        "date": date,
        "price_date": gate["date"],
        "seq": seq,
        "nav": C.jnum(nav),
        "cash": C.jnum(state["cash"]),
        "positions": positions,
        "realized_r": float(C.q4(realized_r)),
        "open_risk_r": float(orisk_r),
        "twr": float(C.q12(twr)),
        "day_ret": float(C.q12(day_ret)),
        "bench": bench,
        "gate": {"state": gate["state"], "close": gate["close"], "ma200": gate["ma200"],
                 "ma50": gate["ma50"], "dist": gate["dist"]},
        "counts": {"journal": len(journal), "history": len(history), "trades": len(trades),
                   "signals": signals, "orders": orders},
        "heads": {
            "journal": journal[-1]["hash"] if journal else C.GENESIS,
            "history": history[-1]["hash"] if history else C.GENESIS,
            "trades": str(trades[-1]["hash"]) if trades else C.GENESIS,
        },
        "engine": {
            "config_sha256": C.file_sha256(C.CONFIG_PATH),
            "settle_sha256": C.file_sha256(C.ROOT / "tools" / "settle.py"),
            "market_sha256": C.file_sha256(C.ROOT / "tools" / "market.py"),
            "book_sha256": C.file_sha256(C.ROOT / "tools" / "book.py"),
        },
        "files": {"data/idx/KOSPI.csv": C.file_sha256(C.DATA / "idx" / "KOSPI.csv")},
        "ots": None,
    }


def write_snapshot(snap: dict) -> tuple[dict, Path]:
    path = C.SNAPSHOTS / f"{snap['date']}.json"
    body = json.dumps(snap, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        # engine(코드 해시)는 봉인 후 코드가 바뀌면 달라진다 — 데이터가 같으면 재사용하고,
        # 이미 찍힌 스냅샷은 다시 쓰지 않는다(그날의 코드 상태는 git 커밋으로 함께 남는다).
        old = json.loads(path.read_text(encoding="utf-8"))
        cmp_keys = {k for k in set(old) | set(snap) if k != "engine"}
        diff = [k for k in cmp_keys if old.get(k) != snap.get(k)]
        if diff:
            raise SettleError(f"{path.name} 이 이미 봉인됐고 내용이 다르다({', '.join(sorted(diff))}) "
                              f"— 덮어쓰지 않는다. 정정은 correction 레코드로 남겨라")
        return old, path
    path.write_text(body, encoding="utf-8")
    return snap, path


def seal(snap_path: Path, snap: dict, do_stamp: bool = True) -> dict:
    """해시 체인 + OpenTimestamps. 같은 스냅샷이 이미 봉인됐으면 다시 찍지 않는다."""
    digest = C.file_sha256(snap_path)
    rel = f"audit/snapshots/{snap_path.name}"
    chain = C.read_jsonl(C.HASH_CHAIN_PATH)
    rec = next((r for r in chain if r.get("snapshot") == rel and r.get("sha256") == digest), None)
    if rec is None:
        rec = C.chain_append(chain, {"seq": snap["seq"], "date": snap["date"],
                                     "snapshot": rel, "sha256": digest})
        C.append_jsonl(C.HASH_CHAIN_PATH, rec)

    seals = [s for s in C.read_jsonl(C.SEALS_PATH) if s.get("date") == snap["date"]]
    last = seals[-1] if seals else None
    if last and last.get("sha256") == digest and last.get("status") == "stamped":
        return {"chain": rec, "seal": last, "digest": digest}

    seal_rec = {"date": snap["date"], "snapshot": rel, "sha256": digest,
                "status": "not_attempted", "ot": None, "attestations": [],
                "bitcoin_blocks": [], "sealed_at": C.iso_now()}
    if do_stamp:
        ots_path = C.OTS_DIR / f"{snap['date']}.ots"
        try:
            info = OTS.stamp_file(snap_path, ots_path)
            atts = info.get("attestations", [])
            blocks = [a["block_height"] for a in atts if a.get("kind") == "block"]
            seal_rec.update({"status": "stamped", "ot": str(ots_path.relative_to(C.ROOT)),
                             "attestations": atts, "bitcoin_blocks": blocks,
                             "calendars": info.get("calendars", {})})
        except Exception as exc:  # noqa: BLE001 — 봉인 실패는 정산을 막지 않는다(사실만 남긴다)
            seal_rec.update({"status": "failed", "error": f"{type(exc).__name__}: {exc}"})
    C.append_jsonl(C.SEALS_PATH, seal_rec)
    return {"chain": rec, "seal": seal_rec, "digest": digest}


def settle(date: str, offline: bool = False, do_stamp: bool = True, push: bool = False) -> dict:
    cfg = C.load_config()
    log = []

    if not offline:
        try:
            info = P.update(days=10, index_only=False)
        except P.PricesSourceError as exc:
            # Daum 확정치를 못 받은 최근 미봉인 날짜가 있다 — 네이버(NXT 혼입) 값으로 쓰지 않고 정산 보류.
            raise PriceError(f"시세 확정치 확보 실패 — {exc}") from exc
        src = info["symbols"].get("sources") or {}
        log.append(f"[prices] Daum 확정치 {src.get('daum', 0)}종목"
                   + (f" · 네이버 이전 날짜 폴백 {src.get('naver_fallback_older')}종목"
                      if src.get("naver_fallback_older") else "")
                   + f" — 지수 {info['index'].get('added')}행 추가 · 종목 {info['symbols'].get('added')}행 추가"
                   + (f" · 실패 {info['symbols'].get('failed')}" if info["symbols"].get("failed") else ""))
        for w in info.get("warnings") or []:
            log.append(f"[prices] 경고 — {w}")
        cc = info.get("crosscheck") or {}
        if cc.get("ok") is False:
            log.append(f"[prices] 교차확인 경고 — 최대 괴리 {cc.get('max_dev')} (기준 0.3%)")

    gate = M.gate_state(date)
    price_date = gate["date"]
    if price_date > date:
        raise SettleError("시세 날짜가 정산 날짜보다 미래다")
    log.append(f"[gate] {price_date} KOSPI {gate['close']:,.2f} vs MA200 {gate['ma200']:,.2f} "
               f"→ {gate['state']} ({gate['dist']*100:+.1f}%)")

    trades = C.read_trades()
    state = book.build_state(trades, cfg)
    closes = _closes(state["positions"].keys(), price_date)
    nav = book.nav(state["cash"], state["positions"], closes)
    positions = book.positions_view(state["positions"], closes, price_date)
    realized_r = sum(C.D(c["r"]) for c in state["closed"])
    r_unit = M.r_krw(cfg, len(state["closed"]), nav)
    orisk = book.open_risk_r(state["positions"], closes, r_unit)

    history = C.read_jsonl(C.HISTORY_PATH)
    hist_by_date = {h["date"]: h for h in history}
    if date in hist_by_date:
        h = hist_by_date[date]
        if C.D(h["nav"]) != nav or C.D(h["cash"]) != C.q2(state["cash"]):
            raise SettleError(f"{date} 정산이 이미 있는데 값이 다르다(NAV {h['nav']} vs {nav}) — "
                              f"정정은 correction 레코드로 남겨라")
        prev = [x for x in history if x["date"] < date]
        prev_nav = C.D(prev[-1]["nav"]) if prev else C.D(cfg["initial_capital"])
        prev_twr = C.D(prev[-1]["twr"]) if prev else C.D(0)
        twr, day_ret = C.D(h["twr"]), C.D(h["day_ret"])
        history_added = False
        log.append(f"[history] {date} 기존 정산 재사용(NAV {nav:,.2f})")
    else:
        prev = history[-1] if history else None
        prev_nav = C.D(prev["nav"]) if prev else C.D(cfg["initial_capital"])
        prev_twr = C.D(prev["twr"]) if prev else C.D(0)
        day_ret = C.q12(nav / prev_nav - 1) if prev_nav > 0 else C.D(0)
        twr = C.q12((1 + prev_twr) * (1 + day_ret) - 1)
        history_added = True

    bench_close = C.D(gate["close"])
    bench_norm = C.q2(C.D(1000) * bench_close / C.D(cfg["benchmark"]["index_at_inception"]))
    bench = {"symbol": "KOSPI", "close": float(bench_close), "norm": float(bench_norm),
             "ret": float(C.q12(bench_norm / C.D(1000) - 1))}

    scan = M.scan(price_date, cfg)
    signals = scan["signals"]
    log.append(f"[scan] {price_date} 종가 · E6 원신호 {len(signals)}건 ({', '.join(s['symbol'] for s in signals) or '없음'})")

    # ------------------------------------------------------------ 주문 제안
    orders = []
    if gate["state"] == "OPEN":
        slots = cfg["risk"]["max_positions"] - len(state["positions"])
        remaining_risk = C.D(cfg["risk"]["max_open_risk_r"]) - orisk
        cash_left = state["cash"]
        for cand in signals:
            if slots <= 0 or remaining_risk <= 0:
                break
            if cand["symbol"] in state["positions"]:
                continue
            budget = min(r_unit, remaining_risk * r_unit)
            sized = M.size_position(cfg, cand, cash_left, nav, budget)
            if not sized or sized.get("skip"):
                continue
            oid = f"O{len(C.read_jsonl(C.ORDERS_PATH)) + len(orders) + 1:04d}"
            orders.append({
                "order_id": oid, "created": C.iso_now(), "signal_date": price_date,
                "fill_date": _next_trading_day(price_date), "symbol": cand["symbol"],
                "name": cand["name"], "side": "BUY", "qty": sized["qty"],
                "limit": cand["close"], "stop": cand["stop"], "target": cand["target"],
                "r_krw": float(budget), "max_loss": sized["max_loss"],
                "valid_until": _next_trading_day(price_date) + " 15:30",
                "status": "proposed", "strategy": "E6",
            })
            cash_left = C.q2(cash_left - C.D(sized["cost"]) - C.D(sized["fee_est"]))
            remaining_risk = C.q4(remaining_risk - C.D(1))
            slots -= 1
        log.append(f"[order] 주문 제안 {len(orders)}건")

    # ------------------------------------------------------------ journal
    journal = C.read_jsonl(C.JOURNAL_PATH)
    already_logged = any(j.get("date") == date and j.get("type") in ("signal_scan", "plan", "exit_plan")
                         for j in journal)
    top = [{"symbol": s["symbol"], "name": s["name"], "close": s["close"], "atr": s["atr"],
            "r60": s["r60"], "r2": s["r2"], "stop": s["stop"], "target": s["target"]}
           for s in signals]
    decision = "no_trade" if gate["state"] == "CLOSED" else ("planned" if orders else "no_signal")
    reason = "regime_gate" if gate["state"] == "CLOSED" else ("no_cash_or_slot" if signals and not orders
                                                             else "signal")
    if not already_logged:
        jrec = C.chain_append(journal, {
            "seq": len(journal), "ts": C.iso_now(), "date": date, "price_date": price_date,
            "type": "signal_scan", "strategy": cfg["strategy_id"],
            "regime": {"index": "KOSPI", "close": gate["close"], "ma200": gate["ma200"],
                       "ma50": gate["ma50"], "state": gate["state"], "dist": gate["dist"]},
            "candidates": top,
            "near": [{"symbol": s["symbol"], "name": s["name"], "close": s["close"],
                      "hits": s["hits"], "r60": s["r60"]} for s in scan["near"][:3]],
            "decision": decision, "reason": reason, "cash": C.jnum(state["cash"]),
        })
        journal.append(jrec)
        for o in orders:
            jrec = C.chain_append(journal, {
                "seq": len(journal), "ts": C.iso_now(), "date": date, "type": "plan",
                "strategy": cfg["strategy_id"], "order": o,
                "note": "다음 거래일 지정가 1일 유효. 미체결은 소멸(추격 금지).",
            })
            journal.append(jrec)
        if gate["state"] == "CLOSED" and state["positions"]:
            jrec = C.chain_append(journal, {
                "seq": len(journal), "ts": C.iso_now(), "date": date, "type": "exit_plan",
                "strategy": cfg["strategy_id"],
                "symbols": sorted(state["positions"].keys()),
                "note": "국면 게이트 닫힘 — 다음 거래일 시가 전량 청산(현금).",
            })
            journal.append(jrec)
    C.write_jsonl(C.JOURNAL_PATH, journal)

    # ------------------------------------------------------------ history
    if history_added:
        hrec = C.chain_append(C.read_jsonl(C.HISTORY_PATH), {
            "seq": len(history), "date": date, "price_date": price_date,
            "nav": C.jnum(nav), "cash": C.jnum(state["cash"]), "positions": positions,
            "realized_r": float(C.q4(realized_r)), "open_risk_r": float(orisk),
            "signals": len(signals), "orders": len(orders), "fills": len(trades),
            "bench": bench, "twr": float(twr), "day_ret": float(day_ret),
            "gate": {"state": gate["state"], "close": gate["close"], "ma200": gate["ma200"],
                     "dist": gate["dist"]},
            "prices": {k: float(v) for k, v in closes.items()},
        })
        C.append_jsonl(C.HISTORY_PATH, hrec)
        history = C.read_jsonl(C.HISTORY_PATH)
        log.append(f"[history] {date} 추가 — NAV {nav:,.2f} · TWR {float(twr)*100:+.2f}% "
                   f"· KOSPI {float(bench['ret'])*100:+.2f}%")

    if orders and not already_logged:
        for o in orders:
            C.append_jsonl(C.ORDERS_PATH, o)

    C.write_json(C.POSITIONS_PATH, {
        "as_of": price_date, "cash": C.jnum(state["cash"]), "nav": C.jnum(nav),
        "positions": positions,
    })

    # ------------------------------------------------------------ 봉인
    snap = build_snapshot(date, cfg, history, journal, trades, state, gate, nav, twr, day_ret,
                          bench, closes, positions, realized_r, orisk, len(signals), len(orders))
    snap, snap_path = write_snapshot(snap)
    sealed = seal(snap_path, snap, do_stamp)
    log.append(f"[seal] 스냅샷 {snap_path.name} sha256 {sealed['digest'][:16]}… "
               f"· chain seq {sealed['chain']['seq']} · ots {sealed['seal']['status'] if sealed['seal'] else 'n/a'}")

    manifest = {
        "generated_at": C.iso_now(), "date": date, "price_date": price_date,
        "seq": sealed["chain"]["seq"], "snapshot": f"audit/snapshots/{snap_path.name}",
        "snapshot_sha256": sealed["digest"],
        "history_hash": history[-1]["hash"], "journal_hash": journal[-1]["hash"],
        "nav": C.jnum(nav), "twr": float(twr), "bench_ret": bench["ret"],
        "gate": gate["state"], "positions": len(positions),
        "ots": (sealed["seal"] or {}).get("status"),
        "bitcoin_blocks": (sealed["seal"] or {}).get("bitcoin_blocks") or [],
    }
    C.write_json(C.MANIFEST_PATH, manifest)

    import render  # 순환 임포트 방지
    out = render.publish()
    log.append(f"[render] factsheet.md · index.html · site/data/summary.json ({out['bytes']}B)")

    if push:
        log.append(_git_push(date, nav, twr))

    for line in log:
        print(line)
    return {"date": date, "nav": C.jnum(nav), "twr": float(twr), "gate": gate,
            "signals": len(signals), "orders": len(orders), "snapshot": str(snap_path),
            "sha256": sealed["digest"], "seal": sealed["seal"], "push": push}


def _git_push(date: str, nav, twr) -> str:
    repo = C.ROOT
    try:
        v = subprocess.run([sys.executable, str(repo / "verify.py")], cwd=repo,
                           capture_output=True, text=True)
        if v.returncode != 0:
            return "[push] verify FAIL — 푸시 보류(원장·화면 불일치를 먼저 고친다)"
        subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
        msg = (f"feat(settle): {date} E6 스윙 북 정산 — NAV {float(nav):,.0f}원 "
               f"TWR {float(twr)*100:+.2f}% · 게이트·신호·봉인")
        ident = []
        if not subprocess.run(["git", "config", "--get", "user.email"], cwd=repo,
                              capture_output=True, text=True).stdout.strip():
            ident = ["-c", "user.name=DongHoon Lee", "-c", "user.email=donghoonlee0205@gmail.com"]
        subprocess.run(["git", *ident, "commit", "-m", msg], cwd=repo, check=True,
                       capture_output=True, text=True)
        r = subprocess.run(["git", "push", "origin", "main"], cwd=repo, check=True,
                           capture_output=True, text=True)
        sha = subprocess.run(["git", "rev-parse", "HEAD"], cwd=repo, capture_output=True,
                             text=True).stdout.strip()
        return f"[push] {sha[:12]} {msg}"
    except subprocess.CalledProcessError as exc:
        return f"[push] 실패: {exc.stderr or exc}"


def upgrade_seals() -> dict:
    """접수(pending) 상태인 .ots 증명을 비트코인 블록 어테스테이션으로 승격 시도한다.

    같은 날짜에도 봉인 기록이 여럿일 수 있다(정정 스냅샷). 날짜가 아니라 스냅샷 해시(sha256)마다
    마지막 봉인 기록을 골라, 원본과 정정 스냅샷의 .ots 를 각각 승격한다.
    """
    latest: dict[str, dict] = {}
    for s in C.read_jsonl(C.SEALS_PATH):
        latest[s.get("sha256") or s["date"]] = s
    done = []
    for key in sorted(latest):
        s = latest[key]
        rel = s.get("ot")
        if not rel or s.get("bitcoin_blocks"):
            continue
        path = C.ROOT / rel
        if not path.exists():
            continue
        try:
            res = OTS.upgrade_file(path)
        except Exception as exc:  # noqa: BLE001
            print(f"[upgrade] {s['date']} {s.get('snapshot', '')}: {type(exc).__name__}: {exc}",
                  file=sys.stderr)
            continue
        atts = res.get("attestations", [])
        blocks = [a["block_height"] for a in atts if a.get("kind") == "block"]
        if blocks:
            C.append_jsonl(C.SEALS_PATH, {**s, "bitcoin_blocks": blocks, "attestations": atts,
                                          "status": "stamped", "upgraded_at": C.iso_now()})
            done.append({"date": s["date"], "snapshot": s.get("snapshot"), "blocks": blocks})
            print(f"[upgrade] {s['date']} {s.get('snapshot', '')} → 비트코인 블록 {blocks}")
        else:
            print(f"[upgrade] {s['date']} {s.get('snapshot', '')} — 아직 블록 미확정(접수 유지)")
    return {"upgraded": done}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--date", default=C.today_kst())
    ap.add_argument("--offline", action="store_true")
    ap.add_argument("--no-ots", action="store_true")
    ap.add_argument("--push", action="store_true")
    ap.add_argument("--upgrade", action="store_true", help="보류 중인 OTS 증명을 블록 승격만 하고 끝낸다")
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args()
    if a.upgrade:
        res = upgrade_seals()
        import render
        render.publish()
        if a.json:
            print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0
    try:
        res = settle(a.date, a.offline, not a.no_ots, a.push)
    except PriceError as exc:
        print(f"[settle] 시세 미확정: {exc} — 정산 보류", file=sys.stderr)
        return 1
    except SettleError as exc:
        print(f"[settle] 중단: {exc}", file=sys.stderr)
        return 2
    if a.json:
        print(json.dumps({k: v for k, v in res.items() if k != "seal"}, ensure_ascii=False, indent=2))
    return 0


# ─────────────────────────────────────────────────────────────
# career-archive(비공개 기록소) 수치 동기화 훅 — 2026-12-13
# 정산이 끝나면 기록소의 CASE.md AUTO 블록·MILESTONES 1줄·portfolio.html 을 갱신한다.
# 이 훅이 실패해도 정산 결과에는 영향을 주지 않는다(예외를 삼킨다).
def _career_archive_sync() -> None:
    try:
        import pathlib as _pl
        import subprocess as _sp
        for _up in list(_pl.Path(__file__).resolve().parents)[:5]:
            _script = _up / "career-archive" / "scripts" / "sync_metrics.py"
            if _script.exists():
                _sp.run([sys.executable, str(_script), "--commit"],
                        cwd=str(_script.parents[1]), capture_output=True,
                        timeout=150, check=False)
                return
    except Exception:
        pass


if __name__ == "__main__":
    _rc = main()
    if "--dry-run" not in sys.argv:
        _career_archive_sync()
    sys.exit(_rc)
