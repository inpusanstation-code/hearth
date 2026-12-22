"""Hearth 실행 준비 — run.bat이 부른다(표준 라이브러리만, 패키지 설치 전에 돈다).

처음 설치할 때 빈 검은 창만 몇 분씩 보여 '설치 중인지 멈춘 건지' 알 수 없던 문제를 고친다:
단계 번호·설명·걸린 시간을 보여 주고, 패키지 설치는 uv의 진행 막대를, 검색 모델은 내려받기 막대를 그대로 보여 준다.
이미 준비된 PC에서는 몇 초 만에 지나가고 바로 앱을 연다.

    run.bat                → 준비 후 창으로 실행
    run.bat --server-only  → 준비 후 이 창에서 서버만 실행(창 없음)
"""
import json
import os
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent
LOG = ROOT / "logs" / "install.log"
STEPS = 4


def log(msg):
    LOG.parent.mkdir(exist_ok=True)
    with open(LOG, "a", encoding="utf-8") as f:
        f.write(f"[{datetime.now():%Y-%m-%d %H:%M:%S}] {msg}\n")


def say(msg=""):
    print(msg, flush=True)
    if msg.strip():
        log(msg.strip())


def step(n, title, note=""):
    say()
    say(f"[{n}/{STEPS}] {title}")
    if note:
        say(f"      {note}")


def done(t0, ok=True, extra=""):
    took = time.time() - t0
    took_s = f"{took:.0f}초" if took < 60 else f"{int(took // 60)}분 {int(took % 60)}초"
    say(f"      {'완료' if ok else '실패'} ({took_s}){' - ' + extra if extra else ''}")


def fail(msg):
    say()
    say("=" * 60)
    say(f" 준비하지 못했습니다: {msg}")
    say(f" 자세한 기록: {LOG}")
    say(" 인터넷 연결을 확인하고 run.bat을 다시 실행해 보세요.")
    say("=" * 60)
    try:
        input("\n Enter를 누르면 창이 닫힙니다...")
    except EOFError:
        pass
    sys.exit(1)


def graph_extra():
    """설정이 LangGraph 판(engine=graph)이거나 에이전트·자동 실행(agent_on)을 켰으면 그 패키지도 — 그냥 uv sync는 추가로 깐 패키지를 지운다"""
    try:
        cfg = json.loads((ROOT / "data" / "settings.json").read_text(encoding="utf-8"))
        return ["--extra", "graph"] if cfg.get("engine") == "graph" or cfg.get("agent_on") is True else []
    except (OSError, ValueError, AttributeError):
        return []


def main():
    args = sys.argv[1:]
    server_only = "--server-only" in args
    first_time = not (ROOT / ".venv" / "Scripts" / "python.exe").exists()
    log("=" * 50)
    say("=" * 60)
    say(" Hearth - 내 노트에 묻는 AI")
    say(" 처음 설치는 인터넷 속도에 따라 몇 분 걸립니다. 이 창을 닫지 마세요." if first_time
        else " 실행 준비를 확인하고 있습니다.")
    say("=" * 60)

    # 1. 파이썬 패키지
    t0 = time.time()
    step(1, "필요한 프로그램(파이썬 패키지) 설치",
         "처음엔 약 500MB를 내려받습니다. 아래에 진행 막대가 보입니다." if first_time else "바뀐 것이 있는지만 확인합니다.")
    r = subprocess.run(["uv", "sync", *graph_extra()], cwd=ROOT)   # 출력을 가로채지 않는다 — uv의 진행 막대가 그대로 보이게
    if r.returncode != 0:
        if (ROOT / ".venv" / "Scripts" / "python.exe").exists():
            done(t0, False, "이전에 설치된 것으로 계속합니다")
        else:
            fail("파이썬 패키지를 설치하지 못했습니다(uv sync).")
    else:
        done(t0)

    # 2. 검색 모델 (없으면 앱이 첫 색인 때 몰래 받으며 멈췄다)
    t0 = time.time()
    sys.path.insert(0, str(ROOT))
    try:
        import model_setup
        name = model_setup.wanted()
        if not name:
            step(2, "검색 모델 준비")
            done(t0, True, "설정한 임베딩(Ollama·OpenAI)은 따로 받을 모델이 없습니다")
        elif model_setup.model_ready(name):
            step(2, f"{model_setup.MODELS[name]['label']} 준비")
            done(t0, True, "이미 있습니다")
        else:
            m = model_setup.MODELS[name]
            step(2, f"{m['label']} 준비 (약 {m['size_mb']}MB, 처음 한 번)")
            ok = model_setup.download_model(progress=model_setup._console_bar, name=name)
            print()
            done(t0, ok, "" if ok else f"{model_setup.STATE.get('error')} — 앱을 켜면 다시 받습니다")
    except Exception as e:
        done(t0, False, f"{e} — 앱을 켜면 다시 받습니다")

    # 3. 화면 엔진(WebView2) — 없으면 창이 깨진다
    t0 = time.time()
    step(3, "화면 엔진(Microsoft Edge WebView2) 확인")
    if server_only:
        done(t0, True, "서버만 실행하므로 건너뜁니다")
    else:
        try:
            import webview2
            if webview2.webview2_version():
                done(t0, True, f"설치됨 {webview2.webview2_version()}")
            else:
                say("      없어서 Microsoft에서 받아 설치합니다(약 2MB, 1~2분, 관리자 권한 없이 됩니다)...")
                ok = webview2.install_webview2()
                done(t0, ok)
                if not ok:
                    fail("WebView2를 설치하지 못했습니다. https://developer.microsoft.com/microsoft-edge/webview2/ 에서 "
                         "'Evergreen Bootstrapper'를 받아 설치한 뒤 다시 실행하세요.")
        except Exception as e:
            done(t0, False, str(e))

    # 4. 실행
    step(4, "Hearth 실행")
    venv = ROOT / ".venv" / "Scripts"
    if server_only:
        say("      이 창에서 서버를 실행합니다(끄려면 Ctrl+C).")
        sys.exit(subprocess.call([str(venv / "python.exe"), str(ROOT / "start.py"), *args], cwd=ROOT))
    exe = venv / "pythonw.exe"
    if not exe.exists():
        exe = venv / "python.exe"
    flags = 0x00000008 | 0x00000200   # DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP — 이 창을 닫아도 앱은 계속
    subprocess.Popen([str(exe), str(ROOT / "start.py"), *args], cwd=ROOT, creationflags=flags, close_fds=True)
    say("      창이 곧 열립니다. 문서 색인 진행 상황은 앱 화면 맨 아래 줄에 보입니다.")
    say("      이 창은 잠시 뒤 저절로 닫힙니다.")
    time.sleep(4 if first_time else 1.5)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        sys.exit(1)
