# Stockbot 작업 기록 & macOS 이어받기 체크리스트

> **작성일**: 2026-12-02 (KST)  
> **브랜치**: `main` (`https://github.com/ragekahn/ahn-develop.git`)  
> **목적**: Windows 개발 환경에서 완료한 급등주 당일매매·브로커 연동·차트 기술적 분석·텔레그램/헤르메스 구성을 **macOS에서 `git pull` 후 바로 이어서 세팅·구동**하기 위한 인수인계 기록

---

## 1. 완료된 작업 기록

### 핵심 기능 구현
- **보유종목 조회 & 통화 분리** (`stockbot/portfolio.py`, `stockbot/models.py`)
  - 실시간 시세 반영 매입금액·평가금액·평가손익·수익률(%)·비중(%) 조회
  - 국내(`KRW`) / 해외(`USD`) 혼합 보유 시 통화별 분리 집계 및 표시
  - `당일매매(daytrade)` vs `장기보유(long_term)` 구분 태그 표시
- **08:00 · 09:00 급등주 TOP 10 스크리너 & 모멘텀 비교** (`stockbot/screener.py`)
  - 네이버 금융 KOSPI/KOSDAQ 상승률 상위 + 거래량 상위 통합 조회
  - ETF/ETN/스팩/리츠/우선주·동전주(1,000원 미만) 자동 제외
  - 08:00 1차 vs 09:00 2차 비교(`compare_scans`)로 연속 가속 급등주 최우선 선정
  - 스캔 기록 파일 저장(`SCAN_STORE_PATH=.stockbot_scans.json`)
- **차트 기술적 분석 선별 기준** (`stockbot/technical.py`)
  - 이평선 정배열 전환(`SMA5 > SMA20 > SMA60`), 5·20 골든크로스, 20일·60일·52주 신고가 돌파, 20일 평균 대비 거래량 2배 이상 급증, RSI(14), MACD(12,26,9), 볼린저밴드(20, 2σ) 돌파
  - 기본 점수 합산(수급·수익률 60% + 차트 40%) 및 엄격 필터(`REQUIRE_TECHNICAL_SIGNAL=true` / `--require-tech`) 지원
- **당일 매매 엔진 & 장기보유 완전 격리** (`stockbot/daytrader.py`, `stockbot/risk.py`)
  - KST 평일 스케줄러: `08:00` 1차 스캔 → `09:00` 2차 스캔 및 상위 `MAX_BUY_COUNT`(기본 3종목) 자동 매수 → 장중 30초 간격 `+5%` 익절 / `-3%` 손절 → `15:15` 당일 매수 종목 전량 청산
  - 기존 보유종목은 `장기보유`로 자동 분류해 `MAX_POSITIONS` 카운트, 아침 자동매수, 장중 익절/손절, 15:15 청산에서 4중 보호
- **실전 브로커 2종 실연결 완료**
  - **한국투자증권 KIS REST API** (`stockbot/broker/kis.py`): 실전/모의 전환, 24시간 토큰 로컬 캐싱(`.kis_token_cache.json`), TPS 쓰로틀링 + `EGW00201` 자동 재시도 → **실전 계좌 토큰 발급 및 잔고 조회 성공**
  - **토스증권 OpenAPI v1** (`stockbot/tossinvest_client.py`, `stockbot/broker/tossinvest.py`, `stockbot/data/tossinvest.py`): 공식 `https://openapi.tossinvest.com` 스펙 반영 + gzip 응답 해제 → **실계좌 OAuth2 인증 및 보유 13종목(KRW+USD) 조회 성공**
- **웹 대시보드 & CLI 통합** (`stockbot/dashboard/*`, `main_trading.py`)
  - 보유종목(당일/장기), 08:00·09:00·연속급등 TOP 10(차트 신호 배지), 당일매매 스케줄러 제어, `DRY_RUN/LIVE` 전환, 체결 로그, 종목 차트·RSI UI 완성
- **텔레그램 알림 & 헤르메스(Hermes) 연동** (`stockbot/telegram_bot.py`, `hermes/stockbot/SKILL.md`)
  - 푸시 알림 전용 `TelegramNotifier` (헤르메스 게이트웨이와 동일 봇 토큰으로 충돌 없이 공존)
  - 단독 텔레그램 수동 명령어 봇 `TelegramCommandBot` (`--telegram-bot`)
  - 헤르메스용 `SKILL.md` 작성 완료

### 검증 완료 내역
- `pytest`: 전체 **29개** 단위/통합 테스트 통과 (`tests/test_stockbot_daytrade.py` 포함)
- 네이버 금융 라이브 TOP 10 스캔 + 차트 기술적 분석 신호(`정배열 전환`, `60일 신고가`, `거래량 급증`) 실시간 동작 확인
- 네이버 KRX 실시간 현재가 & 일봉 차트(UTF-8 JSON API 전환) 정상 확인
- 토스증권 실계좌 보유종목 조회 성공 / 한국투자증권 실계좌 토큰 발급·캐싱·잔고 조회 성공

