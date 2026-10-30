@echo off
rem Starts the match clipper. Folders default to %USERPROFILE%\OBS and %USERPROFILE%\OBS\FRC Match Recordings.
title ffmpeg match clipper
cd /d "%~dp0"
python match_clipper.py --mode clock
pause
