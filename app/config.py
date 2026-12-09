"""Configuración leída de variables de entorno / archivo .env."""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path

from pydantic import Field, SecretStr, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

PROJECT_ROOT = Path(__file__).resolve().parents[1]
LOCAL_DB = PROJECT_ROOT / "datos_desarrollo.db"


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    app_env: str = "development"
    app_url: str = "http://localhost:8080"
    app_secret_key: SecretStr = Field(default=SecretStr("solo-para-desarrollo-cambiar-en-.env"))
    require_2fa: bool = False  # en producción se fuerza a True

    # Base de datos.
    # - Desarrollo (por defecto): SQLite, un archivo local. No hay que instalar nada.
    # - Producción: PostgreSQL, con la URL que da Railway:
    #     postgresql://usuario:clave@host:5432/base
    # La app elige el driver adecuado (async para la web, sync para migraciones).
    database_url: str = ""  # vacío → SQLite en la carpeta del proyecto (ver abajo)
    # Rol propietario para migraciones; si se omite se usa database_url
    database_migration_url: str | None = None

    # Cifrado de campos sensibles
    app_encryption_key: SecretStr | None = None  # base64, 32 bytes (AES-256-GCM)
    app_hmac_key: SecretStr | None = None

    # WhatsApp Cloud API (el token y el phone_number_id van por residencial, cifrados en BD)
    whatsapp_app_secret: SecretStr | None = None
    whatsapp_verify_token: SecretStr | None = None
    whatsapp_graph_api_version: str = "v25.0"

    # IA del chatbot
    llm_provider: str = "gemini"
    llm_model: str | None = None
    gemini_api_key: SecretStr | None = None
    anthropic_api_key: SecretStr | None = None

    # Email
    resend_api_key: SecretStr | None = None
    email_from: str | None = None

    # Archivos (S3 compatible, bucket privado)
    s3_endpoint: str | None = None
    s3_region: str = "auto"
    s3_bucket: str | None = None
    s3_access_key_id: str | None = None
    s3_secret_access_key: SecretStr | None = None

    log_level: str = "INFO"
    port: int = 8080
    sentry_dsn: str | None = None

    @model_validator(mode="after")
    def _production_rules(self) -> Settings:
        if not self.app_secret_key.get_secret_value().strip():
            self.app_secret_key = SecretStr("solo-para-desarrollo-cambiar-en-.env")
        if not (self.database_url or "").strip():
            # Ruta absoluta: siempre el mismo archivo, se arranque desde donde se arranque.
            self.database_url = f"sqlite:///{LOCAL_DB.as_posix()}"
        if self.app_env == "production":
            if self.is_sqlite:
                raise ValueError("En producción DATABASE_URL debe ser PostgreSQL.")
            if self.app_secret_key.get_secret_value().startswith("solo-para-desarrollo"):
                raise ValueError("Define APP_SECRET_KEY en producción.")
            self.require_2fa = True
        return self

    @property
    def is_sqlite(self) -> bool:
        return self.database_url.startswith("sqlite")

    @property
    def is_production(self) -> bool:
        return self.app_env == "production"

    @property
    def async_database_url(self) -> str:
        return with_driver(self.database_url, async_=True)

    @property
    def migration_url(self) -> str:
        return with_driver(self.database_migration_url or self.database_url, async_=False)


def with_driver(url: str, *, async_: bool) -> str:
    """Añade el driver a la URL según el motor y el modo.

    postgresql://…  → postgresql+asyncpg://… (async) | postgresql+psycopg://… (sync)
    sqlite:///…     → sqlite+aiosqlite:///…  (async) | sqlite:///…            (sync)
    """
    scheme, sep, rest = url.partition("://")
    engine = scheme.split("+")[0]
    if not sep or engine not in ("postgresql", "postgres", "sqlite"):
        raise ValueError("DATABASE_URL debe empezar por postgresql:// o sqlite:///")
    if engine == "sqlite":
        return f"sqlite+aiosqlite://{rest}" if async_ else f"sqlite://{rest}"
    return f"postgresql+{'asyncpg' if async_ else 'psycopg'}://{rest}"


@lru_cache
def get_settings() -> Settings:
    return Settings()
