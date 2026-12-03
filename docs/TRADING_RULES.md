# Stockbot 매매·선별 규칙 명세서 (KRX 급등주 당일매매)

> **기준 시장**: 대한민국 주식시장 (KOSPI / KOSDAQ, 한국시간 KST)  
> **지원 브로커**: 한국투자증권 KIS OpenAPI (`kis`, macOS/클라우드 권장) · 토스증권 OpenAPI v1 (`tossinvest`) · 모의투자 (`paper`)  
> **알림 · 원격 제어**: 텔레그램 푸시 알림 (`stockbot/telegram_bot.py`) & 헤르메스(Hermes Agent) 스킬 (`hermes/stockbot/SKILL.md`) — 상세 연동법은 [HERMES_TELEGRAM.md](./HERMES_TELEGRAM.md) 참고  
> **핵심 모듈**: `stockbot/screener.py`, `stockbot/technical.py`, `stockbot/daytrader.py`, `stockbot/risk.py`, `stockbot/portfolio.py`, `stockbot/broker/kis.py`, `stockbot/telegram_bot.py`

---

## 1. 하루 매매 타임라인 (KST 평일 기준)

주말(토·일)은 스케줄러가 자동으로 건너뜁니다.

| 시각 (KST) | 단계 | 수행 내용 |
|---|---|---|
| **08:00** | **1차 스캔** | 거래량↑ · 수익률↑ + 차트 기술적 분석 기반 **TOP 10** 조회 및 스냅샷 저장 (매수 미실행) |
| **09:00** | **2차 스캔 & 자동 매수** | 정규장 개장 시점 **TOP 10** 재조회 → 08:00 대비 수익률·거래량 모멘텀 가속 종목 최대 `MAX_BUY_COUNT`(기본 3개) 자동 매수 |
| **09:00 ~ 15:14** | **장중 모니터링** | `MONITOR_INTERVAL_SECONDS`(기본 30초) 간격으로 실시간 수익률 점검 → **익절 `+5%`** 또는 **손절 `-3%`** 도달 시 즉시 전량 매도 |
| **15:15** | **당일 전량 청산** | 당일 매수한 잔여 포지션을 장 마감 동시호가(15:20) 전에 일괄 시장가 매도 |

---

## 2. 1단계: 기본 유니버스 및 수급·수익률 선별 기준

네이버 금융 KOSPI/KOSDAQ 상승률 상위(`up`) + 거래량 상위(`quantTop`) 풀을 병합·중복 제거한 뒤 아래 기본 필터를 적용합니다.

| 항목 | 기본값 | 환경변수 | 설명 |
|---|---|---|---|
| **최소 수익률** | `+2.0%` 이상 | `MIN_RETURN_PCT` | 상승 추세가 확인된 종목만 선별 |
| **최소 거래량** | `100,000주` 이상 | `MIN_VOLUME` | 유동성이 충분한 거래량 상위 종목 선별 (08:00 장전 거래량이 부족할 경우 양봉+거래량>0 후보로 보완) |
| **최소 주가** | `1,000원` 이상 | `MIN_PRICE` | 동전주·저가 변동성 종목 제외 |
| **비일반주 제외** | `true` | `EXCLUDE_ETF_SPAC` | ETF(`KODEX`, `TIGER` 등), ETN, 스팩(SPAC), 리츠(REIT), 우선주(`*우`, 코드 끝자리 5/7/9) 자동 제외 |
| **선별 종목 수** | `TOP 10` | `TOP_N` | 최종 랭킹 상위 10개 출력 |

### 1차 수급·수익률 점수 (`Base Score`, 0.0 ~ 1.0)
후보군 내 정규화(Min-Max)를 통해 계산합니다.
- **수익률 강도**: `55%`
- **거래량·거래대금 강도**: `45%` (로그 스케일 거래량 `60%` + 로그 스케일 거래대금 `40%`)

---

