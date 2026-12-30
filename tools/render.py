#!/usr/bin/env python3
"""문서·화면 생성 — factsheet.md, site/index.html, site/data/summary.json, 루트 index.html.

    python3 tools/render.py       # 현재 원장·정산에서 다시 만든다(멱등)

화면 원칙(사용자 기준)
- 폰만 쓴다: 360px 폭에서 잘리지 않고 한 손으로 읽힌다.
- 정보 위계는 사용 빈도: ① 오늘 살 수 있나(게이트) ② 계좌 ③ 규칙 ④ 기록의 신뢰.
- 상태는 글자보다 색·도형이 먼저. 숫자는 고정폭.
- 외부 라이브러리·CDN 없음(오프라인·저사양 대응). 차트는 인라인 SVG.
"""
from __future__ import annotations

import html
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import book  # noqa: E402
import common as C  # noqa: E402

WEEKDAY = ["월", "화", "수", "목", "금", "토", "일"]


# ------------------------------------------------------------------ 수집
def effective_scan(journal: list[dict]) -> dict:
    """마지막 signal_scan. 뒤에 붙은 correction 이 그 스캔을 정정했으면 정정값으로 덮어쓴다.

    원래 기록은 지우지 않는다 — 정정 레코드(`corrects.journal_seq`)가 가리키는 스캔만 화면에 반영한다.
    """
    last = next((j for j in reversed(journal) if j.get("type") == "signal_scan"), {})
    if not last:
        return {}
    scan = dict(last)
    for c in journal:
        if c.get("type") != "correction":
            continue
        if (c.get("corrects") or {}).get("journal_seq") == last.get("seq") and c.get("candidates") is not None:
            scan["candidates"] = c["candidates"]
            if c.get("near") is not None:
                scan["near"] = c["near"]
    return scan


def gather() -> dict:
    cfg = C.load_config()
    history = C.read_jsonl(C.HISTORY_PATH)
    journal = C.read_jsonl(C.JOURNAL_PATH)
    trades = C.read_trades()
    seals = C.read_jsonl(C.SEALS_PATH)
    manifest = C.read_json(C.MANIFEST_PATH, {}) or {}
    if not history:
        raise SystemExit("forward/history.jsonl 이 비어 있다 — tools/init_book.py 먼저")
    state = book.build_state(trades, cfg)
    last_scan = effective_scan(journal)
    # 마지막 날짜의 마지막 봉인 스냅샷(정정 스냅샷이 있으면 그것)의 봉인 기록을 고른다.
    chain = C.read_jsonl(C.HASH_CHAIN_PATH)
    day_recs = [r for r in chain if r.get("date") == history[-1]["date"]]
    last_sha = day_recs[-1]["sha256"] if day_recs else None
    seal = next((s for s in reversed(seals) if last_sha and s.get("sha256") == last_sha), None) \
        or next((s for s in reversed(seals) if s.get("date") == history[-1]["date"]), None)
    return {"cfg": cfg, "history": history, "journal": journal, "trades": trades,
            "state": state, "scan": last_scan, "seal": seal, "manifest": manifest,
            "seals": seals}


# ------------------------------------------------------------------ 표기
def money(x, dec: int = 0) -> str:
    return f"{float(x):,.{dec}f}"


def pct(x, dec: int = 2, sign: bool = True) -> str:
    return f"{float(x)*100:+.{dec}f}%" if sign else f"{float(x)*100:.{dec}f}%"


def dlabel(d: str) -> str:
    try:
        import datetime as dt
        x = dt.date.fromisoformat(d)
        return f"{x.month:02d}-{x.day:02d} ({WEEKDAY[x.weekday()]})"
    except Exception:
        return d


def tlabel(iso: str | None) -> str:
    """2026-12-12T16:52:03+09:00 → 12-12 16:52"""
    if not iso or "T" not in iso:
        return ""
    try:
        d, t = iso.split("T")
        return f"{d[5:]} {t[:5]}"
    except Exception:
        return ""


