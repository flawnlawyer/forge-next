@echo off
setlocal DisableDelayedExpansion
title FORGE portable test
set "HERE=%~dp0"
set "TAR=%SystemRoot%\System32\tar.exe"
set "WORK=%LOCALAPPDATA%\Temp\forge-portable-%RANDOM%%RANDOM%"
set "CODE=2"

echo.
echo   FORGE portable test
echo   Nothing is installed. Leave the window open; the report opens at the end.
echo.
if not exist "%HERE%kit.zip" (
  echo   kit.zip is missing. If you opened this inside a ZIP file, extract the whole folder first.
  goto end
)
if /i not "%PROCESSOR_ARCHITECTURE%"=="AMD64" (
  echo   This kit needs 64-bit Windows on an Intel or AMD processor. Found: %PROCESSOR_ARCHITECTURE%
  goto end
)
if not exist "%TAR%" (
  echo   This kit needs Windows 10 version 1803 or newer.
  goto end
)
mkdir "%WORK%" || goto end
echo   Copying the kit to this computer. This can take a few minutes from a slow stick...
"%TAR%" -xf "%HERE%kit.zip" -C "%WORK%"
if errorlevel 1 (
  echo   The kit could not be unpacked. Is there 1.5 GB of free space? Is the copy of kit.zip complete?
  goto clean
)
"%WORK%\python\python.exe" "%WORK%\runner.py" --out "%HERE%results" %*
set "CODE=%ERRORLEVEL%"
if "%CODE%"=="0" goto clean
if "%CODE%"=="1" goto clean
echo.
echo   The test did not finish (code %CODE%). If Windows showed a message about a blocked program, an administrator's
echo   policy, Smart App Control or an antivirus stopped it. Please do not switch protection off for this test.

:clean
echo   Removing the temporary copy...
rmdir /s /q "%WORK%" 2>nul
if exist "%WORK%" echo   Some files are still in use. You can delete this folder later: "%WORK%"
:end
echo.
if not defined FORGE_PORTABLE_UNATTENDED pause
exit /b %CODE%
