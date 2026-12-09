"""Registro de auditoría. Se llama en la MISMA transacción que el cambio, de
modo que no puede existir un cambio sin su registro (ni al revés)."""

from __future__ import annotations

import uuid
from datetime import date, datetime
from decimal import Decimal
from enum import Enum
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.db.enums import ActorType
from app.db.models import AuditLog


def _jsonable(value: Any) -> Any:
    if isinstance(value, dict):
        return {k: _jsonable(v) for k, v in value.items()}
    if isinstance(value, list | tuple | set):
        return [_jsonable(v) for v in value]
    if isinstance(value, uuid.UUID | date | datetime | Decimal):
        return str(value)
    if isinstance(value, Enum):
        return value.value
    return value


def snapshot(obj: Any, fields: list[str]) -> dict[str, Any]:
    return _jsonable({f: getattr(obj, f) for f in fields})


async def audit(
    session: AsyncSession,
    *,
    action: str,
    entity_type: str,
    entity_id: uuid.UUID | str,
    actor_user_id: uuid.UUID | None,
    residential_id: uuid.UUID | None = None,
    actor_type: ActorType = ActorType.USER,
    before: dict | None = None,
    after: dict | None = None,
) -> None:
    session.add(
        AuditLog(
            residential_id=residential_id,
            actor_type=actor_type,
            actor_user_id=actor_user_id,
            action=action,
            entity_type=entity_type,
            entity_id=str(entity_id),
            before=_jsonable(before) if before else None,
            after=_jsonable(after) if after else None,
        )
    )