# ------------------------------------------------------------------ 지표
def metrics(history: list[dict], closed: list[dict]) -> dict:
    n = len(closed)
    wins = [c for c in closed if c["r"] > 0]
    sum_r = sum(c["r"] for c in closed)
    gains = sum(c["pnl_krw"] for c in closed if c["pnl_krw"] > 0)
    losses = -sum(c["pnl_krw"] for c in closed if c["pnl_krw"] < 0)
    navs = [float(h["nav"]) for h in history]
    peak, mdd = navs[0], 0.0
    for v in navs:
        peak = max(peak, v)
        mdd = min(mdd, v / peak - 1)
    return {
        "trades": n,
        "win_rate": (len(wins) / n) if n else None,
        "avg_r": (sum_r / n) if n else None,
        "sum_r": sum_r,
        "pnl_krw": sum(c["pnl_krw"] for c in closed),
        "profit_factor": (gains / losses) if losses > 0 else (None if gains == 0 else float("inf")),
        "mdd": mdd,
        "best_r": max((c["r"] for c in closed), default=None),
        "worst_r": min((c["r"] for c in closed), default=None),
    }


def r_unit_now(cfg: dict, closed_count: int):
    r = cfg["r_rule"]
    return r["first_r_krw"] if closed_count < r["first_n_round_trips"] else r["then_r_krw"]


def sparkline(series: list[dict], w: int = 340, h: int = 76) -> str:
    pad = 6
    if len(series) < 2:
        return (f'<svg viewBox="0 0 {w} {h}" class="spark" role="img" aria-label="누적 비교 시작점">'
                f'<line x1="{pad}" y1="{h/2}" x2="{w-pad}" y2="{h/2}" class="sp-base"/>'
                f'<circle cx="{pad+4}" cy="{h/2}" r="3.5" class="sp-e6"/>'
                f'</svg>')
    vals = [s["twr"] for s in series] + [s["bench"] for s in series]
    lo, hi = min(vals), max(vals)
    if hi - lo < 1e-9:
        hi, lo = hi + 0.01, lo - 0.01

    def xy(i, v):
        x = pad + (w - 2 * pad) * (i / (len(series) - 1))
        y = pad + (h - 2 * pad) * (1 - (v - lo) / (hi - lo))
        return x, y

    def path(key):
        pts = [xy(i, s[key]) for i, s in enumerate(series)]
        return " ".join(("M" if i == 0 else "L") + f"{x:.1f},{y:.1f}" for i, (x, y) in enumerate(pts))

    return (f'<svg viewBox="0 0 {w} {h}" class="spark" role="img" aria-label="E6와 코스피 누적 비교">'
            f'<path d="{path("bench")}" class="sp-ks"/>'
            f'<path d="{path("twr")}" class="sp-e6l"/>'
            f'{_end_dot(series, "twr", xy)}</svg>')


def _end_dot(series, key, xy):
    x, y = xy(len(series) - 1, series[-1][key])
    return f'<circle cx="{x:.1f}" cy="{y:.1f}" r="3.5" class="sp-e6"/>'


