@echo off
setlocal
cd /d "%~dp0"
if exist "%USERPROFILE%\.cargo\bin\cargo.exe" set "PATH=%USERPROFILE%\.cargo\bin;%PATH%"
cargo build --release --locked
if errorlevel 1 exit /b 1
echo %CD%\target\release\melnitsa.exe
