"""Windows '연결 프로그램' 목록에 Hearth 올리기(사용자: "데스크톱 버전에서 윈도우 연결된 프로그램 목록에 뜨도록").

이 사용자(HKCU)에만, 관리자 권한 없이 등록한다. 기본 앱을 빼앗지 않는다 — 파일을 오른쪽 클릭 → 연결 프로그램에 'Hearth'가 나오고,
사용자가 '항상 이 앱으로'를 고를 때만 기본이 된다(Windows가 그렇게만 허락한다).
  Software\\Classes\\Hearth.Document              — 'Hearth 문서', 아이콘, 열기 = "Hearth.exe" "%1"
  Software\\Classes\\Applications\\Hearth.exe      — 이름(FriendlyAppName)·지원 형식(SupportedTypes)
  Software\\Classes\\.확장자\\OpenWithProgids       — Hearth.Document (연결 프로그램 목록에 뜨게)
Hearth.exe(launcher/hearth_launcher.c)가 같은 폴더의 .venv\\Scripts\\pythonw.exe로 start.py를 켜며 파일 경로를 넘긴다.
켤 때마다(뒤에서) 다시 맞춘다 — 폴더를 옮겨도 경로가 저절로 바뀐다. 이미 같으면 아무것도 쓰지 않는다.
"""
import sys
from pathlib import Path

PROGID = "Hearth.Document"
# 연결 프로그램 목록에 올릴 형식(문서 위주 — 코드 파일은 넣지 않는다: 편집기와 겹쳐 목록만 길어진다)
EXTS = [".pdf", ".hwp", ".hwpx", ".docx", ".doc", ".xlsx", ".xls", ".csv", ".tsv", ".pptx", ".md", ".markdown", ".txt",
        ".epub", ".fb2", ".mobi", ".html", ".htm", ".rtf"]


def register(app_dir: Path) -> str:
    """등록하고 무엇을 했는지 한 줄로. Windows가 아니거나 Hearth.exe가 없으면 아무것도 안 한다"""
    if sys.platform != "win32":
        return "skip: not windows"
    exe = (app_dir / "Hearth.exe").resolve()
    if not exe.exists():
        return "skip: no Hearth.exe"
    import winreg
    icon = app_dir / "hearth.ico"
    icon_ref = f'"{icon.resolve()}"' if icon.exists() else f'"{exe}",0'
    cmd = f'"{exe}" "%1"'
    changed = False
    root = winreg.HKEY_CURRENT_USER

    def put(path, name, value, kind=winreg.REG_SZ):
        nonlocal changed
        with winreg.CreateKeyEx(root, path, 0, winreg.KEY_READ | winreg.KEY_WRITE) as k:
            try:
                cur, ckind = winreg.QueryValueEx(k, name)
                if cur == value and ckind == kind:
                    return
            except FileNotFoundError:
                pass
            winreg.SetValueEx(k, name, 0, kind, value)
            changed = True

    base = r"Software\Classes"
    put(rf"{base}\{PROGID}", "", "Hearth 문서")
    put(rf"{base}\{PROGID}", "FriendlyTypeName", "Hearth 문서")
    put(rf"{base}\{PROGID}\DefaultIcon", "", icon_ref)
    put(rf"{base}\{PROGID}\shell\open", "FriendlyAppName", "Hearth")
    put(rf"{base}\{PROGID}\shell\open\command", "", cmd)
    app = rf"{base}\Applications\Hearth.exe"
    put(app, "FriendlyAppName", "Hearth")
    put(rf"{app}\DefaultIcon", "", icon_ref)
    put(rf"{app}\shell\open", "FriendlyAppName", "Hearth")
    put(rf"{app}\shell\open\command", "", cmd)
    for ext in EXTS:
        put(rf"{app}\SupportedTypes", ext, "")
        put(rf"{base}\{ext}\OpenWithProgids", PROGID, b"", winreg.REG_NONE)
    if changed:
        try:   # 탐색기에 연결이 바뀌었다고 알린다(바로 목록에 보이게)
            import ctypes
            ctypes.windll.shell32.SHChangeNotify(0x08000000, 0, None, None)   # SHCNE_ASSOCCHANGED
        except Exception:
            pass
    return "registered" if changed else "already"


def register_in_background(app_dir: Path) -> None:
    import threading

    def run():
        try:
            print(f"[INFO] Windows 연결 프로그램 등록: {register(app_dir)}")
        except Exception as e:
            print(f"[WARN] Windows 연결 프로그램 등록 실패: {e}")
    threading.Thread(target=run, daemon=True, name="hearth-assoc").start()
