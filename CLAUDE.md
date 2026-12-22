# Hearth (폴더 이름은 Private RAG)

앱 이름은 **Hearth**(2026-10-27, 사용자 선택). 아이콘은 `ui/hearth.svg`(원본) → `ui/hearth.png`·`hearth.ico`(창·작업 표시줄, `webview.start(icon=)` + 작업 표시줄 앱 ID).
아이콘을 고치면 SVG를 고친 뒤 PNG·ICO를 다시 만든다(resvg-py + Pillow, 앱 실행에는 필요 없음).
**자격 증명 관리자 서비스 이름 `private-rag`와 pyproject 패키지 이름은 바꾸지 않는다** — 바꾸면 저장한 키를 다시 넣어야 하고 .venv를 새로 만든다.

저장소: 비공개 https://github.com/inpusanstation-code/hearth (main). 작성자는 저장소 안에서만 `Dan <inpusanstation@gmail.com>`(다른 앱과 같음, PC에 전역 git 설정 없음).
"올려" = 커밋(한국어 메시지) + 푸시. `data/`·`logs/`는 .gitignore — 키·볼트·대화가 올라가지 않는다.

내 Obsidian 볼트·문서(PDF, HWP, DOCX, XLSX, EPUB 등)를 ChromaDB에 색인하고, 질문하면 관련 노트를 찾아 AI가 답하는 데스크톱 앱.
상위 폴더 `CLAUDE.md`(새 앱 인수인계서)를 따르고, 이 문서가 그보다 우선한다.

## 구조 (스타터 키트와 다른 점)
- 스타터 키트는 pywebview `js_api`지만, 이 앱은 **FastAPI 서버 + pywebview가 그 주소를 띄우는 구조**다
  (`start.py` → 백그라운드 uvicorn → `webview.create_window(url=...)`). `--server-only`로 창 없이 서버만 띄울 수 있다(나중에 모바일 연동용).
  그래서 화면 ↔ 서버는 `fetch('/api/...')`이고, 스타터 키트의 `_js` 줄 대신 **스트리밍은 NDJSON 응답**(`/api/chat/stream`)으로 한다.
- 화면은 `ui/index.html` 한 파일(Tailwind CDN + Google Fonts). 인터넷이 없으면 스타일이 빠진다 — 오프라인 대응은 아직 안 함.

## 스타터 키트에서 들여온 것 (2026-10-27)
- `llm.py`: 키트 판 그대로(APP_TITLE만 바꿈). 공급자 5종, 붐빔 재시도 `wait_state()/wait_cancel()`, `stream()`, Ollama 다중 주소.
  `config.AppSettings.llm_config()`가 이 앱의 설정 이름(`ollama_base_url`, `openai_base_url` …)을 키트 이름으로 바꿔 넘긴다.
- `keystore.py`: 서비스 이름 `private-rag`. 키 이름은 **설정 항목 이름과 같다**(`openai_api_key`, `gemini_api_key`, `anthropic_api_key`,
  `openrouter_api_key`, `gdrive_api_key`, `onedrive_access_token`). `load_settings()`가 읽어 끼워 넣고, `save_settings()`는 빼고 쓴다.
  `/api/status`·`/api/settings` 응답은 `public_dump()`(키 없음) — 화면은 `keys` 상태(…끝 4자리)만 받는다.
- `webview2.py`, `run.bat`의 WebView2 확인(ASCII + CRLF 유지), `prompts.py`(VERSION, RAG·문서 분석 프롬프트).

## 설치·첫 실행 (2026-10-28, "다른 PC에 새로 깔면 다 먹통" 수정)
- `run.bat`은 uv만 확인(없으면 설치, 영어 안내)하고 `uv run --no-project --python 3.11 hearth_setup.py`를 부른다.
  `hearth_setup.py`(표준 라이브러리만)가 [1/4] uv sync(진행 막대 그대로) → [2/4] 검색 모델 → [3/4] WebView2 → [4/4] `pythonw start.py` 실행을
  단계 번호·걸린 시간과 함께 보여 주고 `logs/install.log`에 남긴다. 예전엔 출력을 전부 로그로 보내 빈 검은 창만 몇 분씩 보였다.
- 검색 모델(Chroma 기본 all-MiniLM-L6-v2, 79MB): Chroma가 첫 색인 때 **몰래** 받으며 색인·검색·대화를 다 멈췄다(느린 회선에서 1시간+).
  `model_setup.py`가 공식 S3에서 이어 받기·재시도·sha256 확인·프로세스 간 잠금(`.hearth_download.lock`)으로 받는다(Hugging Face 판은 파일이 달라 쓰지 않음).
  앱에서도 없으면 뒤에서 받고(`start_background_download`), 그동안 문서 목록은 바로 보이고 검색은 "⏳ 내려받는 중 n%"로 즉시 답한다.
  다 받으면 `ON_READY` → 색인 자동 시작. 그동안 들어온 파일은 mtime을 빼 두어 나중에 다시 색인(`server._apply_events`).
- 색인은 늘 뒤에서(`request_sync`): 설정 저장·동기화 버튼이 색인이 끝날 때까지 붙잡혀 "진행 중"에서 멈추던 문제. 진행은 상태 줄 `#workStatus`
  (`pollStatus`: 일하는 중 1.5초, 평소 5초, `/api/status`의 `model`·`sync.total_files/pending_files/syncing`). 일이 끝나거나 문서 수가 바뀌면 목록을 다시 받는다.
- `start.py`: 창(준비 화면)을 먼저 띄우고 서버는 뒤에서, 이미 같은 포트에 Hearth가 있으면 그 서버에 창만 연다. 창을 닫으면 `os._exit(0)` —
  APScheduler 작업 스레드가 보이지 않는 프로세스로 남아 다음 실행과 같은 DB를 붙잡던 문제("한참 안 되다가 다시 됨").
- 새 PC 시험: 작업 폴더 복사본 + 빈 HOME(`USERPROFILE`/`HOME`을 빈 폴더로)으로 `hearth_setup.py --server-only --port 88xx`.
  설정 API(`POST /api/settings`)는 **설정 전체**를 받는다 — 시험할 때 한 칸만 보내면 나머지(볼트 경로 등)가 기본값으로 돌아간다.

## 새 PC에서 문서가 안 열리던 문제 (2026-10-29)
- 원인: 새 PC엔 추출 캐시(`data/extracted_cache`)가 없어 백그라운드 색인이 PDF·HWP 수백 개의 글을 처음 뽑는다. 글 뽑기(pypdf 등)는 순수 파이썬이라
  GIL을 붙잡아 문서 열기·상태 확인·창 닫기가 줄줄이 기다렸고, 문서 열기는 그 문서를 그 자리에서 임베딩까지 한 뒤에야 보여 줬다(문서 하나 5~10초+, 느린 PC면 수십 초).
  사용자 PC는 캐시가 있어 잘 됐다 — **새 PC 시험은 늘 빈 data로**.
- **글 뽑기는 별도 프로세스**(`extract_worker.py`, `sync_manager.read_doc`): stdin/stdout 한 줄 JSON, 문서 열기(fg, 120초)와 색인(bg, 300초)을 나눔,
  시간 초과면 그 프로세스만 죽이고 다음에 새로. 앱이 꺼지면 stdin이 닫혀 스스로 끝난다(창 닫고 2.4초에 모두 종료 확인). 가벼운 글 파일(`CHEAP`)·이미 뽑은 문서는 바로 읽는다.
  pythonw에서 띄울 땐 같은 폴더의 python.exe + CREATE_NO_WINDOW.
- 문서 열기(`/api/notes/detail`)는 색인을 기다리지 않는다: 글만 보여 주고 `sync_manager.priority`(대기열 맨 앞)에 넣어 `request_sync`. 청크 칸엔 "⏳ 아직 색인 전".
  0.25초 넘으면 노트 화면에 "문서를 읽는 중…"(`showNoteLoading`). 새 PC에서 처음 여는 문서 0.4~3.4초(PDF는 글 뽑기 시간).
- `list_local_notes`는 10초 기억(`_notes_cache`, 쓰기·지우기·색인 뒤 비움) — 문서 열 때마다 600여 개 파일을 다시 훑었다(0.5~2.7초).
- 색인 묶음 사이 2초 쉼 → 0.3초. 임베딩(onnxruntime)은 CPU 코어 절반만(`intra_op_num_threads`) — 색인 중에도 화면이 굼뜨지 않게.
- 진행 표시: 탭 줄 오른쪽 `#topWorkPill`(색인 n/N · 남은 시간(최근 2분 속도) · 문서 여는 중), 리본 동기화 아이콘이 돈다. `/api/status`의 `work`(indexing_file, opening_file).

## 문서 읽기·조각 나누기 (2026-10-29, CHUNKER 2)
- PDF는 **pypdfium2**(C, 크롬 PDF 엔진)로 읽는다 — pypdf보다 수 배~수십 배 빠름(930쪽 사전 50쪽 28.7초 → 1초), 못 열면 pypdf로.
  **한도 없음**(2026-10-30, 사용자: "길다고 일부만 색인하면 RAG 의미가 없다"): PDF 쪽·글자 수, XLSX 행, 파일당 조각 수, 모든 형식의 30만 자 자르기(`_clean_extracted_text`)를 없앴다.
  남긴 것: 1.5MB 넘는 코드·한 줄이 아주 긴(minified) 코드(생성물), 알 수 없는 바이너리 형식의 글자 훑기. 추출 캐시 한 파일 한도 2MB → 64MB(`CACHE_MAX_BYTES`, 넘으면 매번 다시 뽑았다).
  예전 한도로 잘린 추출본(`_TRUNCATED_MARKS` 표시가 있음)은 캐시를 버리고 다시 뽑는다. XLSX는 추출 판 3.
  추출 캐시에 형식별 판(`EXTRACT_VERSION`): 방식·한도를 바꾼 형식은 예전 캐시를 다시 뽑는다.
- 조각 나누기(`note_parser`): 800자 기계 자르기 → **문단·문장 경계, 검색 모델 토큰 수로 잰다**. 문서마다 조각 머리([태그]·[문서|섹션]) 몫을 빼고
  256토큰 안에 들게(`_budget`). 예전엔 조각의 96%가 256토큰을 넘어 뒷부분이 임베딩에서 잘렸다 → 0.3%. 경계는 앞 조각의 마지막 문장(60토큰 이내)부터.
  PDF는 `## [페이지 n / N]`을 이어 한 흐름으로(문장이 안 끝난 쪽은 문단을 이어 붙임), 쪽마다 되풀이되는 머리말·꼬리말·쪽 번호 줄을 빼고, 조각 머리 = "페이지 a–b".
  짧은 조각(70토큰 미만)은 이웃과 합친다. 토크나이저가 없으면(한국어 모델 안 받음) 글자 수로 어림.
- 판을 바꾸면(`CHUNKER_VERSION`, 지금 4) `embed_signature`(…`|chunk4`)가 달라져 다음 색인이 한 번 전체 재색인한다.

## 색인 속도 (2026-10-30, "색인이 너무 오래 걸린다")
- 잰 것: 임베딩이 거의 전부다. 이 PC(12코어)에서 e5 초당 약 30조각, MiniLM(`local`) 약 23 — 스레드 4→10, 묶음 8→32, 세션 여러 개 병렬 모두 27~32로 같다(CPU 한계).
  그래서 모델을 빠르게 하는 대신 **같은 일을 다시 하지 않는다**:
- **임베딩 캐시** `embed_cache.py`(`data/embed_cache.sqlite`, 열쇠 sha1(임베딩 이름+조각 글), float32, 40만 개 넘으면 오래 안 쓴 것부터): `rag_engine._embed_passages`가
  캐시에 있는 건 꺼내고 없는 것만 계산. `local`도 ChromaDB 안이 아니라 직접(`_default_passage_embeddings`, 같은 모델) 계산해 넘긴다(그래야 캐시에 남는다).
  색인의 벡터를 캐시로 옮기기(`_harvest_to_cache`): 전체 재색인 전(`reset_collection`)·문서를 다시 색인하기 전(그 file_id) — 지금 설정과 같은 임베딩으로 만든 색인일 때만.
  → 조각 나누기 판을 올려도·문서를 고쳐도 글이 같은 조각은 계산하지 않는다. 복사본 문서도.
- **미리 읽기 — 여러 프로세스가 동시에**(2026-11-20, 사용자: "병렬로 읽게" — 1만 9천 문서 색인에서 글 뽑기가 한 프로세스씩이라 CPU 28%·GPU는 거의 놀았다):
  `pf_workers` = CPU 코어 절반(최대 `PF_MAX` 4 — 하나에 100~200MB) 개의 추출 프로세스가 큐(`_pf_queue`)에서 하나씩 가져가 추출 캐시에 둔다(`_prefetch`·`_pf_run`).
  묶음을 읽기 **전에** 이번 묶음 + 다음 max(20, 프로세스×6)개를 맡긴다 → 아래 순서대로 읽기는 다 뽑힌 것을 바로 가져가고, 맡긴 문서는 두 번 뽑지 않고 기다린다(`_pf_todo`).
  색인할 게 없고 60초 쉬면 미리 읽기 프로세스를 끝낸다(`_pf_idle_cleanup`). 시험(4코어 → 2개, DOCX 48개 글 뽑기만): 7.6초 → 4.0초.
