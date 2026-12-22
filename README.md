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

---

## 🧪 찾기 평가와 LangGraph 판 (브랜치 `feat/langgraph-rag`)

찾기·답하기 엔진이 둘입니다. 기본은 지금까지의 **classic**(`rag_engine.py`)이고, **graph**(`graph_rag/`)는 같은 일을 LangGraph 단계로 나눈 판입니다.
같은 시험지로 둘을 재서 견줍니다. LangGraph 판을 붙이기 전 상태는 태그 `v-classic-before-graph`입니다.

평가는 앱이 쓰는 볼트·색인·AI 설정(`data/`)을 그대로 읽으므로 **그 볼트가 있는 PC에서, 앱을 끄고** 돌립니다.

```powershell
git fetch
git switch feat/langgraph-rag
```

### 1. 정답(gold) 채우기 — `eval/questions.json`
문항마다 `gold`에 정답 문서 **경로의 일부**를 적습니다. 여럿이면 하나만 맞아도 정답입니다. 대소문자·`\`와 `/`는 가리지 않습니다.
```json
"gold": ["대항해시대 전시안내", "박물관/대항해 패널원고"]
```
* `gold`가 빈 문항은 건너뛰고 몇 개인지 알려 줍니다. `no_answer`는 점수에 넣지 않습니다.
* 오타 확인(AI를 부르지 않음): gold마다 색인의 어떤 문서와 맞는지 보여 줍니다. 너무 많은 문서와 맞으면 더 길게 적으세요.
  ```powershell
  uv run python eval/run_eval.py --check
  ```

### 2. classic 점수 먼저 재기
```powershell
uv run python eval/run_eval.py
```
Hit@1·Hit@4·MRR·질문당 시간·AI 호출 수가 화면과 `eval/results/classic-날짜-시각.csv`에 남습니다(문항마다 3회 평균, `--runs`로 바꿈).
* 순위는 답에 붙는 출처 목록의 자리입니다. 같은 문서의 조각이 둘이면 자리도 둘을 차지합니다.
* "AI 호출 n번이 실패"가 나오면 그 단계 없이 찾은 점수이므로 다시 재세요(요청 한도 초과 등).
* CSV에는 질문과 볼트의 문서 경로가 들어 있습니다. 기록으로 커밋해도 되는지 보고 올리세요.

### 3. graph 점수 재고 비교표 만들기
```powershell
uv run --extra graph python eval/run_eval.py --engine graph
uv run python eval/compare.py --out eval/results/비교.md
```
가장 최근의 classic·graph 결과를 견줍니다. 질문·gold·색인·AI·횟수가 서로 다르면 표 위에 경고가 붙습니다.
graph는 classic과 같은 규칙으로 찾으므로 점수가 **같게 나오는 것이 정상**입니다(AI의 순위 매기기가 매번 조금 달라 생기는 차이만).

### 앱에서 graph로 쓰기
1. 앱을 끄고 `data/settings.json`에 `"engine": "graph"`를 넣습니다(되돌릴 때는 `"classic"`).
2. `run.bat`(또는 `./run.sh`)으로 켭니다. 이 설정이면 LangGraph 패키지도 같이 깝니다.

💡 아이디어 발굴은 graph로 켜도 classic으로 돕니다. 패키지가 없으면 답 대신 설치 안내가 나옵니다.

### 구조
```
guard → rewrite → gather → library ┬→ plan → split_search → finalize
                                   └→ score → [rerank] → [약하면 retry 한 번] → finalize → generate
```
* `graph_rag/nodes.py` 단계마다 함수 하나 · `graph.py` 잇는 길과 바깥에서 부르는 함수 · `state.py` 상태와 부품의 모양 · `lc.py` Hearth의 AI 연결을 LangChain 모델로
* 부품 갈아끼우기: 자료 소스(`Source`)·판단(`Judge`)·답 모델(`chat_model`)은 `graph.make_context()`에서 고르고, 단계 하나는 `build_graph(rerank=내_함수)`로 바꿉니다.
* classic의 `retrieve()`나 그래프를 고치면 둘이 같은 결과를 내는지 확인하세요(볼트·AI를 쓰지 않음, 약 15초):
  ```powershell
  uv run --extra graph python tests/test_graph_parity.py
  ```