---

## 2. macOS에서 `git pull` 후 남은 설정 체크리스트

> **보안 주의**: `.env`, `.kis_token_cache.json`, `.stockbot_scans.json`은 `.gitignore`로 제외되어 Git에 올라가지 않았습니다. API 키는 맥의 `.env`에 직접 입력해 주세요.

### [x] Step 1. 코드 받기 & macOS 가상환경 생성
```bash
git pull origin main
./scripts/setup_macos.sh
# (선택) 헤르메스 스킬까지 함께 설치:
# ./scripts/setup_macos.sh --with-hermes
```

### [ ] Step 2. `.env` 생성 및 API 키 입력
```bash
cp .env.example .env
```
`.env`를 열어 아래 항목을 입력합니다.
- **사용할 브로커 선택**:
  - macOS 상시 구동 권장: `BROKER=kis`
  - 토스증권 사용 시: `BROKER=tossinvest`
- **안전모드 확인**: 처음 테스트 시 `DRY_RUN=true` 유지 (실주문 준비 완료 후 `false` 또는 `--live`)
- **한국투자증권(KIS) 키 입력**:
  ```env
  KIS_APP_KEY=발급받은_36자_앱키
  KIS_APP_SECRET=발급받은_180자_시크릿
  KIS_ACCOUNT_NO=계좌번호_앞8자리_또는_10자리
  KIS_ACCOUNT_PRDT_CD=01
  KIS_IS_MOCK=false   # 실전 앱키는 false, 모의 앱키는 true
  ```
- **텔레그램 봇 설정**:
  1. 텔레그램 `@BotFather` → `/newbot`으로 봇 토큰 발급
  2. 텔레그램 `@userinfobot`으로 본인 숫자 Chat ID 확인
  3. `.env`에 입력:
     ```env
     TELEGRAM_BOT_TOKEN=발급받은_봇_토큰
     TELEGRAM_CHAT_ID=본인_숫자_ID
     TELEGRAM_ALLOWED_CHAT_IDS=본인_숫자_ID
     ```

### [ ] Step 3. macOS 연결 검증 (필수)
```bash
# 1) 단위 테스트 확인
.venv/bin/python -m pytest -q

# 2) 한국투자증권 계좌/보유종목 연결 확인
.venv/bin/python main_trading.py --mode holdings --broker kis

# 3) 급등주 TOP 10 + 차트 기술적 분석 스캔 확인
.venv/bin/python main_trading.py --mode scan
```

### [ ] Step 4. 헤르메스(Hermes Agent) 연동 (텔레그램 자연어 수동 명령)
```bash
# 1) Hermes 설치 및 초기 설정 (아직 미설치 시)
curl -fsSL https://raw.githubusercontent.com/NousResearch/hermes-agent/main/scripts/install.sh | bash
hermes setup
hermes gateway setup   # Step 2와 동일한 텔레그램 봇 토큰 + 본인 User ID 입력

# 2) stockbot 스킬 등록
mkdir -p ~/.hermes/skills/stockbot
cp hermes/stockbot/SKILL.md ~/.hermes/skills/stockbot/SKILL.md

# 3) 헤르메스 백그라운드 서비스 실행
hermes gateway install
```

### [ ] Step 5. `stockbot` 실행 (절전 방지 / 백그라운드 서비스)
```bash
# 1차 검증 (DRY_RUN=true 모의 주문 + 텔레그램 푸시 알림 + 헤르메스 연동 API)
./scripts/run_dashboard_macos.sh --broker kis --auto-start

# (선택) macOS 로그인 시 자동 실행되는 LaunchAgent로 상시 구동:
./scripts/install_launchagent_macos.sh --broker kis
# 해제 시:
./scripts/install_launchagent_macos.sh --uninstall
```
- 웹 대시보드 확인: `http://127.0.0.1:8501`
- 텔레그램(헤르메스) 테스트 메시지: `"내 보유종목 알려줘"`, `"지금 급등주 TOP 10 스캔해줘"`
- **실전 가동 전 확인**:
  1. 계좌 원화 예수금 입금 확인
  2. `DRY_RUN=true` 상태로 최소 1거래일(08:00 → 09:00 → 15:15) 알림·로그 흐름 검증
  3. 문제 없으면 `--live` 추가(또는 `.env`에서 `DRY_RUN=false`)하여 실주문 전환
  4. *(선택)* 헤르메스 없이 단독 텔레그램 명령어 봇으로만 쓸 경우 `--telegram-bot` 추가

---

## 3. 참고 문서
- 매매·선별 규칙 전체 명세: [`docs/TRADING_RULES.md`](./TRADING_RULES.md)
- 헤르메스·텔레그램 상세 가이드: [`docs/HERMES_TELEGRAM.md`](./HERMES_TELEGRAM.md)
- 헤르메스 스킬 파일: [`hermes/stockbot/SKILL.md`](../hermes/stockbot/SKILL.md)