# ------------------------------------------------------------------ 요약
def summary(g: dict) -> dict:
    cfg, history = g["cfg"], g["history"]
    h = history[-1]
    m = metrics(history, g["state"]["closed"])
    r_krw = r_unit_now(cfg, m["trades"])
    twr, bench_ret = float(h["twr"]), float(h["bench"]["ret"])
    gate = h["gate"]
    scan = g["scan"]
    closure = next((j for j in reversed(g["journal"]) if j.get("type") == "closure"), None)
    watch = [w for w in (scan.get("candidates") or [])][:3]
    source = "signal"
    if not watch:
        watch = [w for w in (scan.get("near") or [])][:3]
        source = "near"
    seal = g["seal"] or {}
    blocks = seal.get("bitcoin_blocks") or []
    if blocks:
        ots = f"블록 {blocks[0]:,}"
    elif seal.get("status") == "stamped":
        ots = "접수 (블록 대기)"
    elif seal.get("status") == "failed":
        ots = "봉인 실패 — 기록만"
    else:
        ots = "미제출"
    return {
        "project": cfg["project"],
        "subtitle": cfg["subtitle"],
        "mode": (cfg.get("forward_test") or {}).get("mode", "paper"),
        "mode_label": "모의 포워드 테스트",
        "capital_notional": bool((cfg.get("forward_test") or {}).get("capital_is_notional", True)),
        "test_start": (cfg.get("forward_test") or {}).get("start"),
        "test_end": (cfg.get("forward_test") or {}).get("end"),
        "strategy": cfg["strategy_name"],
        "strategy_version": cfg["strategy_version"],
        "manager": "이동훈",
        "inception": cfg["inception_date"],
        "initial_capital": float(cfg["initial_capital"]),
        "as_of": h["date"],
        "price_date": h["price_date"],
        "nav": float(h["nav"]),
        "cash": float(h["cash"]),
        "cash_pct": float(h["cash"]) / float(h["nav"]) * 100 if float(h["nav"]) else 0.0,
        "day_ret": float(h["day_ret"]),
        "twr": twr,
        "bench": {"name": cfg["benchmark"]["name"], "close": h["bench"]["close"],
                  "norm": h["bench"]["norm"], "ret": bench_ret},
        "alpha": twr - bench_ret,
        "gate": gate,
        "positions": h["positions"],
        "position_count": len(h["positions"]),
        "max_positions": cfg["risk"]["max_positions"],
        "open_risk_r": h["open_risk_r"],
        "r_krw": r_krw,
        "r_rule": cfg["r_rule"]["note"],
        "closed_trades": m["trades"],
        "win_rate": m["win_rate"],
        "avg_r": m["avg_r"],
        "profit_factor": m["profit_factor"],
        "mdd": m["mdd"],
        "realized_r": h["realized_r"],
        "watch": watch,
        "watch_source": source,
        "series": [{"date": x["date"], "twr": float(x["twr"]), "bench": float(x["bench"]["ret"])}
                   for x in history],
        "seal": {"date": seal.get("date"), "snapshot": seal.get("snapshot"), "sha256": seal.get("sha256"),
                 "status": seal.get("status"), "ots": ots, "blocks": blocks,
                 "sealed_at": seal.get("sealed_at"), "kind": seal.get("kind", "settle")},
        "corrections": [{"seq": c.get("seq"), "date": c.get("date"),
                         "summary": c.get("summary") or c.get("note") or ""}
                        for c in g["journal"]
                        if c.get("type") == "correction" and c.get("corrects")],
        "settle_time": cfg["settle_time"],
        "status": "closed" if closure else "active",
        "closed_date": ((closure or {}).get("closed_date") or (closure or {}).get("date")),
        "closure_note": (closure or {}).get("note", ""),
        "closure_reason": (closure or {}).get("reason", ""),
        "closure_journal_seq": (closure or {}).get("seq"),
        "generated_at": C.iso_now(),
        "verify_cmd": "python3 verify.py",
    }


