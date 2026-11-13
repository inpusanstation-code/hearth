"""🔔 데스크톱 업데이트 알림(휴대폰 앱처럼 GitHub에서): 이 폴더가 git으로 받은 저장소면 origin/main에 새 커밋이 있는지 본다.
- 확인: 앱을 켤 때 한 번 + 30분마다(뒤에서), 설정 화면·팔레트에서 손으로. `git fetch`는 이 PC의 git 자격 증명(비공개 저장소)을 그대로 쓴다.
- 업데이트: `git pull --ff-only origin main`(이 폴더에서 손으로 고친 코드가 있으면 멈추고 그 이유를 보여 줌) → 다시 켜기(run.bat — 새 의존성은 uv sync가 깐다).
"""
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent
BRANCH = "main"
_state = {"checked": 0.0, "behind": 0, "commits": [], "error": "", "git": None, "dirty": False, "pulled": False, "checking": False}
_lock = threading.Lock()


def _git(*args, timeout=60):
    env = dict(os.environ, GIT_TERMINAL_PROMPT="0")
    kw = {"creationflags": 0x08000000} if sys.platform == "win32" else {}   # CREATE_NO_WINDOW — 검은 창이 번쩍이지 않게
    r = subprocess.run(["git", "-C", str(ROOT), *args], capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=timeout, env=env, **kw)
    return r.returncode, (r.stdout or "").strip(), (r.stderr or "").strip()


def is_repo() -> bool:
    if _state["git"] is None:
        try:
            _state["git"] = _git("rev-parse", "--is-inside-work-tree", timeout=10)[1] == "true"
        except Exception:
            _state["git"] = False
    return _state["git"]


def check() -> dict:
    if not is_repo():
        return status()
    with _lock:
        if _state["checking"]:
            return status()
        _state["checking"] = True
    try:
        code, _, err = _git("fetch", "--quiet", "origin", BRANCH, timeout=60)
        if code != 0:
            _state["error"] = "GitHub에서 새 버전을 확인하지 못했습니다: " + (err.splitlines()[-1] if err else f"git {code}")
        else:
            _state["error"] = ""
            n = _git("rev-list", "--count", f"HEAD..origin/{BRANCH}")[1]
            _state["behind"] = int(n or 0)
            log = _git("log", "--format=%h\t%cs\t%s", "-n", "15", f"HEAD..origin/{BRANCH}")[1]
            _state["commits"] = [dict(zip(("id", "date", "title"), l.split("\t", 2))) for l in log.splitlines() if l.strip()]
            _state["dirty"] = bool(_git("status", "--porcelain", "--untracked-files=no")[1])
        _state["checked"] = time.time()
    except Exception as e:
        _state["error"] = f"업데이트 확인 실패: {e}"
    finally:
        _state["checking"] = False
    return status()


def status() -> dict:
    return {"repo": is_repo(), "behind": _state["behind"], "commits": _state["commits"], "error": _state["error"],
            "checked": _state["checked"], "dirty": _state["dirty"], "pulled": _state["pulled"], "checking": _state["checking"],
            "version": _git("log", "-1", "--format=%h %cs", timeout=10)[1] if is_repo() else ""}


def apply() -> dict:
    if not is_repo():
        raise RuntimeError("이 폴더는 git으로 받은 저장소가 아니라 앱에서 업데이트할 수 없습니다.")
    code, out, err = _git("pull", "--ff-only", "origin", BRANCH, timeout=180)
    if code != 0:
        msg = err or out
        if "would be overwritten" in msg or "local changes" in msg:
            msg = "이 폴더에서 직접 고친 코드 파일이 있어 덮어쓰지 않았습니다 — " + msg.splitlines()[-1]
        elif "Not possible to fast-forward" in msg or "diverg" in msg:
            msg = "이 PC의 커밋과 GitHub 커밋이 갈라져 자동으로 합칠 수 없습니다 — 명령창에서 git pull로 직접 맞춰 주세요."
        raise RuntimeError(msg[-600:])
    _state.update(pulled=True, behind=0, commits=[])
    return {"ok": True, "output": out[-1200:]}


def restart() -> None:
    """run.bat으로 다시 켠다(새 패키지는 uv sync). 이 프로세스는 잠깐 뒤 끝낸다 — 같은 포트를 새 창이 쓰게"""
    bat = ROOT / "run.bat"
    if sys.platform == "win32" and bat.exists():
        # 'start run.bat'은 .bat을 cmd /K로 열어 다 끝나도 검은 창이 남는다 → cmd /c로 새 콘솔에서 직접(끝나면 저절로 닫힘)
        subprocess.Popen(["cmd", "/c", str(bat)], cwd=str(ROOT),
                         creationflags=0x00000010 | 0x00000200)   # CREATE_NEW_CONSOLE | CREATE_NEW_PROCESS_GROUP
    else:
        subprocess.Popen([sys.executable, str(ROOT / "start.py")], cwd=str(ROOT), start_new_session=True)
    threading.Timer(1.2, lambda: os._exit(0)).start()


def start_background(interval=1800):
    def loop():
        time.sleep(20)   # 켜는 동안은 비켜 준다
        while True:
            try:
                check()
            except Exception:
                pass
            time.sleep(interval)
    threading.Thread(target=loop, daemon=True, name="hearth-updater").start()
