@echo off
REM Genera las claves secretas para Railway. Doble clic en este archivo.
cd /d "%~dp0"
if not exist .venv\Scripts\python.exe (
  echo.
  echo Primero abre iniciar.bat una vez para que se instale todo.
  goto fin
)
.venv\Scripts\python.exe scripts\generar_claves.py
:fin
pause
