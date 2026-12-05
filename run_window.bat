@echo off
rem Runs Momentum Desk for today's trading window only, then it exits by itself at 11:05 New York time.
rem Started automatically by the "MomentumDeskWindow" task (SCHEDULE_WINDOW.bat). Also fine to double-click.
cd /d "%~dp0"
set "RUN_UNTIL=11:05"
set "PYW="
for /f "delims=" %%p in ('where pythonw 2^>nul') do if not defined PYW set "PYW=%%p"
if not defined PYW set "PYW=pythonw"
start "" "%PYW%" "%~dp0momentum_scanner.py" --no-browser
