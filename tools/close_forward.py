#!/usr/bin/env python3
"""E6 모의 포워드 공식 종료(아카이브) 기록 — append-only.

    python3 tools/close_forward.py --date 2026-12-30

하는 일
  1. forward/journal.jsonl 끝에 type=closure 레코드 1줄 추가 — 종료일·사유·종료 시점 상태.
  2. audit/snapshots/{date}-c1.json (kind=closure) 생성 — heads.journal 을 종료 레코드 해시로 맞춘 최종 스냅샷.
     (그날 정산 스냅샷 audit/snapshots/{date}.json 은 건드리지 않는다.)
  3. audit/hash_chain.jsonl · audit/seals.jsonl 에 추가하고 OpenTimestamps 로 봉인(audit/ots/{date}-c1.ots).
  4. audit/manifest.json 갱신 · render.publish() 로 factsheet·화면 재생성.

기존 원장·스냅샷·OTS 증명은 지우거나 고치지 않는다. 이미 종료 기록이 있으면 아무것도 하지 않는다.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import common as C  # noqa: E402
import timestamp as OTS  # noqa: E402


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--date", default=C.today_kst())
    ap.add_argument("--no-ots", action="store_true")
    a = ap.parse_args()
    date = a.date

    journal = C.read_jsonl(C.JOURNAL_PATH)
    if any(j.get("type") == "closure" for j in journal):
        print("[close] 이미 closure 레코드가 있다 — 아무것도 하지 않는다")
        return 0
    history = C.read_jsonl(C.HISTORY_PATH)
    trades = C.read_trades()
    if not history or history[-1]["date"] != date:
        raise SystemExit(f"[close] {date} 정산이 아직 없다 — tools/settle.py --date {date} 먼저")
    snap_path = C.SNAPSHOTS / f"{date}.json"
    snap = C.read_json(snap_path)
    if not snap:
        raise SystemExit(f"[close] 스냅샷 없음: {snap_path}")
    chain = C.read_jsonl(C.HASH_CHAIN_PATH)
    c1_path = C.SNAPSHOTS / f"{date}-c1.json"
    if c1_path.exists():
        raise SystemExit(f"[close] 이미 있다: {c1_path}")

    # 1) journal — 종료 기록(append-only)
    rec = {
        "seq": len(journal), "ts": C.iso_now(), "date": date, "type": "closure",
        "strategy": "E6", "event": "forward_closed", "status": "closed_archived",
        "closed_date": date,
        "reason": ("사용자 지시(2026-12-30 KST '일단 e6는 종료하자.')로 E6 모의 포워드를 종료"
                   " — 핵심 과제(Core 실전 포트폴리오·재량 단기 북·실험실/5-1호 포워드·AI 모의운용 검증)에 집중"),
        "user_utterance": "일단 e6는 종료하자.",
        "final_state": {
            "as_of": date,
            "gate": {"state": snap["gate"]["state"], "close": snap["gate"]["close"],
                     "ma200": snap["gate"]["ma200"], "ma50": snap["gate"]["ma50"]},
            "cash_krw": snap["cash"], "nav_krw": snap["nav"], "twr": snap["twr"],
            "positions": snap["positions"], "completed_trades": len(trades),
            "realized_r": snap["realized_r"],
            "settled_through": date,
            "final_snapshot": f"audit/snapshots/{date}.json",
            "final_snapshot_sha256": C.file_sha256(snap_path),
            "final_journal_seq": journal[-1]["seq"],
            "final_history_seq": history[-1]["seq"],
        },
        "preserved": {
            "discretionary_journal_seqs": [j["seq"] for j in journal if j.get("type") == "discretionary"],
            "note": "재량 단기 북(BOX 13주·SPCX 7주) 기록은 E6 성과에 합산하지 않고 journal 에 그대로 보존한다.",
        },
        "note": ("E6 모의 포워드 공식 종료(아카이브) — 2026-12-30. 게이트 CLOSED · 전액 현금 2,495,760원 · "
                 "누적 TWR +0.00%. 원장·스냅샷·OTS 봉인은 삭제하지 않고 그대로 보존한다."),
    }
    jrec = C.chain_append(journal, rec)
    C.append_jsonl(C.JOURNAL_PATH, jrec)
    journal = journal + [jrec]

    # 2) 종료 스냅샷 (그날 정산 스냅샷은 그대로 두고 별도 파일로 덧붙인다)
    c1 = dict(snap)
    c1["seq"] = len(chain)
    c1["kind"] = "closure"
    c1["revision"] = 1
    c1["supersedes"] = {"seq": snap["seq"], "snapshot": f"audit/snapshots/{date}.json",
                        "sha256": C.file_sha256(snap_path)}
    c1["closure"] = {"journal_seq": jrec["seq"], "journal_hash": jrec["hash"],
                     "closed_date": date, "status": "closed_archived", "reason": rec["reason"]}
    c1["heads"] = dict(snap["heads"])
    c1["heads"]["journal"] = jrec["hash"]
    c1["heads"]["history"] = history[-1]["hash"]
    c1["counts"] = dict(snap["counts"])
    c1["counts"].update({"journal": len(journal), "history": len(history),
                         "trades": len(trades), "orders": 0})
    c1["ots"] = None
    c1_path.write_text(json.dumps(c1, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
                       encoding="utf-8")
    digest = C.file_sha256(c1_path)
    crec = C.chain_append(chain, {"seq": c1["seq"], "date": date,
                                  "snapshot": f"audit/snapshots/{c1_path.name}", "sha256": digest})
    C.append_jsonl(C.HASH_CHAIN_PATH, crec)

    # 3) 봉인 — OpenTimestamps
    seal_rec = {"date": date, "snapshot": f"audit/snapshots/{c1_path.name}", "sha256": digest,
                "status": "not_attempted", "ot": None, "attestations": [], "bitcoin_blocks": [],
                "sealed_at": C.iso_now(), "kind": "closure"}
    if not a.no_ots:
        ots_path = C.OTS_DIR / f"{date}-c1.ots"
        try:
            info = OTS.stamp_file(c1_path, ots_path)
            atts = info.get("attestations", [])
            blocks = [at["block_height"] for at in atts if at.get("kind") == "block"]
            seal_rec.update({"status": "stamped", "ot": str(ots_path.relative_to(C.ROOT)),
                             "attestations": atts, "bitcoin_blocks": blocks,
                             "calendars": info.get("calendars", {})})
        except Exception as exc:  # noqa: BLE001 — 봉인 실패는 종료 기록을 막지 않는다(사실만 남긴다)
            seal_rec.update({"status": "failed", "error": f"{type(exc).__name__}: {exc}"})
    C.append_jsonl(C.SEALS_PATH, seal_rec)

    # 4) manifest · render
    manifest = {"generated_at": C.iso_now(), "date": date, "price_date": snap["price_date"],
                "seq": crec["seq"], "snapshot": f"audit/snapshots/{c1_path.name}",
                "snapshot_sha256": digest, "history_hash": history[-1]["hash"],
                "journal_hash": jrec["hash"], "nav": snap["nav"], "twr": snap["twr"],
                "bench_ret": snap["bench"]["ret"], "gate": snap["gate"]["state"],
                "positions": len(snap["positions"]), "ots": seal_rec["status"],
                "bitcoin_blocks": seal_rec["bitcoin_blocks"],
                "closure": {"journal_seq": jrec["seq"], "journal_hash": jrec["hash"],
                            "closed_date": date}}
    C.write_json(C.MANIFEST_PATH, manifest)

    import render  # 순환 임포트 방지
    out = render.publish()

    print(f"[close] journal seq {jrec['seq']} closure {date} — {jrec['hash'][:12]}…")
    print(f"[close] 스냅샷 {c1_path.name} seq {crec['seq']} sha256 {digest[:16]}… · ots {seal_rec['status']}")
    print(f"[close] manifest · render ({out['bytes']}B)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
