@echo off
REM Crea el residencial de demostracion grande: 40 edificios, 320 apartamentos.
REM Doble clic en este archivo. Solo hace falta una vez.
cd /d "%~dp0"
if not exist ".venv\Scripts\python.exe" (
    echo Primero ejecuta iniciar.bat una vez para instalar la aplicacion.
    pause
    exit /b 1
)
echo Antes de seguir, cierra la ventana negra de iniciar.bat (la aplicacion debe estar cerrada).
pause
echo Creando "Residencial Los Almendros (DEMO)". Tarda alrededor de un minuto...
".venv\Scripts\python.exe" -m app.demo --grande
if errorlevel 1 (
    echo.
    echo ERROR: la carga no termino. Haz una captura de esta ventana y enviasela a quien te dio el programa.
    pause
    exit /b 1
)
echo.
echo Listo. Vuelve a abrir iniciar.bat y elige "Residencial Los Almendros (DEMO)"
echo en el selector de arriba a la izquierda.
pause
