# 증권봇(StockBot) 코드 검증 보고서

- **작성일:** 2027-01-02
- **검증 범위:** 최근 5커밋(`a9653b0..88c0ce7`)에서 변경된 증권봇 코드 약 4,900줄 / 10개 파일
- **검증 방식:** 4개 그룹 병렬 정적 리뷰 + 최상위 치명 주장 3건 직접 코드 재확인
- **변경 여부:** 없음 (요청에 따라 읽기 전용 검증, 소스 미수정)

## 대상 커밋

| 커밋 | 내용 |
|---|---|
| `88c0ce7` | Add H1+R8 hybrid, Smart R8+ quant play, oil filter, and pension ETF |
| `2de37f5` | fix(stockbot): harden Toss & KIS KR/US token locks, holidays, R8 rotation, and OpenAPI v1 handling |
| `b3667b8` | feat(stockbot): add Telegram quarterly sector-review notifier and approval commands |
| `41d28bd` | feat(stockbot): add equal-footing quarterly sector review tool and KR_ETF_UNIVERSE env support |
| `9cadd84` | feat(us-bot): add US 1x R8 balanced sector momentum rotation strategy and KIS exchange mappings |

---

## 0. 요약 (Executive Summary)

실제 돈이 오가는 KR/US 트레이딩 봇(KIS·Toss 브로커)의 최근 변경분을 검증했다. 전체적으로 **자격증명 관리**(하드코딩 없음, `.env` gitignore, 시크릿 로그 미출력)와 **원자적 상태 저장**(`atomic_write_json`: temp+fsync+replace)은 견고하다. 그러나 다음 다섯 가지 구조적 결함이 실계정 자금 위험으로 직결된다.

1. **주문 상태 오처리** — 전송 실패를 "거부"로 단정해 중복 주문 가능
2. **데이터 실패 시 fail-open** — 보호 로직(손절/트레일링/MA50)이 데이터가 나쁠 때만 꺼짐
3. **단일 `pending_order` 슬롯** — 다중 매도/전량청산 시 미추적 주문 양산
4. **Windows 미지원** — 토큰 잠금·서비스 재시작·chmod가 POSIX/macOS 가정 (본 기기는 Windows 11)
5. **로컬 제어 API 무인증** — 임의 웹 페이지가 CSRF/DNS-rebinding으로 전량청산 호출 가능

**Critical 4건, High 16건, Medium 24건, Low 11건**을 확인했다. 아래에 심각도순 상세, 반복 패턴, 테스트 공백, 우선순위 로드맵을 정리했다.

---

## 1. 검증 대상 파일

| 그룹 | 파일 | 변경 규모 |
|---|---|---|
| KR ETF + 연금 | `stockbot/kr_etf_trader.py`, `stockbot/pension_etf.py`, `stockbot/kr_etf_server.py`, `stockbot/sector.py`, `stockbot/state_utils.py` | +1,907 |
| US SOXL | `stockbot/us_soxl_trader.py`, `stockbot/us_soxl_server.py` | +1,873 |
| 브로커/클라이언트 | `stockbot/broker/kis.py`, `stockbot/broker/kis_us.py`, `stockbot/broker/tossinvest.py`, `stockbot/tossinvest_client.py` | +711 |
| 분기 리뷰 + 텔레그램 + 설정 | `stockbot/quarterly_sector_review.py`, `stockbot/telegram_bot.py`, `stockbot/config.py` | +639 |

---

## 2. 심각도 분포

| 심각도 | 건수 | 정의 |
|---|---|---|
| 🔴 Critical | 4 | 실계정 자금 직접 위험 — 즉시 수정 |
| 🟠 High | 16 | 거래 정확성/안정성 심각한 손상 — 우선 수정 |
| 🟡 Medium | 24 | 조건부 위험 또는 보안 약화 — 계획수정 |
| ⚪ Low | 11 | 잠재적/장기적 — 여유시 개선 |

---

## 3. 🔴 Critical — 실제 돈 위험, 최우선

