# MIGRATION — 모의펀드 → E6 실전 단기 스윙 북 (2026-12-12)

> **2026-12-13 변경:** 사용자 결정으로 E6는 **실돈을 넣지 않고 1개월(2026-12-13 ~ 2027-01-13) 모의 포워드 테스트**로만 돌립니다
> (`forward/config.json`의 `forward_test`, journal `type=mode_change`). 원금 2,495,760원은 주문가능금액 기준 **가상 원금**이며,
> 대시보드·팩트시트·README 표기도 "실계좌"가 아니라 "모의 포워드 테스트(실돈 미투입)"으로 적습니다.
> 실돈 투입 전략은 별도 5차 재설계 중입니다.

이 저장소는 원래 **모의펀드(현대글로비스 단일종목) 트랙 레코드**였습니다.
2026-12-12 사용자 결정으로 **E6 리더 눌림 지속(국내) 실전 단기 스윙 북**으로 전환했습니다.
옛 기록은 지우지 않고 브랜치와 태그로 보존했습니다.

## 1. 옛 기록 (보존)

| 항목 | 값 |
|---|---|
| 이름 | ROKAF Military Service Track Record Fund |
| 기간 | 2026-08-31 ~ 2026-12-11 (71거래일) |
| 대상 | 현대글로비스(086280) 1종목, 진입 207,500원 |
| 최종 성과 | **+2.65%** (코스피 −25.74%, **Alpha +28.39%p**) |
| MDD | 포트폴리오 −16.24% / 코스피 −33.66% |
| Beta · IR · Sharpe | 0.59 · 2.54 · 0.43 |
| 마지막 봉인 | `audit/snapshots/2026-12-11.json` seq 71 |

**복원 방법**

```bash
git fetch origin
git checkout archive/mock-fund-2026-12      # 또는: git checkout v1-mock-fund-final
python3 verify.py                            # 당시 검증 스크립트 그대로
```

- 브랜치: `archive/mock-fund-2026-12` (2026-12-11 HEAD)
- 태그: `v1-mock-fund-final`
- 강제 푸시·이력 삭제는 하지 않았습니다. `main`의 과거 커밋도 그대로 남아 있습니다(파일만 교체).

## 2. 왜 바꿨나

4차 라운드(개별주 전용·단기 3~15거래일, 12칸)에서 **E6 '리더 눌림 지속' 국내만 7기준 중 6개**를
통과했습니다(민감도 1개 미달). 모의펀드는 단일종목 장기 보유라 "규칙이 만든 성과"를 검증할 수
없었지만, E6는 신호·체결·청산이 전부 기계 규칙이라 공개 기록의 신뢰를 만들 수 있습니다.

- 원금 2,500,000원 · **1R 첫 20거래 25,000원(원금 1%)** — 학습 비용을 원금 1% 안쪽으로 제한
  - 2026-12-13 정정: 실제 **주문가능금액 2,495,760원** 확인 → 원금 2,495,760원 · 1R 24,958원(1%).
    이전 봉인본은 `audit/superseded/2026-12-12-baseline-2500000/`에 보존.
- 국면 게이트(코스피 < MA200 → 현금)로 하락장에 노출되지 않는 구조
- 재량(재료·심리) 판단은 이 북의 성과에 **합산하지 않음** — journal에 `type=discretionary`로 분리

## 3. 새 프로젝트 (이 저장소의 현재 내용)

```
forward/config.json      전략·원금·1R·게이트·비용 (동결)
forward/journal.jsonl   1줄 = 1판단
forward/trades.csv      실제 체결 원장
forward/history.jsonl   일별 정산 + 해시 체인
audit/snapshots|ots     스냅샷 · SHA-256 체인 · OpenTimestamps
site/index.html         모바일 대시보드 (index.html 과 동일)
tools/                  prices·market·book·settle·record·render
verify.py               원장→정산→화면→봉인 전 구간 재검산 (오차 0)
strategy/               동결 규칙 전문
```

검증: `python3 verify.py` (표준 라이브러리만) — 체결 원장에서 NAV를 다시 계산해 정산·화면·봉인과 대조합니다.

## 4. 옛 파일 정리 내역

삭제(아카이브 브랜치에 보존): `app.py`, `data/portfolio.json`, `data/performance_series.json`,
`data/trade_log.csv`, `tools/audit_engine.py`, `tools/price_sources.py`, `tools/test_*.py`,
`audit/genesis-2026-11-26.json`, `audit/snapshots/*`(모의펀드분), `audit/ots/*`(모의펀드분),
`ci/`, `.streamlit/`, `requirements.txt`, 옛 `index.html`.

유지: `LICENSE`, `README.md`(새로 씀).

gh-pages의 `vacation-board/`(휴가판 앱 배포본)는 이 프로젝트와 무관해 **그대로 두었습니다.**
