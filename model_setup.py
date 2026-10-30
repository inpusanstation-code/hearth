"""검색 모델 준비 — 표준 라이브러리만 쓴다(설치 스크립트가 패키지 설치 전에도 쓸 수 있게).

설정의 임베딩(embedding_provider)에 따라 필요한 모델이 다르다:
- local_ko (기본, 2026-10-28~): 한국어를 잘 아는 multilingual-e5-small(약 135MB). Hearth가 직접 돌린다(embedder.py).
  이 볼트에서 쉬운 한국어 질문 15개로 시험했을 때 맞는 문서를 1위로 찾은 수: 예전 모델 2개 → 15개.
- local: ChromaDB 기본 all-MiniLM-L6-v2(약 79MB, 영어 중심). ChromaDB가 첫 색인 때 이 모델을 몰래 받는 동안
  색인·검색·질문이 모두 멈추고 화면엔 아무 안내가 없었다(느린 회선에선 1시간 넘게). 그래서 Hearth가 미리 받는다.
- local_ko_gpu (2026-10-30): 같은 e5의 fp16 판(약 235MB)을 GPU(DirectML)로 돌린다 — RTX 3060에서 초당 37 → 417조각.
  양자화 판과 결과가 아주 가깝지만 같지는 않아(코사인 0.996) 다른 모델로 친다(바꾸면 한 번 전체 재색인).
  설정 embed_gpu: auto(외장 GPU가 있으면) | on | off. GPU를 못 쓰게 되면 같은 fp16 모델을 CPU로 돌린다(결과가 섞이지 않게).
- ollama·openai: 모델을 받지 않는다.

받는 방법은 같다: 설치할 때(run.bat → hearth_setup.py) 진행률을 보여 주며 받고, 그래도 없으면 앱이 뒤에서 받으며
화면 아래에 진행률을 보여 준다(/api/status → model). 끊기면 받은 데부터 이어받고(Range), 몇 번 다시 시도한다.
다 받으면 SHA-256으로 확인한다. 다른 Hearth가 이미 받는 중이면(잠금 파일) 기다린다.
"""
import hashlib
import json
import os
import sys
import tarfile
import threading
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent
SETTINGS_FILE = ROOT / "data" / "settings.json"
DEFAULT_EMBEDDING = "local_ko"   # config.AppSettings.embedding_provider 기본값과 같게

_E5 = "https://huggingface.co/Xenova/multilingual-e5-small/resolve/761b726dd34fb83930e26aab4e9ac3899aa1fa78/"
MODELS = {
    "local_ko": {
        "label": "한국어 검색 모델",
        "size_mb": 135,
        "dir": Path.home() / ".cache" / "hearth" / "multilingual-e5-small",
        # (받을 주소, 저장 이름, SHA-256)
        "files": [
            (_E5 + "onnx/model_quantized.onnx", "model_quantized.onnx",
             "f80102d3f2a1229f387d3c81909990d8945513e347b0eab049f7de3c6f98c193"),
            (_E5 + "tokenizer.json", "tokenizer.json",
             "0b44a9d7b51c3c62626640cda0e2c2f70fdacdc25bbbd68038369d14ebdf4c39"),
        ],
    },
    "local_ko_gpu": {
        "label": "한국어 검색 모델(GPU용)",
        "size_mb": 235,
        "dir": Path.home() / ".cache" / "hearth" / "multilingual-e5-small",
        "files": [
            (_E5 + "onnx/model_fp16.onnx", "model_fp16.onnx",
             "0e0fe349c99ea21c6f3aa273af21f7fb753c1e1174ef1647032029c2be3251c3"),
            (_E5 + "tokenizer.json", "tokenizer.json",
             "0b44a9d7b51c3c62626640cda0e2c2f70fdacdc25bbbd68038369d14ebdf4c39"),
        ],
    },
    "local": {
        "label": "검색 모델",
        "size_mb": 79,
        "dir": Path.home() / ".cache" / "chroma" / "onnx_models" / "all-MiniLM-L6-v2",
        # 압축 파일 하나 → onnx/ 폴더로 푼다. ChromaDB는 아래 6개 파일이 있으면 내려받지 않고 그대로 쓴다
        "tar": ("https://chroma-onnx-models.s3.amazonaws.com/all-MiniLM-L6-v2/onnx.tar.gz", "onnx.tar.gz",
                "913d7300ceae3b2dbc2c50d1de4baacab4be7b9380491c27fab7418616a16ec3"),
        "required": ["onnx/" + f for f in ("config.json", "model.onnx", "special_tokens_map.json",
                                           "tokenizer_config.json", "tokenizer.json", "vocab.txt")],
    },
}


def _saved(key, default):
    try:
        return json.loads(SETTINGS_FILE.read_text(encoding="utf-8")).get(key) or default
    except Exception:
        return default


_gpu_cache = None


