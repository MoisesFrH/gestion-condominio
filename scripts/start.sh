#!/bin/sh
# Arranque en Railway: migraciones, demostración (opcional) y la aplicación.
set -e

echo "Aplicando migraciones de la base de datos..."
python -m alembic upgrade head

if [ "$LOAD_DEMO" = "1" ]; then
  echo "Cargando la demostración si la base de datos está vacía..."
  python -m app.demo --si-vacia
fi

echo "Arrancando la aplicación..."
exec python main.py
