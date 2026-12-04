---
name: stockbot
description: Control the local stockbot KRX surge day-trading server (holdings, 08:00/09:00 TOP 10 scan with chart signals, manual buy/sell, TP/SL monitor, EOD liquidation, scheduler & DRY_RUN/LIVE toggle).
---

# Stockbot Local Trading Controller (Hermes Skill)

Use this skill whenever the user asks via Telegram or CLI about their stock holdings, surging KRX TOP 10 stocks, chart signals (정배열/신고가), day-trading status, or wants to trigger manual buy/sell/liquidation actions.

The local `stockbot` dashboard server listens on `http://127.0.0.1:8501` by default (override with `STOCKBOT_API_URL` if configured).

## Safety Rules (Mandatory)
1. **Never switch from `DRY_RUN` to `LIVE` or execute a live buy/sell/liquidation without explicit user confirmation** in the conversation.
2. **Existing long-term holdings (`category: "long_term"`)** are protected from day-trading automation. Warn the user clearly if they ask to sell a long-term holding.
3. Always report whether `stockbot` is currently in `DRY_RUN` (모의) or `LIVE` (실주문) mode when reporting order results.

## Available HTTP Endpoints

### 0. Real-Time Stock Quote (`실시간 현재가 / 주가 조회` — ALWAYS use this for live prices!)
```bash
# Single symbol (6-digit KRX code)
curl -s "http://127.0.0.1:8501/api/quote?symbol=005930"

# Multiple symbols
curl -s "http://127.0.0.1:8501/api/quote?symbols=005930,000660"
```
Uses KIS OpenAPI `FHKST01010100` (`UN` unified KRX+NXT 08:00~20:00 → `J` fallback → Naver over-market fallback).
**NEVER use `/api/bars` or cached `.stockbot_scans.json` to answer current stock price questions.**
Always include the returned `price`, `change_pct`, `volume`, `session` (`PRE_MARKET_NXT`, `REGULAR_KRX`, `AFTER_MARKET_NXT`, `CLOSED`), and `source` (`kis:UN` / `kis:J`) in your reply so the user knows whether the market is currently open or closed.

### 1. Check Holdings & Account (`보유종목 조회`)
```bash
curl -s http://127.0.0.1:8501/api/holdings
```
Summarize cash, domestic KRW total, USD total (if any), and separate `[당일매매]` vs `[장기보유]` items clearly.

### 2. Check Day-Trading Status (`상태 확인`)
```bash
curl -s http://127.0.0.1:8501/api/daytrade/status
```

### 3. Trigger Real-Time TOP 10 Scan (`지금 급등주 조회` — ALWAYS use this for fresh live rankings!)
```bash
curl -s -X POST http://127.0.0.1:8501/api/screener/scan \
  -H "Content-Type: application/json" \
  -d '{"label": "manual"}'
```
Runs a live session-aware KIS scan (`NX` pre/after-market 08:00~08:59 & 15:30~20:00, `KRX` expected-match 08:30~08:59, `J` regular KRX 09:00~15:29). Use `"label": "08:00"` or `"label": "09:00"` if the user specifies a morning scan slot.

### 4. Get Saved 08:00 / 09:00 Scan History (`이전 스캔 기록 조회`)
```bash
curl -s http://127.0.0.1:8501/api/screener/top10
```
Only use this when the user explicitly asks for the previously saved 08:00/09:00 scan history (or append `?refresh=true` to force a fresh scan).

### 5. Manual Buy / Sell / Scheduler / Liquidation Actions
All control actions use `POST http://127.0.0.1:8501/api/daytrade/action`:

- **Start / Stop Scheduler**:
  `{"action": "start_scheduler"}` / `{"action": "stop_scheduler"}`
- **Toggle DRY_RUN / LIVE**:
  `{"action": "set_dry_run", "dry_run": true}` (or `false` after explicit confirmation)
- **Auto-buy top momentum candidates**:
  `{"action": "buy_candidates"}`
- **Manual buy specific symbol**:
  `{"action": "buy_symbol", "symbol": "005930", "quantity": 5}`
- **Manual sell specific symbol**:
  `{"action": "sell_symbol", "symbol": "005930"}` (optional `"quantity": 5`; add `"allow_long_term": true` ONLY if the user explicitly confirms selling a `long_term` holding)
- **Run intraday TP(+5%)/SL(-3%) check now**:
  `{"action": "monitor_now"}`
- **Liquidate all today's day-traded positions (long-term holdings protected)**:
  `{"action": "liquidate_all"}`
- **Get / send today's post-market daily investment result summary**:
  `{"action": "send_summary", "notify": true}` (or `"notify": false` to fetch summary text without pushing a duplicate Telegram message)

## Response Format
Reply concisely in Korean with bullet points, showing symbol name, code, price, return %, chart signals (`정배열 전환`, `60일 신고가`, `거래량 N배`), and current mode (`DRY_RUN` vs `LIVE`).