### C-1. 연금: 월간 리밸런싱 게이트가 죽어 "손절→같은 날 재매수" 루프
- **위치:** `stockbot/pension_etf.py:844, 894-900` · 직접확인
- **증상:** `last_rebalance_month`가 선언(703)·로드(729)·저장(738)만 되고 **어디서도 대입되지 않는다**(repo-wide grep 확인). 따라서 `do_rebalance = force_rebalance or (ledger.last_rebalance_month != cur_month)`이 매 실행 unconditional True.
- **영향:** 방금 손절된 ETF가 같은 배치에서 즉시 재진입 대상이 되어, 운영자가 "AAA 100주 손절 매도 → AAA 24주 재매수" 주문을 **매일** 발급받는다. 수수료·스프레드만 낭비.
- **재현:** AAA -12% (모멘텀 상위)에서 `STOP_LOSS AAA` + `ENTRY_T1 AAA`가 동일 실행에 동시 출력.
- **수정안:** 리밸런싱 발생 시 `ledger.last_rebalance_month = cur_month` 대입+저장(`_cmd_signal`에서 ledger save), 진입 루프에서 `exited_syms` 제외(또는 미사용 `stopped_this_month` 게이트 활성화).

### C-2. 주문 전송 중 네트워크 실패를 "REJECTED"로 오처리 → 중복 주문/유령 포지션
- **위치:** `stockbot/broker/tossinvest.py:244-249`, `stockbot/broker/kis_us.py:870-895` · 직접확인
- **증상:** 브로커가 주문을 *수락한 뒤* 타임아웃/연결절단이 나면 `except Exception`이 `order.status = REJECTED`로 마킹. 실패 후 미체결 주문 조회(정합성 확인) 없이 단정.
- **영향:** 트레이더는 "체결 안 됨"으로 오인하고 재시도 → **이중 매수(포지션 2배)** 또는 매도 측에서 이미 없는 주식이라고 착각. 비멱등 주문에 치명적.
- **수정안:** 전송 오류 시 `UNKNOWN`/`PENDING`으로 두고, `clientOrderId`(Toss) / 미체결 조회(KIS)로 정합성 확인한 후에만 재시도.

### C-3. 분기 교체안: 한 시장 승인하면 다른 시장이 영구 차단
- **위치:** `stockbot/quarterly_sector_review.py:476, 449`
- **증상:** `approve()`가 `pend["status"] = f"approved:{scope}"`로 무조건 덮어쓰는데, 가드(449)는 `status == "pending"`만 허용.
- **영향:** `/qreview approve us` 후 `/qreview approve kr`은 "현재 승인 대기 중인 분기 교체안이 없습니다"만 반환하고 **`.env`가 갱신되지 않아** KR 교체가 조용히 유실. `/qreview reject`도 차단. 유일한 복구는 재실행뿐인데 이는 실시간가로 다른 대안을 생성.
- **수정안:** scope별 해결 상태(`scopes_resolved`) 추적, 두 시장 모두 처리돼야 최종 resolved.

### C-4. 분기 리뷰: 데이터 전면 실패에도 "전 종목 양호"라고 자신 있게 보고
- **위치:** `stockbot/quarterly_sector_review.py:424, 270-309`
- **증상:** `errors`는 수집(158)·반환(198)되지만 텔레그램 포매터(`format_proposal_telegram`)가 **읽지 않는다**. Yahoo가 전부 429여도 "교체 대상 없음 (전 종목 양호)" 전송. 게다가 `notified_quarter`를 반환 *전에* 스탬프(424).
- **영향:** ~40개 심볼 중 **0개**가 평가된 상태에서 "이상 없음"으로 종료, 그리고 그 분기는 재실행 안 됨.
- **수정안:** 실패 비율이 임계 초과(또는 `evals` 비어있음)면 "점검 실패 — 데이터 조회 실패" 메시지 + `notified_quarter` 스탬프 안 찍고 재시도.

---

## 4. 🟠 High — 거래 정확성/안정성 심각한 손상

### 4.1 주문/청산 (KR·US 공통 패턴)

