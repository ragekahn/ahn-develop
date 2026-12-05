# ahn-develop (macOS / Cross-Platform)

Unified Python workspace containing:
1. **`stockbot`** — KRX surge day-trading engine, technical analysis, KIS & Toss Invest brokers, zero-dependency web dashboard (`http://127.0.0.1:8501`), Telegram notifier/bot, and Hermes Agent skill.
2. **`llm_app`** — Minimal unified chat client supporting **OpenAI**, **Anthropic**, and local **Ollama**.
3. **`ego_agent.py`** — Local AI browser-automation agent using Ollama + `ego-browser`.

## Requirements
- macOS / Linux / Windows with Python **3.10+** (macOS Apple Silicon & Intel supported; `uv` recommended if installed)

## Quick Start (macOS)

```bash
# 1. Create .venv, install dependencies, copy .env.example -> .env, and run tests
./scripts/setup_macos.sh

# 2. Edit .env with your API keys (KIS / Toss Invest / Telegram / OpenAI / Anthropic)
```

> Manual setup (macOS / Linux):
> ```bash
> python3 -m venv .venv
> source .venv/bin/activate
> pip install -r requirements.txt
> cp .env.example .env
> ```

## Running on macOS

### 1. Stockbot Web Dashboard (with macOS `caffeinate -i` sleep prevention)
```bash
# Mock / DRY_RUN mode (safe default)
./scripts/run_dashboard_macos.sh --broker kis --auto-start

# Live orders (only after verifying DRY_RUN)
./scripts/run_dashboard_macos.sh --broker kis --auto-start --live
```
Open `http://127.0.0.1:8501` in your browser.

### 2. Stockbot Background Service (`launchd` LaunchAgent)
```bash
# Register and start on login
./scripts/install_launchagent_macos.sh --broker kis

# Stop and remove
./scripts/install_launchagent_macos.sh --uninstall
```

### 3. Stockbot CLI
```bash
.venv/bin/python main_trading.py --mode holdings --broker kis
.venv/bin/python main_trading.py --mode scan
.venv/bin/python main_trading.py --mode scan --require-tech
./scripts/run_daytrade_macos.sh --broker kis
```

### 4. Unified LLM Client (`llm_app`)
```bash
.venv/bin/python main.py
.venv/bin/python main.py "Explain RAG in 2 sentences"
```

### 5. Local Browser Agent (`ego_agent.py`)
```bash
# Auto-detects ego-browser from PATH / ~/.local/share/ego / /Applications,
# or override via EGO_BROWSER and EGO_AGENT_DIR in .env
.venv/bin/python ego_agent.py "go to example.com"
```

## Tests
```bash
.venv/bin/python -m pytest
```

## Documentation
- Trading & screener rules: [`docs/TRADING_RULES.md`](docs/TRADING_RULES.md)
- macOS · KIS · Hermes · Telegram guide: [`docs/HERMES_TELEGRAM.md`](docs/HERMES_TELEGRAM.md)
- Remote access & safe remote editing (Tailscale + SSH + `agy` + Hermes): [`docs/REMOTE_ACCESS.md`](docs/REMOTE_ACCESS.md)
- macOS handoff checklist: [`docs/WORKLOG_MACOS_HANDOFF.md`](docs/WORKLOG_MACOS_HANDOFF.md)
- Hermes Agent skills: [`hermes/stockbot/SKILL.md`](hermes/stockbot/SKILL.md), [`hermes/ahn-dev/SKILL.md`](hermes/ahn-dev/SKILL.md)
