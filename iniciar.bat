@echo off
REM Arranca la aplicacion. Doble clic en este archivo.
REM La primera vez instala todo (tarda unos minutos); las siguientes arranca directo.
cd /d "%~dp0"

if not exist main.py (
  echo.
  echo No encuentro main.py. Este archivo debe estar en la misma carpeta que main.py.
  goto error
)

if not exist .venv\Scripts\python.exe (
  echo Creando el entorno virtual...
  py -m venv .venv || goto error
)

REM Cuando cambian las dependencias se sube el numero de version del marcador
REM y se vuelve a ejecutar la instalacion (solo instala lo que falta).
if not exist .venv\instalado-v4.ok (
  echo Instalando o actualizando dependencias, puede tardar unos minutos...
  .venv\Scripts\python.exe -m pip install --upgrade pip || goto error
  .venv\Scripts\python.exe -m pip install -r requirements-dev.txt || goto error
  echo ok> .venv\instalado-v4.ok
)

REM Carga la demostracion solo si la base de datos esta vacia (sin usuarios).
.venv\Scripts\python.exe -m app.demo --si-vacia || goto error

echo.
echo Abriendo la aplicacion en http://localhost:8080
echo Usuario: admin@demo.local   Contrasena: demo123456
echo Para cerrarla, cierra esta ventana.
echo.
.venv\Scripts\python.exe main.py
goto fin

:error
echo.
echo Algo ha fallado. Copia el mensaje de arriba y envialo.

:fin
pause
