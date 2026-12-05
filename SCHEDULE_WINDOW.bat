@echo off
rem Runs Momentum Desk ONLY around the trading window, Monday-Friday, so the PC doesn't need to stay on all day.
rem  * starts at 13:50 your time (before 09:00 New York all year, summer and winter time) and exits at 11:05 New York
rem  * wakes the PC from SLEEP to do it (not from shut down: then it starts as soon as you turn the PC on)
rem  * on holidays / weekends it exits right away
rem Remove it again with UNSCHEDULE_WINDOW.bat.
cd /d "%~dp0"
powershell -NoProfile -ExecutionPolicy Bypass -Command ^
  "$a = New-ScheduledTaskAction -Execute '%~dp0run_window.bat' -WorkingDirectory '%~dp0';" ^
  "$t = New-ScheduledTaskTrigger -Weekly -DaysOfWeek Monday,Tuesday,Wednesday,Thursday,Friday -At 13:50;" ^
  "$s = New-ScheduledTaskSettingsSet -WakeToRun -StartWhenAvailable -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -ExecutionTimeLimit (New-TimeSpan -Hours 6);" ^
  "Register-ScheduledTask -TaskName 'MomentumDeskWindow' -Action $a -Trigger $t -Settings $s -Force | Out-Null"
if errorlevel 1 ( echo Failed to create the task. & pause & exit /b 1 )
powercfg /SETACVALUEINDEX SCHEME_CURRENT 238c9fa8-0aad-41ed-83f4-97be242c8f20 bd3b718a-0680-4d9d-8ab2-e1d2b4ac806d 1 >nul 2>&1
powercfg /SETACTIVE SCHEME_CURRENT >nul 2>&1
echo.
echo  Done. Momentum Desk will start every weekday at 13:50 and stop by itself after the trading window.
echo  Put the PC to SLEEP (not shut down) and it wakes up for the scan.
echo  While it runs, the dashboard is at http://localhost:8765
pause