# ------------------------------------------------------------------ 팩트시트
def factsheet(s: dict) -> str:
    g = s["gate"]
    sample = "일화" if s["closed_trades"] < 30 else ("대략" if s["closed_trades"] < 100 else "판정 가능")
    mdd = pct(s["mdd"]) if s["closed_trades"] else "—"
    wr = f"{s['win_rate']*100:.1f}%" if s["win_rate"] is not None else "—"
    ar = f"{s['avg_r']:+.2f}R" if s["avg_r"] is not None else "—"
    pf = (f"{s['profit_factor']:.2f}" if isinstance(s["profit_factor"], float)
          and s["profit_factor"] != float("inf") else "—")
    lines = []
    a = lines.append
    a(f"# {s['project']} — 팩트시트")
    a("")
    a(f"- 운용: {s['manager']} · 전략: **{s['strategy']}** ({s['strategy_version']})")
    a(f"- 기준일: **{s['as_of']}** (시세 {s['price_date']}) · 최초 설정 {s['inception']}")
    a(f"- 성격: **모의 포워드 테스트 (1개월, {s['test_start']} ~ {s['test_end']}) — 실돈 미투입**. "
      "주문을 실제로 넣지 않고, 그날 실제 시세로 신호·체결 가정·청산을 원장에 기록한다.")
    if s.get("status") == "closed":
        a(f"- 운용 상태: **종료 · 아카이브 ({s['closed_date']})** — 사용자 지시로 모의 포워드를 종료했다. "
          f"종료 시점 게이트 닫힘 · 전액 현금 {money(s['cash'])}원 · 누적 TWR {pct(s['twr'])}. "
          "원장·스냅샷·OTS 봉인은 삭제하지 않고 그대로 보존한다.")
    a(f"- 원금: {money(s['initial_capital'])}원(**가상 원금** — M-STOCK 주문가능금액 기준) · "
      f"벤치마크: {s['bench']['name']} · 1R: {s['r_krw']:,}원")
    a("- 실돈 투입 전략은 별도 5차 재설계 중이며, 이 기록은 그 전 1개월 검증이다.")
    a("")
    a("## 1. 국면 게이트")
    a("")
    a("| 항목 | 값 |")
    a("|---|---|")
    a(f"| 상태 | **{'열림 (매수 가능)' if g['state'] == 'OPEN' else '닫힘 (현금 대기)'}** |")
    a(f"| 코스피 종가 | {g['close']:,.2f} |")
    a(f"| 200일선 | {g['ma200']:,.2f} |")
    a(f"| 거리 | {g['dist']*100:+.1f}% |")
    a("")
    a("규칙: 지수 종가가 200일선 위일 때만 신규 진입. 아래로 내려가면 보유 전량 다음 거래일 시가 청산.")
    a("")
    a("## 2. 성과")
    a("")
    a("| 항목 | 값 |")
    a("|---|---|")
    a(f"| 평가금액(NAV) | **{s['nav']:,.0f}원** (현금 {s['cash']:,.0f}원, {s['cash_pct']:.0f}%) |")
    a(f"| 누적 수익률(TWR) | **{pct(s['twr'])}** |")
    a(f"| {s['bench']['name']} | {pct(s['bench']['ret'])} |")
    a(f"| 초과 | **{pct(s['alpha'])}p** |")
    a(f"| 고점 대비(MDD) | {mdd} |")
    a(f"| 실현 R 합계 | {s['realized_r']:+.2f}R |")
    a("")
    a("## 3. 거래 통계")
    a("")
    a("| 항목 | 값 |")
    a("|---|---|")
    a(f"| 완결 거래 | {s['closed_trades']}건 (**표본 {sample}** — 30건 미만은 우연과 구분할 수 없다) |")
    a(f"| 승률 | {wr} |")
    a(f"| 평균 R | {ar} |")
    a(f"| 손익비(PF) | {pf} |")
    a(f"| 보유 | {s['position_count']} / {s['max_positions']}종목 · 오픈 리스크 {s['open_risk_r']:.2f}R |")
    a("")
    a("## 4. 규칙 준수")
    a("")
    a("- 재량(재료·심리) 주문: **이 성과에 합산하지 않음** (journal `type=discretionary`로 분리 기록).")
    a("- 오버라이드·규칙 위반은 journal에 남기고, 팩트시트에는 건수만 적는다.")
    a(f"- 1R 규칙: {s['r_rule']}")
    a("")
    a("## 5. 무결성")
    a("")
    a(f"- 마지막 스냅샷: `{s['seal'].get('snapshot') or ('audit/snapshots/' + str(s['seal']['date']) + '.json')}`")
    a(f"- SHA-256: `{s['seal']['sha256']}`")
    a(f"- OpenTimestamps: {s['seal']['ots']}")
    a("- 기준선 정정: 2026-12-13 원금 2,500,000원(임시) → 2,495,760원(M-STOCK 주문가능금액 실측). "
      "이전 봉인본·OTS 증명은 `audit/superseded/2026-12-12-baseline-2500000/` 에 그대로 보존.")
    for c in s.get("corrections") or []:
        a(f"- 정정({c['date']}, journal seq {c['seq']}): {c['summary']}")
    a(f"- 검증: `{s['verify_cmd']}` — 체결 원장에서 NAV를 다시 계산해 정산·화면·봉인과 대조한다.")
    a("")
    a(f"_생성 {s['generated_at']} · 이 문서는 정산이 자동 갱신한다._")
    return "\n".join(lines) + "\n"


