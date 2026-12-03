# macOS · 한국투자증권(KIS) · 헤르메스(Hermes) · 텔레그램 연동 가이드

이 문서는 **macOS(맥북/맥미니)**에서 `stockbot`을 한국투자증권(`kis`) 또는 토스증권(`tossinvest`)에 연결하고, **헤르메스(Hermes Agent)** + **텔레그램**으로 실시간 알림과 수동 명령을 주고받는 구성 방법을 정리합니다.

---

## 1. 전체 연동 구조 (헤르메스 + 텔레그램 공존 설계)

텔레그램 Bot API는 동일 봇 토큰당 `getUpdates`(수신 폴링) 프로세스를 **1개만** 허용하지만, `sendMessage`(푸시 알림 발송)는 여러 프로세스에서 동시에 호출할 수 있습니다.

```text
[사용자 텔레그램]
   │  ▲
   │  ├── (1) 자동 푸시 알림: stockbot(TelegramNotifier) ── sendMessage ──▶ 텔레그램
   │  │       (08:00/09:00 TOP 10 스캔, 자동매수, +5% 익절/-3% 손절, 15:15 청산)
   │  │
   ▼  │
[Hermes Gateway] ◀── getUpdates ── 텔레그램
   │  (자연어 수동 명령: "보유종목 보여줘", "급등주 스캔해줘", "005930 5주 매수해줘")
   ▼
~/.hermes/skills/stockbot/SKILL.md ── HTTP API (127.0.0.1:8501) ──▶ [stockbot 서버]
                                                                          │
                                                                          ▼
                                                              [한국투자증권 KIS / 토스증권]
```

> **장점**: 헤르메스 없이 단독으로 쓰고 싶을 때는 `stockbot` 실행 시 `--telegram-bot` 플래그만 붙이면 내장 명령어 봇(`/holdings`, `/scan`, `/buy`, `/sell`, `/liquidate`, `/mode`)이 바로 동작합니다. (헤르메스와 함께 쓸 때는 `--telegram-bot`을 끄고 푸시 알림만 켜두면 충돌이 전혀 없습니다.)

---

## 2. macOS 초기 세팅 & 한국투자증권(KIS) 설정

### 2-1. macOS 가상환경 생성
```bash
cd /path/to/dev
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

### 2-2. `.env` 설정 (한국투자증권 모의투자 먼저 권장)
[KIS Developers](https://apiportal.koreainvestment.com)에서 모의투자(또는 실전) `App Key`, `App Secret`과 계좌번호(`12345678-01`)를 발급받아 `.env`에 입력합니다.

```env
BROKER=kis
DRY_RUN=true

# 한국투자증권 KIS (먼저 모의투자 KIS_IS_MOCK=true 로 검증 후 실전 false 전환 권장)
KIS_APP_KEY=발급받은_APP_KEY
KIS_APP_SECRET=발급받은_APP_SECRET
KIS_ACCOUNT_NO=12345678-01
KIS_ACCOUNT_PRDT_CD=01
KIS_IS_MOCK=true
KIS_TOKEN_CACHE_PATH=.kis_token_cache.json

# 텔레그램 푸시 알림 (BotFather 토큰 + @userinfobot 에서 확인한 본인 chat_id)
TELEGRAM_BOT_TOKEN=123456789:ABCdef...
TELEGRAM_CHAT_ID=123456789
TELEGRAM_ALLOWED_CHAT_IDS=123456789
```

> **KIS 내장 안전장치**:
> - 접근 토큰(24시간 유효)은 `.kis_token_cache.json`에 자동 캐싱되어 재시작 시 6시간 재발급 제한에 걸리지 않습니다.
> - 모의투자 1 TPS / 실전 ~12+ TPS 자동 쓰로틀링과 `EGW00201` 호출제한 시 지수 백오프 재시도가 내장되어 있습니다.

### 2-3. macOS에서 `stockbot` 백그라운드 구동 (절전 방지 포함)
```bash
# 대시보드 + HTTP API(127.0.0.1:8501) + 08:00/09:00/15:15 스케줄러 + 텔레그램 자동 푸시 알림
./scripts/run_dashboard_macos.sh --broker kis --auto-start

# 또는 macOS launchd(LaunchAgent) 상시 백그라운드 서비스로 등록:
./scripts/install_launchagent_macos.sh --broker kis
```
*(실주문 활성화 시 `--live`, 한투 실전 서버 전환 시 `--kis-live` 또는 `.env`에서 `KIS_IS_MOCK=false` 설정)*

---

## 3. 헤르메스(Hermes Agent) 연동 방법 (macOS)

1. **Hermes 설치 및 텔레그램 게이트웨이 연결**
   ```bash
   curl -fsSL https://raw.githubusercontent.com/NousResearch/hermes-agent/main/scripts/install.sh | bash
   hermes setup
   hermes gateway setup   # BotFather 토큰과 본인 Telegram User ID 입력
   ```

2. **프로젝트에 포함된 `stockbot` 스킬을 헤르메스에 등록**
   ```bash
   mkdir -p ~/.hermes/skills/stockbot
   cp hermes/stockbot/SKILL.md ~/.hermes/skills/stockbot/SKILL.md
   ```

3. **헤르메스 게이트웨이 상시 실행**
   ```bash
   hermes gateway install   # macOS launchd 백그라운드 서비스 등록 (또는 hermes gateway run)
   ```

4. **텔레그램에서 자연어로 바로 제어**
   - `"내 보유종목이랑 수익률 정리해줘"` → `GET /api/holdings` 호출 후 당일/장기 구분 보고
   - `"지금 급등주 TOP 10 스캔하고 정배열/신고가 종목 알려줘"` → `POST /api/screener/scan` 호출
   - `"대원전선 10주 수동 매수해줘"` → `POST /api/daytrade/action` (`buy_symbol`)
   - `"오늘 당일매매 종목 전량 청산해줘"` → `POST /api/daytrade/action` (`liquidate_all`, 장기보유 자동 보호)

---

## 4. (대안) 헤르메스 없이 `stockbot` 단독 텔레그램 봇 사용 시

헤르메스를 띄우지 않고 `stockbot`만으로 텔레그램 알림 + 수동 명령을 쓰고 싶다면 `--telegram-bot` 옵션만 추가하면 됩니다.

```bash
caffeinate -i .venv/bin/python -m stockbot.dashboard --broker kis --auto-start --telegram-bot
```

지원 명령어 (`TELEGRAM_ALLOWED_CHAT_IDS`에 등록된 본인만 실행 가능):
- `/status` — 브로커, DRY_RUN/LIVE, 스케줄러, 오늘 진행 현황
- `/holdings` — 보유종목 현황 (`[당일]` / `[장기]` 구분)
- `/scan [08:00|09:00]` — 급등주 TOP 10 + 차트 신호 즉시 조회
- `/buy <종목코드> [수량]` — 수동 매수 (장기보유 종목 자동 차단)
- `/sell <종목코드> [수량]` — 수동 매도
- `/monitor` — 익절(+5%)/손절(-3%) 즉시 점검
- `/liquidate` — 당일 매수 종목 전량 청산
- `/mode dry` / `/mode live` — 모의/실주문 모드 전환