- **임베딩 말고 남은 몫**(2026-11-20, 사용자: "rust로 어떻게 안 될까" — 재 보니 언어 문제가 아니었다. 임베딩을 '무한히 빠르게' 흉내 내고 잼):
  ① **ChromaDB를 문서마다 부름**: 문서 하나에 get·delete·upsert·count 4~5번, 부를 때마다 드는 몫이 커서 색인이 커질수록 upsert 하나가 40 → 440ms
  (조각 몇 개짜리라도). → `apply_sync_events`가 묶음 전체를 get 1·delete 1(`$in`)·upsert 1(`UPSERT_ROWS` 4천 개씩)·count 1, 키워드 색인도 트랜잭션 하나(`keyword_index.replace_files`).
  ② **묶음(10개)마다 볼트 전체를 다시 훑음**(rglob + stat + 추출 캐시 확인): 1만 9천 문서면 1,900번. → 훑기 결과를 20초 다시 쓴다(`cloud_sync._scan`, `SCAN_REUSE_SEC`) —
  그동안 새로 생긴·바뀐 파일은 다음 훑기에서, **다시 쓴 결과로는 지우기를 판단하지 않는다**(그사이 앱이 만든 파일을 지운 줄로 볼 수 있어서).
  잰 값(합성 md 300개): 86초 → 11.7초, 6천 개의 처음 1천 개 345초 → 35초. 증분(고침·지움·새 파일·훑기 재사용 중 앱 저장) 시험 통과.
  ③ **키워드 색인 지우기가 표 전체를 훑음**: fid가 FTS5에서 UNINDEXED라 `DELETE … WHERE fid = ?`가 늘 전체 훑기(6천 문서에 89초, 색인이 클수록 더) →
  곁 표 `kmap(rid → fid)`(색인 있음)로 그 문서 줄만 rowid로 지운다. 넣을 때 rowid를 직접 정해 맞춘다(`_insert`). 예전 색인은 열 때 한 번 채운다(info 'kmap').
  ④ **색인 기록**(sync_state.json, 문서마다 수정 시각)을 묶음마다 들여쓰기로 통째로(6천 문서에 10초) → 색인 중엔 5초에 한 번(`STATE_SAVE_SEC`, 다 끝나면 바로), 들여쓰기 없이, 임시 파일 → 바꿔 넣기.
  6천 문서(3만 2천 조각, 임베딩 제외): ①② 뒤 414.6초 — ChromaDB 저장 265초(조각 하나 약 8ms, ChromaDB 자체 몫이라 묶음을 키워도 안 줄어듦 — 이제 GPU 임베딩보다 길다), 키워드 107초, 훑기·읽기 28초, 기록 10초.
  ③④ 뒤 **320.8초**: ChromaDB 268초(84%) · 키워드 21.6초(대부분 낱말 나누기 `normalize`, 지우기 몫은 사라짐) · 훑기·읽기 17초 · 기록 저장은 상위에서 빠짐. 남은 큰 몫은 ChromaDB 자체.
  ⑤ **조각 글을 ChromaDB 밖에** `chunk_store.py`(`data/chroma_db/chunks.sqlite`, id → 글·clean_snippet): ChromaDB는 넣은 글마다 자기 전문 검색 색인을 만드는데
  Hearth는 쓰지 않는다(`where_document` 없음 — 키워드는 keyword_index). 잰 값(조각 2만 개 위에): 글+메타 6.36ms/조각 · 글 없이 2.55 · 글 없이 + clean_snippet 뺌 **1.12** · 벡터만 0.61
  (HNSW ef_construction·M·sync_threshold는 바꿔도 그대로 — 벡터 몫은 작다). `StoredCollection`이 컬렉션을 감싸 upsert/add 때 글·clean_snippet을 빼서 저장하고
  get/query 때 다시 채운다 → rag_engine 호출은 그대로. 벡터 없이 넣는 길(임베딩 실패 → ChromaDB가 계산)은 예전처럼 글째로.
  **예전 색인은 다시 색인하지 않는다**: 저장소에 없는 조각은 ChromaDB에서 글을 읽는다(고친 문서부터 차차 옮겨짐). `reset_collection`이 저장소도 비운다.
  시험: 예전 코드·새 코드로 같은 볼트 → 모든 조각 글·메타·문서 조각 목록·query 결과 같음, 예전 색인을 새 코드로 읽어도 같음, 올라온 뒤 고침·지움도 맞음. 색인 폴더 32MB → 19MB.
  6천 문서 **94.3초**(ChromaDB 44초 · 키워드 21.6초(낱말 나누기) · 훑기·읽기 10.6초). 처음(①~⑤ 전)은 처음 1천 개에만 345초였다.
  ⑥ 키워드 낱말 나누기(`keyword_index.normalize`): 같은 낱말이 수없이 되풀이되니 낱말마다 결과를 기억(`_tok_cache`, 30만 개 넘으면 비움) — 결과 같음(글 920만 자, 코드·전각·특수 문자 포함 비교).
  16.4초 → 2.0초, 6천 문서 **76.1초**(ChromaDB 42초 · 키워드 6.9초 · 훑기·읽기 9.8초).
  ⑦ **ChromaDB를 뺌 → `vector_store.py`**(`data/chroma_db/hearth_vectors.sqlite`, 표 하나: id·fid·rel·meta JSON·vec float32·doc — 폴더 이름은 예전 그대로).
  검색은 이미 Hearth가 직접(정확 비교 `_exact_candidates` + 키워드)이라 ChromaDB는 넣고 꺼내는 곳뿐이었는데 글을 뺀 뒤에도 조각 하나 1.1ms(HNSW 그래프·메타 색인·로그).
  `VectorStore`가 컬렉션과 같은 모양(upsert/add·get(ids·where·limit·offset·include)·delete·count·query — where는 값·$eq·$ne·$in·$nin·$and·$or, 결과 순서 = 넣은 순서,
  벡터 없이 넣거나 글로 찾으면 ChromaDB 기본 모델(MiniLM)로 계산, 차원이 다르면 'dimension' 오류 → rag_engine이 비우고 다시) — rag_engine 호출은 그대로.
  **예전 색인은 처음 켤 때 한 번 옮긴다**(`migrate_from_chroma`, info 'migrated' — ChromaDB에 글이 있던 판·chunk_store 판 모두, 벡터 그대로라 다시 임베딩 안 함).
  못 옮기면 빈 저장소 + 색인 기록을 'migration-failed'로 → 다음 색인이 전체 재색인. 예전 ChromaDB 파일(chroma.sqlite3·HNSW 폴더)은 지우지 않는다(되돌아가도 쓰게 — 자리가 아까우면 나중에 지워도 됨).
  chromadb 패키지는 남긴다(기본 임베딩 `local`·옮기기). `chunk_store.py`는 옮기기에서만 쓴다.
  시험: 예전 코드(두 판)·새 코드로 같은 볼트 → 조각 글·메타·문서 조각 목록·query 같음, 두 판 모두 옮긴 뒤 같음·벡터 비트까지 같음, where·차원·같은 id 다시 넣기 등 14가지, 증분, API(상태·문서·연관 문서·모바일 내보내기).
  6천 문서 **25.5초**(저장 42초 → 2.6초 · 남은 건 조각 나누기 6.7초 · 키워드 6.5초 · 훑기·읽기 8.4초), 검색 준비(벡터 전체 읽기) 3만 2천 조각 0.57초. 색인 폴더 19MB → 16MB.
  ⑧ **조각 나누기의 토큰 재기**(`note_parser`): 실제 PC엔 e5 토크나이저가 있어 문단·문장·자른 조각마다 `encode`를 하나씩(문서 하나에 수백 번) — 시간의 99%.
  → 단계마다(문단 → 문장 → 잘게) 묶어서 `encode_batch_fast`(여러 코어, 없으면 encode_batch)로 먼저 재고(`_prefetch_costs`), 글 → 토큰 수를 기억(`_cost_memo`, 5만 개, 묶음마다 비움),
  색인 묶음 전체 문단을 한 번에(`prefetch_docs`, `apply_sync_events` 처음). 나누는 규칙은 그대로라 조각이 예전과 같다(글 855만 자 3만 2천 조각, 토크나이저 있을 때·없을 때 모두 비교).
  글 855만 자 14.3초 → 5.4초. 6천 문서(토크나이저 있음) 조각 나누기 25.4초 → 8.4초, 색인 전체 47.2초 → **35.1초**(위 ⑦의 25.5초는 토크나이저 없이 잰 값 — 조각 수도 다르다).
  ⑫ **묶음 전체를 단계로**(`note_parser.parse_many(docs)`, `parse_markdown`은 그 한 개짜리): 문서마다 재면 토크나이저를 작은 묶음으로 수천 번(글 하나에 1개씩 459µs · 16개씩 175µs · 큰 묶음 약 60µs).
  → ① 모든 문서의 조각 머리 → 문서마다 예산 ② 모든 구역의 문단 + 그 예산을 넘는 문단의 문장(`_prefetch_sections`) ③ 문서마다 조각 구간 ④ 합치기 전 모든 조각 → 문서마다 짧은 조각 합치기·조각 만들기(`_build_chunks`).
  `apply_sync_events`는 `new_batch()` 뒤 `parse_many` 한 번. 문단 나누기(`_paragraphs`)는 예전 정규식(글자마다 앞보기) 대신 '빈 줄 구분(앞이 공백 아닌 글자)' 자르기 — 2.4배,
  예전 정규식의 버릇(글자 하나짜리 문단은 다음 문단과 붙음)까지 같게(무작위 40만 가지 비교). 시험해 본 것: 낱말마다 토큰 수 기억(끝 공백에서 1개 차이) ·
  토크나이저의 정규화+미리 나누기로 조각마다 기억(정확하지만 파이썬 반복이 더 느림) — 둘 다 버림.
  조각 예전과 같음(토크나이저 있을 때·없을 때·하나씩 부를 때). 글 855만 자 5.08초 → 4.26초(남은 건 거의 토크나이저 자체), 6천 문서 24.9초 → **20.1초**.
  ⑮ **합치기 전 다시 재기를 거의 없앰**: 짧은 조각 합치기(`_merge_small`)는 '70토큰보다 짧은가'만 알면 되는데 모든 조각을 다시 쟀다(글 전체를 토큰으로 한 번 더).
  조각의 토큰 수 = 그 조각 단위(문단·문장)들의 토큰 합이었다(조각 3만 600개 모두 차이 0) → `_chunk_spans`가 (시작, 끝, 단위 합, 단위 수)를 주고,
  어림이 `MIN_TOKENS + 3×단위 수 + 3` 이상이면 재지 않고 '짧지 않음'(`_maybe_small` — 단위 경계 빈칸이 다르게 묶이는 드문 글도 이 여유 안), 가까운 조각과 그 앞뒤만 한 번에 잰다(약 5.6%).
  합쳐 글이 바뀐 조각은 어림을 쓰지 않고 잰다. 조각 예전과 같음(말뭉치·토크나이저 없음·하나씩, 까다로운 무작위 문서 400개(전각·nbsp·탭·\r 빈칸, 아주 긴 문장, 짧은 문단) 1만 2천 조각).
  글 855만 자 4.26초 → **3.1초**(토크나이저 없으면 2.21 → 1.45초), 실제 색인 작업 6천 문서 15.8 → 15.1초.
  ⑨ **묶음마다 볼트 전체 목록 다시 만들기**: ②로 훑기는 다시 썼지만 묶음(10개)마다 기록 복사·대기 목록·정렬을 볼트 전체로 다시 해 문서 수의 제곱으로 늘었다
  (6천 문서: 정렬 열쇠 180만 번). → 새로 훑을 때 대기 문서를 정렬해 두고(`_queue`) 다음 묶음은 그 자리부터(`_next_from_queue`): 사용자가 연 문서는 먼저,
  그사이 다른 길로 색인된 문서(기록 시각이 같거나 새로움)·지워진 파일은 건너뜀, 기록은 그 자리에서 고침. 지우기·새 파일·고침은 다음 새 훑기에서(예전과 같음).
  훑기를 다시 쓰는 시간 = max(20초, 지난 훑기 시간 × 10)(`_reuse_sec` — Drive 데스크톱 G:·네트워크 드라이브처럼 훑기가 느린 볼트에서 색인의 1할 넘게 훑지 않게).
  시험: 6천 문서 색인 순서·내용이 예전과 같음, 대기열 가장자리 9가지(연 문서 먼저·앱이 색인한 문서·지운 파일·다시 쓰는 동안 안 봄·새 훑기에서 지우기 등).
  훑기·읽기 4.2초 → 1.3초(md 6천 개), 색인 전체(토크나이저 있음) 35.1초 → **29.8초**.
  ⑩ 미리 읽기 프로세스: 최대 4 → 6(`PF_MAX`), 코어 절반·**메모리 3GB에 하나**(`_total_ram_gb`, Windows는 GlobalMemoryStatusEx) — 12코어 16GB 5개, 32GB 6개, 8GB PC는 2개(예전 4개보다 적다 — 메모리 쪽을 지킴).
  이 시험 PC(4코어)로는 늘린 효과를 잴 수 없었다 — **실제 PC에서 PDF·HWP 많은 볼트로 확인 필요**.
  ⑪ **키워드 색인은 뒤 스레드가**(`keyword_index.replace_files_later` → 쓰는 스레드 하나, 차례대로): 남은 몫(낱말 나누기 + FTS5 넣기·합치기, 6천 문서 7초)이 색인을 붙잡았는데
  SQLite는 일하는 동안 GIL을 놓아 GPU 임베딩·다음 묶음과 겹쳐 돈다. 밀린 묶음은 하나로(`_combine` — 문서마다 마지막 묶음이 이김, 무작위 300가지로 하나씩 적용한 것과 같음 확인).
  읽기·지우기(count·clear·rebuild·add·delete_file)는 먼저 `flush()`로 다 쓸 때까지 기다린다(찾기는 count 확인을 거쳐서). FTS5 automerge 등 설정은 1할 남짓이라 그대로.
  **쓰다 꺼지면**(창 닫기 = os._exit): 맡길 때 info 'pending'을 남기고 다 쓰면 지운다(맡기기·지우기 같은 잠금 — 엇갈리지 않게) → 다음에 켤 때 남아 있으면 `needs_rebuild()` →
  `_keyword_search`가 조각 저장소에서 다시 만든다(조각 수 1% 차이 검사로는 묶음 몇 개 잃은 것을 못 잡는다). 시험: 느린 쓰기 흉내 + os._exit → 다시 켜 96조각 복구.
  키워드 내용 예전과 같음(kmap도 맞음). 6천 문서(토크나이저 있음, GPU 없이) 31.2초 → **24.9초**, 끝에 남은 키워드 쓰기 0.02초. GPU PC에선 임베딩을 기다리는 동안 쓰므로 거의 0.
  ⑬ **색인 작업이 묶음마다 문서 목록 전체를 만듦**(`server.scheduled_sync_job`의 `list_local_notes()` — 문서 수만 쓰는데 파일마다 stat 두 번·추출 캐시 확인, 묶음마다 목록 기억도 비워짐):
  6천 문서에서 묶음 600번 × 볼트 전체 → 위 측정들은 이 작업을 거치지 않아 몰랐다. → 색인이 이어지는 동안엔 15초에 한 번만 세고(`_note_count_at`) 끝나면 바로.
  **볼트 훑기는 os.scandir로**(`cloud_sync._walk_supported` → [(경로, '/' 경로, stat)], `_iter_supported_files`는 그 경로만): Windows는 폴더 목록이 크기·시각을 같이 줘 파일마다 stat을 안 하고
  (NTFS·Drive 데스크톱 G:·네트워크 드라이브에서 큰 몫 — 리눅스에선 0.123 → 0.078초), 건너뛸 폴더(IGNORED_DIRS·점 폴더·Hearth 폴더)는 들어가지 않는다. 색인 훑기·문서 목록이 그 stat을 그대로 쓴다.
  결과·차례가 예전 rglob과 같게: 폴더마다 그 폴더 항목 → 하위 폴더, 링크된 폴더는 안 따라감·링크된 파일은 따라감, 못 여는 폴더는 건너뜀, 확장자는 `Path.suffix` 규칙(`.md`·`a.`은 확장자 없음).
  시험: 까다로운 폴더(node_modules·.git·점 폴더·링크 폴더/파일·끊긴 링크·FIFO·`.md`·`a.`·대문자 확장자·.min.js·잠금 파일·권한 없는 폴더) · 6천 문서 · Hearth 폴더 자체(data 뺌) · 사본 — 모두 같은 파일·같은 차례.
  읽기 줄의 문서마다 `time.sleep(0)`도 뺌(약 60µs — 스레드는 5ms마다 저절로 바뀜). 색인 순서·대기열 9가지·증분 시험 통과.
  훑기·읽기 1.3초 → 0.7초, **실제 색인 작업으로 6천 문서(임베딩 흉내) 198.3초 → 16.5초**.
  ⑭ **저장의 fsync**: 모델만 흉내 내고 임베딩 캐시까지 진짜로 돌려 재니 커밋 2,361번에 4.4초 — SQL은 빠르고 시간의 대부분이 fsync였다(Windows는 fsync가 더 비싸다).
  wal_autocheckpoint 키우기는 1할 남짓이라 버리고, **조각 저장소·키워드 색인·임베딩 캐시 모두 `synchronous=OFF`**(WAL은 그대로): 앱이 꺼지는 것(창 닫기 = os._exit)엔 안전 — 쓴 것은 OS에 있다.
  전원이 나가 파일이 상하면: 열 때 가볍게 확인(`SELECT … LIMIT 1`) → 상했으면 `.broken`으로 치우고 새로 — 조각 저장소는 `recovered` → `rag_engine`이 색인 기록을 'store-recovered'로(전체 재색인, 'migrated'도 표시해 예전 ChromaDB를 다시 옮기지 않게),
  키워드 색인은 조각 수가 안 맞아 저절로 다시 만듦, 임베딩 캐시는 그냥 새로(쓰다 'malformed'가 나도 새로). 시험: 세 파일 머리를 망가뜨리고 다시 켬 → 셋 다 새로, 전체 재색인으로 조각·키워드·캐시 3,364개 복구.
  임베딩 캐시는 넣을 때마다 `COUNT(*)`로 표 전체를 세던 것 → 줄 수 어림(`_rows`, 늘 실제 이상)을 두고 넘칠 듯할 때만 진짜로 센다.
  조각 저장소·키워드 내용 예전과 같음, 증분 통과. 실제 색인 작업 6천 문서(모델만 흉내, 임베딩 캐시 포함) 19.9초 → **15.4초**.
  **문서 읽기**: DOCX는 python-docx `p.style`이 문단마다 스타일 목록 전체를 훑었다 → 스타일 이름 표를 한 번(문단 3천 개 2.78초 → 0.19초, 결과 같음).
  XLSX 색인 글 뽑기는 **python-calamine**(Rust, 미리 빌드된 휠 — 새 의존성)으로(`_xlsx_sheets_calamine`, 3만 행 1.74초 → 0.51초, 못 읽으면 openpyxl).
  값을 openpyxl 꼴로 맞춘다(`_calamine_value`: 1.0 → 1, 날짜 → 자정 datetime, '' → None) — 글이 달라지면 임베딩 캐시를 못 쓴다. 시험 파일 3개에서 추출 글이 예전과 같음.
  서식 보기(`xlsx_render`)·표 보기(`sheet_view`)는 서식·병합이 필요해 openpyxl 그대로. PDF는 이미 pypdfium2(C)라 Rust로 바꿀 몫이 없다. 다른 점 하나: 오류 칸(#DIV/0!·#N/A)은 calamine이 빈칸으로 준다(옵션 없음 — 검색에 쓸모없는 글이라 그대로, 그 조각만 한 번 다시 임베딩). **실제 Excel이 만든 파일로는 아직 비교 못 함.**
- 잰 값(내 볼트 사본 647문서, e5): 처음부터 27분 21초·58,972조각(한도를 없애 예전 29,693조각의 2배, 처리량은 초당 27 → 36조각 — 미리 읽기로 글 뽑기가 겹침).
  조각 나누기 판을 올린 전체 재색인(캐시 사용) 5분 34초(키워드 색인 포함). 캐시 파일 약 100MB, 키워드 색인 약 98MB(6만 조각).

## GPU 색인 (2026-10-30, "GPU 리소스를 써서 더 빠르게")
- **DirectML**(`onnxruntime-directml`, 약 20MB, NVIDIA·AMD·Intel 모두, GPU 없으면 CPU로 그대로). CUDA(`onnxruntime-gpu` + 2GB 런타임)는 쓰지 않는다.
  일반 `onnxruntime`과 모듈 이름이 같아 둘 다 깔리면 나중 것이 덮는다 → `pyproject.toml`에서 Windows는 directml만,
  `[tool.uv] override-dependencies`로 일반 판을 Windows에서 뺀다(ChromaDB 기본 임베딩도 directml 판으로 돈다, 1.5.9에서 확인).
- 모델: e5의 **fp16 판**(`model_fp16.onnx`, 235MB, `model_setup.MODELS["local_ko_gpu"]`, 같은 폴더·같은 토크나이저). 잰 값(RTX 3060, 실제 조각 960개):
  CPU 양자화 37조각/초 · GPU fp32 189 · **GPU fp16 64개씩 385, 128개씩 417**. fp16 = fp32(코사인 1.0000), 양자화 판과는 0.996(상위 10개 중 9.1개 같음)
  → 다른 모델로 친다: 임베딩 이름 `local_ko:e5-small-256-fp16`(`rag_engine._embed_name`), 바꾸면 한 번 전체 재색인, 캐시도 따로.
- 설정 `embed_gpu`: auto(외장 GPU가 있으면 — `model_setup.gpu_name()`: PowerShell `Win32_VideoController`에서 NVIDIA·Radeon RX/Pro·Arc, 내장 그래픽은 CPU보다 느릴 수 있어 뺌) | on | off.
  auto는 **DirectML 판이 깔렸을 때만**(`directml_installed()`: `.venv/…/onnxruntime/capi/DirectML.dll`) — run.bat(uv sync) 없이 업데이트하면 아직 일반 판이라
  fp16을 CPU로 돌려 지금보다 느려진다(설치 스크립트도 파일로 확인).
  `model_setup.wanted()`가 local_ko + GPU면 `local_ko_gpu`를 돌려줘 받기·준비 확인·설치 스크립트가 저절로 fp16 판을 다룬다.
  `embedder._E5`: GPU 세션을 못 열면 **같은 fp16 판을 CPU로**(양자화 판과 섞지 않게). DirectML 세션은 동시에 돌리면 안 돼 `_run_lock`(색인 중 질문은 한 묶음 기다림).
  설정을 바꾸면 다음 호출에서 새 판을 연다. 화면: 설정 '검색' 카드 "한국어 임베딩을 GPU로" + `#gpuInfo`(찾은 GPU · 지금 GPU/CPU로 도는 중, `/api/status`의 `gpu`).
- 색인은 묶음(문서 10개)의 조각을 **한꺼번에** 임베딩한다(`apply_sync_events`: 나누기 → 한 번에 벡터 → 문서마다 저장) — 문서마다 하면 짧은 문서는 몇 조각뿐이라 GPU가 놀았다.
- 색인하는 동안 GPU 사용률 80%+, GPU 메모리 약 1.4GB.
- **GPU가 기다리던 CPU 몫 줄이기**(2026-11-20, 사용자: "GPU 임베딩도 빠르게" — 이 클라우드엔 GPU가 없어 fp16 판을 CPU로 돌리며 모델 실행 밖 몫만 잼):
  모델 밖(토큰화·fp16→fp32·평균 풀링) 0.47ms/조각 = RTX 3060 실행 시간(2.6ms)의 약 18%, 그동안 GPU가 놂. → `embedder._E5`:
  모든 글을 한 번에 토큰으로(`encode_batch_fast`, 빈칸 채우기는 묶음마다 직접 `_feeds` — 입력이 예전과 같음) 0.112 → 0.074, 출력이 이미 float32라 복사 안 함,
  평균 풀링을 행렬 곱 한 번(`np.matmul(mask, hidden)`) 0.232 → 0.021 → 모델 밖 몫 약 0.1ms(실행 시간의 4%).
  GPU 묶음 64 → **128**(`GPU_BATCH`, 위 잰 값 385 → 417/초), 실패하면(작은 GPU 메모리) 64로 줄여 남은 글을 다시(`GPU_BATCH_SAFE`).
  시험(CPU, 실제 조각 303개 + 빈 글·아주 긴 글): 예전과 벡터 차이 최대 9e-8(코사인 0.9999998 — 부동소수 반올림만), 질문 벡터는 똑같음, 128 실패 흉내 → 64로 같은 결과.
  **실제 GPU 속도는 아직 못 잼** — 기대: 조각당 약 3.1ms → 2.5ms(1할~2할). 128개씩이면 GPU 메모리가 1.4GB보다 더 든다(확인 필요).
- 잰 값(볼트 사본 647문서·58,972조각, 처음부터 임베딩): CPU 27분 21초 → **GPU 8분 50초**. 임베딩이 없는 캐시 재색인이 5분 34초라
  남은 시간은 대부분 ChromaDB 저장·조각 나누기·키워드 색인이다(더 줄이려면 그쪽). 색인이 끝나면 `warm_up`을 다시 돌려 끝난 뒤 첫 질문도 기다리지 않는다.

## 볼트가 Hearth 폴더를 품을 때 (2026-11-20, 사용자: "HearthVault도 없고 추가 소스도 없는데 9만 개 넘는 색인이 멋대로 돈다")
- 단서: 문서 경로가 `hearth/data/vault_cache/…`로 보였다 = 볼트가 Hearth 폴더의 **위 폴더**(설정 화면 칸은 비어 보였다 — 상태를 못 받아 칸을 못 채운 듯).
  `.json`도 색인 대상인데 `data/`는 건너뛰지 않아 추출 캐시(`extracted_cache/<해시>.json`)·서식 캐시·대화까지 색인하고, **문서를 색인할 때마다 캐시 파일이 늘어 대상이 끝없이 불어났다**(77,266 → 91,901).
- `cloud_sync._iter_supported_files`: 볼트·소스가 Hearth 폴더를 품으면 Hearth 폴더 통째로, Hearth 폴더 자체면 `data/`를 건너뛴다(`_app_inside`·`_rel_inside`, 볼트 기준 상대 경로로 비교 — Windows 대소문자). 기본 볼트 `data/vault_cache`는 그대로. 이미 색인된 것은 다음 색인 때 삭제로 빠진다.
- 설정 화면 볼트 칸 아래 `#vaultActual`: **지금 실제로 색인하는 폴더**·문서 수·켠 자료 소스 + 경고(`/api/status`의 `vault_info` ← `server._vault_info`·`_folder_warning`: 드라이브 맨 위·사용자 폴더 전체·Hearth 폴더 자체·Hearth 폴더를 품은 폴더).
- 문구(사용자: "cache 폴더를 색인할 필요가 있나? 문서를 넣어 둔 폴더도 아닌데" — 실제 원인은 그 아래 자료 소스 'HSJ: D:\HSJ'였고 경고가 기본 볼트 줄에 붙어 보였다): 칸 이름 '기본 볼트 경로' + "Hearth 기본 볼트 — 앱이 만든 노트·받은 문서가 저장되는 곳, 이름은 cache지만 캐시가 아님".
  `#vaultActual`은 줄마다 이름(🏠 기본 볼트 / 📦 자료 소스 '이름')을 붙이고 경고도 "⚠ 자료 소스 'HSJ': …" + [이 소스 고치기 ↓](`focusExtraSource` — 자료 소스 목록의 그 줄로 굴리고 반짝).
- 설정을 못 받은 채(`settingsFormFilled` 거짓·`appSettings` 빔) [저장]하면 빈 칸으로 볼트·AI 설정을 덮으므로 막고 다시 받는다.

## 볼트 폴더가 안 보일 때 (2026-10-29, "다시 켜면 볼트가 기본 폴더로 초기화됨")
- 원인: 지정한 볼트가 앱을 켤 때 안 보이면(Drive 데스크톱 G:·외장·네트워크 드라이브 연결 전) `get_active_local_vault_dir`가 조용히 data/vault_cache로 넘어갔다
  → 기본 폴더 문서가 보여 설정이 초기화된 것처럼 보였고, 색인은 볼트가 바뀐 줄 알고 원래 볼트 색인을 다 지웠다.
- 이제 지정한 경로를 그대로 돌려주고(만들지도 않음) `vault_missing()`. 색인은 안 보이는 볼트·소스의 기록을 그대로 둔다(지우지 않음, 경로 바뀜으로도 안 봄) → 다시 보이면 이어서.
  화면 위쪽 배너 "⚠ 폴더를 찾을 수 없습니다 … [폴더 다시 고르기]" (`/api/status`의 `vault_missing`·`missing_folders`).

## 색인 진행 배너 (`#indexBanner`, 2026-10-29)
- 탭 줄 아래 전체 폭: 진행 막대·"312 / 634 문서 (49%)"·남은 시간·지금 "📖 글 읽는 중/🧩 색인하는 중 · 파일"·조각 수. 남은 문서 5개 이상이면 뜬다, [숨기기]는 이번 색인 동안만.
  끝나면 "✅ 색인 완료"를 6초. 검색 모델 받기도 같은 배너(%·MB/s).
- 진행 수는 문서 하나 단위(`server._live_work`: 묶음 안에서 `sync_manager.batch`(읽은 수)·`rag_engine.progress`(색인한 수)) — 예전엔 10개 묶음이 끝날 때만 바뀌었다.
  화면은 이번 색인 동안 본 가장 큰 수를 보여 준다(`doneHigh`, 단계가 바뀔 때 잠깐 줄어 보이지 않게).

## 코드 파일 (2026-10-29, CHUNKER 3)
- 약 40가지 확장자(`CODE_LANGUAGES`: py·js/ts·java·c/cpp·cs·go·rs·kt·php·rb·sql·sh/ps1·xml·toml·ipynb…, json·yaml·ini도 코드처럼). `.env`는 넣지 않는다(비밀).
  node_modules·dist·build·target·.venv 등(`IGNORED_DIRS`)·잠금 파일(`IGNORED_FILES`)·*.min.js는 건너뛴다. 1.5MB 넘거나 한 줄이 아주 긴 파일은 앞부분만.
- 코드는 글 그대로(머리말 없음), `#include`·`# 주석`을 태그·머리말로 읽지 않는다. 태그 = 언어, `imports`(가져온 라이브러리)를 따로(`note_parser.extract_imports`).
  조각은 함수·클래스 경계로(들여쓰기로 겹침을 따져 "class A > def b (줄 10–42)"), 머리 `[코드: 경로 · 언어][가져온 것: …][위치: …]`, 토큰 예산 안.
- 라이브러리 질문(`_library_files`·`_library_candidates`): 질문의 영문 이름이 어떤 파일의 import와 맞으면('langchain' → langchain_core·langchain_openai…)
  그 라이브러리를 쓰는 파일마다 그 이름이 가장 많이 나오는 조각 2개씩(최대 16파일)을 후보에 넣고, 답 프롬프트에 "파일별로 무엇을 위해 쓰는지 정리" 안내(`rag_user(note)`), 순위 다시 매기기는 건너뛴다.
  시험: langchain 쓰는 파일 3개(+안 쓰는 2개) → 3개 모두 용도별로 정리한 답.
- 읽기 화면은 코드로(줄 번호, `.code-view`), 메타 줄은 '나가는 위키링크' 대신 '가져온 것(import)'.
- **코틀린 `fun`**(2026-12-04, 사용자 요청 — 휴대폰 `chunkCode`와 맞춤): `_DEF_LINE`에 `fun`이 없어 코틀린 함수를 못 알아보고 앞의 한 줄 클래스 이름이 뒤 함수들에 붙었다 → `fun` 추가,
  함수를 낱말로 여는 언어(kotlin·swift·go·rust·scala·ruby, `_NO_CLIKE`)는 C식 메서드 짐작(`_CLIKE_METHOD`)을 하지 않는다(코틀린 `JSONObject()` 줄을 메서드로 봤다).
  **전체 재색인 대신 그 형식만**: `CHUNKER_VERSION`은 그대로 두고 `CODE_CHUNK_REV`(2)·`CODE_CHUNK_EXTS`(.kt .kts .swift .go .rs .scala .rb) → 켤 때 `server._migrate_code_chunks`가 색인 기록(sync_state `local_mtimes`)에서 그 파일들의 수정 시각을 지워
  다음 색인이 바뀐 파일로 다시 조각 낸다(글이 같은 조각은 임베딩 캐시), 한 번만(`code_chunk_rev` — 새 기록·전체 재색인 기록엔 처음부터 2). 시험: Drive.kt 조각 머리 'class Drive > fun get', JSONObject() 없음, 가짜 기록에서 .kt·.GO·.rs만 지우고 .py·.md 그대로·두 번째는 0, 서버 켜기.

## 그래프: 문서를 연 뒤 그래프로 오면 그 문서 위주 (2026-10-29)
- `graphFocusPending`: 사용자가 문서를 열면(remember=true) 켜지고, 그래프 탭으로 오면 `showDocFocusGraph(지금 문서)`. [전체] 등을 누르면 그대로 바뀌고, 다시 문서를 열기 전까지는 유지.
- 빨리 열기(2026-10-30, "그래프가 열리는 데 오래 걸린다"): 느린 건 연관 문서(`/api/notes/similar`)의 문서 단위 색인 `_doc_index` 첫 만들기(6만 조각 7.8초,
  그다음은 0.01~0.06초)였고, 색인이 조금만 바뀌어도 버려져 다시 8초였다. → `warm_up`이 이것도 미리 만든다: 앱을 켤 때·색인이 끝났을 때·노트 저장 등 뒤
  (`request_warm_up`: 3초 기다려 연달아 바뀌면 마지막 한 번만, 겹쳐 돌지 않게 `_warm_lock`). 화면은 0.3초 안에 안 오면 링크·같은 폴더로 먼저 그리고
  "⏳ 연관 문서 찾는 중…" → 오면 다시 그린다(`drawDocFocus`, 그사이 다른 그래프로 옮겼으면 그대로 `docFocusSeq`). 문서 열고 그래프 탭까지 0.55초.
- 그래프 탭으로 올 때 문서 위주로 그릴 거면 예전 그래프를 다시 그리지 않는다(`initGraphSimulation(sizeOnly)`): 예전엔 '지금 데이터로 다시 그리기'
  (`graphSearch.refresh`)가 이전 문서의 위주 그래프도 요청해, 그 답이 늦게 오면 새 문서 그래프를 덮었다(사용자 지적: 다른 파일을 열었는데 그래프가 그대로).
  `showDocFocusGraph`는 답이 오면 늘 `docFocusSeq`로 마지막 요청인지 본다.

## 💡 아이디어 발굴 (mode `idea`, 2026-10-29)
- 범위 `scope` {folders, tags, paths}(합집합, 비면 볼트 전체) + 창의성 `temperature`(0.3~1.4, 기본 1.0 — 보통 답은 0.3). `/api/chat/stream`에 같이 보낸다.
- `rag_engine.idea_retrieve`: 범위 안에서 요청과 가까운 조각 8개(파일마다 2개까지) + 이미 고른 것들과 **가장 덜 닮은 다른 문서의 조각** 6개(무작위 600개 안에서 하나씩) —
  비슷한 것만 모으면 아는 얘기만 나와서 '먼 자료(발상 전환용)'를 섞는다. 출처 match_type = 관련/먼 자료.
- 프롬프트 `prompts.IDEA_SYSTEM/IDEA_FORMAT`(VERSION 5): 먼 자료를 엮은 조합 2개 이상, 아이디어마다 근거 [[문서]]·첫 단계, 마지막에 가장 해 볼 만한 것. 자료에 없는 건 '가정:'.
- 화면: 모드 버튼 💡, 입력칸 위 `#ideaBar`(범위 칩·＋폴더/태그/문서 = 팔레트 `folder/scopetag/scopedoc`·문서 수·[🕸️ 범위 그래프]·창의성 밀대).
  바로 시작(`startIdeaWithScope`): 태그 우클릭, 그래프 폴더 점 우클릭, 그래프 목록 위 [💡 이 n개로 아이디어 내기](`ideaFromGraphSet`, 제목 아래 한 줄 전체 —
  예전 "이 문서들로"는 무엇을 하는지 몰랐다), 팔레트. 범위 칩은 문서 4개까지 보이고 나머지는 "문서 외 n개"로 접는다(`ideaScopeExpanded`), 보내기 버튼은 "아이디어 내기".
  임베딩이 `local`(ChromaDB 기본)이어도 된다: 질문 벡터를 `_default_query_embedding`(같은 MiniLM)으로 만든다 — 예전엔 "한국어 임베딩에서 됩니다"만 답했다.
  시험: 'The Korea Times' 폴더(64개)로 "번역 학습 콘텐츠 아이디어" → 관련 8 + 먼 자료 6, 먼 자료를 엮은 아이디어 포함(36초).

## 찾기 보강 (2026-10-28, LangChain 등 프레임워크 대신 개념만 들여옴)
- **한국어 임베딩 `local_ko`(새 설치 기본)**: Xenova/multilingual-e5-small 양자화 ONNX(리비전 고정, 135MB, `~/.cache/hearth/`)를
  `embedder.py`가 onnxruntime·tokenizers로 직접 돌린다(torch 없음). 문서 "passage: ", 질문 "query: ", 256토큰에서 자름(512와 정확도 같고 3배 빠름).
  사용자 볼트(11,276조각)에서 쉬운 한국어 질문 18개: 맞는 문서 1위 12개(예전 `local`) → 16개. 전체 색인 약 12분.
  e5 유사도는 0.75~0.9에 몰려 있어 `_calibrate`(`_SIM_RANGE`)로 0~1로 펴서 하이브리드 점수에 넣는다(안 펴면 키워드 점수가 순위를 다 정한다).
  `local_ko`는 실패해도 ChromaDB 기본 모델로 넘기지 않는다(같은 384차원이라 섞이면 오류 없이 결과만 망가진다).
- **색인 모델 기록** `data/chroma_db/hearth_index.json`(`embed_signature`): 지금 설정과 다르면 다음 색인이 전체 재색인으로 바뀌고,
  그동안 검색은 "다시 만드는 중"으로 답한다. 기록이 없던 예전 색인은 지금 설정으로 만든 것으로 본다(업그레이드만으로 재색인하지 않게).
  예전 설치는 설정에 `local`이 남아 있다 — 사용자가 설정에서 한국어로 바꿔야 적용된다.
- **이어 묻는 질문 다시 쓰기**(`query_rewrite`, 기본 켬): history가 있으면 `prompts.REWRITE_SYSTEM`으로 온전한 질문을 만들어 그걸로 찾는다.
  답 프롬프트에는 원래 질문. 화면 출처 위에 "🔎 이렇게 찾았어요: …"(meta의 `search_query`).
- **순위 다시 매기기**(`rerank`: auto|on|off): RAG 모드에서 후보 12~20개를 AI가 쓸모 있는 순서로 고르고 쓸모없는 건 뺀다(최소 2개).
  auto = Ollama·localhost(LM Studio)만 끔 — `…ts.net` 프록시는 켬(`llm.is_local`과 다르게 본다). 검색 모드에서는 하지 않는다.
- 둘 다 `llm.quick_json`(한 번만, 붐빔 대기 없음, 실패하면 None → 원래 방식)으로 부른다. 프롬프트 VERSION 3.
  곁다리 AI 호출의 `max_tokens`는 1200~1500 — 생각하는 모델(gemini-3.5-flash 등)은 생각도 한도에 들어가 500~600이면 JSON이 잘려 늘 None이었다.

## 찾기 보강 2 (2026-10-30, autonomous_rag_manus에서 개념만 — LlamaIndex·LangGraph는 들이지 않음)
- **키워드 색인** `keyword_index.py`(SQLite FTS5 BM25, `data/chroma_db/keywords.sqlite`): 예전엔 조각 2,000개 이하일 때만 전체 키워드 훑기를 해서
  이 볼트(1만~6만 조각)에선 고유명사·숫자·코드명이 벡터에 안 걸리면 못 찾았다. 색인할 때 낱말 + 조사 뗀 꼴을 넣고(`normalize`),
  찾을 때 한국어는 앞부분 일치(`피고인*`), 영어·숫자는 그 낱말만(ITER가 iteration에 걸리지 않게). 결과 40개를 후보에 넣고(벡터 점수는 실제 유사도로,
  `_exact_candidates(extra_ids=)`) 순위로 가산(`_kw_bonus`: 1위 +0.2, 10위 +0.1 — RRF처럼). 화면 match_type "Keyword".
  색인과 함께 갱신(`apply_sync_events`·`reset_collection`), 조각 수와 1% 넘게 다르면 뒤에서 다시 만든다(`_start_keyword_rebuild`, 1만 조각 5초).
  시험: "토르데시야스 조약" 예전 상위 6개 모두 엉뚱 → 대항해시대 문서들, "증인신문 순차통역" → 구술시험 참고자료 1·2위.
- **후보 모으기 `_gather`**: 벡터(정확) + 폴더·파일 이름 + 키워드. `local` 임베딩도 같은 MiniLM으로 질문 벡터를 만들어 정확 검색(`_default_query_embedding`).
  질문 나누기·다시 찾기가 모두 이걸 쓴다.
- **질문 나누기**(`smart_search`, 기본 켬): `_MULTI_HINT`(비교·차이·공통·각각·종합… 'A와 B')가 걸리면 AI(`prompts.PLAN_SYSTEM`)가 작은 질문 2~4개로 —
  나눌 필요 없으면 빈 목록. 작은 질문마다 따로 찾아 몫만큼 번갈아 섞고(`_retrieve_parts`), 답 프롬프트에 "작은 질문마다 답한 뒤 비교·종합" 안내. 순위 다시 매기기는 건너뜀.
  시험: "대항해시대 전시와 찬란한 도전 기획전은 어떻게 다른가?" → 두 전시 자료가 고르게, 표로 비교한 답.
- **약하면 다시 찾기**(Self-RAG): 순위 다시 매기기 AI가 `enough: false`(답하기에 모자람)나 빈 목록을 주면, 순위 다시 매기기를 안 쓰면 최고 점수 < `WEAK_RANK`(0.45)이면
  AI(`ALT_SYSTEM`)가 다른 검색어 2~3개(동의어·핵심 명사·영어 번역) → 다시 모아 합친다. AI가 고른 쓸모 있는 조각은 앞에, 두 번째 순위 매기기는 하지 않는다(생각하는 모델에서 8초).
  시험: "옛날에 배로 지구를 한 바퀴 돈 사람 이야기" 예전 엉뚱 → "최초 세계 일주 항해 마젤란 · first circumnavigation…"으로 마젤란·김승진 요트 세계일주 자료.
- `_query_terms`: '중국어판·학생용·한글본'처럼 4글자 이상이면 끝의 판·본·용·쪽·측을 뗀 꼴도 함께(파일 이름엔 '(중국어)').
- 화면: 찾는 동안 `{"type":"status"}`(retrieve의 `on_status`, stream_query가 스레드로 돌리며 보냄) → 답 칸에 "⏳ 질문을 나눠 찾는 중: …" 등.
  출처 위 "이렇게 찾았어요"에 "나눠 찾음: a · b" / "→ 다시 찾음: …". 설정 '검색' 카드에 "질문 나눠 찾기 · 약하면 다시 찾기". 프롬프트 VERSION 6.
- 답 길이: 생각하는 모델로 답이 문장 중간에 잘리던 문제 — 답 한도 2000 → 4000(아이디어 5000), OpenAI 호환은 +2000 여유(`llm._openai_req`, Gemini·OpenRouter는 원래 +1500).
- **조각 전체 읽기는 나눠서**(`_get_all`, 5천 개씩): 한도를 없애 6만 조각이 되자 `collection.get()` 한 번이 'too many SQL variables'로 실패해 검색이 통째로 안 됐다.
  전체를 읽는 곳(정확 검색 벡터·경로 목록·문서 색인·키워드 색인 다시 만들기·모바일 내보내기)은 모두 `_get_all`로.
- 앱을 켤 때 뒤에서 `rag_engine.warm_up`(정확 검색 벡터 읽기 6만 조각 약 6초 + 키워드 색인 확인) — 첫 질문이 기다리지 않게.
- 들이지 않은 것: LLM이 쓴 코드를 `exec`로 돌리는 표 분석(샌드박스가 아님), 위키백과 검색(질문이 밖으로 나간다), 1024토큰 조각(e5는 512까지만 읽는다).

## LangGraph 판과 찾기 평가 (2026-12-22, 브랜치 `feat/langgraph-rag` — main은 그대로)
- 설정 `engine`: classic(기본, `rag_engine.py`) | graph(`graph_rag/`, 패키지는 optional extra `graph`). `HybridRAGEngine.retrieve·query·stream_query` 맨 앞에서 갈라진다. 아이디어 발굴은 classic만.
  LangGraph 전 상태 = 태그 `v-classic-before-graph`. 쓰는 법은 README '찾기 평가와 LangGraph 판'.
- **점수·고르기 규칙은 rag_engine의 함수를 그대로 부른다**(두 벌로 두지 않게). 흐름(retrieve의 순서)만 두 벌 — 한쪽을 고치면 다른 쪽도 고치고 `tests/test_graph_parity.py`(결과·화면 안내·AI 호출 순서까지 견줌)를 돌린다.
  classic과 다른 점 하나: AI가 빈 답을 보내면 흘려 받기에서도 노트 원문 요약으로 대신한다(classic은 빈 칸).
- 설정·API 키·엔진은 그래프 상태가 아니라 `GraphContext`에(상태는 저장하거나 보일 수 있는 값만). LangSmith 추적은 `graph_rag/__init__.py`에서 끈다 — 켜지면 질문·노트가 밖으로 나간다.
- 길게는 Hearth를 외주 요구에 맞춰 끼우는 기본 틀로(자료 소스·모델·도구·배포를 설정으로): 부품을 고르는 곳은 `graph.make_context()` 하나, 모양은 `state.Source`·`state.Judge`, 단계 바꾸기는 `build_graph(이름=함수)`.
- 그냥 `uv sync`는 extra로 깐 패키지를 지운다 → `hearth_setup.graph_extra`·`run.sh`가 설정을 보고 `--extra graph`를 붙인다.
- 평가 `eval/run_eval.py`(시험지 `eval/questions.json`, gold는 Dan이 채움) → CSV, `eval/compare.py` → 비교표. 찾을 수 없는 상태(색인 준비 전 등)는 0점이 아니라 멈춤, 실패한 AI 호출은 따로 센다.
- 남은 것: gold 채우기 → classic 점수 → graph 점수·비교표(볼트가 있는 PC에서) → 그다음 웹 검색 갈림길(no_answer).

## 🤖 에이전트 · ⚡ 자동 실행 (2026-12-22, 브랜치 `feat/agent-triggers` — `feat/langgraph-rag` 위에 쌓음, 사용자: "st_monitor처럼 langgraph 붙여 agent처럼" → 둘 다)
- 켜기: 설정 카드 7(`#agentCard`)의 스위치 = 설정 `agent_on` → `hearth_setup.graph_extra`·`run.sh`가 `--extra graph`를 붙인다(engine=graph일 때와 같음). `agent_max_steps`(기본 6, 1~12).
  이 두 칸은 설정 [저장]이 아니라 `POST /api/agent/config`로 바꾼다(화면은 `appSettings`도 같이 고쳐 [저장]이 예전 값으로 덮지 않게). 패키지가 없으면 에이전트 답·카드가 켜는 법을 안내(`server.GRAPH_HINT`).
- **에이전트** `graph_rag/agent.py`(대화 mode `agent` → `server._agent_events`, 흘려 받기 사건은 classic과 같은 꼴 + meta의 `steps`·done의 `proposals`):
  `guard → search → think ⇄ act → answer`. 첫 걸음(search)은 AI에게 묻지 않고 질문 그대로 찾는다(또는 `first=`로 정해 준 도구 — 자동 실행의 대상 문서는 바로 read) → 작은 모델이 도구를 못 골라도 답할 자료가 있다.
  think는 **JSON으로 다음 도구**(`prompts.AGENT_SYSTEM`, `llm.LLM.chat(want_json=True)` — 붐빔 대기 그대로). 공급자별 도구 호출(langchain_openai 등)은 들이지 않았다: Ollama 포함 5종에서 같은 코드로 돌게.
  멈춤: 한도(`max_steps`)·`done`·AI가 못 고름·⏹. 같은 도구·같은 인자 되풀이와 없는 도구는 실행하지 않고 그 사실을 결과로 돌려준다. answer는 조사 기록으로 답을 흘려 쓴다(`AGENT_ANSWER_SYSTEM`), 실패하면 모은 자료 목록.
- **도구** `graph_rag/tools.py`(`Tool(name, about, args, run, doing)` → `ToolResult(text, brief, sources, proposal)`): search·read·similar·list는 읽기만. **save_note는 제안만**(done의 `proposals` → 화면 [💾 저장] = 기존 `POST /api/notes`, 자리 `Hearth 에이전트/`). 지우는 도구는 두지 않는다.
  문서 글 안의 지시를 따르지 말라는 문구가 두 프롬프트에 있다. 도구를 더하는 곳은 `make_agent_context(tools=)` 하나(웹 검색 갈림길도 여기에 도구로).
- **자동 실행** `triggers.py`(st_monitor의 triggers.py와 같은 모양, 서버를 모르고 `start()`가 받은 함수로만 일한다): `collect → match → run → record`.
  조건 `doc`(색인한 문서 — 폴더·확장자로 거름) · `index_done` · `daily`(HH:MM, 그 시각을 지나는 순간만), 하는 일 `agent`(문서마다 한 번, 결과를 `Hearth 자동 실행/이름/날짜 문서.md`로) · `script`(`trigger_scripts/*.py`만, 환경 변수 `HEARTH_TRIGGER`, 120초).
  서버가 알리는 곳: `_apply_events`·`scheduled_sync_job`(→ `_feed_triggers`), 색인 끝(`triggers.feed("index_done")`). 실행은 뒤 스레드(큐) — 색인을 붙잡지 않는다.
  되풀이 막기: 자기 결과 폴더(`OWN_DIRS`)·연결 메모는 안 걸림, 쉬는 시간(기본 60초)·한 시간 20번·한 번에 문서 5개, **한꺼번에 30개 넘게 색인하는 중(전체 재색인·처음 색인)은 문서 조건을 건너뜀**(1만 9천 문서마다 AI를 부르지 않게).
  API `/api/triggers`(GET·POST·DELETE /{id}·POST /{id}/test) · `/api/agent/config` — **`mobile_link.ALLOWED`에 넣지 않는다**(Python 파일을 실행하는 기능이라 이 PC에서만). 휴대폰은 대화의 mode `agent`만 쓸 수 있다(읽기 도구뿐).
- **휴대폰 화면**(`ui/mobile.html`, hearth-mobile 브랜치 `feat/agent-triggers`와 같은 파일): 묻기 탭 [🤖 에이전트] — PC 연결 모드는 mode `agent`를 보내 이 서버의 에이전트를 쓰고(한 일 목록·저장 제안 [💾 저장] = `POST /api/notes`),
  휴대폰 모드는 화면 안 `localAgent`가 같은 흐름을 JS로(도구 search·read·list·save_note 제안). 프롬프트 두 개는 `prompts.py`와 같은 글 — 고치면 둘 다. 앱은 hearth-mobile **main**의 화면만 받아 가므로 합치기 전엔 브라우저 `/m`에서만 보인다.
- 같이 고침: `config.save_settings`에 잠금 — 두 요청이 같은 `settings.tmp`를 동시에 쓰면 한쪽이 500이었다(키를 keyring에 못 옮기는 환경에서 load마다 다시 저장해 드러남).
- 시험: `tests/test_agent.py`(9)·`tests/test_triggers.py`(8) — 가짜 AI, 임시 폴더. 실제 서버 + 흉내 AI + 브라우저(Playwright)로 에이전트 답·저장 제안 → 저장, 자동 실행 등록·시험 실행·문서 저장 → 에이전트가 돌아 결과 노트(결과 노트로 다시 돌지 않음), 설정 [저장] 뒤 agent_on 유지.
  **실제 AI·실제 볼트·Windows 창(스타일 포함 — 시험 환경은 Tailwind CDN이 막힘)은 아직.**

## 자료 소스 여러 개 (2026-10-29, 사용자 결정: 동기화가 아니라 '읽기 전용 저장소'를 늘린다)
- 기본 볼트(`local_vault_path`)는 그대로 — 앱이 만든 노트·정리본·`(연결).md` 메모가 여기에. 경로에 접두사가 없어 예전 색인·대화·링크 기록이 그대로 맞는다.
- 추가 자료 소스(`extra_sources`: [{name, path, enabled}]): 읽기만 해서 색인·검색·답변에 쓴다. 문서 경로는 **`@이름/폴더/파일`**, file_id `src:이름::…`.
  `cloud_sync.split_source`·`_resolve_safe_note_path`(접두사면 그 소스 폴더에서)·`_rel_of`(디스크 → 앱 경로). 탐색기에선 맨 아래 📦 폴더.
- 고치기·지우기·링크/태그·업로드는 `_ensure_writable`이 막는다(ValueError → 400). 화면도 편집칸 읽기 전용·저장/삭제 숨김·"📦 이름 · 읽기 전용" 배지(`applyReadOnlyUi`, `readOnlyBlock`).
  읽기 전용 문서의 정리본(.md)은 기본 볼트 `Hearth 정리본/이름/…`에 저장. 기본 볼트 노트가 소스 문서를 [[링크]]하는 건 된다(역방향 링크에 보임).
- 예전 클라우드 API 동기화(sync_provider·Google Drive API·OneDrive)는 설정의 '고급'에 접어 둠(지운 건 아님). Drive는 Drive 데스크톱 폴더를 소스로 더하는 쪽을 권한다.
- 시험할 때 주의: 설정 읽기 API(GET /api/settings)는 **없다**(설정은 /api/status의 settings). 한 칸만 POST하면 나머지가 기본값으로 돌아가 볼트가 바뀐다.

## 모바일용 색인 파일 (`portable_index.py`, 2026-10-29)
- 데스크톱이 만든 색인을 휴대폰이 그대로 쓰게 `hearth_index.zip` 하나로: manifest.json(embed 이름·차원·조각 수…) + vectors.f16(길이 1, float16) + chunks.jsonl({id, doc, meta}).
  설정 '검색' 카드의 📱: 내보낼 폴더(`mobile_index_dir`, 비우면 data/export), 자동(`mobile_index_auto`: 색인이 바뀌고 다 끝나면), [지금 내보내기] → `/api/mobile-index/export`, 상태는 `/api/status`의 mobile_index.
  지금 볼트(11,242조각) 기준 13.5MB.
- `PortableIndex.search`는 데스크톱 `retrieve`(검색 모드)와 같은 규칙: 후보 모으기 같게, 점수는 `rag_engine.score_candidates`(모듈 함수로 뺌)·`paths_matching`·`_pick_diverse` 공유.
  같은 질문 20개: 1위 20/20, 상위 5개 묶음 19/20 같음, 검색 8ms. **휴대폰 판(JS 등)은 이 파일을 기준으로 옮긴다.** 질문 벡터는 같은 모델(e5)로.
- 데스크톱도 **정확 검색**으로 바꿈(`_vector_cache`·`_exact_candidates`, 질문 벡터가 있는 임베딩일 때): ChromaDB 근사 검색(HNSW, ef_search 100)이
  이 모델처럼 유사도가 촘촘한 벡터에서 진짜 상위 15개 중 7~10개만 찾았다. 정확 비교는 11,000조각에 1ms. 벡터는 색인이 바뀌면 다음 질문 때 다시 읽는다.

## 📱 휴대폰 연결 (2026-11-13, 사용자: "모바일 버전, 데스크톱 앱과 연동")
- 따로 깔 앱이 아니라 **데스크톱 Hearth가 휴대폰 화면을 내보낸다**: `ui/mobile.html`(`/m`, CSS 포함 한 파일, PWA manifest `/m/manifest.webmanifest`·`/m/sw.js`).
  색인·대화·AI 키는 모두 PC에 — 휴대폰에서 물은 대화는 같은 `chat_store`라 데스크톱 💬 대화에도 보인다. 탭: 💬 묻기(AI 답/찾기만, NDJSON 흘려 받기·⏹) · 🗂 대화 · 📄 문서(찾기·#태그·읽기·[[링크]]·역링크·원본 PDF) ·
  ✏️ 메모(기본 볼트 `모바일 메모/날짜 제목.md`, 초안은 localStorage) + 파일·사진 보내기(`모바일 업로드/`) · 🔗 연결(PC 상태·연결 끊기). PC에 닿지 않으면 위쪽 배너, 다시 닿으면 저절로.
- `mobile_link.py`: 설정 '📱 6. 휴대폰 연결'을 켜면 같은 앱을 **두 번째 포트 0.0.0.0:8766**(lifespan 끔)으로도 연다. 데스크톱 창은 예전처럼 127.0.0.1:8765.
  저장은 `data/mobile_link.json`(켬·포트·기기 — 토큰은 sha256만). **settings.json에 두지 않는다**(설정 화면이 설정 전체를 다시 보내 덮는다).
- 켜기(사용자: "'끔'이라고 써 놓은 거 안 보이냐" — 오른쪽 위 작은 체크 칸이라 켜야 하는 줄 몰랐다): 머리의 밀어 켜는 스위치(`.ml-switch`, 꺼짐/켜짐) + 꺼져 있으면 카드 안에 안내와 큰 [📱 휴대폰 연결 켜기](`#mobileLinkOff`).
  켜면 연결 코드·QR을 바로 만든다(`setMobileLink` → `newMobilePairCode`).
- 짝짓기: [🔑 연결 코드 만들기] → 6자리 코드(10분, 한 번 쓰면 끝, 5번 틀리면 버림) + QR(`http://IP:8766/m#pair=코드`, qrcodejs cdnjs) → `/api/mobile/pair`가 기기 토큰을 준다(휴대폰 localStorage, `Authorization: Bearer`).
  주소는 `local_addresses()`(Tailscale 100.64/10 먼저 — 밖에서도 되고 잘 안 바뀜, 그다음 같은 Wi-Fi). 주소(origin)가 바뀌면 휴대폰 저장소가 달라져 다시 짝지어야 한다.
- **문지기 `mobile_guard`(미들웨어) → `mobile_link.guard`**: 휴대폰용 포트로 왔거나 이 PC 밖(loopback 아님)에서 온 요청은 토큰이 있어야 하고(401), `ALLOWED`에 있는 API만(403):
  묻기·대화·노트 읽기·메모 쓰기·업로드·동기화. 설정·키·노트 삭제·파일 위치 열기·휴대폰 연결 설정은 막는다. 토큰 없이 열리는 건 `/m`·아이콘·`/api/mobile/pair|ping`, `/`는 `/m`으로.
  원본 PDF는 새 창이라 `?t=토큰`도 받는다(그 경로만). 그래서 `--server-only --host 0.0.0.0`도 이제 인증이 있다 — 시작할 때 30분짜리 연결 코드를 콘솔에 찍는다.
- 시험(빈 data, 이 리포 사본): 토큰 없이 /api/notes 401, 토큰으로 /api/status·/api/keys·POST /api/settings·DELETE /api/notes 403, 메모 저장·문서 열기·찾기 흘려 받기 200,
  휴대폰에서 만든 대화가 데스크톱 /api/chats에 보임, Pixel 7 화면(Playwright)에서 QR 주소(#pair=)로 열어 바로 연결.
- 남은 것: HTTP라 휴대폰에서 '앱 설치'(서비스 워커)는 안 되고 홈 화면 바로가기만 된다 — 필요하면 `tailscale serve`로 HTTPS. 휴대폰이 PC 없이 혼자 찾는 건(`portable_index.py` 색인 파일) 아직 안 만듦.

## 📲 안드로이드 앱 → 저장소 `inpusanstation-code/hearth-mobile` (2026-11-13)
- 휴대폰 앱은 **기본이 휴대폰 모드**(v1.2, PC 없이 휴대폰 폴더를 휴대폰에서 색인·검색·AI 답) — PC 연결은 선택. 자세한 건 hearth-mobile CLAUDE.md.
- 앱 코드(`android/`)는 **hearth-mobile** 저장소로 옮겼다(Five Ways ↔ five-ways-mobile처럼). 처음 v1.0은 이 저장소 `android/`에서 만들었고, v1.1부터 그쪽에서.
  자세한 구조·업데이트·빌드는 그 저장소의 CLAUDE.md.
- 이 저장소에 남은 휴대폰 쪽: 서버(`mobile_link.py`, `/api/mobile/*`, 짝짓기 답의 `port`·`addresses` — 앱이 PC의 다른 주소를 기억), 브라우저용 `/m` 화면 `ui/mobile.html`.
  **`ui/mobile.html`은 hearth-mobile에도 같은 파일이 있다** — 앱은 hearth-mobile main의 것을 GitHub에서 받아 쓰고, 이 저장소의 것은 PC가 브라우저에 내보낸다. 고치면 둘 다.
  앱용 코드는 `window.AndroidApp`이 있을 때만 돈다(앱 저장소·`pcPaired`·`reconnect`·`hearthBack`·`hearthUpdate`·📲 앱 업데이트 카드).
- **⬇ claude.ai 결과물을 휴대폰에 저장**(2026-11-20, 앱 v1.23): 앱 안 창이 결과물 상자(`<uuid>.frame.claudeusercontent.com/_f/…?__frame_v=…` — 로그인 없이 받힘)를 받아
  claude.ai 실행 틀(`<!-- frame-runtime -->…`)을 빼고 CDN 스크립트·CSS를 넣어 `받은 문서/<제목>.html`로(자세한 건 hearth-mobile CLAUDE.md, `ClaudeSave.kt`). 이 저장소엔 같은 `ui/mobile.html`만 맞춤(휴대폰 모드 기능이라 PC 쪽 API 변경 없음).
  데스크톱도 같은 방식 → 아래 '⬇ claude.ai 결과물을 볼트에'.
- 휴대폰 화면이 새 API를 쓰면 `mobile_link.ALLOWED`에도 넣는다(아니면 휴대폰에서 403).
- **📲 휴대폰 폴더 → PC**(2026-11-13, 사용자: "폰에서는 PC 걸 볼 수 있는데 PC에서는 폰 걸 못 본다" — 휴대폰 모드 폴더의 문서는 휴대폰에만 있었다): 휴대폰 앱 v1.14(`PhoneSync.kt`)가 보낸다.
  `GET|PUT|DELETE /api/mobile/phone-files?path=`(+`&mtime=` 휴대폰 수정 시각을 그대로 `os.utime`) · `POST /api/mobile/phone-files/done`(색인 `request_sync`) — 기기 토큰만(`_phone_root`: 그 기기 이름 폴더 `볼트/휴대폰 문서/<기기 이름>/`),
  경로는 그 폴더 안·점 파일 없음·Hearth가 읽는 형식만(`_phone_file`), 300MB까지, 지우기는 휴지통. `휴대폰 문서`는 `PHONE_DIRS`에 있어 📱 폰으로 보인다.
  이 폴더는 휴대폰 것을 비춰 두는 곳이라 PC에서 고친 것은 다음 동기화 때 휴대폰 판으로 덮일 수 있다.

## 휴대폰 기능을 데스크톱에도 + 휴대폰 PC 연결 모드와 같은 데이터 (2026-11-13, 사용자: "모바일에만 있는 기능 데스크톱에도, 연동되게 싱크")
- 사용자가 고른 범위: 북마크·주석 / 고른 글 상자 / 녹음 파일로 노트 / 전자책·DOCX·HTML 서식 보기, 싱크는 **PC 연결 모드에서 같은 데이터**(휴대폰 모드(휴대폰 폴더)는 따로 둔다).
- **🔖 북마크·💬 주석** `mark_store.py`(`data/marks.json`) + `GET/POST /api/marks`, `DELETE /api/marks/{id}` — 휴대폰 mobile.html과 같은 모양 {id, path, title, kind pdf|frame|text, page, para, idx, where, text, note, ts, edited}.
  데스크톱: 글을 끌어 고른 상자의 [🔖 북마크]·[💬 주석](주석 창 `mkEditModal`, Ctrl+Enter 저장), 문단 왼쪽 노란 띠(글 보기·서식 보기 `paintMarksIn` — 덩어리 순번 → 글 앞 24자로 `mkLocate`),
  PDF 앱 보기는 글자 층에 노란 칠(CSS Highlight `hmark`, 글 첫 줄 앞 28자를 그 쪽에서 `rangesIn`), 정보 줄 칩 [🔖 n · 💬 n] → 목록(`openMarksModal`), 팔레트 "🔖 모든 북마크·주석" → 모두(✕ 지우기, 📤 노트로 모으기), 누르면 `jumpMark`(문서 열기 → 그 자리로 굴리고 반짝).
  휴대폰 PC 연결 모드는 `marksAll/marksSave`가 이 API를 쓴다(받아 둔 목록 + 바뀐 것만 POST/DELETE, 문서를 열 때·🔖 보기에서 다시 받음) → 데스크톱에서 단 것이 휴대폰에, 휴대폰에서 단 것이 데스크톱에.
- **고른 글 상자**(예전 `selBubble`의 🔗 링크·# 태그를 넓힘): 노트 읽기·AI 정리본·PDF 앱 보기(글자 층)·서식 보기(iframe — 그 문서에 mouseup) 어디서 고르든(`captureAny`/`captureFrame`)
  [묻기 칸] 📋 복사 · 🌍 웹 검색 · 🔎 문서에서 찾기(Ctrl+F 찾기 줄에) · 📖 뜻(40자 이하) · 💡 쉽게 설명 · 📝 요약 · 🌐 영어로/한국어로 · 🔖 · 💬 · (노트 읽기의 300자 이하만) 🔗 링크 · # 태그.
  답은 오른쪽 아래 답 칸(`#ansPanel`: 흘려 받기·이어 묻기·⏹·답 복사·대화에서 이어 보기) ← **`POST /api/passage/stream`**(kind passage|doc, 휴대폰과 같은 프롬프트 `prompts.PASSAGE_SYSTEM/DOC_SYSTEM`, doc은 서버가 문서 글을 읽어 3만 자(Ollama 6천 자)까지, history [{q,a}], chat_id면 '📄 문서 이름' 대화에 남김, 멈춤은 /api/chat/stop).
  문서 전체: 메타 줄 [💬 문서에 묻기]·[❓ 확인 문제], 팔레트 "지금 문서 요약·핵심 정리·확인 문제". 휴대폰 PC 연결 모드의 답도 이 API(예전엔 RAG 묻기).
- **🎧 녹음 파일로 노트**: 탐색기 위 [🎧 녹음]·팔레트 → `recModal`(정리 방식 고르기 → 파일) → **`POST /api/notes/transcribe`**(`transcribe.py`: 설정의 Gemini 키면 소리를 직접(14MB 넘으면 서버에서 Gemini 파일 올리기 — 브라우저처럼 CORS에 막히지 않음, m4a는 audio/mp4 → 400이면 audio/aac), 없으면 OpenAI Whisper(25MB), 정리는 지금 AI로 `prompts.REC_SYSTEM`)
  → [✨ 정리한 메모 | 🎧 받아쓴 글] 오가기 → [📝 새 노트로 열기] = `openNewNoteEditor('녹음 메모/날짜 제목.md')`(Ctrl+S로 저장). 휴대폰 PC 연결 모드의 녹음 메모도 이 API(키는 PC에).
- **서식 보기** `doc_render.py` + `GET /api/notes/rendered?path=`: DOCX(**mammoth** — 새 의존성), EPUB(차례대로 장, 그림은 data:, 책 CSS·스크립트 뺌, DRM 안내), FB2, HTML(원문, 같은 폴더 파일은 `GET /api/notes/asset/<경로>` — 볼트·소스 안, 그림·CSS·글꼴·소리·영상만;
  `?path=` 꼴은 base로 상대 경로가 안 풀려 경로 꼴을 둠). 노트 읽기에서 `renderRichPreview`가 [📄 문서 모양/📖 책 모양/🌐 HTML 모양 | 📝 뽑은 글](형식별 기억 `hearth_view_<kind>`)·스크립트 막은 iframe(`#richFrame`, 높이는 내용에 맞춤),
  전자책은 글자 크기 가−/가+ · 읽기 색 5가지(휴대폰과 같은 `BOOK_THEMES`). 스크립트 HTML은 "멈춘 모양 — 파일 위치에서 브라우저로" 안내. MOBI는 서식 보기 없음(뽑은 글만). 휴대폰 PC 연결 모드의 문서 모양 보기도 이 API.
- **▶ 실행해서 보기**(2026-11-20, 사용자: claude.ai에서 받은 HTML 결과물처럼 스크립트로 움직이는 HTML): 서식 보기 iframe은 스크립트를 막으므로, 스크립트가 든 HTML이면 보기 줄에 [▶ 실행해서 보기]·[🌍 브라우저로]
  (+ 탐색기 줄 우클릭·팔레트) → `POST /api/notes/run {path, browser}`(볼트·소스 안 .html/.htm/.svg, 휴대폰 ALLOWED에 없음): `webview.create_window`로 **file:// 주소** 새 창(`server.WINDOW`가 있을 때 — 없으면 기본 브라우저 `os.startfile`).
  출처가 앱(127.0.0.1)과 달라 그 페이지 스크립트는 노트·키 API 답을 읽지 못하고, 같은 폴더 CSS·그림은 상대 경로로 그대로. 본 창을 닫으면 `window.events.closed` → `os._exit(0)`(실행 창이 남아도 끝나게).
  시험(리눅스): 버튼·엔드포인트(200·md 400·볼트 밖 404). **실제 Windows의 새 창(WebView2 file://)은 아직.**
- **🔗 링크로 가져오기**(2026-11-20): 탐색기 위 [🔗 링크]·팔레트 → `#urlModal`(클립보드의 주소를 미리 채움) → `POST /api/notes/import-url {url}`(이 PC만): requests로 받아(60MB까지) 기본 볼트 `받은 문서/<제목>.확장자`
  (HTML은 `<title>`, 그 밖은 주소의 파일 이름 · 형식은 확장자 → content-type, 같은 내용이면 다시 쓰지 않음) + 색인 → 화면이 그 문서를 연다.
  HTML엔 `<base href=원래 주소>`(+ 가져온 곳 주석)를 끼워 그 사이트의 CSS·그림이 그대로 — `doc_render`가 문서의 http(s) base를 보면 asset 경로 대신 그 주소를 base로. 봇 확인 화면만 오면 이유를 오류로.
  **claude.ai 링크는 받지 않는다**(서버는 400 + 안내 — 화면은 보내기 전에 걸러 `urlClaudeChoices`: [▶ Hearth 창에서 보기](`POST /api/open-link` — claude.ai·claude.com https만, `webview.create_window(url)` 따로 창, 창이 없으면 기본 브라우저; 노트 속 claude.ai 링크 클릭도 가로채 같은 창 `openClaudeLink`) · 이름 칸 + [🔖 링크를 노트로 남기기](`POST /api/notes` → `받은 문서/<이름>.md`, 머리말 source·#claude링크 + 열기 링크, 휴대폰 `claudeLinkSheet`와 같은 꼴)): `/chat/`은 로그인 뒤, `/public/artifacts/`도 빈 SPA 틀(Cloudflare)이고 내용은 Claude 내부 API로 그려진다 → 결과물을 내려받아 [📤 가져오기].
  시험: 로컬 사이트 HTML(상대 CSS 색이 서식 보기에 적용·실행 단추)·PDF·claude.ai 거절·ftp 거절.
  **휴대폰도**(2026-11-20, 문서 탭 [🔗 링크] · v1.21부터 다른 앱에서 공유 → Hearth): PC 연결 모드는 이 API(`mobile_link.ALLOWED`에 넣음 — 기기 토큰은 문지기가 확인), 휴대폰 모드는 앱 v1.20 `UrlImport.kt`. HTML 머리 주석에 시각을 넣지 않는다(다시 가져와도 같은 파일).
- **⬇ claude.ai 결과물을 볼트에**(2026-11-20, 사용자: "데스크톱도 같은 방식으로" — 휴대폰 v1.23과 같은 규칙, `claude_save.py`): 결과물은 상자 `<uuid>.frame.claudeusercontent.com/_f/<판>/?__frame_v=…`에 그려지고
  그 문서 = 실행 틀(`<!-- frame-runtime -->…`) + 결과물 HTML, 주소는 로그인 없이 받힌다. pywebview는 요청을 가로챌 수 없어서 **링크 창(claude.ai 화면)에서 `iframe#frame-content`의 src를 `evaluate_js`(`PROBE_JS`)로 읽는다**(상자 안은 다른 출처라 못 읽어도 src는 읽힘).
  `/api/open-link {url, save}` → 창 + `_claude_watch`(0.5초마다 약 5분: 주소를 찾으면 왼쪽 아래 [⬇ Hearth에 저장] 단추를 끼움 `_CLAUDE_BTN_JS` — style은 CSSOM으로(CSP), 다시 그려져 사라지면 다시; save면 한 번 눌러 줌)
  → 단추 = 창의 `js_api` `_ClaudeLinkApi.save()`(인자 없음 — 주소는 서버가 창에서 다시 읽음) → `claude_save.save_to_vault`: 실행 틀 빼기 · CDN `<script src>`(모듈 빼고)·`<link stylesheet>` 글 안에 넣기(Google 글꼴만 링크) ·
  HTML이 상대 경로로 가리키는 파일(여러 파일 결과물)은 같은 상자 폴더에서 받아 `받은 문서/<제목>/index.html`과 함께(상자 폴더 밖·`_`로 시작하는 경로 뺌), 아니면 `받은 문서/<제목>.html`(같은 내용이면 다시 안 씀, 다르면 "(2)") · 머리 주석에 원래 링크
  → 본 창 `hearthClaudeSaved({id,path,name,title})`(목록 새로 받고 그 문서 열기 → ▶ 실행해서 보기). **창 상태는 `_CLAUDE_LINKS` 표에** — pywebview는 JS가 부른 이름을 밑줄 이름까지 getattr로 따라가므로 api 객체에 창을 붙이면 claude.ai 화면이 그 창 기능을 부를 수 있다.
  화면: 링크 창 claude.ai 선택지(`urlClaudeChoices`)에 결과물 링크면 [⬇ 볼트에 저장하고 보기](`openClaudeLink(url, true)`). 창이 없으면(서버만) save는 400.
  시험: 실제 claude.ai 결과물 화면(Playwright)에서 PROBE → 단추 끼우기 → 누르기 → ✅ + 볼트에 파일, 저장본은 three.js를 넣어 인터넷을 막고 3D까지(휴대폰 판과 같은 결과), 여러 파일 흉내(CSS·JS·그림 + `../` 거름), 서버 `save()` → 본 창 알림, 화면 버튼 → `{url, save:true}`.
  **실제 Windows WebView2 창(js_api가 claude.ai 화면에 붙는지·evaluate_js·단추)은 아직.**
- **claude.ai 화면을 Ctrl+S로 저장한 HTML**(2026-11-20, 사용자: 공개 결과물 링크를 Ctrl+S → Hearth에선 빈 틀, **브라우저에선 잘 됨**): 결과물은 열 때 claude.ai 스크립트가 불러오므로
  스크립트를 막는 서식 보기에선 빈 틀. `doc_render`가 `claude_shell`(claudeusercontent·assets-proxy.anthropic·"사용자가 생성한 것으로 검증되지 않았습니다")을 알려 주면
  보기 줄 아래 주황 안내 `.rich-warn` + 큰 [▶ 실행해서 보기]·[🌍 브라우저로](인터넷이 필요할 수 있음 — 오프라인으로 되는지는 확인 못 함, 글이 거의 없어 검색에는 안 쓰임). (처음엔 '결과물이 빠졌다'고 잘못 안내했다.)
  휴대폰 화면도 같은 규칙(`CLAUDE_SHELL`) — 실행 띠 `#runBar.rb-claude`(주황), PC 연결 모드의 PC 문서는 실행 단추 없이 'PC Hearth에서 ▶ 실행해서 보기로' 안내(스크립트 HTML 모두).
- **FB2 색인**: `document_extractor`에 .fb2(`doc_render.fb2_markdown` — 장 제목 ##, 문단).
- **한글(HWP·HWPX) 문서 모양**(2026-11-16, 사용자: "PC에서도 한글 문서 모양으로"): `hwp_render.py` — 휴대폰 화면 `hwpHtml`/`hwpxHtml`을 파이썬으로 옮김(olefile, 레코드 나무: 문단·글자 모양·문단 모양·표(병합 칸)·그림·글상자 / HWPX xml).
  압축 풀기는 `zlib.decompressobj(-15)`(끝 뒤 남은 바이트 괜찮음), 그림은 data: 주소 — **Pillow**(새 의존성)로 1200px 넘으면 줄이고 BMP 등은 JPEG(투명은 PNG): 사용자 15MB HWP가 38MB → 2.8MB HTML·1초. Pillow가 없으면 원본 그대로.
  `doc_render.render` kind `hwp`, 데스크톱 `RICH_EXT`에 hwp·hwpx(`richKindOf` → 'docx' 모양), 휴대폰 PC 연결 모드도 `/api/notes/rendered`로 같은 것. 배포용·암호 문서는 이유를 오류로.
- `mobile_link.ALLOWED`에 /api/notes/rendered · /api/marks(GET|POST, DELETE /{id}) · /api/passage/stream · /api/notes/transcribe.
- 시험(빈 data, 시험 문서 6개, CDN이 막혀 Tailwind 없이·pdf.js는 npm 판): 서식 보기 4형식(그림 포함)·전자책 색, 고른 글 상자 버튼·답(가로챈 흉내 AI), 주석 → 서버 저장 → 띠·칩, 휴대폰이 단 PDF 북마크 → 칠·목록·그 자리로, PDF 글자 층 고르기, 녹음 → 새 노트.
  휴대폰 화면을 PC의 /m으로 열어(PC 연결 모드): DOCX 문서 모양, 데스크톱 북마크가 🔖 1로 보임, 휴대폰 북마크가 서버에, 답이 /api/passage/stream, 녹음이 /api/notes/transcribe. **실제 AI·실제 녹음·실제 휴대폰은 아직.**

## 🎤 말로 쓰기 · 🔔 업데이트 알림 · 📱/💻 문서 출처 (2026-11-13)
- **🎤 말로 쓰기**(사용자: "왜 여긴 메모에 말로 쓰기가 없나"): 노트 편집기 머리(`#noteRawPane`)의 [🎤 말로 쓰기] + 다듬기 방식(✨ 깔끔하게 `voice` / 📋 목록으로 `voice_list` / 그대로 `voice_raw`, 기억 `hearth_dict_style`) — 팔레트에도.
  MediaRecorder(마이크, 레벨 막대·시간) → ⏹ → 브라우저에서 16kHz 모노 WAV로(`toWav16k` — Gemini가 webm을 안 받을 수 있어서) → `/api/notes/transcribe`(style voice… → `transcribe.tidy`가 `prompts.VOICE_SYSTEM`(휴대폰 말로 쓰기와 같은 문구)으로 군말·되풀이·말하다 고친 부분만 정리, 말투 그대로)
  → 녹음 시작 때 커서 자리에 `insertText`(Ctrl+Z 됨) → 띠(`#dictBar`) [✨ 다듬은 글 | 🎤 원래 말 | ↩ 넣기 전] 오가기(`dictSwap` — 그사이 그 부분을 고쳤으면 바꾸지 않음). 읽기 모드였으면 분할 편집으로 연다.
  마이크가 막히면 Windows 설정 → 개인 정보 → 마이크 안내. WebView2의 마이크 허락 창은 실제 PC에서 아직 확인 못 함.
- **🔔 업데이트 알림**(사용자: "hearth mobile처럼 git에서 업데이트 알림"): `updater.py` — 이 폴더가 git 저장소면 켤 때(20초 뒤)·30분마다 `git fetch origin main`(이 PC의 git 자격 증명, 창 없이) → `HEAD..origin/main` 커밋 수·제목.
  화면은 30초 뒤·10분마다 `/api/update/status`를 보고 위쪽 띠 `#updBanner`("새 버전이 있습니다 — 커밋 n개" · 무엇이 바뀌었나(커밋 제목 15개) · [⬇ 업데이트] · [나중에] — 그 커밋에서 다시 안 띄움 `hearth_upd_snooze`).
  [업데이트] = `/api/update/apply`(`git pull --ff-only` — 손으로 고친 코드·갈라진 커밋이면 멈추고 이유) → "받았습니다 — [↻ 지금 다시 켜기]" = `/api/update/restart`(run.bat을 띄우고 1.2초 뒤 이 프로세스 끝 — 새 의존성은 uv sync가 깐다; 저장 안 한 노트가 있으면 먼저 묻는다) — `cmd /c run.bat` + 새 콘솔. `start run.bat`은 cmd /K로 열려 다 켜진 뒤에도 검은 창이 남았다(사용자 지적).
  `run.bat`도 끝에서 그 창이 run.bat만을 위해 열린 것이면(`%cmdcmdline%`에 run.bat) `exit 0`으로 닫는다 — 예전 앱의 다시 켜기(cmd /K)로 열린 창도. 열린 콘솔에서 run.bat을 친 경우는 그대로 둔다.
  팔레트 "🔔 업데이트 확인". 휴대폰 ALLOWED에는 넣지 않았다(데스크톱만).
  **늘 보이는 🔔**(사용자: "위에 업댓 종이 안 보인다" — 띠는 새 버전이 있을 때만 떠서): 탭 줄 오른쪽 `#updBell`, 새 버전·받은 뒤면 빨간 점(`#updDot`), 툴팁에 지금 판.
  누르면 새 버전이 있을 땐 띠를 다시 펼치고(나중에 해도), 없으면 바로 확인(`updBellClick`). 켠 뒤 3초에 한 번 먼저 본다.
- **📱/💻 문서 출처**(사용자: "휴대폰에서 온 문서인지 데스크톱 문서인지 태그든 색이든 직관적으로"): `server.note_origin` — 경로에 '모바일 메모'·'모바일 업로드'·'Hearth 메모' 폴더가 있거나 머리말 `source: 모바일`이면 phone, 아니면 desktop.
  `/api/notes`의 각 문서·`/api/notes/detail`에 `origin`. 데스크톱: 탐색기 줄 끝 청록 📱(휴대폰 것만 — 다 달면 시끄럽다), 노트 메타 줄 배지 "📱 휴대폰에서"(청록)/"💻 PC"(남색). 휴대폰 화면도 같은 규칙(`isPhoneDoc`).
  북마크·주석에도 `dev`(phone|desktop) — 목록에 📱/💻(예전 것은 desktop으로 본다).
  **모든 문서에 글자 태그**(사용자 두 번째 지적: "폰에서도 컴에서도 구분이 안 간다, 태그를 붙여" — 휴대폰 것에만 📱를 달아 PC 문서엔 아무 표시가 없었다):
  탐색기 파일 줄마다 `📱 폰`(밝은 청록)/`💻 PC`(차분한 남색), 폴더 줄은 휴대폰 문서가 있으면 `📱 폰 n`, 노트 구역 머리 `💻 n · 📱 m`(`#noteOriginSum`).
  휴대폰 화면도 같게(PC 연결 모드: 줄마다 📱 폰/💻 PC, 목록 위 요약 `#noteSrc`, 폴더 칩 / 휴대폰 모드: 모두 `📱 폰`·"이 휴대폰 폴더의 문서").
  → **다른 쪽 것에만 표시**(사용자 세 번째: "PC에서는 PC 태그, 폰에서는 폰 태그를 달 필요가 없다"): PC 화면은 휴대폰 문서에만 `📱 폰`(파일·폴더·머리 `📱 n`·메타 배지·북마크 📱),
  휴대폰 화면은 PC 문서에만 `💻 PC`(PC 연결 모드 — 줄·폴더·문서 배지·북마크 💻, 휴대폰 모드는 표시 없음).
- 같이 고침: 탐색기 맨 위 버튼 이름이 잘림(🎧 녹음이 늘어) → 이름 숨기는 폭 17.5rem → 25rem, "수정됨" 표시가 세로로 꺾이던 것 → `shrink-0 whitespace-nowrap`.

## 노트 도구 줄 정리 (2026-11-13, 사용자: "메뉴가 난잡 — 중복 정리, UI/UX, 기능을 카테고리별로")
- 한 줄: 왼쪽 [📄 경로 칸 · 📂 · 수정됨] / 오른쪽 **[보기]** [📖 읽기 | ✨ 정리본 | ✏️ 편집 | 🌗 분할 | 📄 원본 PDF(PDF만)] · **[🤖 AI ▾]** · [💾 저장] · [🗑️].
  `pickView(mode)`: 정리본 = `pickReadView('ai')`(문서면 기억 `hearth_read_tidy`), 읽기로 오면 그 기억을 끈다. 정리본 단추는 코드 파일에서 숨김. `setNoteEditorMode`가 tidy 단추도 칠한다.
- **🤖 AI 메뉴**(`#aiMenu`, 바깥 클릭·Esc로 닫힘): 💬 묻기(이 문서에 묻기 → 답 칸 / 다른 노트와 함께 묻기 → AI 대화 탭) · 📚 정리·학습(핵심 요약·학습노트로·확인 문제·표·데이터 분석) ·
  💾 노트로 남기기(요약 정리본 .md 저장 · 보기 좋게 정리 보기) + 끝에 "글을 끌어 고르면 그 부분만…" 안내.
  누를 수 있는 것과 설명 구분(사용자: "어디가 선택 가능하고 어디가 설명인지 모르겠다"): 구역 이름 `.ai-sec`는 이모지 없는 작은 흐린 글 + 위 선(누를 수 없음),
  항목 `.ai-item`은 아이콘 칸(`.ai-ic`) + 굵은 이름 + 흐린 설명 + 마우스 올리면 보라 테두리·›, 안내 `.ai-tip`은 회색 상자.
- 없앤 중복: 도구 줄의 '이 문서로 질문'·'보기 좋게 정리'·'AI 분석·정리' 단추, 메타 줄 오른쪽 6개(문서에 묻기·확인 문제·핵심요약·학습노트화·표·데이터분석·정리본 .md 저장) — 모두 AI 메뉴로,
  읽기 칸 머리 `#readSwitch`와 정리 칸 머리의 [📄 추출 원문 | ✨ AI 정리본] 두 벌 — 보기 단추로(정리 칸의 상태·멈춤·이어서·💾 정리본 저장은 그대로). 메타 줄은 형식·출처·태그·링크·칩·최근 수정만.

## 🪟 Windows '연결 프로그램'에 Hearth (2026-11-20, 사용자: "윈도우 연결된 프로그램 목록에 뜨도록")
- `Hearth.exe`(폴더 맨 위, 46KB, 저장소에 올림): `launcher/hearth_launcher.c` + `launcher/hearth.rc`(아이콘 hearth.ico·이름 "Hearth" 판 정보 — 목록에 Python이 아니라 Hearth로 뜨게).
  같은 폴더 `.venv\Scripts\pythonw.exe start.py <인자>`를 켠다, .venv가 없으면 run.bat(새 콘솔). 다시 만들기(리눅스 MinGW):
  `x86_64-w64-mingw32-windres launcher/hearth.rc -O coff -o hearth_res.o && x86_64-w64-mingw32-gcc -municode -mwindows -Os -s launcher/hearth_launcher.c hearth_res.o -o Hearth.exe`.
- `win_assoc.py`: 켤 때마다 뒤에서 HKCU에 등록(관리자 권한 없음, 바뀐 게 있을 때만 쓰고 `SHChangeNotify`) — ProgID `Hearth.Document`(열기 = `"Hearth.exe" "%1"`), `Applications\Hearth.exe`(FriendlyAppName·SupportedTypes),
  `EXTS`(pdf·hwp·hwpx·docx·doc·xlsx·xls·csv·tsv·pptx·md·txt·epub·fb2·mobi·html·rtf) `.확장자\OpenWithProgids`. **기본 앱은 바꾸지 않는다** — 사용자가 '항상 이 앱으로'를 고를 때만.
- `start.py`: 남은 인자 중 있는 파일 = 열 파일. Hearth가 이미 켜져 있으면 `/api/open-external`로 넘기고 창을 더 띄우지 않는다, 아니면 켜고 서버가 준비되면 넘긴다(`server.WINDOW = window`).
- `POST /api/open-external {path}`(이 PC만 — loopback·휴대폰 포트 아님, ALLOWED에 없음): 볼트·자료 소스 안이면 그 경로, 밖이면 기본 볼트 `받은 문서/`에 복사(같은 파일이면 다시 쓰지 않음, 이름이 겹치면 "이름 (2)") + 색인.
  창을 앞으로(restore·show·잠깐 on_top) + `evaluate_js(hearthOpenExternal)`, 30초 동안 `/api/status`의 `open_request`로도(막 뜬 창) → 화면 `hearthOpenExternal`(id로 한 번만) → `openNoteByTitleOrPath`.
- 시험(리눅스): 엔드포인트(복사·같은 파일 다시·볼트 안·없는 파일 404·형식 400·다른 기기 401), 화면이 상태 확인으로 받은 문서를 엶. **실제 Windows 레지스트리·탐색기 목록·Hearth.exe 실행은 아직.**

## 대화 세션 (2026-10-27)
- `chat_store.py`: `data/chats/<id>.json` 하나가 대화 하나. localStorage에 두지 않는다(포트가 바뀌면 브라우저 저장소가 바뀐다).
- `/api/chat/stream`에 `chat_id`를 주면 서버가 끝날 때(멈춤·끊김 포함) 질문·답·출처를 저장하고, 이어 묻기 history도 저장된 대화에서 다시 조립한다.
  대화는 첫 질문을 보낼 때 만든다(빈 대화가 쌓이지 않게). 문서 분석 결과는 `/api/chats/{id}/messages`로 덧붙인다.
- 왼쪽 탐색기는 접이식 구역(💬 대화 → 질문들 / 📂 노트 폴더 트리 / 🏷️ 태그). 구역 펼침 상태만 localStorage(`rag_sidebar`)에 둔다.
  **폴더는 앱을 켤 때 모두 접힌 채로**(사용자 요청, 2026-10-28) — 지난번 펼친 폴더를 되살리지 않고, 시작 때 '마지막 노트' 자동 열기·다시 읽기(`remember=false`)는 폴더를 펼치지 않는다.

## 화면 구조 (Obsidian식, 2026-10-27)
- 왼쪽 리본(`#ribbon`, 늘 보임) · 탐색기(`#leftSidebar`) · 탭 줄(`#tabBtn-*`, 노트 탭 이름 = 지금 노트) · 아래 상태 줄(`footer`).
  예전 머리글의 id(`headerLlmBadge`, `headerNoteCount`, `syncBtn` …)는 새 자리로 옮겨 그대로 쓴다.
- 색은 Obsidian 기본 테마 값(`--bg-canvas` #1e1e1e, 강조 #8a5cf5). 밝은 테마는 Tailwind `text-*-200/300/400`을 진한 색으로 덮어쓴다.
- **창 제목 줄 색**(2026-11-20, 사용자: "상단 title 패널 부분도 색깔 맞춰줄 수 있나" — Windows가 그리는 흰 제목 줄만 따로 놀았다): `win_titlebar.py` — DwmSetWindowAttribute로
  Windows 11(빌드 22000+)은 제목 줄 색 35·글자색 36·테두리 34를 탭 줄과 같게(어둡게 #262626/#dadada/#363636, 밝게 #f6f6f6/#222222/#e0e0e0), Windows 10은 어두운 제목 줄(20, 옛 빌드 19)만(색은 시스템 #202020 근처).
  이 프로세스의 보이는 최상위 창 모두(EnumWindows + pid, 주인 있는 작은 창 빼고), 바꾼 뒤 SetWindowPos(FRAMECHANGED)로 다시 그림. 함수 인자 형식을 정해 둠(64비트 창 핸들).
  창이 뜰 때 `win_titlebar.follow(window)`(본 창·▶ 실행해서 보기 창·claude.ai 링크 창, 지금 테마로) + 화면 `initTheme`·`toggleTheme` → `syncTitlebar` → `POST /api/ui/titlebar {theme}`(이 PC만). **실제 Windows에서는 아직 확인 못 함.**
- 명령 팔레트 `PALETTE_COMMANDS`(Ctrl+P) · 노트 빠른 열기(Ctrl+O). 새 기능을 만들면 팔레트에도 넣는다.
  팔레트 키보드(2026-11-20, 사용자: "Ctrl+P 메뉴를 화살표로 고를 수 없다" — 검색어가 비면 그릴 때마다 `paletteSel = 0`으로 되돌리던 버그): `paletteSel` -1 = 입력칸, 0… = 목록 줄.
  ↑↓로 입력칸 → 첫 줄 … 마지막 줄 → 입력칸 한 바퀴, PgUp/PgDn 8줄, 입력칸에서 Enter = 맨 위 줄, 글을 치면 0(oninput), 한글 조합 중 ↑↓는 무시. 고른 줄은 보라 바탕 + 왼쪽 띠, 입력칸에 있으면 입력칸 밑줄(`.pal-in`).

- 오른쪽 버튼 끌기 스크롤은 스타터 키트 `common.js`와 같은 방식(`setupMouseGestureBrowsing`, 8-B): 커서 아래 칸만 위아래로,
  4px 넘게 끌어야 시작, 안쪽 칸이 끝나면 바깥 칸으로, 끈 뒤엔 우클릭 메뉴를 먹는다. 설정 `drag_scroll`(follow|grab|off)·`drag_scroll_speed`(기본 1.5).
  예전 제스처 엔진(양방향·여러 칸 동시·HUD·밀어 보이기)은 "너무 과하다"는 말을 듣고 2026-10-27에 걷어냈다 — 다시 키우지 않는다.
  **문서 상자(iframe)에서도**(2026-11-20, 사용자: "엑셀이나 다른 문서를 볼 때도 우클릭 브라우징" — 엑셀·한글·워드·전자책·HTML 모양은 iframe이라 마우스가 상자 문서에만 가서 안 됐다):
  처리를 `dsDown`·`dsMove`·`dsUp`·`dsMenu`로 떼어 `hookFrameDrag(fr)`가 상자 문서에도 건다(`#richFrame`·`#xlFrame` onload). 좌표는 바깥 화면 기준(상자 top + 상자 안 clientY), 굴리는 칸은 상자를 품은 칸(`scrollableAt(fr)`). 브라우저 PDF 보기(iframe)는 여전히 안 됨 — 앱 PDF 보기를 쓴다.

## 지식 그래프
- 전체: 노트 → 폴더 → 위 폴더를 점·선으로 이어 폴더별로 묶는다(이 볼트는 [[위키링크]]가 거의 없어서 묶지 않으면 점만 흩어진다).
  색 = 맨 위 폴더. 글자는 맨 위·큰 폴더와 확대·마우스 올린 이웃만. 다 퍼지면 한 번 자동 맞추기(사용자가 움직였으면 안 함).
- 검색 결과: `/api/chat`(mode=search, top_k 60) 조각을 노트로 모아 상위 20개. 질문을 가운데, 거리 = 점수·순위, 크기 = 관련도.
  답변 카드의 [🕸️ 그래프]는 그 답의 출처로 같은 그래프를 만든다.
- **답변·질문의 [🕸️ 그래프]**(2026-11-02, 사용자: "질문과 관계없는 예전 그래프가 뜬다"): 탭을 옮기며 하던 자동 그리기(예전 그래프 다시 그리기·지금 문서 위주)의
  답이 늦게 와 답변 그래프를 덮었다 → `graphNoAuto`로 그 자동 그리기를 건너뛰고(`initGraphSimulation(sizeOnly)`, `docFocusSeq++`로 늦은 답 버림) 그 답의 그래프만.
  질문 글은 방금 받은 답이면 `card.graphQuery`, 저장된 대화를 다시 연 답이면 위 질문 말풍선. 사이드바 질문 줄의 '이 질문의 그래프'도 같은 길.
  **관계도**(`graphSearch.answer`): 가운데 질문 → 인용한 문서(거리 = 점수) + 인용한 문서끼리 핵심어가 겹치면 청록 선(`/api/notes/relations` →
  `rag_engine.doc_relations`: 연관 문서와 같은 TF-IDF 겹침, 2개 이상·0.03 이상, 굵기 = 겹침), 점을 고르면 선 위에 겹치는 말. 목록·카드에 "인용: 페이지 3 · 2. 구술시험"
  (그 질문에서 인용한 부분)과 "함께 인용된 문서와 겹치는 말". 관계는 1.5초 안에 오면 함께, 늦으면 받은 뒤 다시 그림.
  시험(내 볼트 색인): 대항해시대 전시안내 ↔ 대항해 패널원고(정화·대원정·함대·마젤란), 구술시험 참고자료 ↔ 법정 통역인 편람(피고인·증인·재판장), 서로 무관한 묶음끼리는 선 없음.
- 대화: `showChatGraph(id)` — 저장된 대화의 답 출처(`sources`)로 대화(가운데) → 질문(원 위에 고정, 같은 노트를 인용해도 겹치지 않게) → 인용 노트.
  여러 질문이 인용한 노트는 선이 여러 개·점이 크다. 사이드바 대화 행의 🕸️, 그래프의 [대화] 모드, 팔레트에서 연다.

## 링크·태그 걸기 (Obsidian처럼)
- 텍스트 노트(.md·.txt): 고른 글을 `[[대상|글]]` / `#태그`로 바꾼다(편집기 `execCommand('insertText')` → Ctrl+Z 가능, 저장은 Ctrl+S).
- 원본을 고칠 수 없는 문서(PDF·HWP·DOCX…): 원본은 두고 같은 폴더 `파일 (연결).md`에 `- 「글」 (n번째) → [[대상]]` 줄로 적는다
  (`cloud_sync.read/write_annotations`, `/api/notes/annotate`). 같은 글이 여러 번 나오면 고른 그 자리(n번째)만 링크로 겹쳐 그린다.
  `_merge_companions`가 메모의 링크·태그를 원본 항목에 합친다 → 그래프·역방향 링크·태그 거르기에서 원본이 연결된 것으로 보인다. 메모는 탐색기·그래프에서 숨긴다.
- 링크 이름: .md는 확장자 없이, 다른 형식은 파일 이름 그대로(`linkNameFor`), 같은 이름이 여럿이면 경로. 찾기는 `noteIndex`(제목·파일 이름·경로).
- 편집기 `[[`·`#` 자동완성, 링크 미리보기(마우스 올리고 0.4초), 없는 노트 링크는 점선. Alt+←/→·마우스 옆 버튼 = 뒤로/앞으로.

## 🔗 링크 구역 (`link_store.py`, `/api/links`)
- 앱에서 만든 링크·태그의 시각을 `data/link_log.json`에 남긴다: 연결 메모는 거는 순간(`/api/notes/annotate`),
  텍스트 노트는 저장할 때 이전 내용과 비교해 새로 생긴 것만(`log_note_save`). 목록은 늘 '지금' 볼트의 링크 — 기록에 있으면 '최근 만든 링크'(시각 순), 나머지는 문서별.
  텍스트 노트의 #태그는 앱에서 단 것만 넣는다(원래 있던 태그는 태그 구역). 누르면 그 문서의 그 자리로, 우클릭: 대상 열기·문서 그래프·원문에서 고치기(노트)·**지우기**.
  지우기(2026-10-28, `removeLink`, 앱 확인 창): 연결 메모는 그 줄을, 텍스트 노트는 `/api/links/remove`(`link_store.unlink`)가 `[[대상|글]]`→글, `#태그`→태그로 풀어 저장한다.
  같은 링크가 여럿이면 목록의 `occ`(몇 번째)로 고른 그 자리만. 머리말·코드 안은 건드리지 않는다. 열린 노트에 저장 안 한 고침이 있으면 지우지 않고 저장부터 하라고 알린다.
- 탐색기에서 태그를 왼쪽 클릭(거르기)하면 [전체] 그래프도 그 태그 문서만(+그 폴더) 그린다(`buildAllGraph`, 위쪽 "#태그 만 ✕").
  예전엔 탐색기 목록만 걸러져 "적용이 안 된다"는 지적을 받았다.
  태그를 눌러도 노트 구역을 열거나 폴더를 펼치지 않는다(목록이 길어져 태그를 다시 찾기 어렵다는 지적). 폴더 펼치기는 검색어로 찾을 때만.
- 태그·링크 모음 그래프: `showTagSetGraph(tag)`(그 태그가 달린 문서, 최근 수정 순, 최대 120) · `showLinkSetGraph(name)`(대상 + 링크한 문서 + 대상이 링크한 문서).
  `graphSearch.refresh`로 노트·링크 목록을 다시 받을 때와 그래프 화면으로 돌아올 때 지금 데이터로 다시 계산한다(지운 링크가 그림에 남던 버그),
  남은 문서가 없으면 그림을 비우고 "문서 없음". 검색 결과 그래프 모양을 그대로 쓰고(`graphSearch.plain`), 점이 30개 넘으면 상위 12개만 이름. 태그 칩·링크 칩·링크 구역 우클릭과 팔레트에서 연다.

## 파일 위치 열기 (2026-11-03, 사용자 요청)
- `/api/notes/reveal {path, folder}`: Windows 탐색기로 파일이 있는 폴더를 열고 그 파일을 골라 둔다(`explorer.exe /select, <경로>` — `/select,`와 경로를 따로 넘겨야
  공백 있는 경로가 맞게 넘어간다). `folder`면 그 폴더 자체를 연다(폴더 경로는 안쪽 가짜 파일로 `_resolve_safe_note_path`를 거쳐 볼트·소스 밖으로 못 나감).
- 화면 `revealInExplorer(path, folder)`: 노트 화면 경로 칸 옆 [📂 파일 위치], 탐색기 파일 줄 우클릭 "파일 위치 열기", 폴더 줄 우클릭 `folderRowMenu`
  (펼치기/접기·폴더 열기·이 폴더 문서 그래프·이 폴더로 아이디어 발굴), 팔레트 "지금 문서의 파일 위치 열기".

## 탐색기 우클릭 메뉴
- 대화 줄: 열기·질문 펼치기/접기·대화 그래프·이름·고정·삭제. 질문 줄: **이 질문의 그래프**(`showQuestionGraph`, 그 답의 출처로 검색 결과 그래프)·이동·복사·다시 묻기.
  오른쪽 버튼으로 끌어 스크롤한 뒤에는 메뉴를 띄우지 않는다(`DS.eatMenu`).
- 대화 줄을 누르면 질문 목록 접기/펴기만 한다(`chatRowClick`). 이름 바꾸기는 F2(누른 줄 `pickedChatId`) 또는 우클릭 — 줄 클릭·더블클릭으로 바꾸지 않는다(사용자 요청).
  대화 열기는 질문 줄 클릭 또는 우클릭 → 대화 열기.

- 마우스를 올린 점 강조: 관련 없는 점·선의 밝기는 바꾸지 않는다(예전엔 전부 15%로 어둡게 → 점 사이를 지날 때 화면 전체가 깜빡인다는 지적).
  올린 점·이웃만 `p.hl`/`e.hl`을 서서히(프레임당 30%) 올려 밝기·테두리·보라 선·이름을 더한다. 바뀌는 동안만 다시 그린다(`graphFading`).
  어둡게 하는 건 '노트·태그 강조' 칸으로 거를 때뿐.

- 점 위치 유지: [전체] 그래프는 `graphLayout`(점 위치·카메라)을 기억해, 다시 그릴 때(화면 오가기·태그 거르기·동기화) 있던 점은 제자리,
  새 점만 자리를 찾는다(모두 있으면 물리 계산 없이 그대로, 같은 조건이면 카메라도 그대로). 사이드바를 여닫으면 다시 만들지 않고 크기만 맞춘다.
  폴더(속 빈 점)를 누르면 강조 + 카드([탐색기에서 보기])만 — 예전엔 탐색기를 펼치며 그래프를 새로 만들어 배치가 바뀌었다(사용자 지적).
  [탐색기에서 보기] = `revealFolderInSidebar`: 그 폴더까지 펼치고 그 줄로 스크롤 + 강조(`revealedFolder`, 반짝임). 예전엔 펼치기만 해서 이미 펼쳐져 있으면 반응이 없어 보였다.

- 누르기·끌기 반응: 사용자는 "물에 떠 있는 듯한" 움직임은 원하고, **끈 방향과 상관없이 한쪽으로 흘러가는 것**은 싫어한다(여러 번 지적).
  - 누르거나 끄는 동안엔 그 점에서 두 단계 이웃(`graphLocalSet`)만 움직인다(`updateLocalFloat`). 각 점은
    '원래 자리(rx, ry) + 끈 거리 × 비율(바로 이웃 0.3, 그다음 0.1, `FLOAT_SHARE`)'을 목표로 물속처럼 다가가고, 놓으면 제자리로 돌아온다.
    끈 점은 놓은 자리에 남는다. 이 동안 배치 계산(밀어내기·가운데로 당기기)은 쓰지 않는다 → 끌지 않은 쪽으로 흐를 수 없다.
  - 시도했다가 버린 것: 평균 이동·회전 빼기(배치가 불균형 상태로 굳어 무리가 가운데로 끌려감), 원래 선 힘으로 끌기
    (폴더 점이 형제 노트 수십 개에 붙잡혀 거의 안 따라옴).
  - 4px 넘게 끌 때만 잡는다(`pendingGraphDrag`, 잡은 자리 그대로). 누르기만 하면 바깥으로 작은 물결.
  - 처음 그릴 때 200틱을 미리 계산해 화면에서 흘러가는 시간을 없앴다.

## 문서 삭제
- 영구 삭제하지 않는다: `cloud_sync._move_to_trash`(send2trash)로 Windows 휴지통에. 옮기지 못하면 지우지 않고 오류. 연결 메모도 함께(`delete_document`).
- 화면: `deleteDocument(path)` → 앱 안 확인 창 `appConfirm`(처음 초점 [취소], ←/→로 오가기, Esc·바깥 클릭 = 취소). 브라우저 `confirm()`은 쓰지 않는다.
  Delete 키: 노트 화면 = 열린 문서, 그래프 = 카드가 뜬 문서(입력 중·창이 떠 있으면 무시). 노트 줄 우클릭 → 삭제, 툴바 🗑, 팔레트.
- 노트 열기가 겹치면 마지막 요청만 반영(`noteOpenSeq`) — 앱 시작 때 '마지막 노트' 열기가 늦게 끝나 사용자가 연 노트를 덮던 문제.

## AI 모델 고르기·연결 시험 (2026-10-28)
- Gemini 모델 목록(`llm.gemini_models`)은 `/models`에 나온 것 중 대화 모델만(받아쓰기·그림·omni 등 `GEMINI_SKIP`) 골라
  **하나씩 짧게 물어 답하는 것만** 남긴다(은퇴한 gemini-2.5-flash-lite·2.5-pro가 목록엔 있는데 404였다). 결과는 6시간 기억, 새 판 먼저.
- 모델 칸은 브라우저 datalist 대신 앱 목록 상자(`data-model-picker`, `openModelPicker`) — datalist는 지금 값과 맞는 이름만 보여 다른 모델은 직접 쳐야 했다.
  설정 화면을 열거나 공급자를 바꾸면 목록을 조용히 받는다(`autoLoadModels`). 이름을 직접 써도 저장된다.
- 연결 시험(`test_llm_connection`): 한도 600토큰(생각하는 모델이 20토큰을 생각에 다 써서 "응답 확인 ()"이 떴다), "연결됨 — … · 답: "OK"".
  위쪽 연결 표시는 **저장한** 설정이라 시험한 것과 다르면 "아직 저장하지 않았습니다 [💾 이 설정으로 저장]".

## 이름 (2026-10-28, Obsidian → Hearth)
- 화면 글·예시 노트(`Hearth_단축키_및_팁.md`, 예전 이름은 시작할 때 옮김)·기본 OneDrive 폴더(`/HearthVault`)·프롬프트(VERSION 4, 손대지 않은 예전 기본 프롬프트는 새 기본으로)·
  테마 저장 이름(`hearth_theme`)·파서 모듈(`note_parser.py`, `NoteParser`)을 Hearth/중립 이름으로 바꿨다.
- 남긴 것: 볼트 안 `.obsidian` 폴더 건너뛰기(Obsidian 앱 설정 폴더), ChromaDB 컬렉션 이름 `obsidian_vault`(바꾸면 전체 재색인),
  pyproject 이름, 코드 주석의 "Obsidian처럼"(화면 설계 참고 표시). [[위키링크]]·#태그 문법은 Obsidian과 같다.

## 설정 화면 (2026-10-28)
- 카드는 두 단으로 흘려 쌓는다(`.settings-flow`: CSS columns, 한 단 최소 27rem → 글자를 키우거나 좁으면 한 단). 예전엔 두 카드씩 한 줄이라 짧은 카드 아래가 텅 비었다.
  카드: 1 볼트 · 2 AI · 3 검색(임베딩·찾기 보강) · 4 프롬프트 · 5 화면·조작(글자 크기·버튼 모양·AI 스크롤·시작 노트·오른쪽 버튼 끌기). 화면 설정을 AI 카드에 붙이지 않는다.
- 모델 칸은 공급자마다 하나(`data-model-picker`). OpenAI 호환도 예전의 '선택된 모델명' + '사용 가능한 모델' 드롭다운 + 추천 칩(같은 일 세 번)을 모델 칸 하나로 합쳤다
  (`renderCloudModels`는 이제 `modelCache.openai`만 채운다, 추천 모델이 맨 위). 목록에서 고르면 바로 연결 시험.
- 글자 크기(`font_scale`, 80~160% 밀대): html 기본 크기를 바꾸므로 **글자 크기는 rem으로만** 쓴다(`text-[0.6875rem]`, px 금지) — 예전엔 `text-[11px]` 107곳이 따라 커지지 않아 설정이 듣지 않는 것처럼 보였다. 그래프 이름도 따라간다.

- 글자를 키웠을 때 레이아웃(100·130·160%, 1280px 창에서 잘림·넘침 검사로 맞춤): 탐색기 `min(20rem, max(240px, 30vw))`,
  노트 오른쪽 칸 `min(18rem, 24vw)` — 글자는 커져도 본문 자리를 지킨다. 리본 폭도 rem. 탭은 자리가 모자라면 지금 탭 말고는 아이콘만(`fitTabs`, `.tab-strip.compact`).
  탐색기 맨 위 버튼은 칸이 17.5rem보다 좁으면 이름을 숨긴다(container query). 노트 도구 줄·AI 버튼 묶음은 줄을 바꾼다(버튼 안 글은 한 줄).
- 문서(PDF·HWP…) 추출본 안내 줄은 없앴다 — [✨ 정리본 .md 저장]과 같은 일을 한 줄 더 차지했다(사용자 지적). 안내는 형식 배지(HWP 등) 툴팁.

## 버튼 이름 (설정 `button_labels`, 기본 켬)
- 아이콘만 있던 버튼에 짧은 이름(`.btn-label`): 리본은 아이콘 아래, 나머지는 옆. `body.icons-only`면 숨기고 리본 폭 44px.
  켤 때 깜빡이지 않게 localStorage `hearth_icons_only`로 먼저 적용. 탐색기 맨 위 «(접기)는 자리가 모자라 아이콘만.

## 그래프 점 우클릭 (`showDocFocusGraph`, `showFolderSetGraph`)
- 문서 점: 이 문서 위주로 보기 = 그 문서 + 링크로 이어진 문서 + 연관 문서(`/api/notes/similar`) + 같은 폴더 최근 문서 6개. 폴더 점: 그 폴더 문서만. 팔레트에도 "지금 노트 위주로 보기".
- **연관 문서는 이유를 댈 수 있는 것만**(2026-10-30, 사용자 지적: "연관성이 거의 없다"): 예전엔 조각 벡터 평균 하나로 찾아,
  영어 중심 `local` 모델에선 '영어 문서끼리' 같은 엉뚱한 묶음이 나왔다. 이제 `rag_engine._doc_index`(문서 단위, `_vector_cache`와 함께 다시 만듦)로
  ① **핵심어**(문서마다 TF-IDF 상위 80개 — 그 문서에 자주 나오고 볼트의 6% 이하 문서에만 나오는 말, 제목 말 ×3)의 겹침(가장 큰 몫 0.6),
  ② 드문 태그 공유(#문서추출·#hwp 같은 흔한 태그·언어 태그는 빼고), ③ 문서 벡터 유사도(한국어·외부 임베딩일 때 0.3, `local`은 0.15).
  핵심어 2개 이상(코사인 ≥0.03)·드문 태그·(좋은 임베딩에서) 벡터 상위 중 하나도 없으면 넣지 않는다 — 결과가 적어도 엉뚱한 것보다 낫다.
  결과마다 `reason`("핵심어 24개 겹침 · 같은 태그 #… · 내용이 비슷함(검색 모델)"), `shared`(겹치는 핵심어), 그 말이 가장 많이 든 문단 한 쌍(`mine`·`theirs`).
  목록 두 번째 줄 = 이유 — 핵심어, 점을 누르면 카드 "왜 함께 떴나 — 이유" + 핵심어 칩 + 두 문단(핵심어 강조).
  시험(내 볼트, `local`): '구술시험 참고자료' → 법정 통역인 편람들(피고인·증인·재판장), '대항해시대 전시안내' → 대항해 패널원고·네임텍·개막 인사말(정화·마젤란·포르투갈).
  가운데 문서는 목록에 다시 넣지 않는다(가운데 점을 두 번 누르면 열기). 카드가 뜨면 오른쪽 목록은 카드 위까지(`fitGraphPanels`).
- [⤢ 화면에 맞추기](`fitGraph`): 배치는 그대로 두고 확대·이동만. 오른쪽 결과 목록 왼쪽까지를 보이는 자리로, 점 이름이 잘리지 않게 화면 픽셀 여백(×글자 크기).

## 노트 보기 모드
- 버튼 순서: 읽기 모드 → 마크다운 원본 → 분할 편집(사용자 요청) → PDF면 📄 원본 PDF. 기본은 읽기 모드.
- **📄 원본 PDF**(2026-10-30, 사용자 요청): `/api/notes/original?path=`(PDF만, `_resolve_safe_note_path`로 볼트·소스 밖은 막음, `inline`)를
  `#noteOriginalPane`의 iframe으로 — 창(WebView2/Chromium)의 PDF 보기 프로그램이 쪽 넘기기·확대·찾기·인쇄를 한다. 누를 때만 불러온다(`dataset.src`).
  **PDF는 원본 보기가 기본**(2026-11-20, 사용자 요청). 다른 보기를 누르면 기억해 다음 PDF도 그쪽으로(localStorage `hearth_pdf_view` original|text — 예전 `hearth_pdf_original`은 버림,
  **버튼을 누를 때만** 기억 — `pickNoteMode`. 다른 문서를 열며 저절로 읽기 모드로 바뀌는 건 기억을 지우지 않는다). PDF가 아니면 버튼을 숨기고 읽기 모드로.
- **앱 안 PDF 보기**(2026-11-02, 사용자: "원본 보기에서도 우클릭 브라우징"): 브라우저 PDF 보기(iframe)는 앱이 손댈 수 없는 별도 프로그램이라
  마우스 이벤트가 앱에 오지 않아 오른쪽 버튼 끌기가 안 됐다 → 원본 보기는 PDF.js(3.11.174, cdnjs, 처음 쓸 때만 받음 `ensurePdfJs`)로 앱이 직접 그린다.
  `#pdfScroll`(앱의 칸)에 쪽(`.pdf-page` 캔버스 + 투명 `textLayer` — 글 고르기·복사)을 놓으니 끌기 스크롤(`scrollableAt`)이 저절로 된다.
  보이는 쪽 위아래 1,200px만 그리고 멀어지면 비운다(`pdfRenderVisible`: 열 때·굴릴 때·확대할 때·칸 크기가 바뀔 때 `ResizeObserver` — IntersectionObserver는
  칸이 막 보이게 될 때 첫 알림을 놓쳐 첫 쪽이 빈 채였다). 244쪽 PDF 첫 쪽까지 2.5초. 폭 맞춤으로 시작(칸이 안 보여 못 재면 보일 때 `needsFit`),
  －/＋·Ctrl+휠(PDF만 확대, 보던 자리 유지)·↔ 폭 맞춤·"n / N쪽". [🖨 브라우저 PDF 보기로](`togglePdfNative`, 이번 실행 동안)는 인쇄·내려받기·찾기가 필요할 때 예전 iframe.
  PDF.js를 못 받으면(오프라인) 안내 + 브라우저 보기로 보라고.
- 다른 노트를 열면 읽기 모드로 시작, 같은 노트를 저장·다시 열 때와 뒤로/앞으로는 보던 모드 유지. 새 노트만 분할 편집으로 연다.
- 다른 문서를 열면 처음부터(읽기·정리·편집·PDF 칸 `scrollTop = 0`) — 예전엔 앞 문서에서 내려가 있던 자리가 남아 새 문서가 중간부터 보여
  "사이드 메뉴에서 눌러도 그 문서로 안 간다"는 지적(2026-11-10).

## ✨ 보기 좋게 정리 (`tidy.py`, 2026-10-30, 사용자: "AI가 내용 수정·보충 없이 가독성 있게 정리·정렬만")
- 노트 도구 줄 [✨ 보기 좋게 정리](코드 파일엔 숨김)·팔레트. `/api/documents/tidy/stream`(NDJSON start → section … → done), 멈춤 `/api/documents/tidy/stop`(job_id).
- 내용을 못 바꾸게 세 겹: ① `prompts.TIDY_SYSTEM`(글자 그대로, 줄 잇기·제목·목록·표·인용만, `## [페이지 n / N]` → `*p. n*`)
  ② `tidy.check`: 원문·결과의 글자(한글·영문·숫자) 개수를 비교 — 남은 비율 ≥98%(`MIN_KEEP`)·새 글자 ≤3%(`MAX_ADDED`). 띄어쓰기·마크다운 기호는 안 걸리고 요약·보탬은 걸린다
  (시험: 요약 keep 0.25, 설명 보탬 added 0.41 → 둘 다 걸림) ③ 걸리면 이유를 알려 한 번 더 → 그래도면 그 구역은 원문을 줄만 이어 그대로(`plain_fallback`, 화면 ⚠).
- 구역 약 3,000자(Ollama·localhost 1,500), 클라우드 3개 동시(차례대로 내보냄). 구역 결과는 `data/tidy_cache/<sha1(TIDY_VERSION+원문)>.json`
  → 멈췄다 [▶ 이어서]·다시 열어도 된 구역은 바로(7쪽 PDF 첫 정리 60초, 다시 0.3초). AI 오류 구역은 캐시에 안 남겨 다음에 그 구역만 다시.
- 화면: 보기 모드 'tidy'(`#noteTidyPane`: 진행 막대·남은 시간·멈춤/이어서, 구역마다 받는 대로 붙임). 다른 문서를 열면 닫는다(`resetTidy`).
  저장: [💾 정리본 .md로 저장] → `/api/documents/tidy/save`: 같은 폴더 `이름 (정리).md`(읽기 전용 소스는 `Hearth 정리본/…`), 머리말 title·`source: [[원본]]`·#정리본,
  이미 있으면 409 → 앱 확인 창 후 덮어쓰기. 원본은 건드리지 않는다. 텍스트 노트(.md·.txt, 읽기 전용 아님)는 [✏️ 이 노트에 적용] = 편집기에 넣기(머리말 유지,
  insertText라 Ctrl+Z 됨, 저장은 사용자가 Ctrl+S).
- **읽기 모드의 ✨ AI 정리본**(2026-11-02, 사용자: "PDF 읽기 모드에서 AI가 보기 좋게 정리한 글로, 내용 추가·변경 없이"): 문서(PDF·HWP·DOCX…, `isTidyReadDoc` —
  표·코드 문서 빼고) 읽기 칸 머리에 [📄 추출 원문 | ✨ AI 정리본] + 상태(`/api/documents/tidy/status`: AI 없이 캐시만 봄 — "✨ 정리본 있음"/"AI 정리 전 · n구역 약 m분").
  AI 정리본을 고르면 기억(`hearth_read_tidy`)해 다음 문서도: 이미 정리한 문서는 바로(캐시), 10구역 이하는 저절로 정리, 긴 문서는 [✨ 정리 시작]만
  (열기만 해도 AI 비용이 크게 들지 않게 — 244쪽 PDF는 209구역 약 52분). 정리 칸 머리의 같은 전환으로 추출 원문으로 돌아가면 기억도 끈다. 구역 크기·동시 수는 `_tidy_plan`.
- 같이 고친 것: 마크다운 인용(`>`) 줄마다 인용 상자를 따로 그려 빈 `>` 줄이 빈 상자로 보였다 → 이어지는 `>` 줄은 상자 하나(빈 줄 = 문단 나눔).

## 코드 색칠 (2026-11-02, "VS Code처럼 색깔로")
- highlight.js 11.9.0(cdnjs, 공통 묶음 + powershell·dos·scala·groovy·dart·protobuf). 못 받으면(오프라인) 예전처럼 색 없이 — 코드 칸 위에 "색 없이" 표시.
- 색은 **VS Code Dark+ / Light+ 값 그대로**(테마 따라). hljs는 키워드를 하나로 묶어서, 흐름을 바꾸는 말(if·for·return·import…, `CTRL_KW`)에 `kw-ctrl`을 붙여 보라색으로.
- 줄 번호를 지키려고 색칠한 HTML을 줄마다 나누고 여러 줄 주석·문자열은 줄 끝에서 닫고 다음 줄에 다시 연다(`highlightCodeLines`). 40만 자 넘는 파일은 색칠 안 함.
  언어 이름 바꾸기 `HLJS_ALIAS`(batch→dos, toml→ini, vue/svelte→xml). 2,000줄 파이썬 그리기 27ms.
- 노트·AI 답의 ```언어 코드 블록```도 같은 색(`renderMarkdown`의 코드 블록 → `highlightToHtml`).

## 오래 걸리는 일 보이기 (2026-11-02, 사용자: "AI 분석 버튼을 눌러도 반응이 없다", "모든 버튼")
- **문서 분석**(📊 AI 분석·정리·핵심요약·학습노트화·표·데이터분석·정리본 .md 저장): `/api/documents/analyze/stream`(NDJSON meta → chunk… → done,
  `rag_engine.stream_analysis`, 프롬프트는 `_analysis_parts`로 한 번에 받기와 공유). 누르면 대화 화면에 질문 + 답 칸이 바로 뜨고
  "⏳ AI가 문서를 읽고 분석하는 중 · n초 · 글자 수"(1초마다) → 받는 대로 글 → "완료 · n초". ⏹ 멈춤(`/api/chat/stop` id = job_id, `activeChat`).
  저장 모드면 다 받은 뒤 서버가 저장하고 답 칸에 [📄 저장한 정리본 열기]. 예전엔 한 번에 받아 30~60초 동안 토스트 하나뿐이었다. 답 한도 3000 → 4000.
- **답은 질문·첫 부분부터**: `ai_scroll` 기본 hold — 답이 오면 그 질문을 대화 칸 맨 위에 두고 답이 아래로 차오른다(`scrollChatToQuestion`, 대화 칸만 굴림).
  예전 기본 follow(끝을 따라감)는 답의 끝만 보여 줬다. 예전 설정 파일의 follow는 한 번 hold로 옮겼다(`ai_scroll_rev`). 설정에서 '끝을 따라 내려가기'로 되돌릴 수 있다.
- **모든 버튼**: 버튼마다 달지 않고 `window.fetch`를 감싼다 — 버튼(·팔레트 줄)을 누른 뒤 0.8초 안에 시작된 첫 서버 요청이 0.4초 넘게 걸리면
  그 버튼에 `.is-busy`(오른쪽 위 도는 점·흐리게) + 탭 줄 오른쪽 `#busyPill` "⟳ 버튼 이름 처리 중 · n초"(이름은 누르는 순간에 읽음 — 누른 뒤 '진단 중…'으로 바뀌는 버튼이 있다).
  화면이 저절로 보내는 요청(`BUSY_IGNORE`: status·ai/wait·ui-state·similar·links·chats 목록·tags·graph)은 묶지 않는다.
  흘려 받는 요청(대화·분석·정리)은 머리를 받으면 끝나므로 각 화면이 자기 진행을 보여 준다.

## 표 문서 읽기 (2026-11-02, 사용자: "xlsx·csv가 읽기 모드에서 제대로 안 보인다")
- 원인: 화면의 마크다운 그리기(`renderMarkdown`)가 **표를 몰랐다** — 표 문서 추출본(50행씩 마크다운 표)이 '| a | b |' 줄 그대로 보였다(AI 답의 표도).
  → `renderMarkdown`이 표를 그린다(머리 줄 다음 `|---|` 줄, `:---:` 가운데·`---:` 오른쪽 맞춤, 칸 안 `\|`, 넓으면 옆으로 굴림 `.md-table-wrap`).
- **📊 엑셀 문서 모양**(2026-11-20, 사용자: "이음오피스보다 가독성이 떨어지고 그림이 안 보인다" — 표 보기는 값만 뽑아 병합·너비·색·테두리·그림이 다 사라졌다): `xlsx_render.py`(openpyxl, read_only 아님)
  → 열 너비(문자×7+5px)·행 높이(pt→px)·숨긴 행/열·숨긴 시트 빼기·병합(rowspan/colspan)·글꼴·채움(테마 색+tint, indexed)·테두리·맞춤·숫자 서식(#,##0·0.00·%·통화·날짜)·**칸에 붙은 그림**(그 칸 td 안 absolute — 행이 늘어도 따라감, 두 칸 고정은 끝 칸까지 크기).
  읽기 좋게: 잘릴 글(오른쪽 칸이 차 있음·줄바꿈 칸)은 줄을 바꿔 행이 늘어나고, 오른쪽이 비면 다음 찬 칸 앞까지만 넘친다(겹쳐 쓰지 않게). 25만 칸 넘으면 앞부분만.
  `doc_render.render` kind `sheet`(문서 전체 HTML + sheets 정보), 화면 `renderXlRich`: [📊 문서 모양 | 🧮 표](기억 `hearth_xl_view`, 표 = 예전 `sheet_view`), 스크립트 막은 iframe(높이 맞춤), 시트 여럿이면 시트 단추 → 그 시트로. 휴대폰 PC 연결 모드도 같은 API.
  사용자 파일(366행·그림 30개) 0.4초·2.9MB.
  고침(사용자 PLC 목록 파일): ① 두 칸 고정 그림(D6→Q38)이 데이터 끝 열까지만 재서 납작했다 → 표를 그림 끝 칸까지 늘리고 데이터 밖 열은 기본 너비로. ② 가운데 맞춤 글('M1000')을 옆 빈 칸까지 넘겨 가운데에 놓아 칸 선이 글을 갈랐다 →
  글 폭을 어림해(`_text_px`) 칸에 들어가면 넘기지 않음, 넘치면 맞춤 쪽으로(왼쪽·일반 → 오른쪽 빈 칸, 오른쪽 맞춤 → 왼쪽, 가운데 → 양쪽 고르게), 옆이 차 있으면 정말 넘칠 때만 줄바꿈, 띄어쓰기 없는 짧은 글은 한 줄(`ft`). `RENDER_VERSION` 2.
  **빨리 열기**(사용자: "열리기까지 너무 오래 걸린다" — 1만 9천 문서 색인 중이라 서버 프로세스 안 그리기가 색인과 GIL을 다퉜다): `/api/notes/rendered`는 따로 도는 작업 프로세스(`ExtractWorker("render")`, op `render`가 결과를 JSON 파일로)에서 그리고,
  `doc_render.render_cached`가 `data/render_cache/sha1(판|경로|수정 시각|크기).json`에 기억해 다시 열면 그 파일을 그대로 보낸다(최근 60개). 처음 0.6초 → 다시 0.008초. 모든 서식 보기(엑셀·한글·워드·전자책·HTML)에 같은 길.
- **🖼 PPTX 슬라이드 모양**(2026-11-20, 사용자: "ppt pptx 파일도 원본 보기를 기본으로" — 예전엔 뽑은 글만 있었다): `pptx_render.py`(ZIP·XML 직접, 새 의존성 없음) → 슬라이드마다 HTML.
  위치·크기는 슬라이드 크기에 대한 %, 글자 크기는 슬라이드 폭 비율 `cqw`(container query — 창 폭이 바뀌어도 모양 그대로). 도형(채움·테두리·타원·둥근 사각형)·글(정렬·글머리·단계·크기·굵게·기울임·밑줄·색·세로 맞춤)·
  그림(data:, `hwp_render._img_uri`로 줄임 — EMF·WMF는 빗금 빈자리)·표(칸 채움·병합, 적힌 높이보다 내용이 길면 늘어남 `.tbw`)·묶음(자식 좌표 변환)·배경(단색·그림, 슬라이드 → 레이아웃 → 마스터)·
  레이아웃·마스터의 장식 도형(자리 표시자 빼고, `showMasterSp`)·테마 색(schemeClr + lumMod/lumOff/tint/shade)·자리 표시자 위치·글 모양 상속(레이아웃 → 마스터 `txStyles`, lstStyle의 algn·buNone).
  차트는 그림 대신 "📊 제목 · 종류" + 계열·값 표(`_chart`), SmartArt는 글만, 숨긴 슬라이드는 "숨김" 표시. 예전 .ppt(바이너리)는 그리지 못한다(뽑은 글만).
  `doc_render.render` kind `slides`(문서 전체 HTML) · `RICH_EXTS`에 .pptx · 화면 `RICH_EXT`·`richKindOf` → 'slides', [🖼 슬라이드 모양 | 📝 뽑은 글] — **원본이 기본**(`hearth_view_slides`, 처음엔 rich). 휴대폰 PC 연결 모드도 같은 API(`richKind` '.pptx': 'slides').
  옆 흰 세로 막대(사용자 지적): 상자(iframe) 자체의 스크롤 막대였다 — 슬라이드는 폭에 따라 커지는데(cqw·aspect-ratio) 높이는 켤 때·창 크기 바뀔 때만 맞춰, 칸 폭이 바뀌면(탐색기·정보 칸 여닫기) 넘쳤다.
  → `fitRichFrame`이 상자 안 세로 굴림을 끄고(바깥 칸이 굴림 — 재는 동안 막대가 폭을 줄이지도 않게), 상자 폭이 바뀌면 `ResizeObserver`로 다시 맞춤(모든 서식 보기).
  바탕(사용자: "원본 보기인데 다크 모드 효과가 불필요"): 슬라이드 사이 바탕을 앱 테마와 상관없이 어두운 회색(#2a2a2e)으로 칠했다 → 밝은 회색(#e9e9ec)·옅은 그림자, 슬라이드 안 색은 덱 그대로. `RENDER_VERSION` 3(그림 캐시 버림). 휴대폰은 이미 슬라이드를 문서 어둡게(뒤집기)에서 뺐다.
  글 모양(사용자 덱 IndyDCP3 강의자료 — 남색 표지에 검은 작은 글로 보여 '다크 모드'처럼 보였다): 색·크기·굵기를 글자(rPr)가 아니라 **문단 기본값 `pPr/defRPr`**에 적는 덱 → 상속 맨 끝에 넣음(`_txt_html`),
  도형 스타일 글자 색 `p:style/a:fontRef`(색 칠한 상자의 흰 글)을 맨 앞에, 글꼴 이름(`latin`/`ea`, 테마 글꼴 '+mn-lt'는 뺌) → `font-family:'이름',FONT_STACK`(PC에 있으면). `RENDER_VERSION` 4.
  찌그러짐(사용자 덱 2022 IBM Orientation — 휴대폰에서 제목이 줄바꿈되며 아래 줄과 겹침): `wrap="none"`(줄을 바꾸지 않는 상자, spAutoFit) — 휴대폰 렌더러는 nowrap을 `.tx p{pre-wrap}`이 덮었고 데스크톱은 읽지 않았다
  → `.tx.nw`(줄 안 바꿈·상자 양옆으로 넘침, 그 도형은 overflow 보이게). 데스크톱은 더: `normAutofit fontScale`(넘쳐서 25%로 줄인 글이 4배로 보임), 색 비침 `alpha`(15% 회색 칸이 짙은 회색) → rgba, 쪽 번호 칸 `fld slidenum`(‹#› 그대로) → 번호. `RENDER_VERSION` 5.
  시험: python-pptx로 만든 덱(제목·부제목·글머리 단계·굵게·도형·그림·표·묶음)·pptxgenjs 덱(마스터 배경·띠·바닥글·쪽 번호·어두운 배경·차트·표), 화면에서 열면 슬라이드 모양이 기본. **실제 PowerPoint로 만든 복잡한 덱은 아직.**
- **표 문서 보기**(xlsx·xlsm·xls·csv·tsv의 읽기 모드): `sheet_view.py` + `/api/notes/sheet?path&sheet&offset&limit`(300행씩) → 엑셀처럼
  시트 탭·열 글자(A, B…)·행 번호, 열 글자 줄·첫 행(머리, 끌 수 있음 `hearth_sheet_header`)·행 번호는 굴려도 붙어 있다(`#notePreviewBody.sheet-mode`의 `.sheet-scroll` 안에서 굴림 —
  끌기 스크롤도 된다). 숫자 칸은 오른쪽 맞춤, 아래로 굴리면 300행씩 더(`onSheetScroll`). 긴 글이 많은 시트(칸 평균 30자 넘음 — 번역 문장 쌍 등)는 줄바꿈으로 시작
  ('긴 글 줄바꿈', `hearth_sheet_wrap` auto|on|off), 아니면 한 줄 + … + 마우스 올리면 전체. '마크다운 원본'은 예전처럼 색인용 추출본.
- 읽기: xlsx(openpyxl 읽기 전용·계산된 값), 예전 .xls(Excel 97–2003)는 **xlrd**(새 의존성, 날짜 칸은 날짜) — 색인 추출도 xlrd로(예전엔 바이너리에서 글자만 훑음, 추출 판 xls 4),
  HTML로 저장된 .xls는 표마다 시트, csv는 인코딩 맞추고 구분자(, ; 탭 |)를 알아낸다. 끝의 빈 행·칸은 걷는다. 파일(경로·시각·크기)마다 최근 3개를 기억.
  시험: 내 볼트 Flipped.xlsx(1,750행 번역 쌍)·Division by Zero.csv, 3시트 1,000행 xlsx(날짜·숫자), cp949 세미콜론 csv. 실제 예전 .xls 파일로는 시험 못 함(볼트에 없음).
- **저장 위험 고침**: csv·tsv·html·smi·srt는 '편집 가능한 원본'(`EDITABLE_TEXT_EXTENSIONS`)이었는데 화면엔 바꾼 글(마크다운·자막 글)을 보여 줘서,
  저장하면 그 바꾼 글로 원본을 덮어썼다 → 목록에서 빼서 PDF처럼 고친 글은 `이름.md`로 따로 저장된다.

## 줄바꿈·읽는 폭 (2026-11-02, 사용자: "좌우로 너무 길면 화면에 맞춰 줄바꿈, 가독성·문단 구조와 균형을 해치지 않게")
- 글(`.md-prose`): `word-break: keep-all`(한국어는 띄어쓰기에서만 — 낱말 중간에서 끊지 않음) + `overflow-wrap: anywhere`(아주 긴 URL·영문 덩어리만 어디서든),
  문단·목록·표 칸 `text-wrap: pretty`(마지막 줄에 낱말 하나만 남지 않게), 제목 `text-wrap: balance`(두 줄이면 길이를 고르게). 코드 블록도 `pre-wrap`.
- **읽기 좋은 폭**(설정 `readable_width`, 기본 켬 — 화면·조작 카드 "글 읽는 폭"): 넓은 화면에서 글 칸만 가운데 약 52rem(`#notePreviewBody.readable`·`#noteTidyBody`의
  좌우 여백, 스크롤바는 칸 끝 그대로). 표 문서·코드·PDF 보기는 화면 폭 그대로(`sheet-mode`·`code-mode`).
- **코드 줄바꿈**(VS Code의 단어 줄바꿈처럼, 기본 켬, 코드 칸 위 "↩ 줄바꿈 켬/끔" → `hearth_code_wrap`): 줄마다 `.cl`(줄 번호 + `.cc`), 이어지는 줄은
  그 줄의 들여쓰기(탭 4칸) + 2칸에서 시작(`--ind`, `padding-left`/음수 `text-indent`), 줄 번호는 첫 줄에만.

## Ctrl+F 찾기 (2026-11-10, 사용자: "읽기 모드·PDF 원본 보기에서 Ctrl+F")
- 이 창(pywebview)에선 브라우저 찾기가 안 떠서 앱이 직접: `#findBar`(찾는 글 칸의 오른쪽 위 안쪽 `positionFindBar`), Enter 다음·Shift+Enter 이전·Esc 닫기, 고른 글이 있으면 그걸로.
  노트 화면(읽기 모드·분할·AI 정리본·코드·표)과 대화 화면. 마크다운 원본 편집·브라우저 PDF 보기에선 안내만.
- **문서를 고치지 않고 색만** — CSS Custom Highlight API(`::highlight(find-hit)` 노랑, `find-cur` 주황): 글자 마디를 이어 붙여 찾고 Range로 칠하므로
  굵게·링크·코드 색칠·수식 사이에 걸친 말도 찾는다(`rangesIn`, 줄 번호·행 번호는 뺌). 글이 바뀌면(정리가 이어 붙는 중 등) MutationObserver로 표시해 다음 ↑↓ 때 다시 찾음.
  찾은 자리로는 그 칸 안에서만 굴린다(`scrollRangeIntoView`). 표 문서는 불러온 행에서만("(불러온 행)").
- **PDF 앱 보기**: 모든 쪽 글을 PDF.js `getTextContent`로 읽어(문서마다 기억 `pdfView.texts`) 쪽마다 몇 번 나오는지 센 뒤(244쪽 약 1초) 지금 보는 쪽부터,
  그 쪽으로 가서 그려질 때까지 기다렸다가(`pg.textReady`) 글자 층에 칠한다(`pdfFindGo`). 글자 사이에 빈칸이 들어간 PDF("법 제 처")는 붙여 쓴 말로 못 찾는다.

## 수식 (2026-11-10, 사용자: "읽기 모드·AI 정리본에서 katex·latex 수식이 안 깨지게")
- KaTeX 0.16.9(cdnjs). `renderMarkdown`이 코드 블록 다음, 마크다운 처리 전에 수식을 떼어 두었다가(`@@MATH_n@@`) 마지막에 `renderMath`로 그린다 —
  안 그러면 수식 안의 `*`·`_`가 굵게·기울임으로 바뀌었다. `$$…$$`·`\[…\]`는 가운데 블록(`.math-block`, 넓으면 옆으로 굴림), `$…$`·`\(…\)`는 글 안.
  한 줄 `$…$`는 여는 `$` 뒤·닫는 `$` 앞에 빈칸이 없고 닫는 `$` 뒤에 숫자·영문이 붙지 않을 때만("$5와 $10" 같은 금액은 그대로), 인라인 코드 `` `…` `` 안의 `$`는 수식 아님.
  잘못된 수식·KaTeX를 못 받으면(오프라인) 원래 글을 코드처럼. 읽기 모드·AI 정리본·대화 답 모두(같은 `renderMarkdown`).

## 노트 오른쪽 정보 칸 (2026-10-30, 사용자: "할 수 있는 것도 없고 청크는 반복 정보뿐인데 메인에 있을 이유가 있나")
- `#noteInspectorSidebar`(이 문서에 건 연결·역방향 링크·색인 상세)는 **기본으로 숨긴다** — 본문이 넓게. 정보 줄(태그·나가는 링크 옆) `#noteInfoChips`에
  `🔗 역링크 n`·`📎 연결 n`(있을 때만)·`🧩 n조각`(또는 ⏳ 아직 색인 전)만 두고, 누르면 칸을 열어 그 자리로(`toggleNoteInspector(true, 구역)`, 칸 안에서만 굴림 —
  scrollIntoView는 바깥 칸까지 옆으로 밀어 화면이 쏠렸다). 칸 위 ✕나 같은 칩을 한 번 더 누르면 닫음(`noteInfoChipClick`, 열린 채 다른 칩은 그 구역으로 옮김), 열림 상태는 localStorage `hearth_inspector_open`.
- 조각 목록은 접힌 `<details id="noteChunksDetails">`(색인 상세) — 펼칠 때만 그리고(`renderNoteChunks`) 200개까지(조각이 수천 개인 문서는 늘 다 그리면 무겁다).

## 노트 화면 시작 (설정 `note_start_mode`)
- last(기본): `last_note_path` — 사용자가 직접 연 노트만 기억(`openNoteByTitleOrPath(..., remember)`, `/api/ui-state`). none: 안내 화면. first: 목록 첫 노트.
  예전에는 늘 첫 노트를 자동으로 열어 탭에 고정된 것처럼 보였다.

## 지켜야 할 것
- CORS를 열지 않는다(열면 아무 웹사이트나 127.0.0.1:8765에서 노트를 읽어 간다).
- 이 PC 밖·휴대폰용 포트에서 오는 요청은 짝지은 기기 토큰만 통과한다(`mobile_link.guard`) — 이 문지기를 우회하는 경로를 만들지 않는다. 그래도 Tailscale·집 Wi-Fi 안에서만 쓴다(HTTP라 오가는 글은 암호화되지 않는다).
- AI가 실패하면 `_build_extractive_fallback`(노트 원문 요약)으로 대신 답한다 — 화면이 빈 채로 기다리지 않게.
- 임베딩 `local`은 ChromaDB 기본(all-MiniLM-L6-v2, 영어 중심)이다. 한국어 정확도는 키워드 점수(`_compute_lexical_score`)가 보완한다.
- 폴더·파일 이름 검색(2026-10-27): 질문 단어(`_query_terms`: 조사 떼기, "어떤·자료·폴더" 같은 말 빼기)가 경로에 들어 있으면
  그 노트들 안에서 벡터 검색을 한 번 더 해 후보에 넣고(`_paths_matching`, `where rel_path $in`), 점수에 `0.3 × 경로 일치 비율`을 더한다.
  청크가 2,000개를 넘으면 전체 키워드 훑기가 꺼지므로 이 경로 검색이 없으면 벡터가 놓친 폴더는 아예 안 나온다.
  정렬은 상한 없는 `rank`로, 화면 점수만 99.5%까지.
  결과는 파일당 조각 2개까지(`_pick_diverse`, `PER_FILE_LIMIT`) — 질문 단어가 파일 이름에 있으면 그 파일은 제한 없음, 자리가 남으면 넘긴 조각으로 채움. 경로 목록은 `_path_index()` 캐시(색인이 바뀌면 비움, 첫 질문에서 약 1~2초).
