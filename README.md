# Hearth — Ask your notes

<img src="ui/hearth.png" width="96" alt="Hearth" />

내 노트·문서(PDF, HWP, DOCX, XLSX…)에 묻는 AI. 노트 볼트 + 하이브리드 RAG 데스크톱 앱 (uv 기반 포터블 프로젝트)

마크다운(`.md`) 노트(Obsidian 문법 [[위키링크]]·#태그 지원)에 최적화된 **클라우드 실시간 동기화 + 하이브리드 LLM(Ollama & Cloud API)** RAG 애플리케이션입니다.

## 🚀 다른 컴퓨터 어디서든 1분 만에 실행하기 (`uv` 활용)

이 폴더(`Private RAG`)를 통째로 다른 컴퓨터나 클라우드 서버에 복사(또는 Git 클론)한 뒤 아래 스크립트만 실행하면 **Python 3.11 설치부터 `.venv` 가상환경 구성, 패키지 설치, 앱 실행까지 자동으로 완료**됩니다.

### 1. 데스크톱 앱 모드 실행 (`pywebview` UI + 백그라운드 동기화 서버)
* **Windows:** `run.bat` 더블클릭 또는 터미널에서 실행
  ```powershell
  cd "Private RAG"
  .\run.bat
  ```
* **Mac / Linux:**
  ```bash
  cd "Private RAG"
  chmod +x run.sh
  ./run.sh
  ```
* 또는 직접 `uv` 명령어 사용:
  ```bash
  uv sync
  uv run python start.py
  ```

---

### 2. 내 컴퓨터를 꺼도 24시간 동기화 & 모바일(안드로이드) 연동 모드
무료 클라우드 서버(Oracle Cloud 프리티어, Google Cloud Run, 개인 NAS 등)에 이 폴더를 올리고 아래처럼 **`--server-only` 옵션**으로 실행하면, 내 데스크톱 PC가 꺼져 있어도 24시간 Google Drive / OneDrive의 노트를 감지해 벡터 DB를 최신으로 유지합니다.

```bash
./run.sh --server-only --host 0.0.0.0 --port 8765
```
* 이 PC 밖에서 오는 요청은 짝지은 기기만 통과합니다 — 시작할 때 콘솔에 찍히는 연결 코드로 휴대폰에서 `http://<서버주소>:8765/m`을 열어 연결하세요.

### 📱 휴대폰에서 쓰기
데스크톱 Hearth → ⚙ 설정 → **📱 6. 휴대폰 연결**을 켜고 [연결 코드 만들기] → 휴대폰 카메라로 QR을 찍으면 끝입니다(같은 Wi-Fi 또는 Tailscale). 묻기·대화·문서 보기·메모/파일 보내기가 되고, 대화는 데스크톱과 같이 보입니다.

---

### 3. 실행 및 에러 로그 파일 위치 (`logs/`)
`run.bat` 또는 `start.py` 실행 시 터미널 창은 즉시 닫히며, 모든 실행 상태와 에러 내역은 프로젝트 폴더 내 `logs/` 디렉터리에 자동 기록됩니다.
* **전체 실행 로그:** `logs/app.log` (`uv sync` 패키지 동기화, 서버 기동 상태, 일반 동작 로그)
* **에러 전용 로그:** `logs/error.log` (런처 오류, 서버 예외, Python Traceback 등 에러만 별도 기록)