## 3. 2단계: 차트 기술적 분석 선별 기준 (`stockbot/technical.py`)

1차 수급·수익률 상위 `TECH_POOL_SIZE`(기본 25종목)에 대해 최근 **80거래일 일봉 OHLCV**와 **실시간 현재가·거래량**을 결합해 아래 기술적 지표를 분석합니다.

### 기술적 분석 가점 항목 (`Tech Score`, 최대 1.00점)

| 분류 | 조건 | 배점 | 표시 배지 | 의미 |
|---|---|---:|---|---|
| **이평선 정배열 전환** | 현재 `SMA5 > SMA20 > SMA60`이며, 최근 5거래일 이내 비정배열 → 정배열로 막 전환 | `+0.30` | `정배열 전환` | 하락/횡보 추세에서 상승 추세로 전환되는 초기 시점 포착 |
| **이평선 정배열 유지** | 현재 `SMA5 > SMA20 > SMA60` 유지 (60일 미만 시 `SMA5 > SMA20`) | `+0.20` | `이평선 정배열` | 중기 상승 추세 지속 확인 |
| **단기 골든크로스** | 최근 5거래일 이내 `SMA5`가 `SMA20`을 상향 돌파 | `+0.15` | `5·20 골든크로스` | 단기 반등 모멘텀 개시 |
| **52주 신고가 돌파** | 현재가/고가가 최근 52주 최고가의 `99.5%` 이상 돌파 | `+0.30` | `52주 신고가` | 장기 매물대 돌파, 강한 추세 주도주 |
| **60일 신고가 돌파** | 현재가/고가가 직전 60거래일 최고가의 `99.5%` 이상 돌파 | `+0.28` | `60일 신고가` | 분기(3개월) 박스권 상단 돌파 |
| **20일 신고가 돌파** | 현재가/고가가 직전 20거래일 최고가의 `99.5%` 이상 돌파 | `+0.20` | `20일 신고가` | 월간 저항선 돌파 |
| **거래량 급증** | 당일 거래량이 직전 20거래일 평균 거래량의 **2.0배 이상** | `+0.15` | `거래량 N.N배` | 세력·기관·시장 관심 집중 확인 |
| **MACD 강세** | `MACD(12,26) > Signal(9)` 또는 히스토그램 양수 확대 | `+0.10` | `MACD 강세` | 상승 모멘텀 가속 확인 |
| **RSI 건강한 강세** | `55 <= RSI(14) <= 80` (단, `RSI > 85` 극단 과열 시 `-0.05` 감점) | `+0.10` / `-0.05` | `RSI NN` / `RSI 과열` | 강세 구간 우대, 단기 과열 추격 완화 |
| **볼린저밴드 상단 돌파** | 종가가 `Bollinger(20, 2σ)` 상단 밴드의 `99.5%` 이상 돌파 | `+0.05` | `볼린저 돌파` | 강한 변동성 확장 돌파 |

> 이평선 항목(`정배열 전환 > 이평선 정배열 > 5·20 골든크로스`)과 신고가 항목(`52주 > 60일 > 20일`)은 각각 가장 높은 1개 등급만 적용해 중복 과대평가를 방지합니다.

### 최종 급등주 종합 점수 및 엄격 필터 모드
- **기본 모드 (`REQUIRE_TECHNICAL_SIGNAL=false`)**:  
  $$\text{Final Score} = (1 - w_{\text{tech}}) \times \text{Base Score} + w_{\text{tech}} \times \text{Tech Score}$$
  (기본 `TECHNICAL_WEIGHT=0.40` → 수급·수익률 `60%` + 차트 기술적 분석 `40%`)
- **엄격 필터 모드 (`REQUIRE_TECHNICAL_SIGNAL=true` 또는 CLI `--require-tech`)**:  
  **정배열 전환 · 이평선 정배열 · 5·20 골든크로스 · 20/60일/52주 신고가** 중 **최소 1개 이상 충족하는 종목만 통과**시킵니다.

