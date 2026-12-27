@echo off
rem Windows launcher for the game-profiler web UI (http://127.0.0.1:8766).
rem Double-click this file. First run creates .venv, installs requirements and downloads scc and svn into .tools.
rem Python 3.10+ is used if found, else a pinned standalone Python is downloaded into .tools\python.
rem For Plastic SCM it offers to install Unity's client (cm). SETUP_PLASTIC=1 installs it without asking, 0 never asks.
rem For Perforce it downloads Perforce's client (p4 r25.2, checked against its SHA-256) into .tools\p4, no admin.
rem For Mercurial it installs the pinned release (requirements-hg.txt, every file's SHA-256 checked) into .venv, no admin.
setlocal
cd /d "%~dp0"

set "PY="
call :findpy
if not defined PY call :fetchpy
if not defined PY (echo Could not get Python 3.10+. Install it manually, then double-click again. & pause & exit /b 1)

if not exist ".venv\Scripts\python.exe" (
  echo creating .venv ...
  %PY% -m venv .venv
  if not exist ".venv\Scripts\python.exe" (echo Could not create .venv. & pause & exit /b 1)
  ".venv\Scripts\python.exe" -m pip install -q --upgrade pip
  ".venv\Scripts\python.exe" -m pip install -q -r requirements.txt || (echo pip install failed. & rmdir /s /q .venv & pause & exit /b 1)
)

".venv\Scripts\python.exe" -c "import tree_sitter" 2>nul
if errorlevel 1 (
  ".venv\Scripts\python.exe" -m pip install -q -r requirements.txt || (echo pip install failed. & pause & exit /b 1)
)

rem scc (line counts): use the one on PATH, else download it once into .tools
where scc >nul 2>nul
if errorlevel 1 call :getscc || exit /b 1
where scc >nul 2>nul
if errorlevel 1 set "PATH=%~dp0.tools;%PATH%"

rem svn: use the one on PATH, else download it once into .tools (no admin)
where svn >nul 2>nul
if errorlevel 1 call :getsvn
where svn >nul 2>nul
if errorlevel 1 echo note: svn is missing, so Subversion projects cannot be read. Check the internet connection and start again.

rem p4 (Perforce): use the one on PATH, else download it once into .tools (no admin). Without it the page still opens.
where p4 >nul 2>nul
if errorlevel 1 call :getp4
where p4 >nul 2>nul
if errorlevel 1 echo note: p4 is missing, so Perforce projects cannot be read. Allow cdist2.perforce.com, or put p4.exe in .tools\p4, and start again.

rem Mercurial: installed into .venv on its own (also into an existing .venv). Without it the page still opens.
".venv\Scripts\python.exe" -c "import mercurial.util" >nul 2>nul
if errorlevel 1 call :gethg

rem cm (Plastic): Unity's installer is large and needs admin rights, so ask first
call :findcm
where cm >nul 2>nul
if errorlevel 1 call :getcm

echo starting UI  (close this window to stop)
set PYTHONUNBUFFERED=1
".venv\Scripts\python.exe" game_profiler.py --ui %*
pause

goto :eof

:fetchpy
set "PY_TAG=20261201"
set "PY_VER=3.12.16"
set "PY_TRIPLE=x86_64-pc-windows-msvc"
set "PY_SUM=952f83b16f7e8023bac5e1c48dba9e4c1b9a14d63341eb5433c05869093acb97"
if /i "%PROCESSOR_ARCHITECTURE%"=="ARM64" (
  set "PY_TRIPLE=aarch64-pc-windows-msvc"
  set "PY_SUM=78595db52b1583c4be3491581ec4116a0973e3ec22a8f216b6675fbac544fdfd"
)
echo Python 3.10+ not found - downloading standalone Python %PY_VER% (one time, ~25 MB) ...
if not exist ".tools" mkdir ".tools"
curl -fsSL "https://github.com/astral-sh/python-build-standalone/releases/download/%PY_TAG%/cpython-%PY_VER%+%PY_TAG%-%PY_TRIPLE%-install_only_stripped.tar.gz" -o ".tools\python.tgz" || goto :eof
set "GOT="
for /f "skip=1 tokens=*" %%H in ('certutil -hashfile ".tools\python.tgz" SHA256') do if not defined GOT set "GOT=%%H"
if /i not "%GOT: =%"=="%PY_SUM%" (echo Python download checksum mismatch. & del ".tools\python.tgz" & goto :eof)
if exist ".tools\python" rmdir /s /q ".tools\python"
tar -xzf ".tools\python.tgz" -C ".tools" || goto :eof
del ".tools\python.tgz" >nul 2>nul
call :findpy
goto :eof

:findpy
rem PY keeps its own quotes: the folder's path can hold spaces and brackets
if exist ".tools\python\python.exe" ".tools\python\python.exe" -c "import sys,venv;sys.exit(sys.version_info<(3,10))" >nul 2>nul && set "PY="%~dp0.tools\python\python.exe""
for %%C in ("py -3" "python") do if not defined PY (
  %%~C -c "import sys;sys.exit(sys.version_info<(3,10))" >nul 2>nul && set "PY=%%~C"
)
goto :eof

:getscc
if exist ".tools\scc.exe" exit /b 0
echo downloading scc ...
rem (a label, not an if-block: %SCC_ARCH% must expand after it is set)
set "SCC_ARCH=x86_64"
if /i "%PROCESSOR_ARCHITECTURE%"=="ARM64" set "SCC_ARCH=arm64"
if not exist ".tools" mkdir ".tools"
curl -fsSL "https://github.com/boyter/scc/releases/download/v3.7.0/scc_Windows_%SCC_ARCH%.zip" -o ".tools\scc.zip" || (echo scc download failed. Install it manually: winget install -e --id boyter.scc & pause & exit /b 1)
tar -xf ".tools\scc.zip" -C ".tools" scc.exe || (echo could not unpack scc. & pause & exit /b 1)
del ".tools\scc.zip" >nul 2>nul
exit /b 0

:getsvn
if exist ".tools\svn\bin\svn.exe" goto :usesvn
echo downloading svn (one time, ~4 MB) ...
set "SVN_SUM=23d393431b0aeec67490669b7d3b4a1a83332fdc184055fef48ea9123eaf7e0a"
if not exist ".tools" mkdir ".tools"
curl -fsSL "https://www.visualsvn.com/files/Apache-Subversion-1.14.5.zip" -o ".tools\svn.zip" || goto :eof
set "GOT="
for /f "skip=1 tokens=*" %%H in ('certutil -hashfile ".tools\svn.zip" SHA256') do if not defined GOT set "GOT=%%H"
if /i not "%GOT: =%"=="%SVN_SUM%" (echo svn download checksum mismatch. & del ".tools\svn.zip" & goto :eof)
if exist ".tools\svn" rmdir /s /q ".tools\svn"
mkdir ".tools\svn"
tar -xf ".tools\svn.zip" -C ".tools\svn" || (echo could not unpack svn. & rmdir /s /q ".tools\svn" & goto :eof)
del ".tools\svn.zip" >nul 2>nul
:usesvn
set "PATH=%~dp0.tools\svn\bin;%PATH%"
goto :eof

:getp4
rem Perforce's own client, one file. x64 also for Windows on ARM: Perforce has no ARM p4.exe, and Windows runs x64.
if exist ".tools\p4\p4.exe" goto :usep4
echo downloading p4, the Perforce client r25.2 (one time, ~11 MB) ...
set "P4_SUM=4abb6451677842c74a1fd003f591bcbc9ee6781f70c44217a35322453dd0d8b9"
if not exist ".tools\p4" mkdir ".tools\p4"
curl -fsSL --connect-timeout 20 "https://cdist2.perforce.com/perforce/r25.2/bin.ntx64/p4.exe" -o ".tools\p4\p4.download" || goto :p4blocked
set "GOT="
for /f "skip=1 tokens=*" %%H in ('certutil -hashfile ".tools\p4\p4.download" SHA256') do if not defined GOT set "GOT=%%H"
if /i not "%GOT: =%"=="%P4_SUM%" goto :p4mismatch
move /y ".tools\p4\p4.download" ".tools\p4\p4.exe" >nul
:usep4
set "PATH=%~dp0.tools\p4;%PATH%"
goto :eof
:p4blocked
if exist ".tools\p4\p4.download" del ".tools\p4\p4.download"
echo.
echo p4 could not be downloaded: cdist2.perforce.com is blocked or this computer is offline.
echo The page opens anyway; only Perforce projects need p4.
goto :eof
:p4mismatch
del ".tools\p4\p4.download"
echo.
echo The downloaded p4 does not match the SHA-256 it should have, so it was not used.
echo Perforce may have replaced the file. Tell LH2; until then Perforce projects cannot be read.
goto :eof

:gethg
echo installing Mercurial 7.2.6 into .venv (one time, every file checked against its SHA-256) ...
".venv\Scripts\python.exe" -m pip install -q --disable-pip-version-check --require-hashes -r requirements-hg.txt || goto :hgfailed
".venv\Scripts\python.exe" -c "import mercurial.util" >nul 2>nul || goto :hgfailed
goto :eof
:hgfailed
echo.
echo note: Mercurial could not be installed (offline, or pypi.org blocked), so Mercurial repositories cannot be read.
echo The page opens anyway; only Mercurial needs it. Start this file again to retry.
goto :eof

:findcm
rem a window opened before the installation does not have the new PATH yet
where cm >nul 2>nul
if not errorlevel 1 goto :eof
if exist "%ProgramFiles%\PlasticSCM5\client\cm.exe" set "PATH=%ProgramFiles%\PlasticSCM5\client;%PATH%"
goto :eof

:getcm
if "%SETUP_PLASTIC%"=="0" goto :eof
if "%SETUP_PLASTIC%"=="1" goto :installcm
if exist ".tools\no-plastic" goto :eof
echo.
echo Plastic SCM projects need Unity's client (cm, ~240 MB, asks for admin rights). Subversion does not.
choice /c YN /t 30 /d N /m "Install it now (N after 30 seconds)"
if not "%errorlevel%"=="1" goto :skipcm
:installcm
where winget >nul 2>nul
if errorlevel 1 goto :manualcm
winget install -e --id Codice.PlasticSCM.CloudEdition --source winget
call :findcm
where cm >nul 2>nul
if not errorlevel 1 goto :eof
:manualcm
echo The Plastic client is not ready. Install it from https://www.plasticscm.com/download and start this file again.
goto :eof
:skipcm
if not exist ".tools" mkdir ".tools"
echo Delete this file to be asked about the Plastic client again.> ".tools\no-plastic"
echo Skipped. To be asked again, delete .tools\no-plastic
goto :eof
