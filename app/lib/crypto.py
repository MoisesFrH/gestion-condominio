"""Cifrado de campos sensibles (AES-256-GCM), tokens y hashes."""

from __future__ import annotations

import base64
import hashlib
import hmac
import os
import secrets

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from app.config import get_settings


def _key(name: str) -> bytes:
    """Clave de 32 bytes. En desarrollo, si no está definida, se deriva de
    APP_SECRET_KEY para que la app funcione sin configurar nada."""
    settings = get_settings()
    raw = getattr(settings, name)
    if raw is not None and raw.get_secret_value():
        key = base64.b64decode(raw.get_secret_value())
        if len(key) != 32:
            raise ValueError(f"{name.upper()} debe ser de 32 bytes en base64")
        return key
    if settings.is_production:
        raise RuntimeError(f"Define {name.upper()} en producción")
    return hashlib.sha256(f"{name}:{settings.app_secret_key.get_secret_value()}".encode()).digest()


def encrypt(plaintext: str) -> str:
    nonce = os.urandom(12)
    ct = AESGCM(_key("app_encryption_key")).encrypt(nonce, plaintext.encode(), None)
    return base64.b64encode(nonce + ct).decode()


def decrypt(token: str) -> str:
    raw = base64.b64decode(token)
    return AESGCM(_key("app_encryption_key")).decrypt(raw[:12], raw[12:], None).decode()


def keyed_hash(value: str) -> str:
    """HMAC-SHA256 para buscar valores cifrados sin descifrarlos."""
    return hmac.new(_key("app_hmac_key"), value.encode(), hashlib.sha256).hexdigest()


def new_token() -> str:
    return secrets.token_urlsafe(32)


def sha256_hex(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()
