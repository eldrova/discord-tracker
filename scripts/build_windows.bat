@echo off
rem Builds build\release\DiscordTracker-windows-x64.zip
rem Needs: Python 3.9 venv in .venv (py -3.9 -m venv .venv) and the DPI binaries in dpi\
rem        (dt-ciadpi.exe, dt-sing-box.exe: take them from a release zip, see README "Building from source").
setlocal
cd /d "%~dp0.."
set PYTHONUTF8=1
set PY=.venv\Scripts\python.exe

if not exist "%PY%" (
    echo Missing .venv. Run: py -3.9 -m venv .venv
    exit /b 1
)
for %%f in (dpi\dt-ciadpi.exe dpi\dt-sing-box.exe dpi\sing-box.json dpi\strategies.txt) do (
    if not exist "%%f" (
        echo Missing %%f
        exit /b 1
    )
)

if not exist build mkdir build
"%PY%" -m pip install -q -r requirements-build.txt || exit /b 1
"%PY%" -c "import sys; sys.path.insert(0, 'src'); import tray_icons; tray_icons.write_ico('build/DiscordTracker.ico')" || exit /b 1

"%PY%" -m PyInstaller --noconfirm --clean --onedir --noconsole ^
    --name "Discord Tracker" --icon "%CD%\build\DiscordTracker.ico" ^
    --version-file "%CD%\scripts\version_info.txt" ^
    --distpath build\dist --workpath build\work --specpath build ^
    --paths src --hidden-import pystray._win32 --collect-data tzdata ^
    src\tray.py || exit /b 1

set "OUT=build\release\Discord Tracker"
if exist build\release rmdir /s /q build\release
mkdir "%OUT%\dpi"
xcopy /e /i /q "build\dist\Discord Tracker" "%OUT%" >nul || exit /b 1
copy /y dpi\dt-ciadpi.exe "%OUT%\dpi\" >nul
copy /y dpi\dt-sing-box.exe "%OUT%\dpi\" >nul
copy /y dpi\sing-box.json "%OUT%\dpi\" >nul
copy /y dpi\strategies.txt "%OUT%\dpi\" >nul
copy /y LICENSE "%OUT%\" >nul
copy /y THIRD_PARTY_NOTICES.md "%OUT%\" >nul
powershell -NoProfile -Command "Compress-Archive -Path 'build\release\Discord Tracker' -DestinationPath 'build\release\DiscordTracker-windows-x64.zip' -Force" || exit /b 1

echo.
echo Ready: build\release\DiscordTracker-windows-x64.zip
exit /b 0