def gpu_name() -> str:
    """외장 GPU 이름(NVIDIA·AMD Radeon RX·Intel Arc) — 없으면 "". 내장 그래픽은 CPU보다 느릴 수 있어 넣지 않는다.
    패키지 설치 전에도(설치 스크립트) 쓰도록 표준 라이브러리 + PowerShell로 묻는다. 한 번만 묻고 기억한다"""
    global _gpu_cache
    if _gpu_cache is None:
        _gpu_cache = ""
        if sys.platform == "win32":
            try:
                import re
                import subprocess
                out = subprocess.run(["powershell", "-NoProfile", "-Command", "(Get-CimInstance Win32_VideoController).Name"],
                                     capture_output=True, text=True, timeout=15,
                                     creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)).stdout
                for line in out.splitlines():
                    if re.search(r"NVIDIA|GeForce|Quadro|Radeon (RX|Pro)|Intel\(R\) Arc|Arc\(TM\)", line, re.I):
                        _gpu_cache = line.strip()
                        break
            except Exception:
                pass
    return _gpu_cache


def directml_installed() -> bool:
    """앱의 .venv에 DirectML 판 onnxruntime이 깔렸나 — run.bat(uv sync)을 거치지 않고 업데이트하면 아직 일반 판일 수 있다.
    그때 GPU 판(fp16)을 고르면 CPU로 돌아 지금(양자화 판)보다 느려진다. 설치 스크립트(패키지 import 불가)에서도 쓰도록 파일로 본다"""
    for base in (ROOT / ".venv" / "Lib" / "site-packages", Path(sys.prefix) / "Lib" / "site-packages"):
        if (base / "onnxruntime" / "capi" / "DirectML.dll").exists():
            return True
    return False


def use_gpu(setting=None) -> bool:
    """검색 모델을 GPU로 돌릴까(설정 embed_gpu: auto | on | off). auto = 외장 GPU가 있고 DirectML 판이 깔렸을 때"""
    setting = (setting or _saved("embed_gpu", "auto")).lower()
    if setting == "off" or sys.platform != "win32":
        return False
    return setting == "on" or (bool(gpu_name()) and directml_installed())


def wanted(provider=None, gpu=None):
    """지금 설정에 필요한 모델 이름(local_ko | local_ko_gpu | local) — 모델이 필요 없는 설정(ollama·openai)이면 None.
    gpu: 설정 embed_gpu 값(안 주면 저장된 설정에서)"""
    if provider is None:
        provider = _saved("embedding_provider", DEFAULT_EMBEDDING)
    if provider == "chromadb_default":
        provider = "local"
    if provider == "local_ko" and use_gpu(gpu):
        return "local_ko_gpu"
    return provider if provider in MODELS else None


def model_dir(name="local_ko") -> Path:
    return MODELS[name]["dir"]


def _required(name):
    m = MODELS[name]
    return m.get("required") or [f for _, f, _ in m["files"]]


def model_ready(name=None) -> bool:
    name = name or wanted()
    if not name:
        return True
    return all((model_dir(name) / f).exists() for f in _required(name))


ON_READY = None   # 다 받았을 때 부를 함수(서버가 미뤄 둔 색인을 시작한다)

