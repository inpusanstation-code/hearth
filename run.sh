#!/usr/bin/env bash
set -e
cd "$(dirname "$0")"

echo "========================================================="
echo "  Hearth - uv 가상환경 자동 실행기"
echo "========================================================="

if ! command -v uv &> /dev/null; then
    echo "[안내] uv 패키지 매니저가 없습니다. 자동 설치를 진행합니다..."
    curl -LsSf https://astral.sh/uv/install.sh | sh
    export PATH="$HOME/.local/bin:$PATH"
fi

echo "[1/2] uv 가상환경(.venv) 및 의존성 동기화 중..."
EXTRA=""   # 설정이 LangGraph 판(engine=graph)이거나 에이전트·자동 실행(agent_on)을 켰으면 그 패키지도 — 그냥 uv sync는 추가로 깐 패키지를 지운다
if grep -Eq '"engine": *"graph"|"agent_on": *true' data/settings.json 2>/dev/null; then EXTRA="--extra graph"; fi
uv sync $EXTRA

echo "[2/2] 실행 중... (서버 전용 모드는 ./run.sh --server-only --host 0.0.0.0)"
uv run python start.py "$@"
