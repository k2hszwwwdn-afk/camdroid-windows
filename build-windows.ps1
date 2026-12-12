# Builds CamDroid.exe on Windows. Run from this folder in PowerShell after installing Python 3.12 and ffmpeg
# (for example: winget install Python.Python.3.12 and winget install Gyan.FFmpeg).
$ErrorActionPreference = 'Stop'
py -3.12 -m venv venv
.\venv\Scripts\python -m pip install --upgrade pip
.\venv\Scripts\python -m pip install -r requirements.txt pyinstaller
.\venv\Scripts\pyinstaller --noconfirm --onefile --windowed --name CamDroid --add-data "icons;icons" phonecam.py
Write-Host "Built dist\CamDroid.exe. ffmpeg must be on PATH when it runs."