**H-1. `manual_flatten`이 단일 `pending_order` 슬롯을 덮어써 미추적 주문 양산**
- **위치:** `stockbot/kr_etf_trader.py:1275-1293`, `stockbot/us_soxl_trader.py:2853-2862` · 슬롯구조 직접확인
- **증상:** 심볼별 `_execute_sell`이 `self.pending_order = {...}`를 매번 덮어써 **마지막 주문만 추적**. 앞선 주문은 timeout/cancel/정합성 확인을 모두 못 받음.
- **영향:** 상태는 "flat"인데 다음 틱에 재매수 → 이중 롱. KR은 cancel 실패까지 삼켜(`:1281-1284`) **같은 주식을 두 번 매도** 가능.
- **수정안:** `pending_orders: List[Dict]`로 관리하고 전건 정합성/취소, 또는 cancel 실패 시 추적 유지하며 해당 심볼 재매도 스킵.

### 4.2 데이터 실패 시 손절/청산 로직이 통째로 스킵 (fail-open)

**H-2. US: 점수 계산 실패하면 손절 자체를 스킵**
- **위치:** `stockbot/us_soxl_trader.py:1866-1870` (삼킴 `:1770-1771`)
- **증상:** Yahoo 429로 심볼이 `rank_map`에서 빠지면 `sc is None` → 틱이 `hold` 반환. **하드 SL·트레일링 스탑·MA50 이탈을 모두 미평가.**
- **영향:** 데이터가 나쁠 때(=보호가 필요할 때) only 보호 경로가 꺼짐. -15% 보유 중에도 손절 미발동.
- **수정안:** `sc is None`이면 `broker.get_quote` + `pos.avg_price` 폴백으로 SL/트레일링/MA 체크 수행 후 반환.

**H-3. US: 하이브리드 틱이 3x 하드 SL 확인 전에 중단**
- **위치:** `stockbot/us_soxl_trader.py:2159-2160`
- **증상:** `_evaluate_h1_regime`이 bar 부족 시 `RuntimeError` → 틱 전체 abort. (`_evaluate_oil_regime`은 상태 폴백 있어 안전, H1만 미방어.)
- **영향:** 레짐 심볼 일봉이 짧으면(신규 상장/잘린 시계열) 매 틱 SL 확인 전 중단. 3x SOXL -12% 드로다운에도 하드 SL 미발동.
- **수정안:** 두 호출을 try/except로 감싸고 실패 시 시세 기반 SL-only 평가(`sl_only_after` 블록 재사용)로 폴스루.

**H-4. KR: 종가 기반 트레일링+MA50 이탈이 스코어링 실패 시 조용히 비활성**
- **위치:** `stockbot/kr_etf_trader.py:837, 840, 869`
- **증상:** `completed_close = 0.0`이면 두 가드 모두 스킵. `score_universe_r8`은 예외 시 심볼 드롭(`:556-557`, WARNING만).
- **영향:** 보유 심볼 스코어링 실패 + 시세는 정상(`px>0`)이면 장중 8% SL만 남고, 3개 중 2개 종료 경로가 꺼짐에 대한 알림 없음.
- **수정안:** `sc is None`이면 장중 트레일링/MA 분기(`:855`, `:877`의 `else`)로 폴백 + 로그 ERROR 상향.

### 4.3 토큰/인증 (브로커 레이어)

**H-5. 크로스 프로세스 토큰 잠금이 POSIX 전용 — Windows에 잠금 자체가 없음**
- **위치:** `stockbot/tossinvest_client.py:25-28`, `stockbot/broker/kis_us.py:37-40`, `stockbot/broker/kis.py:34-37`
- **증상:** `import fcntl`가 Windows에서 실패 → `fcntl = None` → 파일 잠금 블록 전체 스킵. 인프로세스 `RLock`만 남음.
- **영향:** Toss는 client_id당 토큰 1개, KIS는 분당 재발급 제한(`EGW00133`). 두 프로세스/인스턴스 동시 갱신 시 서로 토큰 무효화 → 401 폭풍·주문 실패. **본 기기가 Windows 11이라 실제 해당.**
- **수정안:** Windows 폴백 추가(`msvcrt.locking` 또는 `os.open(O_CREAT|O_EXCL)` 원자적 lockfile).

