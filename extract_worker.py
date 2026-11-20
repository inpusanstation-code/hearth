"""문서(PDF·HWP·DOCX…) 글 뽑기를 별도 프로세스에서 — 앱 프로세스를 붙잡지 않게.

왜: 글 뽑기(pypdf 등)는 순수 파이썬이라 파이썬 인터프리터(GIL)를 오래 붙잡는다. 새 PC에선 추출 캐시가 없어
백그라운드 색인이 수백 개 문서를 뽑는 동안 문서 열기·상태 확인·창 닫기까지 줄줄이 기다렸다
("색인 뒤에도 문서를 눌러도 안 보여 준다", "앱을 끌 때 반응이 느리다" — 2026-10-29).

- 작업 프로세스는 한 줄에 한 요청(JSON)을 stdin으로 받고, 뽑은 글을 stdout으로 돌려준다. 뽑은 글은 디스크 추출 캐시에도 남는다.
- 앱이 꺼지면 stdin이 닫혀 작업 프로세스도 스스로 끝난다(따로 정리할 필요 없음).
- 한 문서가 시간 제한을 넘기면 그 프로세스만 죽이고 다음 요청 때 새로 띄운다.
- 문서 열기(fg)와 백그라운드 색인(bg)은 다른 프로세스를 쓴다 — 사용자가 연 문서가 색인 뒤에 줄 서지 않게.
"""
import json
import os
import queue
import subprocess
import sys
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent
# 이 확장자는 바로 읽어도 가볍다(작업 프로세스로 보내지 않음)
CHEAP = {".md", ".markdown", ".txt", ".json", ".yaml", ".yml", ".log", ".ini", ".smi", ".srt", ".csv", ".tsv"}


class ExtractWorker:
    def __init__(self, name: str, cache_dir: Path, log_dir: Path):
        self.name = name
        self.cache_dir = cache_dir
        self.log_path = log_dir / f"extract_{name}.log"
        self.proc = None
        self.lines: "queue.Queue[str]" = queue.Queue()
        self.lock = threading.Lock()
        self.current = ""        # 지금 뽑고 있는 문서(화면 진행 표시용)
        self.seq = 0

    def _start(self):
        log = open(self.log_path, "a", encoding="utf-8", errors="replace")
        flags = 0x08000000 if os.name == "nt" else 0   # CREATE_NO_WINDOW: 콘솔 창을 띄우지 않는다
        exe = sys.executable
        if exe.lower().endswith("pythonw.exe"):   # 창 없는 앱에서도 작업 프로세스는 python.exe(표준 입출력이 필요)
            cand = Path(exe).with_name("python.exe")
            if cand.exists():
                exe = str(cand)
        self.proc = subprocess.Popen(
            [exe, "-X", "utf8", str(ROOT / "extract_worker.py"), str(self.cache_dir)],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=log, cwd=str(ROOT), creationflags=flags,
        )
        self.lines = queue.Queue()
        proc, q = self.proc, self.lines

        def pump():
            for raw in iter(proc.stdout.readline, b""):
                q.put(raw.decode("utf-8", "replace"))
            q.put("")   # 끝남

        threading.Thread(target=pump, daemon=True, name=f"extract-{self.name}-reader").start()

    def _kill(self):
        if self.proc is not None:
            try:
                self.proc.kill()
            except Exception:
                pass
        self.proc = None

    def render(self, path: Path, rel: str, out: Path, timeout: float = 120) -> None:
        """서식 보기를 이 작업 프로세스에서 그려 out(JSON)에 쓴다 — 서버 프로세스(색인과 같은 GIL)를 붙잡지 않게"""
        self._call({"op": "render", "path": str(path), "rel": rel, "out": str(out)}, path, timeout)

    def extract(self, path: Path, timeout: float) -> str:
        """그 문서의 글(마크다운). 시간 제한을 넘기면 TimeoutError, 작업 프로세스가 죽으면 RuntimeError"""
        return self._call({"path": str(path)}, path, timeout)

    def _call(self, req: dict, path: Path, timeout: float) -> str:
        with self.lock:
            if self.proc is None or self.proc.poll() is not None:
                self._start()
            self.seq += 1
            self.current = str(path)
            try:
                self.proc.stdin.write((json.dumps({**req, "id": self.seq}) + "\n").encode("ascii"))
                self.proc.stdin.flush()
                deadline = time.time() + timeout
                while True:
                    left = deadline - time.time()
                    if left <= 0:
                        self._kill()
                        raise TimeoutError(f"{Path(path).name}: {int(timeout)}초 안에 글을 뽑지 못했습니다.")
                    try:
                        line = self.lines.get(timeout=min(left, 1.0))
                    except queue.Empty:
                        continue
                    if not line:
                        self._kill()
                        raise RuntimeError("글 뽑기 작업 프로세스가 멈췄습니다.")
                    msg = json.loads(line)
                    if msg.get("id") == self.seq:
                        if msg.get("ok"):
                            return msg.get("content", "")
                        raise RuntimeError(msg.get("error") or "글을 뽑지 못했습니다.")
            except (BrokenPipeError, OSError) as e:
                self._kill()
                raise RuntimeError(f"글 뽑기 작업 프로세스와 연결이 끊겼습니다: {e}") from None
            finally:
                self.current = ""


def _serve(cache_dir: str):
    """작업 프로세스 쪽: 요청을 받아 뽑고 돌려준다. stdin이 닫히면(앱이 꺼지면) 끝난다"""
    sys.path.insert(0, str(ROOT))
    from document_extractor import configure_extraction_cache, read_document_content

    configure_extraction_cache(Path(cache_dir))
    out = sys.stdout.buffer
    for raw in sys.stdin.buffer:
        try:
            req = json.loads(raw.decode("utf-8"))
        except ValueError:
            continue
        try:
            if req.get("op") == "render":   # 서식 보기(엑셀·한글·워드…)를 그려 파일로 — 큰 HTML을 줄로 넘기지 않게
                import doc_render
                data = doc_render.render(Path(req["path"]), req.get("rel", ""))
                Path(req["out"]).write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
                msg = {"id": req.get("id"), "ok": True, "content": ""}
            else:
                content = read_document_content(Path(req["path"]))
                msg = {"id": req.get("id"), "ok": True, "content": content}
        except Exception as e:
            msg = {"id": req.get("id"), "ok": False, "error": f"{type(e).__name__}: {e}"}
        out.write((json.dumps(msg, ensure_ascii=True) + "\n").encode("ascii"))
        out.flush()


if __name__ == "__main__":
    _serve(sys.argv[1])