# ------------------------------------------------------------------ 화면
CSS = """
:root{--bg:#0A0D12;--card:#111722;--line:#1E2735;--text:#EDF2F7;--muted:#8B97A8;
--dim:#5A6577;--green:#00E599;--green-bg:rgba(0,229,153,.10);--amber:#FFB020;
--amber-bg:rgba(255,176,32,.10);--red:#FF5A6A;--mono:ui-monospace,SFMono-Regular,Menlo,monospace}
*{box-sizing:border-box;margin:0;padding:0;-webkit-tap-highlight-color:transparent}
body{background:var(--bg);color:var(--text);font-family:system-ui,-apple-system,"Apple SD Gothic Neo",
"Pretendard","Malgun Gothic",sans-serif;line-height:1.45;padding:18px 16px 32px;
-webkit-font-smoothing:antialiased}
main{max-width:520px;margin:0 auto;display:flex;flex-direction:column;gap:12px}
.hd-top{display:flex;align-items:center;justify-content:space-between;gap:8px}
h1{font-size:1.22rem;font-weight:800;letter-spacing:-.02em}
.live{display:inline-flex;align-items:center;gap:5px;font-size:.7rem;font-weight:700;
color:var(--green);background:var(--green-bg);border:1px solid rgba(0,229,153,.28);
padding:3px 9px;border-radius:999px}
.live i{width:6px;height:6px;border-radius:50%;background:var(--green);box-shadow:0 0 8px var(--green)}
.live.wait{color:var(--amber);background:var(--amber-bg);border-color:rgba(255,176,32,.28)}
.live.wait i{background:var(--amber);box-shadow:0 0 8px var(--amber)}
.hd-sub{font-size:.78rem;color:var(--muted);margin-top:6px}
.card,.gate{background:var(--card);border:1px solid var(--line);border-radius:16px;padding:16px}
.gate{position:relative;overflow:hidden}
.gate::before{content:"";position:absolute;inset:0 auto 0 0;width:4px;background:var(--amber)}
.gate.open::before{background:var(--green)}
.gate-row{display:flex;align-items:center;gap:9px}
.gate-kicker{display:flex;align-items:center;gap:9px;font-size:.74rem;color:var(--muted)}
h2.gate-title{margin-top:10px;font-size:1.34rem;font-weight:800;letter-spacing:-.02em;line-height:1.25}
.dot{width:11px;height:11px;border-radius:50%;background:var(--amber);
box-shadow:0 0 0 4px var(--amber-bg)}
.gate.open .dot{background:var(--green);box-shadow:0 0 0 4px var(--green-bg)}
.gate-line{margin-top:12px;display:flex;align-items:baseline;gap:8px;flex-wrap:wrap;font-size:.8rem;
color:var(--muted)}
.gate-line b{font-family:var(--mono);font-size:1.02rem;color:var(--text);letter-spacing:-.02em}
.gate-line span{font-family:var(--mono)}
.gate-line em{font-style:normal;font-family:var(--mono);color:var(--amber);font-weight:700}
.gate.open .gate-line em{color:var(--green)}
.gate-note{margin-top:10px;font-size:.82rem;color:var(--muted);line-height:1.55}
.card-hd{display:flex;align-items:baseline;justify-content:space-between;margin-bottom:12px}
h2{font-size:.82rem;font-weight:700;letter-spacing:.02em;color:var(--text)}
.tiny{font-size:.7rem;color:var(--dim);font-family:var(--mono)}
.lbl{font-size:.72rem;color:var(--muted);letter-spacing:.01em}
.acct-top{display:flex;justify-content:space-between;align-items:flex-start;gap:10px}
.big{font-family:var(--mono);font-size:1.72rem;font-weight:700;letter-spacing:-.03em;line-height:1.15}
.big span{font-size:.82rem;font-weight:500;color:var(--muted);margin-left:3px;font-family:system-ui}
.right{text-align:right}
.num{font-family:var(--mono);font-size:.98rem;font-weight:700}
.up{color:var(--green)}.down{color:var(--red)}
.split{display:grid;grid-template-columns:repeat(3,1fr);gap:8px;margin-top:14px;
padding-top:13px;border-top:1px solid var(--line)}
.split .num{font-size:.88rem;margin-top:2px}
.chart .spark{width:100%;height:auto;display:block;margin:2px 0 8px}
.sp-base{stroke:#243043;stroke-width:1;stroke-dasharray:3 4}
.sp-ks{fill:none;stroke:#5A6577;stroke-width:1.6;stroke-linejoin:round}
.sp-e6l{fill:none;stroke:var(--green);stroke-width:2.2;stroke-linejoin:round;stroke-linecap:round}
.sp-e6{fill:var(--green)}
.legend{display:flex;align-items:center;gap:12px;font-size:.72rem;color:var(--muted)}
.lg{display:inline-flex;align-items:center;gap:5px}
.lg::before{content:"";width:14px;height:2.5px;border-radius:2px;background:var(--green)}
.lg.ks::before{background:#5A6577}
.legend .right{margin-left:auto;font-family:var(--mono);color:var(--muted)}
dl{display:flex;flex-direction:column;gap:9px}
dl>div{display:flex;justify-content:space-between;align-items:baseline;gap:12px}
dt{font-size:.78rem;color:var(--muted);flex:0 0 auto}
dd{font-size:.82rem;text-align:right;font-weight:600}
dd.mono{font-family:var(--mono);font-weight:500;font-size:.78rem}
.wrow{display:flex;justify-content:space-between;align-items:center;padding:9px 0;
border-top:1px solid var(--line)}
.wrow:first-of-type{border-top:0;padding-top:0}
.wname{font-size:.85rem;font-weight:600}
.wcode{font-size:.7rem;color:var(--dim);font-family:var(--mono);margin-top:1px}
.wright{text-align:right}
.wp{font-family:var(--mono);font-size:.84rem}
.wr60{font-size:.7rem;font-family:var(--mono);color:var(--green);margin-top:1px}
.wr60.mute{color:var(--dim)}
.wrow .num{font-size:.95rem}
details.rules summary{display:flex;justify-content:space-between;align-items:center;
cursor:pointer;list-style:none;font-size:.82rem;font-weight:700;min-height:20px}
details.rules:not([open]){padding:14px 16px}
details.rules summary::-webkit-details-marker{display:none}
details.rules[open] summary{margin-bottom:12px}
.foot-note{margin-top:10px;font-size:.7rem;color:var(--dim);line-height:1.5}
footer{padding:6px 4px 0;font-size:.68rem;color:var(--dim);line-height:1.6;display:flex;
flex-direction:column;gap:5px}
.tag{display:inline-block;font-size:.68rem;font-family:var(--mono);padding:2px 7px;border-radius:6px;
background:#0d1420;border:1px solid var(--line);color:var(--muted)}
"""