**H-6. Toss 클라이언트 인스턴스 3개가 캐시만 공유, 잠금은 각자 보유 → 토큰 스탐피드**
- **위치:** `stockbot/us_soxl_server.py:250, 310` + `stockbot/data/tossinvest.py:51-53`
- **증상:** 시세 브로커·주문 브로커·데이터 프로바이더가 각자 `TossInvestClient`/토큰 매니저 생성. 동일 `.toss_token_cache.json`를 가리키나 잠금 분리(위 H-5로 Windows엔 잠금 없음).
- **영향:** 각자 만료 판정 후 `/oauth2/token` 호출 → Toss는 재발급 시 이전 토큰 무효화 → 마지막 작성자만 살고 나머지 401.
- **수정안:** 단일 `TossInvestClient`(또는 모듈급 토큰 매니저) 공유 + 디스크 캐시를 단일 진실원으로.

**H-7. 401 재시도가 방금 거부된 토큰을 재사용**
- **위치:** `stockbot/tossinvest_client.py:276-283, 177-183`, `stockbot/broker/kis_us.py:592-596, 505-511`
- **증상:** `_fetch_token(rejected_token=bad_tok)`가 디스크 캐시를 다시 확인한다. 디스크 토큰 == 거부된 토큰이면 가드 통과하나, 다른 프로세스가 쓴 *또한 무효화된* 토큰이면 `/oauth2/token` 호출 없이 그 토큰 반환.
- **영향:** 강제 갱신(`force_refresh`)이 사실상 no-op이 되어 재시도도 401.
- **수정안:** `force_refresh`/`rejected_token` 설정 시 디스크 재확인 우회 + 항상 토큰 엔드포인트 호출.

**H-8. 토큰 갱신이 전역 RLock 잡은 채 HTTP 호출 → 모든 API 정지**
- **위치:** `stockbot/tossinvest_client.py:164`, `stockbot/broker/kis_us.py:556-581`, `stockbot/broker/kis.py:291-350`
- **증상:** 갱신(네트워크 I/O)이 모든 요청을 보호하는 동일 `RLock`를 잡고 수행된다. KIS는 TPS sleep까지 잠금을 유지한다.
- **영향:** 인증 호출 하나 느리면(타임아웃 15~20초) 주문·잔고·시세 전부가 블로킹. 단일 느린 인증이 봇 전체 프리즈.
- **수정안:** 네트워크 갱신은 잠금 밖으로(전용 인증 잠금 + double-checked locking), TPS throttling은 별도 세마포어.

### 4.4 연금

**H-9. 트레일링 스탑이 상승 고점을 못 봄 (백테스트-실전 불일치)**
- **위치:** `stockbot/pension_etf.py:852, 765`
- **증상:** `stop_ref = max(h.peak_price, px)`인데 `h.peak_price`는 매수 체결 시(`:765`)만 갱신, 일봉 종가로 마크 안 됨.
- **영향:** 진입 후 +30% 오른 보유분의 "트레일링"이 사실상 평단 스탑 → 상승분 전량 반납. **백테스터(`:565-566`)는 일별 peak 갱신하므로 실전 자문과 불일치.**
- **수정안:** 매 실행 `h.peak_price = max(h.peak_price, px)` ratchet+영속, 또는 fill-based만임을 문서화.

### 4.5 KR 포지션 / US 공유계정

**H-10. 화이트리스트 밖 포지션이 봇 전체에서 안 보임**
- **위치:** `stockbot/kr_etf_trader.py:639, 362-369, 1287`
- **증상:** `held_etfs = [s for s in allowed if s in positions ...]`로 브로커 포지션을 allowed로 필터링. 유니버스 밖·safe 아님·active 아닌 보유분은 **영구 미확인**.
- **영향:** state 유실/유니버스 스왑/수동 주문으로 생긴 외부 보유분을 flat으로 착각 → Top-1 매수해 ETF 2개 보유. `manual_flatten`도 `_allowed_symbols()` 순회라 정리 못 함.
- **수정안:** `held_etfs`를 `positions`에서 직접 계산, allowed 밖 보유는 경고/선택적 청산, allowed는 *매수 가드*로만 사용.

