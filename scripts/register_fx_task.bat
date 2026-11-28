@echo off
REM 매일 11:30 에 환율을 수집하는 Windows 작업 스케줄러 작업(myAISky_FX)을 등록합니다.
REM 삭제:  schtasks /Delete /TN myAISky_FX /F
REM 확인:  schtasks /Query /TN myAISky_FX
chcp 65001 > nul
set "ROOT=%~dp0.."
for %%I in ("%ROOT%") do set "ROOT=%%~fI"
schtasks /Create /F /SC DAILY /ST 11:30 /TN "myAISky_FX" /TR "cmd /c cd /d \"%ROOT%\" && py scripts\collect_fx.py"
if errorlevel 1 (
  echo 등록 실패
) else (
  echo 등록 완료: 매일 11:30 환율 수집 ^(작업 이름 myAISky_FX^)
)
pause