def _slot_rows(positions: list[dict]) -> str:
    """보유 슬롯 — 매일 아침 실제로 보는 정보(현재 R·손절까지 R·진입일)."""
    if not positions:
        return ""
    rows = []
    for p in positions:
        entry, close, stop = float(p.get("entry_price") or 0), float(p.get("close") or 0), float(p.get("stop") or 0)
        span = entry - stop
        r = (close - entry) / span if span > 0 else 0.0
        to_stop = (close - stop) / span if span > 0 else 0.0
        cls = "up" if r > 0 else ("down" if r < 0 else "")
        rows.append(
            f'<div class="wrow"><div><div class="wname">{html.escape(p.get("name") or p.get("symbol", ""))}'
            f' <span class="wcode">{p.get("qty")}주</span></div>'
            f'<div class="wcode">손절까지 {to_stop:+.1f}R · {dlabel(p.get("entry_date", ""))} 진입</div></div>'
            f'<div class="wright"><div class="num {cls}">{r:+.2f}R</div>'
            f'<div class="wcode">{money(close)}</div></div></div>')
    return "".join(rows)


def index_html(s: dict) -> str:
    g = s["gate"]
    open_ = g["state"] == "OPEN"
    closed_ = s.get("status") == "closed"
    gate_class = "gate open" if open_ else "gate"
    if closed_:
        gate_title = "운용 종료 — 아카이브"
        gate_sub = f"게이트 닫힘 · 전액 현금 · {s['closed_date']} 종료"
    else:
        gate_title = "매수 가능" if open_ else "오늘은 사지 않습니다"
        gate_sub = ("게이트 열림 · 신호가 나온 종목만 매수" if open_
                    else "게이트 닫힘 · 전액 현금 · 오늘 할 일 없음")
    if closed_:
        badge = '<span class="live wait"><i></i>종료 · 아카이브</span>'
    elif open_:
        badge = f'<span class="live"><i></i>{s["mode_label"]} · 실돈 미투입</span>'
    else:
        badge = f'<span class="live wait"><i></i>{s["mode_label"]} · 실돈 미투입</span>'
    if closed_:
        note = (f"{s['closed_date']} 사용자 지시로 E6 모의 포워드를 종료하고 아카이브했습니다. "
                f"종료 시점 게이트 닫힘 · 전액 현금 {money(s['cash'])}원 · 누적 {pct(s['twr'])}. "
                "원장·스냅샷·OTS 봉인은 그대로 보존합니다.")
    elif open_:
        note = ("코스피가 200일선 위입니다. 아래 후보 중 종가 신호가 나온 종목만 다음 거래일 지정가로 사는 것으로 기록합니다"
                "(모의 — 실제 주문 없음).")
    else:
        note = (f"코스피가 200일선 {g['ma200']:,.2f}을 회복할 때까지 전액 현금으로 기다립니다. "
                f"회복하면 그날 종가로 후보를 다시 뽑습니다.")
    twr_cls = "up" if s["twr"] > 0 else ("down" if s["twr"] < 0 else "")
    r60_cls = "wr60" if open_ else "wr60 mute"
    watch_rows = "".join(
        f'<div class="wrow"><div><div class="wname">{html.escape(w.get("name", ""))}</div>'
        f'<div class="wcode">{html.escape(w.get("symbol", ""))}</div></div>'
        f'<div class="wright"><div class="wp">{money(w.get("close", 0))}</div>'
        f'<div class="{r60_cls}">60일 {float(w.get("r60", 0))*100:+.1f}%</div></div></div>'
        for w in s["watch"]) or '<p class="foot-note">오늘 조건에 맞는 종목이 없습니다.</p>'
    if closed_:
        watch_hint = "운용 종료 시점의 관찰 목록입니다. 매수 신호가 아닙니다."
    elif not open_:
        watch_hint = "지금 이름은 실행 가치가 없습니다 — 게이트가 열린 날 종가로 다시 뽑습니다. 매수 신호가 아닙니다."
    elif s["watch_source"] == "near":
        watch_hint = "조건 6/7에 근접한 관찰 목록입니다. 매수 신호가 아닙니다."
    else:
        watch_hint = "종가 신호가 확인된 종목만 다음 거래일 지정가로 삽니다."
    slots = _slot_rows(s["positions"])
    if closed_:
        deal = "거래 0건 — 게이트 닫힘 상태로 전액 현금 종료(아카이브)"
    else:
        deal = ("손절 −2×ATR · 목표 +3R · +1R 뒤 2.5×ATR 트레일" if s["position_count"] else
                "아직 거래 0건 — 게이트가 열린 뒤 첫 기록이 남습니다")
    chart_card = (f'''  <section class="card">
    <div class="card-hd"><h2>누적 비교</h2><span class="tiny">{dlabel(s['inception'])} 시작</span></div>
    {sparkline(s['series'])}
    <div class="legend"><span class="lg">E6</span><span class="lg ks">코스피</span>
      <span class="right">초과 {pct(s['alpha'])}p</span></div>
  </section>
''' if len(s["series"]) > 1 and s["closed_trades"] else "")
    slots_card = (f'''  <section class="card">
    <div class="card-hd"><h2>보유</h2><span class="tiny">{s['position_count']}/{s['max_positions']}종목</span></div>
    {slots}
  </section>
''' if slots else "")
    no_trade_line = ("" if s["closed_trades"] else
                     (f'<p class="foot-note">거래 0건 · {dlabel(s["inception"])} 시작 · {s["closed_date"]} 종료 — 누적 곡선 없음, 전액 현금 보존</p>'
                      if closed_ else
                      f'<p class="foot-note">거래 0건 · {dlabel(s["inception"])} 시작 — 첫 거래가 생기면 누적 곡선이 그려집니다.</p>'))
    period_line = (f"모의 포워드 {s['test_start']} ~ {s['closed_date']} 종료(아카이브)" if closed_
                   else f"{s['mode_label']} 1개월 ({s['test_start']} ~ {s['test_end']})")
    close_foot = (f"\n    <p>E6 모의 포워드는 {s['closed_date']} 종료(아카이브)되었습니다 — 게이트 닫힘 · 전액 현금 · "
                  f"누적 {pct(s['twr'])}. 원장·봉인은 그대로 보존합니다.</p>" if closed_ else "")
    watch_head = ("종료 시점 후보 (참고)" if closed_ else
                  ('게이트가 열리면' if open_ else '게이트가 열리면 다시 볼 후보'))
    return f"""<!DOCTYPE html>
<html lang="ko">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<meta name="theme-color" content="#0A0D12">
<meta name="description" content="{html.escape(s['project'])} — {html.escape(s['strategy'])} 1개월 모의 포워드 테스트(실돈 미투입) 기록">
<title>{html.escape(s['project'])} · {html.escape(s['strategy'])}</title>
<style>{CSS}</style>
</head>
<body>
<main>
  <header>
    <div class="hd-top">
      <h1>{html.escape(s['project'])}</h1>
      {badge}
    </div>
    <p class="hd-sub">{s['manager']} · {html.escape(s['strategy'])}</p>
    <p class="hd-sub">{period_line} · 실돈 미투입 · 기준 {money(s['initial_capital'])}원</p>
  </header>

  <section class="{gate_class}">
    <p class="gate-kicker"><span class="dot"></span>{gate_sub}</p>
    <h2 class="gate-title">{gate_title}</h2>
    <p class="gate-line"><b>{g['close']:,.2f}</b><span>200일선 {g['ma200']:,.2f}</span>
      <em>{g['dist']*100:+.1f}%</em></p>
    <p class="gate-note">{note}</p>
  </section>

  <section class="card">
    <div class="acct-top">
      <div>
        <p class="lbl">평가금액 (모의)</p>
        <p class="big">{money(s['nav'])}<span>원</span></p>
      </div>
      <div class="right">
        <p class="lbl">누적</p>
        <p class="num {twr_cls}">{pct(s['twr'])}</p>
        <p class="tiny">코스피 {pct(s['bench']['ret'])}</p>
      </div>
    </div>
    <div class="split">
      <div><p class="lbl">현금</p><p class="num">{money(s['cash'])}</p></div>
      <div><p class="lbl">보유</p><p class="num">{s['position_count']} / {s['max_positions']}</p></div>
      <div><p class="lbl">오픈 리스크</p><p class="num">{s['open_risk_r']:.1f}R</p></div>
    </div>
    <p class="foot-note">실돈 미투입 — {money(s['initial_capital'])}원은 M-STOCK 주문가능금액을 기준으로 삼은 가상 원금입니다. 주문은 실제로 넣지 않습니다.</p>
    {no_trade_line}
  </section>

  {slots_card}
  {chart_card}

  <section class="card">
    <div class="card-hd"><h2>{watch_head}</h2>
      <span class="tiny">{s['price_date']} 종가</span></div>
    {watch_rows}
    <p class="foot-note">{watch_hint}</p>
  </section>

  <details class="card rules">
    <summary><span>규칙</span><span class="tiny">v1.0 동결 · 펼치기</span></summary>
    <dl>
      <div><dt>1R</dt><dd>{s['r_krw']:,}원 · 첫 20거래</dd></div>
      <div><dt>진입</dt><dd>60일 리더가 MA5 아래로 2일 눌림</dd></div>
      <div><dt>청산</dt><dd>손절 −2ATR · 목표 +3R · 트레일 2.5ATR</dd></div>
      <div><dt>한도</dt><dd>3종목 · 12거래일 · 1주 ≤ 계좌 25%</dd></div>
      <div><dt>국면</dt><dd>MA200 아래면 신규 0 · 보유 청산</dd></div>
    </dl>
  </details>

  <section class="card">
    <div class="card-hd"><h2>기록</h2><span class="tiny">{tlabel(s['seal']['sealed_at']) or s['as_of']}</span></div>
    <dl>
      <div><dt>스냅샷</dt><dd class="mono">{html.escape((s['seal']['sha256'] or '')[:16])}</dd></div>
      <div><dt>비트코인</dt><dd>{html.escape(s['seal']['ots'])}</dd></div>
      <div><dt>완결 거래</dt><dd>{s['closed_trades']}건</dd></div>
      <div><dt>검증</dt><dd class="mono">{s['verify_cmd']}</dd></div>
    </dl>
    <p class="foot-note">{deal}. 정산마다 스냅샷 해시를 체인으로 잇고 비트코인에 앵커링합니다.</p>
  </section>

  <footer>
    <p>모의 포워드 테스트 {s['test_start']} ~ {s['test_end']} (1개월) · 실돈 미투입. 체결은 그날 실제 시세로 가정해 기록하며 실제 주문은 없습니다.</p>{close_foot}
    <p>재량 판단(재료·심리)으로 낸 주문은 이 성과에 합산하지 않습니다.</p>
    <p>E6는 2020~2026 검증에서 7기준 중 6개를 통과했습니다(민감도 1개 미달). 과거 성과는 미래를 보장하지 않습니다.</p>
  </footer>
</main>
</body>
</html>
"""


# ------------------------------------------------------------------ 쓰기
def publish() -> dict:
    g = gather()
    s = summary(g)
    fact = factsheet(s)
    page = index_html(s)
    (C.ROOT / "factsheet.md").write_text(fact, encoding="utf-8")
    site = C.ROOT / "site"
    (site / "data").mkdir(parents=True, exist_ok=True)
    (site / "index.html").write_text(page, encoding="utf-8")
    (C.ROOT / "index.html").write_text(page, encoding="utf-8")
    C.write_json(site / "data" / "summary.json", s)
    return {"summary": s, "factsheet": str(C.ROOT / "factsheet.md"),
            "index": str(site / "index.html"), "bytes": len(page)}


def main() -> int:
    out = publish()
    s = out["summary"]
    print(f"[render] {s['as_of']} · NAV {s['nav']:,.0f}원 · 게이트 {s['gate']['state']} "
          f"· 후보 {len(s['watch'])} · {out['bytes']}B")
    return 0


if __name__ == "__main__":
    sys.exit(main())