**H-11. 공유계정 동거 봇 간 포지션 격리 없음**
- **위치:** `stockbot/us_soxl_trader.py:910-940, 1003-1007, 2644-2649`
- **증상:** `held_syms`가 `broker.get_positions()`(계정 전체)를 설정 심볼 리스트로 필터링만. 오더 태깅/봇 소유권 없음. 공유계정 설계가 코드에 명시적(`max_capital_usd`, `_compute_own_bot_equity`, `check_peer_rebalance`).
- **영향:** A봇(`h1_r8_hybrid`)·B봇(`us_1x_r8`) 동일 KIS 계정 시, B가 산 QQQM을 A가 자기 R8 로직으로 매도 가능. B의 cost basis가 A 예산을 잠식.
- **수정안:** 오더별 봇 태깅(KIS 주문명/로컬 오더ID 레지스트리) + `held_syms`를 이 봇이-open한 심볼로 필터, 최소한 비소유 심볼 감지 시 경고.

### 4.6 손익 집계

**H-12. KIS 실계정 실현손익을 limit가로 집계 (한도가 아닌 체결가 아님)**
- **위치:** `stockbot/us_soxl_trader.py:2410-2418, 2458`, `stockbot/broker/kis_us.py:881`
- **증상:** `_query_actual_fill_price`는 `KISUSBroker`에 `get_order_fill_price`가 없어(=`TossInvestBroker`만 보유) `None` 반환. `place_order`는 `filled_price = limit_px`로 optimism 설정.
- **영향:** $10,000 SOXL urgent exit에서 limit $96.00 / 실제 $93.50 → 왕복당 PnL ~$250 과대계상. 이 값이 `bot_budget_cap`·`_compute_own_bot_equity`(2봇 공유계정 스플릿)에 공급되어 **사이징 오류로 연쇄 증폭**.
- **수정안:** 체결가는 position `avg_price` delta(또는 `cur_qty` 변화)에서 유도, 또는 `KISUSBroker`에 `get_order_fill_price` 추가.

### 4.7 텔레그램 / 분기 설정

**H-13. 같은 봇 토큰으로 두 프로세스가 `getUpdates` 폴링**
- **위치:** `stockbot/kr_etf_server.py:195` vs `stockbot/telegram_bot.py:264-291`
- **증상:** 양쪽이 동일 `.env`의 `TELEGRAM_BOT_TOKEN` 사용. `main_trading.py:220`·`dashboard/server.py:607`도 `TelegramCommandBot` 기동.
- **영향:** `/qreview approve all`이 daytrader 봇으로 전달되면 "알 수 없는 명령어"(`telegram_bot.py:486`) 응답 후 offset 전진 → **승인 유실, 흔적 없음**.
- **수정안:** 분기 워처에 전용 봇 토큰, 또는 `/qreview`를 기존 로컬 REST API로 라우팅.

**H-14. 텔레그램 API 응답 `ok` 미확인, 실패는 debug 로그**
- **위치:** `stockbot/quarterly_sector_review.py:549-554, 605-606`
- **증상:** `_tg_api`가 `ok` 미검사. 토큰 만료 시 `{"ok": false}` → `result`가 `[]` → 워처 영구 폴링, 명령 미확인. `send_message`도 비-`ok`를 성공 취급.
- **영향:** 실패한 교체안 안내가 조용히 유실(C-4의 `notified_quarter` 스탬프와 결합).
- **수정안:** `not resp.get("ok")`이면 raise + warning/error 로그.

**H-15. `KR_ETF_UNIVERSE` 파서 3종 불일치**
- **위치:** `stockbot/quarterly_sector_review.py:382-396` vs `stockbot/kr_etf_trader.py:157-174`
- **증상:** 리뷰는 `.env` *파일*을 `line.startswith("KR_ETF_UNIVERSE=")`로 파싱, 트레이더는 `os.environ` 읽음. `export KR_ETF_UNIVERSE=...`·`KR_ETF_UNIVERSE = ...`(공백)는 리뷰가 **조용히 무시**. 전부 malformed면 `DEFAULT_ETF_UNIVERSE`로 폴백.
- **영향:** 리뷰가 **실제 거래 유니버스와 다른 유니버스**를 평가, `approve()`가 트레이더가 안 읽는 값을 기록. 오타 하나로 포트폴리오가 기본 8섹터로 통째 교체.
- **수정안:** `KREtfConfig.from_env()` / `USSoxlConfig.from_env()` 호출로 통일, 폴백 시 경고 로그.

