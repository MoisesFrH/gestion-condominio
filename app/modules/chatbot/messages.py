"""Mensajes del chatbot, independientes del canal (API de WhatsApp o simulador)."""

from __future__ import annotations

from dataclasses import dataclass, field

from app.modules.cases.service import Photo

# ─── salientes ──────────────────────────────────────────────────────────


@dataclass
class Text:
    body: str


@dataclass
class Buttons:
    """Mensaje con opciones. Hasta 3 → botones (20 caracteres); de 4 a 10 → lista (24 caracteres)."""

    body: str
    buttons: list[tuple[str, str]]  # (id, título)


@dataclass
class FlowForm:
    """Mensaje que abre un formulario de WhatsApp (Flow)."""

    body: str
    cta: str  # texto del botón que abre el formulario
    flow_token: str
    screen: str
    data: dict = field(default_factory=dict)


Outbound = Text | Buttons | FlowForm


def summary(msg: Outbound) -> str:
    """Texto que se guarda y se muestra en el historial."""
    if isinstance(msg, Buttons):
        return msg.body + "\n" + " · ".join(f"[{t}]" for _, t in msg.buttons)
    if isinstance(msg, FlowForm):
        return f"{msg.body}\n[{msg.cta}]"
    return msg.body


def kind(msg: Outbound) -> str:
    return "text" if isinstance(msg, Text) else "interactive"


# ─── entrantes ──────────────────────────────────────────────────────────


@dataclass
class MediaRef:
    """Archivo recibido por la API: se descarga antes de pasarlo al bot."""

    media_id: str
    file_name: str | None = None
    mime_type: str | None = None


@dataclass
class Inbound:
    kind: str  # text | button | flow | media | other
    text: str = ""
    button_id: str | None = None
    flow_data: dict | None = None
    flow_token: str | None = None
    media: list[Photo] = field(default_factory=list)  # ya descargados
    media_refs: list[MediaRef] = field(default_factory=list)  # pendientes de descargar
    media_failed: bool = False

    def describe(self) -> str:
        if self.kind == "text":
            return self.text
        if self.kind == "button":
            return f"[{self.text or self.button_id}]"
        if self.kind == "flow":
            return "[Formulario enviado]"
        if self.kind == "media":
            return self.text or "[Archivo]"
        return "[Mensaje no compatible]"
