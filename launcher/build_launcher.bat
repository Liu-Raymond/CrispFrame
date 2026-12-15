@echo off
setlocal
call "C:\Program Files (x86)\Microsoft Visual Studio\2022\BuildTools\VC\Auxiliary\Build\vcvars64.bat" >nul
if errorlevel 1 exit /b 1
cd /d "%~dp0" || exit /b 1
rc /nologo app.rc || exit /b 1
cl /nologo /utf-8 /O2 /W3 /DUNICODE /D_UNICODE launcher.c app.res /link /SUBSYSTEM:WINDOWS /OUT:CrispFrame.exe
exit /b %errorlevel%