**H-16. env 경로 CWD 상대 + CLI `--market kr`이 `.env` 미로드**
- **위치:** `stockbot/quarterly_sector_review.py:317-319, 610-635`
- **증상:** `QuarterlyReviewManager`가 `min_quarter`만 받고 `us_env_path=".env.us"`/`kr_env_path=".env"`는 서비스 CWD 기준. CLI `main()`은 US 브랜치만 `load_us_env` 호출, KR 브랜치는 `.env` 미로드.
- **영향:** 다른 `WorkingDirectory`로 기동 시 파일 못 찾아 기본값 폴백, `approve()`가 `KR_ETF_UNIVERSE=...`만 담은 **stub `.env` 생성** 후 재시도. CLI `--market kr`은 클린 셸에서 `DEFAULT_ETF_UNIVERSE` 평가.
- **수정안:** 경로를 repo root(`config._PROJECT_ROOT`) 기준으로 해석, 대상 파일 없으면 쓰기 거부, KR 브랜치도 dotenv 로더 호출.

---

## 5. 🟡 Medium — 조건부 위험 또는 보안 약화

| ID | 영역 | 문제 | 위치 |
|---|---|---|---|
| M-1 | 보안 | 로컬 제어 API 무인증·무CSRF·Host 미검증 — 임의 페이지가 CORS-safelisted POST로 `flatten` 실행, DNS rebinding으로 읽기+쓰기 | `us_soxl_server.py:152-209`, `kr_etf_server.py:122-165` |
| M-2 | 보안 | 토큰 캐시 평문 저장, `chmod`는 Windows에서 no-op, 상대 경로 | `tossinvest_client.py:63-67` 외 |
| M-3 | 보안 | 분기 승인 권한이 chat ID만 검사 → 그룹채팅이면 **모든 멤버**가 실계정 변경 승인 가능 | `quarterly_sector_review.py:590-595`, `telegram_bot.py:295` |
| M-4 | 안정성 | `flock(LOCK_EX)` 무한대기 → 프로세스 stop 시 영구 행 | `tossinvest_client.py:175` 외 |
| M-5 | US | Toss 브로커는 stale-Yahoo extended-hours 가드 비활성(`allow_yahoo_extended_quotes=True`) | `us_soxl_trader.py:1259`, `tossinvest.py:91` |
| M-6 | US | Yahoo 시세는 `bid=0/ask=0` → `spread_pct=0`으로 스프레드 가드 항상 통과 | `kis_us.py:150-154` |
| M-7 | US | "최소 1주" 오버라이드가 예산·scale 무시 → 오일 디리스크링 무력화 | `us_soxl_trader.py:2659-2660` |
| M-8 | US | 안전자산(SGOV) 진입만 quote-safety 체크 생략 | `us_soxl_trader.py:2027-2039` |
| M-9 | US | 외부에서 주식 줄이면 reconcile이 "체결"로 오판 | `us_soxl_trader.py:2510, 2570` |
| M-10 | US | 음수 봇 에쿼티 0 클램프 → peer-rebalance가 드로다운 못 봄 | `us_soxl_trader.py:586` |
| M-11 | US | `US_KIS_IS_MOCK` 기본값 시세(live)/주문(mock) 불일치 → dry-run이 실계정 인증 | `us_soxl_server.py:237 vs 313` |
| M-12 | KR | KOFR beat-hurdle 실패 시 0.0 반환(fail-open), 로그 없음 | `kr_etf_trader.py:451-471` |
| M-13 | KR | `r8_close_peak`가 장중 high에서 마이그레이션 → 조기 스탑 | `kr_etf_trader.py:274` |
| M-14 | KR | 분기 승인 후 재시작이 macOS 전용(`launchctl`) → Windows에서 .env만 바뀌고 미반영 | `quarterly_sector_review.py:354-368` |
| M-15 | 분기 | swap gate가 선정(`ret_6m`)과 게이트(`trend_score`) 지표가 달라 사실상 무의미 | `quarterly_sector_review.py:162, 178` |
| M-16 | 분기 | `notified_quarter`를 전송 *전에* 스탬프 | `quarterly_sector_review.py:424` |
| M-17 | 분기 | 알맹이 `/qreview`가 pending 대안을 force 덮어쓰기 + `min_quarter` 우회 | `quarterly_sector_review.py:501` |
| M-18 | 브로커 | `get_account`의 holdings try/except 제거 → holdings 실패가 계정상태 전체 실패 | `tossinvest.py:140-150` |
| M-19 | 브로커 | 소수 수량 `int()` 절단, 6자리 US 심볼을 KR로 오판 | `tossinvest.py:214, 235` |
| M-20 | 브로커 | `clientOrderId`를 호출마다 신규 생성 → 재시도 멱등성 없음 | `tossinvest.py:220` |
| M-21 | 브로커 | `get_open_orders`가 `status=OPEN` 필터(Toss 상태값과 불일치) | `tossinvest.py:305` |
| M-22 | 브로커 | `get_positions` market 필터가 값 불일치 시 전 포지션 유실 | `tossinvest.py:166-169` |
| M-23 | 연금 | ledger가 초과지출/초과매도 시 cash를 조용히 clamp → 장부 왜곡 | `pension_etf.py:757, 777` |
| M-24 | 연금 | config를 무타입 JSON으로 `setattr` (문자열 `top_n` 등) | `pension_etf.py:104-141` |