---

## 4. 3단계: 08:00 → 09:00 연속 급등 모멘텀 선별 규칙

09:00 2차 스캔 완료 후 `compare_scans(scan_08, scan_09)`가 아래 우선순위로 매수 후보를 선정합니다.

1. **최우선 (1순위 — 8시→9시 연속 가속 급등주)**  
   08:00 TOP 10과 09:00 TOP 10에 **모두 등장**하고, 수익률 변화량(`change_pct(09:00) - change_pct(08:00) >= 0`) 및 거래량 증가가 확인된 종목 (`+0.5` 기본 가산 + 수익률 가속도/거래량 증가 배수 보너스).
2. **2순위 (양쪽 스캔 중복 종목)**  
   08:00과 09:00 모두 상위권에 유지된 종목.
3. **3순위 (09:00 신규 급등 돌파주)**  
   `REQUIRE_BOTH_SCANS=false`(기본)일 때, 1·2순위만으로 `MAX_BUY_COUNT`를 채우지 못하면 09:00 최종 종합점수 상위 종목으로 보충합니다. (`REQUIRE_BOTH_SCANS=true`로 설정하면 8시·9시 중복 종목만 매수합니다.)

---

## 5. 4단계: 자금 관리 및 리스크 통제 규칙 (`stockbot/risk.py`)

모든 매수·매도 주문은 브로커 전송 직전에 `RiskManager.evaluate()` 검증을 거칩니다.

| 규칙 | 기본값 | 환경변수 | 동작 |
|---|---|---|---|
| **안전모드 (`DRY_RUN`)** | `true` | `DRY_RUN` | `true`일 때는 매매 신호만 기록하고 브로커 실주문을 전송하지 않음 (`--live` 또는 대시보드 토글로 해제) |
| **아침 자동매수 최대 종목 수** | `3종목` | `MAX_BUY_COUNT` | 09:00 자동매수 시 주문 가능 예수금을 매수 대상 종목 수로 균등 배분 |
| **최대 동시 보유 종목 수** | `5종목` | `MAX_POSITIONS` | 현재 보유 종목이 한도 이상이면 신규 매수 자동 거절 |
| **종목당 최대 비중** | `25%` | `MAX_POSITION_PCT` | 단일 종목 평가액이 총 자산(`Equity`)의 25%를 초과하지 않도록 수량 자동 축소 |
| **1회 주문 최대 금액** | 미설정(선택) | `MAX_ORDER_VALUE` | 설정 시 1회 주문 금액 상한 강제 적용 |
| **예수금 초과 방지** | 자동 적용 | - | 주문 금액이 주문가능 현금(`cash`)을 초과하면 매수 가능 수량으로 자동 조정 |
| **중복 매수 방지** | 자동 적용 | - | 이미 보유 중인 종목은 09:00 자동매수 대상에서 제외 |

---

## 6. 5단계: 장중 청산 및 기존 장기보유 종목 완전 격리 규칙

- **기존 보유종목 = `장기보유` 자동 분류**: 프로그램 시작·조회 시 계좌에 이미 보유 중인 종목(오늘 당일매매로 매수하지 않은 종목)은 모두 **`장기보유(long_term)`**로 자동 분류됩니다.
- **당일매매 완전 제외 (4중 보호)**:
  1. **`MAX_POSITIONS` 한도 계산에서 제외**: 기존 장기보유 종목이 몇 개 있든(예: 13종목) 당일매매 최대 보유 한도(`MAX_POSITIONS=5`)에는 **오늘 당일매매로 매수한 종목 수만** 카운트됩니다.
  2. **아침 자동매수 제외**: 장기보유 종목이 급등주 TOP 10에 포착되더라도 자동매수하지 않습니다.
  3. **장중 익절/손절 제외**: 장기보유 종목은 `+5%` 익절 / `-3%` 손절 자동 매도 대상에서 영구 제외됩니다.
  4. **15:15 당일 청산 제외**: `15:15 KST` 전량 청산은 오직 **당일 매수 종목(`당일매매`)**에만 실행됩니다.
