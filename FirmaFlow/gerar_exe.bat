@echo off
title Gerar FirmaFlow.exe
cd /d "%~dp0"

python -m pip install --upgrade pip
python -m pip install -r requirements.txt pyinstaller

python -m playwright install chromium

pyinstaller --clean --noconfirm FirmaFlow.spec

echo.
echo ==========================================
echo EXE criado em: dist\FirmaFlow.exe
echo ==========================================
pause
