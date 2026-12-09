"""Almacenamiento de archivos (comprobantes, documentos).

Se guardan en la carpeta ``archivos/`` del proyecto, o en la que indique la variable
``FILES_DIR``. En Railway apunta a un volumen persistente (``/data/archivos``) para que los
archivos no se pierdan en cada despliegue. Quien lo usa solo llama a ``save()`` y ``read()``.
"""

from __future__ import annotations

import hashlib
import mimetypes
import os
import uuid
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(os.environ.get("FILES_DIR") or Path(__file__).resolve().parents[2] / "archivos")
MAX_BYTES = 10 * 1024 * 1024
ALLOWED = {"application/pdf", "image/jpeg", "image/png", "image/webp", "image/heic"}


class StorageError(Exception):
    pass


@dataclass
class StoredFile:
    key: str
    size: int
    sha256: str
    mime: str


def guess_mime(file_name: str) -> str:
    return mimetypes.guess_type(file_name)[0] or "application/octet-stream"


def save(residential_id: uuid.UUID, file_name: str, content: bytes) -> StoredFile:
    mime = guess_mime(file_name)
    if mime not in ALLOWED:
        raise StorageError("Solo se admiten PDF o imágenes (JPG, PNG, WEBP, HEIC).")
    if len(content) > MAX_BYTES:
        raise StorageError("El archivo supera los 10 MB.")
    ext = Path(file_name).suffix.lower()[:8]
    key = f"{residential_id}/{uuid.uuid4().hex}{ext}"
    path = ROOT / key
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)
    return StoredFile(key, len(content), hashlib.sha256(content).hexdigest(), mime)


def read(key: str) -> bytes:
    path = (ROOT / key).resolve()
    if ROOT.resolve() not in path.parents:
        raise StorageError("Ruta no válida.")
    return path.read_bytes()