- **당일매매 청산 기준**:
  - **목표 익절 (`TAKE_PROFIT_PCT=0.05`)**: 당일 매수 종목의 평균 매입가 대비 수익률이 **`+5.0%` 이상** 도달 시 즉시 시장가 전량 매도 (`TAKE_PROFIT`).
  - **손절 기준 (`STOP_LOSS_PCT=0.03`)**: 당일 매수 종목의 평균 매입가 대비 수익률이 **`-3.0%` 이하** 도달 시 즉시 시장가 전량 매도 (`STOP_LOSS`).
  - **당일 장 마감 청산 (`LIQUIDATION_TIME=15:15`)**: `15:15 KST` 이후 잔여 당일 매수 종목 전량 시장가 매도 (`EOD_LIQUIDATION`).

---

## 7. 보유종목 조회 규칙 (`stockbot/portfolio.py`)

- 토스증권 계좌에 **국내(`KRW`)와 해외(`USD`) 종목이 함께 보유**되어 있는 경우, 통화를 합산하지 않고 **국내(KRW) 합계**와 **해외(USD) 합계**를 분리해 정확하게 계산·표시합니다.
- 조회 시점의 실시간 현재가 기준으로 종목별 매입금액, 평가금액, 평가손익, 수익률(%), 비중(%)을 산출합니다.

---

## 8. `.env` 주요 설정 요약 및 실행 명령

### 핵심 `.env` 설정 예시
```env
BROKER=tossinvest
DRY_RUN=true

SCAN_TIMES=08:00,09:00
LIQUIDATION_TIME=15:15
TOP_N=10
MAX_BUY_COUNT=3
MIN_VOLUME=100000
MIN_RETURN_PCT=2.0
MIN_PRICE=1000
EXCLUDE_ETF_SPAC=true
REQUIRE_BOTH_SCANS=false

ENABLE_TECHNICAL_ANALYSIS=true
REQUIRE_TECHNICAL_SIGNAL=false
TECHNICAL_WEIGHT=0.40
TECH_POOL_SIZE=25

TAKE_PROFIT_PCT=0.05
STOP_LOSS_PCT=0.03
MAX_POSITION_PCT=0.25
MAX_POSITIONS=5
MONITOR_INTERVAL_SECONDS=30
DAYTRADE_LIQUIDATE_ALL=false
SCAN_STORE_PATH=.stockbot_scans.json
```

### 자주 쓰는 실행 명령 (macOS / Linux)
```bash
# 초기 세팅 (.venv 생성 + 의존성 설치 + 테스트 검증)
./scripts/setup_macos.sh

# 웹 대시보드 실행 (http://127.0.0.1:8501, macOS 절전 방지 포함)
./scripts/run_dashboard_macos.sh --broker kis --auto-start
# 토스증권 사용 시:
./scripts/run_dashboard_macos.sh --broker tossinvest

# 보유종목 조회
.venv/bin/python main_trading.py --mode holdings --broker kis

# 급등주 TOP 10 스캔 (수급 + 수익률 + 차트 기술적 분석)
.venv/bin/python main_trading.py --mode scan

# 급등주 TOP 10 엄격 스캔 (정배열/골든크로스/신고가 충족 종목만)
.venv/bin/python main_trading.py --mode scan --require-tech

# 08:00·09:00·15:15 자동 당일매매 (기본 DRY_RUN, 실주문은 --live 추가)
./scripts/run_daytrade_macos.sh --broker kis

# macOS 백그라운드 상시 실행 (LaunchAgent 등록 / 해제)
./scripts/install_launchagent_macos.sh --broker kis
./scripts/install_launchagent_macos.sh --uninstall
```
