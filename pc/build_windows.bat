@echo off
REM Builds dist\PodLite\PodLite.exe. Put mpv.exe in dist\PodLite\ afterwards (or install mpv).
python -m pip install --upgrade pyinstaller
python -m PyInstaller --noconfirm --windowed --name PodLite run.py
if exist mpv.exe copy /Y mpv.exe dist\PodLite\
echo Done: dist\PodLite\PodLite.exe