---

## 6. ⚪ Low — 잠재적/장기적

| ID | 문제 | 위치 |
|---|---|---|
| L-1 | NYSE 공휴일 캘린더 공백 (1월 1일 토요일 시 직전 금요일 휴일 누락 등) | `kis_us.py:189-221` |
| L-2 | naive datetime을 ET로 `replace`(변환 아님) → 세션 오판 가능 | `kis_us.py:238`, `tossinvest.py:123` |
| L-3 | KR 잔고 캐시 TTL 15초→30초 (의도 확인 필요) | `kis.py:133-134` |
| L-4 | `chmod`에 파일타입 비트 혼입 (`stat.S_IMODE` 미사용) | `quarterly_sector_review.py:263-264` |
| L-5 | 하드코딩 "최대 2건"이 `--max-replacements` 무시 | `quarterly_sector_review.py:220` |
| L-6 | `start_date`를 문자열로 직접 비교 (잘못된 `US_START_DATE` 형식 오작동) | `us_soxl_trader.py:960` |
| L-7 | 500 응답에 `str(exc)` 유출 (브로커 내부/계정번호/토큰경로 노출 가능) | `us_soxl_server.py:150, 209` |
| L-8 | `held_dates`가 거래일이 아닌 틱 날짜 카운트 (재시작/반단축일 왜곡) | `us_soxl_trader.py` |
| L-9 | state 유실 시 200건 로그로 PnL 재계산 → 생애적 손익 과소계상 | `us_soxl_trader.py:435-496` |
| L-10 | 백테스터 `stopped_this_month` 죽은 코드 (동월 재진입 금지 미적용) | `pension_etf.py:405, 521, 573` |
| L-11 | `_execute_sell`이 `r8_close_peak` 리셋 누락 (지금은 self-heal) | `kr_etf_trader.py:1225-1256` |

---

## 7. 반복되는 패턴 (루트 원인)

동일한 결함이 여러 파일에서 반복된다. 고칠 때 루트 기준으로 잡으면 효율적이다.