# 화면에 보여 줄 상태 (앱 안에서 받을 때)
STATE = {"state": "missing", "name": "", "label": "", "size_mb": 0, "done": 0, "total": 0, "speed": 0.0, "error": ""}
_lock = threading.Lock()


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def _acquire_file_lock(lock_path: Path, name: str, wait_s: float = 3600):
    """다른 Hearth 프로세스와 동시에 받지 않게. 잠금이 10분 넘게 안 바뀌면(죽은 프로세스) 가져온다"""
    start = time.time()
    while True:
        try:
            fd = os.open(str(lock_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            os.write(fd, str(os.getpid()).encode())
            os.close(fd)
            return True
        except FileExistsError:
            try:
                if time.time() - lock_path.stat().st_mtime > 600:
                    lock_path.unlink()
                    continue
            except OSError:
                continue
            if model_ready(name) or time.time() - start > wait_s:
                return False
            time.sleep(1)


def download_model(progress=None, retries: int = 6, name=None) -> bool:
    """모델을 받아 둔다. 이미 있으면 바로 True. progress(done, total, speed) 를 수시로 부른다"""
    name = name or wanted()
    if not name:
        return True
    m = MODELS[name]
    STATE.update(name=name, label=m["label"], size_mb=m["size_mb"])
    if model_ready(name):
        STATE.update(state="ready")
        return True
    with _lock:
        if model_ready(name):
            STATE.update(state="ready")
            return True
        base = model_dir(name)
        base.mkdir(parents=True, exist_ok=True)
        lock_path = base / ".hearth_download.lock"
        if not _acquire_file_lock(lock_path, name):
            ok = model_ready(name)
            STATE.update(state="ready" if ok else "error", error="" if ok else "다른 프로그램이 모델을 받는 중입니다.")
            return ok
        STATE.update(state="downloading", error="", done=0, total=0)
        try:
            items = [m["tar"]] if "tar" in m else m["files"]
            # 진행률은 모든 파일을 합쳐서(이미 받은 파일은 건너뛴다)
            todo = [(url, fname, sha) for url, fname, sha in items if not (base / fname).exists()]
            sizes = [_remote_size(url) for url, _, _ in todo]
            grand = sum(sizes) or 0
            before = 0
            for (url, fname, sha), size in zip(todo, sizes):
                part = base / (fname + ".part")
                bar = (lambda d, t, s, b=before: (STATE.update(done=b + d, total=grand or t),
                                                   progress and progress(b + d, grand or t, s)))
                for attempt in range(1, retries + 1):
                    try:
                        _fetch(url, part, lock_path, bar)
                        break
                    except Exception as e:   # 끊김·시간 초과: 받은 데부터 다시
                        STATE.update(error=f"다시 연결하는 중… ({attempt}/{retries}) {e}")
                        if attempt == retries:
                            raise
                        time.sleep(min(30, 3 * attempt))
                if _sha256(part) != sha:
                    part.unlink(missing_ok=True)
                    raise RuntimeError("받은 파일이 손상됐습니다(확인 값 불일치). 다시 시도하세요.")
                part.replace(base / fname)
                before += size or (base / fname).stat().st_size
                STATE.update(error="")
            if "tar" in m:
                STATE.update(state="extracting")
                with tarfile.open(base / m["tar"][1], "r:gz") as tar:
                    try:
                        tar.extractall(path=base, filter="data")
                    except TypeError:   # 파이썬 3.11 초기 판에는 filter가 없다
                        tar.extractall(path=base)
            ok = model_ready(name)
            STATE.update(state="ready" if ok else "error", error="" if ok else "받았지만 파일이 모자랍니다.")
            if ok and ON_READY:
                try:
                    ON_READY()
                except Exception:
                    pass
            return ok
        except Exception as e:
            STATE.update(state="error", error=str(e))
            return False
        finally:
            lock_path.unlink(missing_ok=True)


def _remote_size(url) -> int:
    try:
        req = urllib.request.Request(url, method="HEAD", headers={"User-Agent": "Hearth"})
        with urllib.request.urlopen(req, timeout=20) as r:
            return int(r.headers.get("Content-Length") or 0)
    except Exception:
        return 0


def _fetch(url, part: Path, lock_path: Path, progress):
    have = part.stat().st_size if part.exists() else 0
    req = urllib.request.Request(url, headers={"User-Agent": "Hearth"})
    if have:
        req.add_header("Range", f"bytes={have}-")
    with urllib.request.urlopen(req, timeout=30) as r:
        if have and r.status != 206:   # 이어받기를 안 받아 주면 처음부터
            have = 0
        total = have + int(r.headers.get("Content-Length") or 0)
        mode = "ab" if have else "wb"
        t0, b0, last = time.time(), have, 0.0
        with open(part, mode) as f:
            while True:
                chunk = r.read(1 << 16)
                if not chunk:
                    break
                f.write(chunk)
                have += len(chunk)
                now = time.time()
                if now - last > 0.3:
                    speed = (have - b0) / max(0.001, now - t0)
                    STATE.update(speed=speed)
                    progress(have, total, speed)
                    os.utime(lock_path, None)   # 살아 있다는 표시
                    last = now
        progress(have, total, STATE.get("speed", 0.0))
        if total and have < total:
            raise ConnectionError("받다가 끊겼습니다")


_bg = None


def start_background_download():
    """앱이 켜질 때·임베딩을 바꿀 때: 필요한 모델이 없으면 뒤에서 받는다(화면은 STATE로 진행률을 본다). 이미 받는 중이면 그대로"""
    global _bg
    name = wanted()
    if not name:
        return
    STATE.update(name=name, label=MODELS[name]["label"], size_mb=MODELS[name]["size_mb"])
    if model_ready(name):
        STATE.update(state="ready")
        return
    if _bg is not None and _bg.is_alive():
        return
    _bg = threading.Thread(target=download_model, kwargs={"name": name}, daemon=True, name="hearth-model-download")
    _bg.start()


def _console_bar(done, total, speed):
    pct = done / total * 100 if total else 0
    width = 30
    fill = int(width * pct / 100)
    left = (total - done) / speed if speed > 0 else 0
    eta = f"{int(left // 60)}분 {int(left % 60)}초 남음" if speed > 0 else "계산 중"
    sys.stdout.write(f"\r   [{'#' * fill}{'.' * (width - fill)}] {pct:5.1f}%  {done / 1e6:5.1f}/{total / 1e6:.1f}MB  "
                     f"{speed / 1e6:4.1f}MB/s  {eta}    ")
    sys.stdout.flush()


if __name__ == "__main__":   # 따로 실행: 진행 막대를 보여 주며 받기
    name = wanted()
    if model_ready(name):
        print("   검색 모델: 이미 있습니다(또는 필요 없음).")
        sys.exit(0)
    print(f"   {MODELS[name]['label']}(약 {MODELS[name]['size_mb']}MB)을 내려받습니다. 처음 한 번만 받습니다.")
    ok = download_model(progress=_console_bar, name=name)
    print()
    print("   검색 모델: 준비 완료" if ok else f"   검색 모델을 받지 못했습니다: {STATE['error']}\n   (앱을 켜면 다시 받습니다)")
    sys.exit(0 if ok else 1)
