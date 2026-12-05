---
name: ahn-dev
description: Safely apply code, strategy, or configuration modifications to /Users/ahn/dev/ahn-develop via Telegram/CLI using isolated git branches, mandatory pytest verification, explicit user approval before merging to main, market-hours restart protection, and 1-command rollback.
---

# Safe Remote Code-Modification Skill (`ahn-develop`)

Use this skill whenever the user asks via Telegram or Hermes CLI to **modify code, adjust strategy/screener logic, fix a bug, add a feature, or roll back a change** in `/Users/ahn/dev/ahn-develop`.

> For operational trading queries/orders (`보유종목`, `급등주 스캔`, `매수/매도`, `청산`), use the `stockbot` skill instead.

## Repository & Helper Script
- Workspace root: `/Users/ahn/dev/ahn-develop`
- Mandatory workflow script: `./scripts/remote_dev_workflow.sh`

## Mandatory Safety Rules (NEVER violate)
1. **Never edit directly on `main`.** Always start an isolated branch first with `./scripts/remote_dev_workflow.sh start <slug>`.
2. **Never read, print, commit, or transmit secrets.** Do NOT display contents of `.env`, `.kis_token_cache.json`, SSH private keys, or API tokens in Telegram messages.
3. **Never apply (merge to `main`) or restart `stockbot` without explicit user approval** in the conversation.
4. **Always run `./scripts/remote_dev_workflow.sh verify` (`pytest`)** before asking the user for approval. If tests fail, fix them or report the failure clearly — never ask to apply broken code.
5. **Respect KRX/NXT market hours (Mon–Fri 08:00–15:30 KST).** Do NOT pass `--force-market-hours` unless the user explicitly acknowledges that restarting during trading hours is acceptable.

---

## Two-Phase Execution Flow

### Phase 1 — Draft, Edit & Verify (No `main` changes yet)
When the user requests a modification (e.g. `"최소 거래량 기준을 20만으로 올려줘"`, `"스캐너 버그 고쳐줘"`):

1. Check current repository status:
   ```bash
   cd /Users/ahn/dev/ahn-develop
   ./scripts/remote_dev_workflow.sh status
   ```
   - If the working tree is dirty or another `remote/*` branch is already active, stop and tell the user before touching anything.
2. Start an isolated branch:
   ```bash
   ./scripts/remote_dev_workflow.sh start <short-english-slug>
   ```
3. Make the requested code/test edits cleanly in `/Users/ahn/dev/ahn-develop`.
   - For complex multi-file changes, you may also inspect/edit carefully or advise the user to open an interactive `agy` session over Tailscale SSH (`./scripts/remote_agy_macos.sh`).
4. Verify with tests and diff summary:
   ```bash
   ./scripts/remote_dev_workflow.sh verify
   ```
5. Report concisely to the user in Korean and **WAIT for explicit approval**:
   - 브랜치명 (`remote/...`)
   - 변경된 파일 목록 및 핵심 diff 요약
   - `pytest` 결과 (통과/실패 개수)
   - `stockbot` 재시작 필요 여부 (장중 08:00~15:30 여부 포함)
   - 안내 문구: *"반영하시려면 `승인` (또는 `반영 후 재시작`), 취소하시려면 `취소`라고 답장해 주세요."*

---

### Phase 2 — Apply, Cancel, or Rollback (Only after explicit user reply)

- **User approves code merge only (`"승인"`, `"반영해줘"`)**:
  ```bash
  cd /Users/ahn/dev/ahn-develop
  ./scripts/remote_dev_workflow.sh apply --message "<concise commit message>"
  ```
- **User approves merge + restart (`"반영 후 재시작"`, `"적용하고 재시작해줘"`)**:
  ```bash
  cd /Users/ahn/dev/ahn-develop
  ./scripts/remote_dev_workflow.sh apply --message "<concise commit message>" --restart
  ```
  - If blocked by the KST 08:00–15:30 market-hours guard, tell the user that the merge succeeded on `main` and ask if they explicitly want to force-restart during market hours (`./scripts/remote_dev_workflow.sh restart --force-market-hours`).
- **User cancels (`"취소"`, `"버려줘"`)**:
  ```bash
  cd /Users/ahn/dev/ahn-develop
  ./scripts/remote_dev_workflow.sh abort
  ```
- **User requests rollback (`"롤백해줘"`, `"이전 버전으로 되돌려줘"`)**:
  ```bash
  cd /Users/ahn/dev/ahn-develop
  ./scripts/remote_dev_workflow.sh rollback
  ```
  (Add `--restart` only if the user also asks to restart `stockbot`.)

## Response Style
- Keep Telegram replies concise, structured with bullet points in Korean.
- Always state the current branch, `pytest` result, backup rollback tag (`pre-remote-*`) after `apply`, and whether `stockbot` is running (`UP`/`DOWN`).
