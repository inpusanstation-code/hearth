@echo off
chcp 65001 >nul
rem Hearth 안드로이드 APK 만들기. 결과: android\Hearth.apk
rem 도구는 C:\Users\<사용자>\android-dev (Five Ways와 같은 것), 서명 열쇠는 C:\Users\<사용자>\.hearth 에 있어야 한다.
rem 휴대폰 화면(ui\mobile.html)만 바뀐 경우에는 APK를 다시 만들 필요 없이 main에 올리면 앱이 GitHub에서 받는다.
rem 앱(android\) 자체를 바꿨을 때만 app\build.gradle.kts의 versionCode·versionName을 올리고 이걸 실행한 뒤,
rem GitHub 릴리스 android-vX.Y 에 Hearth.apk 로 올린다(앱이 알아서 알려 주고 설치한다).
setlocal
cd /d "%~dp0"
set "TOOLS=%USERPROFILE%\android-dev"
for /d %%J in ("%TOOLS%\jdk-17*") do set "JAVA_HOME=%%J"
set "ANDROID_HOME=%TOOLS%\sdk"
for /d %%G in ("%TOOLS%\gradle-8*") do set "GRADLE=%%G\bin\gradle.bat"
if not exist "%JAVA_HOME%\bin\java.exe" (echo 자바가 없습니다: %TOOLS% & pause & exit /b 1)
if not exist "%ANDROID_HOME%\platforms" (echo 안드로이드 SDK가 없습니다: %ANDROID_HOME% & pause & exit /b 1)
if not exist "%USERPROFILE%\.hearth\keystore.properties" (echo 서명 열쇠가 없습니다: %USERPROFILE%\.hearth - 처음 받은 hearth-signing-key 를 거기에 풀어 두세요 & pause & exit /b 1)
if not exist local.properties (echo sdk.dir=%ANDROID_HOME:\=/%> local.properties)
call "%GRADLE%" --no-daemon assembleRelease
if errorlevel 1 (echo 빌드 실패 - 위의 메시지를 확인하세요. & pause & exit /b 1)
copy /y "app\build\outputs\apk\release\app-release.apk" "Hearth.apk" >nul
echo.
echo 완성: %CD%\Hearth.apk
pause
