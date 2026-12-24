@echo off
rem Launch the game-profiler web UI in Docker on Windows. Double-click this file. The image holds every tool, p4 and
rem Mercurial too. Mercurial repositories go in .\hg-repos (LOCAL_HG_REPOS_DIR), mounted read-only.
rem Offers to install Docker Desktop when it is missing (needs admin rights, and usually a restart).
setlocal
cd /d "%~dp0"

call :finddocker
where docker >nul 2>nul
if errorlevel 1 goto :install

docker info >nul 2>nul
if not errorlevel 1 goto :up
echo starting Docker Desktop (accept its terms if it asks) ...
if exist "%ProgramFiles%\Docker\Docker\Docker Desktop.exe" start "" "%ProgramFiles%\Docker\Docker\Docker Desktop.exe"
set /a TRIES=0
:wait
ping -n 4 127.0.0.1 >nul
docker info >nul 2>nul
if not errorlevel 1 goto :up
set /a TRIES+=1
if %TRIES% lss 60 goto :wait
echo Docker is not running. Start Docker Desktop, wait until it is ready, then double-click this file again.
pause
exit /b 1

:up
docker compose up -d --build
if errorlevel 1 (echo Docker could not start the profiler. & pause & exit /b 1)
set "ADDR="
for /f "tokens=*" %%A in ('docker compose port game-profiler 8766') do set "ADDR=%%A"
echo UI is on http://%ADDR%  (stop it with: docker compose down)
start "" "http://%ADDR%"
pause
exit /b 0

:install
echo Docker is not installed. Docker Desktop is a large download, asks for admin rights and usually needs a restart.
echo It has its own licence; larger companies need a paid plan (https://www.docker.com/pricing).
choice /c YN /m "Install it now"
if not "%errorlevel%"=="1" (echo Nothing installed. Without Docker, use run.bat. & pause & exit /b 1)
where winget >nul 2>nul
if errorlevel 1 goto :manual
winget install -e --id Docker.DockerDesktop --source winget
if errorlevel 1 goto :manual
echo Docker Desktop is installed. Restart the computer, then double-click this file again.
pause
exit /b 0

:manual
echo Docker Desktop was not installed. Get it from https://docs.docker.com/get-docker/ and double-click this file again.
pause
exit /b 1

:finddocker
where docker >nul 2>nul
if not errorlevel 1 goto :eof
if exist "%ProgramFiles%\Docker\Docker\resources\bin\docker.exe" set "PATH=%ProgramFiles%\Docker\Docker\resources\bin;%PATH%"
goto :eof
