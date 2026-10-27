"""API 키·토큰 보관 — 설정 파일(평문) 대신 Windows 자격 증명 관리자(keyring)에 저장한다.

키를 읽는 순서: 자격 증명 관리자(이 앱의 SERVICE 항목) → 환경변수.
설정 파일(data/settings.json)에는 키를 쓰지 않는다. 이름은 설정 항목 이름과 같게 둔다
(load_settings가 읽어 AppSettings에 끼워 넣으므로 다른 코드는 settings.openai_api_key를 그대로 쓴다).
SERVICE는 이 앱만 쓴다 — 다른 앱과 키를 공유하지 않는다.
"""
import os

SERVICE = "private-rag"
SECRETS = {
    "openai_api_key": ("OPENAI_API_KEY",),
    "gemini_api_key": ("GEMINI_API_KEY", "GOOGLE_API_KEY"),
    "anthropic_api_key": ("ANTHROPIC_API_KEY",),
    "openrouter_api_key": ("OPENROUTER_API_KEY",),
    "gdrive_api_key": ("GDRIVE_API_KEY",),
    "onedrive_access_token": ("ONEDRIVE_ACCESS_TOKEN",),
}

try:
    import keyring
    from keyring.errors import PasswordDeleteError
except ImportError:          # run.bat으로 실행하면 설치됨
    keyring = None


class KeyStoreError(Exception):
    pass


def available():
    return keyring is not None


def stored(name):
    """자격 증명 관리자에 저장된 키만 (환경변수 제외)."""
    if keyring is None:
        return ""
    try:
        return keyring.get_password(SERVICE, name) or ""
    except Exception:
        return ""


def get(name):
    """(키, 출처) — 출처: 'keyring' | '환경변수 이름' | ''"""
    v = stored(name)
    if v:
        return v, "keyring"
    for e in SECRETS.get(name, ()):
        if os.environ.get(e):
            return os.environ[e], e
    return "", ""


def put(name, value):
    if name not in SECRETS:
        raise KeyStoreError(f"알 수 없는 키 이름: {name}")
    if keyring is None:
        raise KeyStoreError("keyring 패키지가 없어 키를 안전하게 저장할 수 없습니다 — run.bat으로 실행하세요 "
                            "(또는 환경변수 " + " / ".join(SECRETS.get(name, ())) + " 사용)")
    try:
        keyring.set_password(SERVICE, name, value.strip())
    except Exception as e:  # 자격 증명 관리자는 아주 긴 값(2.5KB 넘는 토큰)을 거절한다
        raise KeyStoreError(f"자격 증명 관리자에 저장하지 못했습니다: {e}") from None


def delete(name):
    if keyring is None:
        return
    try:
        keyring.delete_password(SERVICE, name)
    except PasswordDeleteError:
        pass
    except Exception:
        pass


def all_keys():
    """설정에 끼워 넣을 키들 (설정 파일에는 저장하지 않는다)"""
    return {name: get(name)[0] for name in SECRETS}


def status():
    """화면에 보여줄 상태 (키 값은 돌려주지 않음)."""
    out = {}
    for name in SECRETS:
        v, src = get(name)
        out[name] = {"set": bool(v), "source": src,
                     "masked": ("…" + v[-4:]) if len(v) > 12 else ("설정됨" if v else "")}
    return out


def migrate_plain(settings: dict):
    """예전 판이 설정 파일에 평문으로 남긴 키가 있으면 자격 증명 관리자로 옮기고 설정에서 지운다. 바뀌었으면 True.
    keyring이 없으면 옮길 곳이 없으니 지우지 않고 그대로 둔다(키를 잃지 않게)."""
    if keyring is None:
        return False
    moved = False
    for name in SECRETS:
        if name not in settings:
            continue
        v = settings.pop(name)
        moved = True
        if v and not stored(name):
            try:
                put(name, v)
            except KeyStoreError:
                settings[name] = v      # 저장 못 했으면 잃지 않게 되돌려 둔다
    return moved
