/* Hearth.exe — Windows '연결 프로그램'·바탕 화면 바로가기용 작은 실행 파일.
 * 같은 폴더의 .venv\Scripts\pythonw.exe 로 start.py 를 켜고, 받은 인자(열 파일 경로)를 그대로 넘긴다.
 * .venv 가 아직 없으면(처음 설치) run.bat 을 대신 켠다. 창 없이(GUI 하위 시스템) 돈다.
 * 빌드(리눅스에서): x86_64-w64-mingw32-windres launcher/hearth.rc -O coff -o hearth_res.o &&
 *   x86_64-w64-mingw32-gcc -municode -mwindows -Os -s launcher/hearth_launcher.c hearth_res.o -o Hearth.exe
 */
#include <windows.h>
#include <wchar.h>

static int exists(const wchar_t *p) { DWORD a = GetFileAttributesW(p); return a != INVALID_FILE_ATTRIBUTES && !(a & FILE_ATTRIBUTE_DIRECTORY); }

int WINAPI wWinMain(HINSTANCE h, HINSTANCE prev, PWSTR args, int show) {
    (void)h; (void)prev; (void)show;
    wchar_t dir[MAX_PATH];
    DWORD n = GetModuleFileNameW(NULL, dir, MAX_PATH);
    if (!n || n >= MAX_PATH) return 1;
    for (wchar_t *p = dir + n; p > dir; p--) if (*p == L'\\') { *p = 0; break; }

    wchar_t py[MAX_PATH + 64], script[MAX_PATH + 32];
    _snwprintf(py, MAX_PATH + 64, L"%s\\.venv\\Scripts\\pythonw.exe", dir);
    _snwprintf(script, MAX_PATH + 32, L"%s\\start.py", dir);

    size_t len = wcslen(args) + 3 * MAX_PATH + 64;
    wchar_t *cmd = (wchar_t *)HeapAlloc(GetProcessHeap(), 0, len * sizeof(wchar_t));
    if (!cmd) return 1;
    DWORD flags = 0;
    if (exists(py) && exists(script)) {
        _snwprintf(cmd, len, L"\"%s\" \"%s\" %s", py, script, args);
    } else {   /* 처음 설치: run.bat 이 uv·패키지를 깔고 켠다(열 파일은 이번엔 넘기지 않는다) */
        wchar_t bat[MAX_PATH + 32];
        _snwprintf(bat, MAX_PATH + 32, L"%s\\run.bat", dir);
        if (!exists(bat)) { MessageBoxW(NULL, L"run.bat을 찾을 수 없습니다. Hearth 폴더 안의 Hearth.exe를 실행하세요.", L"Hearth", MB_ICONERROR); return 1; }
        _snwprintf(cmd, len, L"cmd.exe /c \"\"%s\"\"", bat);
        flags = CREATE_NEW_CONSOLE;
    }
    STARTUPINFOW si; PROCESS_INFORMATION pi;
    ZeroMemory(&si, sizeof si); si.cb = sizeof si; ZeroMemory(&pi, sizeof pi);
    if (!CreateProcessW(NULL, cmd, NULL, NULL, FALSE, flags, NULL, dir, &si, &pi)) {
        MessageBoxW(NULL, L"Hearth를 켜지 못했습니다. Hearth 폴더의 run.bat을 한 번 실행해 주세요.", L"Hearth", MB_ICONERROR);
        return 1;
    }
    CloseHandle(pi.hThread); CloseHandle(pi.hProcess);
    return 0;
}
