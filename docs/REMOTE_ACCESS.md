# 외부 원격 접속 & 수정 명령 가이드 (macOS · Tailscale · SSH · `agy` · Hermes/Telegram)

이 문서는 외출 중 **스마트폰 또는 외부 노트북**에서 집/사무실 맥(`ahn-develop`)에 안전하게 접속해 **코드·전략 수정, 테스트, 재시작, 대시보드 확인**을 수행하는 하이브리드 구성 방법을 정리합니다.

---

## 전체 구성 요약 (하이브리드 2채널)

```text
[외부 스마트폰 / 노트북]
   ├── (A) 코드 수정·디버깅·대시보드 (주 채널)
   │        └── Tailscale (WireGuard 사설 VPN, 공인 포트 개방 없음)
   │              ├── SSH + tmux ──▶ agy (Antigravity CLI 대화형 수정/검증)
   │              └── tailscale serve ──▶ https://<mac>.<tailnet>.ts.net (127.0.0.1:8501 대시보드)
   │
   └── (B) 일상 운영 제어 + 간단한 수정 요청 (보조 채널)
            └── Telegram ──▶ Hermes Gateway
                  ├── stockbot 스킬: 보유종목/급등주 스캔/수동 매매/청산
                  └── ahn-dev 스킬: 격리 브랜치 수정 → pytest → diff 보고 → 승인 후 반영/롤백
```

---

## 1. 최초 1회 세팅 (맥에서 실행)

### 1-1. 도구 설치 및 Hermes 스킬 동기화
```bash
cd /Users/ahn/dev/ahn-develop
./scripts/setup_remote_macos.sh --install-deps
```
- `tmux`, `Tailscale.app` 설치 확인
- `hermes/stockbot/SKILL.md` 및 `hermes/ahn-dev/SKILL.md`를 `~/.hermes/skills/`에 자동 복사

### 1-2. Tailscale 로그인 및 사설 HTTPS 대시보드 연결
1. 맥에서 **Tailscale.app** 실행 후 로그인 (스마트폰/외부 노트북에도 동일 계정으로 Tailscale 앱 설치 및 로그인).
2. `stockbot` 웹 대시보드(`127.0.0.1:8501`)를 내 Tailnet 기기에서만 HTTPS로 열 수 있도록 연결:
   ```bash
   tailscale serve --bg http://127.0.0.1:8501
   tailscale serve status
   ```
   > **장점**: `stockbot`은 계속 `127.0.0.1:8501`에만 바인딩되므로 로컬 Hermes와 충돌하지 않고, 인터넷에 포트가 열리지 않습니다.

### 1-3. macOS SSH(원격 로그인) 활성화 & 키 인증 전용 설정
1. **시스템 설정 → 일반 → 공유 → 원격 로그인(Remote Login)** 켜기 (`다음 사용자만 허용`: 본인 계정만 지정).
2. 외부 노트북 또는 스마트폰 SSH 앱(**Termius** / **Blink**)에서 SSH 키를 생성해 맥의 `~/.ssh/authorized_keys`에 등록합니다.
3. 보안을 위해 비밀번호 로그인을 끄고 키 인증만 허용하는 것을 권장합니다:
   ```bash
   sudo tee /etc/ssh/sshd_config.d/99-key-only.conf >/dev/null <<'EOF'
   PasswordAuthentication no
   KbdInteractiveAuthentication no
   PubkeyAuthentication yes
   PermitRootLogin no
   EOF
   sudo launchctl kickstart -k system/com.openssh.sshd
   ```

### 1-4. 맥 절전 방지 (외부 접속 끊김 방지)
- 전원 어댑터 연결 상태에서 맥이 잠들지 않도록 설정합니다:
  ```bash
  # AC 전원 연결 시 시스템 절전 해제 (디스플레이만 꺼짐)
  sudo pmset -c sleep 0 disablesleep 0
  ```
- `stockbot` LaunchAgent는 이미 `caffeinate -i`와 함께 실행됩니다.

---

## 2. 채널 A 사용법: Tailscale + SSH + `tmux` + `agy`

외부 노트북 터미널 또는 스마트폰 SSH 앱(Termius)에서 아래 명령으로 접속합니다.

```bash
# 1) agy 원격 개발 세션 접속 (끊겨도 tmux 안에서 유지됨)
ssh ahn@<맥_Tailscale_IP> -t "/Users/ahn/dev/ahn-develop/scripts/remote_agy_macos.sh"

# 2) 일반 셸 창으로 접속
ssh ahn@<맥_Tailscale_IP> -t "/Users/ahn/dev/ahn-develop/scripts/remote_agy_macos.sh --shell"

# 3) 접속 상태·Tailscale IP·tmux·stockbot 헬스 확인
ssh ahn@<맥_Tailscale_IP> "/Users/ahn/dev/ahn-develop/scripts/remote_agy_macos.sh --status"
```

- **Termius(모바일) 팁**: 호스트 설정의 *Startup Snippet*에 `/Users/ahn/dev/ahn-develop/scripts/remote_agy_macos.sh`를 넣어두면 탭 한 번으로 `agy` 세션에 바로 재접속됩니다.
- **`tmux` 단축키**: 세션에서 나가기(작업은 유지) `Ctrl+b` → `d` / `agy`↔`shell` 창 전환 `Ctrl+b` → `n`

---

## 3. 채널 B 사용법: 텔레그램 + Hermes 안전 코드 수정 (`ahn-dev` 스킬)

Hermes Gateway가 실행 중이라면 (`hermes gateway status`), 텔레그램 채팅방에서 자연어로 코드·전략 수정을 지시할 수 있습니다.

### 2단계 승인 흐름 (실계좌 보호)
1. **수정 요청 (Phase 1 — 격리 브랜치 + 테스트)**
   - 예: *"급등주 스캐너 최소 거래량 기본값을 15만으로 올리고 테스트 돌려줘"*
   - Hermes가 자동으로 `./scripts/remote_dev_workflow.sh start <slug>`로 `remote/YYYYMMDD-HHMMSS-...` 브랜치를 만들고 수정 후 `verify`(`pytest` + diff 요약)를 실행해 텔레그램으로 보고합니다.
   - 이 시점에는 **`main`과 실행 중인 `stockbot`에 아무 영향이 없습니다.**
2. **승인 / 취소 / 롤백 (Phase 2)**
   - 반영만: `"승인"` 또는 `"반영해줘"` → `pytest` 재검증 → `pre-remote-*` 백업 태그 생성 → `main` 병합
   - 반영 + 재시작: `"반영 후 재시작해줘"` → 병합 후 `stockbot` 재시작 및 헬스체크
   - 취소: `"취소해줘"` → `remote/*` 브랜치 폐기 후 `main` 복귀
   - 롤백: `"롤백해줘"` → 직전 `pre-remote-*` 태그로 즉시 복구 + `pytest` 확인

### 내장 안전장치 (`scripts/remote_dev_workflow.sh`)
- **시크릿 파일 차단**: `.env`, `.kis_token_cache.json`, `*.key`, `*.pem` 등이 변경 목록에 포함되면 즉시 차단
- **테스트 게이트**: `.venv/bin/python -m pytest`가 100% 통과해야만 `main` 병합 허용
- **장중 재시작 보호**: 평일 KST **08:00~15:30** 사이에는 `--restart`가 자동 차단되며, 본인 명시 확인 후 `--force-market-hours`로만 재시작 가능
- **1-명령 롤백**: 모든 반영 직전에 `pre-remote-YYYYMMDD-HHMMSS` 태그를 자동 생성