1. **단일 `pending_order` 슬롯** — KR·US 트레이더 모두. 다중 주문/전량청산에서 미추적 주문 양산 (H-1).
2. **데이터 실패 시 fail-open** — bare `except` → `0.0`/`None`/`REJECTED`로 가드를 풀거나 상태를 오보고, **정작 보호 로직이 데이터가 나쁠 때만 꺼짐** (C-2, H-2, H-3, H-4, M-12).
3. **Windows 미지원** — 토큰 잠금(`fcntl`), 서비스 재시작(`launchctl`), `chmod` no-op. macOS/POSIX 가정 (H-5, M-2, M-4, M-14).
4. **체결가 optimism** — 제출 시 `filled_price = limit` → PnL/사이징 연쇄 오류 (H-12, M-19).
5. **로컬 제어 API 무인증** — 두 서버 모두 CSRF/DNS-rebinding으로 `flatten` 도달 (M-1).
6. **설정 파서 분산** — `KR_ETF_UNIVERSE`를 파일/환경변수/CLI에서 제각기 파싱 → 불일치 (H-15, H-16).

---

## 8. 테스트 공백 (버그가 안 잡힌 이유)

| 공백 | 영향 |
|---|---|
| `manual_flatten` 다중 보유·cancel 실패·`r8_close_peak` 마이그레이션·`sc is None` 보유 포지션 테스트 없음 | H-1, H-4, M-13, L-11 미검출 |
| 연금 테스트가 `force_rebalance=True`만 사용 → `last_rebalance_month` 게이트를 한 번도 타지 않음 | **C-1이 테스트를 통과** |
| 분기 부분 승인·조회 실패·env 파서 불일치 미커버 | C-3, C-4, H-15 미검출 |
| 브로커 전송 실패/정합성 시나리오 없음 | C-2 미검출 |

기존 테스트 스위트는 happy path와 "승인 전 env 미변경" 불변식은 커버하지만, **실패 경로와 경계 조건**에 집중된 버그는 전무하다.

---

## 9. 권장 우선순위 로드맵

| 단계 | 항목 | 대상 |
|---|---|---|
| **1 (즉시)** | Critical 4건 수정 | C-1 연금 게이트, C-2 주문 정합성, C-3 분기 부분승인, C-4 데이터 실패 보고 |
| **2 (이번 주)** | fail-open 손절 스킵 + 단일 슬롯 pending_order | H-1, H-2, H-3, H-4 (양 트레이더) |
| **3 (이번 주)** | Windows 토큰 잠금 + 로컬 제어 API 인증 | H-5, H-6, M-1 |
| **4 (다음 스프린트)** | 토큰 갱신 잠금 설계 + 체결가 집계 | H-7, H-8, H-12 |
| **5 (다음 스프린트)** | 분기 설정 파서 통일 + 텔레그램 안정성 | H-13~H-16 |
| **6 (지속)** | 테스트 공백 보강 (실패 경로 중심) | §8 전체 |

---

## 10. 부록: 견고하게 확인된 부분 (고칠 필요 없음)

- `atomic_write_json`: mkstemp(대상 디렉토리) + fsync + `os.replace` + 실패시 unlink — 전 파일 정상
- 자격증명: 하드코딩 없음, `.env` gitignore, 토큰/시크릿 값 로그 미출력
- 0나눗셈/NaN 가드: 종가는 `> 0` 필터, bar-count 가드(`max(ma_n, 64)`) 적절
- KRX 새해 개장일 캘린더 산술: 1월 1일 요일/주말 조합 전부 정확
- D+2 결제대금: `prvs_rcdl_excc_amt` 우선 사용 + 주문후 `invalidate_balance_cache()` 정상
- ETF tick size: 2단 테이블이 KRX ETF 5원 단위 실거래와 일치(경험 검증)
- dry-run은 `USPaperBroker.place_order`가 항상 FILLED 반환 → pending 경로 미경유
- ER 스코어 가중치: `[1-w, 1+w] ⊆ [0.5, 1.5]` 범위, `blend_mom > 0`일 때만 적용
- `vol20 = max(0.08, ...)`, `_r8_vol_stop_multiplier` percent→decimal 변환, `stop_cooldown_dates` 프루닝 정상

---

*본 보고서는 읽기 전용 정적 검증 결과이며, 소스 코드는 수정하지 않았다. 최상위 치명 주장 3건(C-1, C-2, H-1 슬롯구조)은 직접 코드 재확인했다. 수정 진행 원하면 특정 항목 지정해 달라.*