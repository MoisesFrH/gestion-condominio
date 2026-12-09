"""Formulario «Reportar una avería» (WhatsApp Flow).

``flow_json()`` es el archivo que se publica una vez en la cuenta de Meta (Administrador de
WhatsApp → Flows → Crear → pegar el JSON). El formulario no tiene endpoint propio: los datos
(tipos de avería y apartamentos del residente) viajan al abrirlo, y la respuesta llega al
webhook como un mensaje normal.

El simulador del sistema dibuja este mismo formulario a partir de ``FIELDS``.
"""

from __future__ import annotations

import json

FLOW_JSON_VERSION = "7.3"
SCREEN = "AVERIA"
MAX_PHOTOS = 3

# Campos del formulario, en orden: (nombre, tipo, etiqueta, obligatorio, ayuda)
FIELDS = [
    ("apartamento", "dropdown", "Apartamento", False, None),
    ("tipo", "dropdown", "Tipo de avería", True, None),
    ("lugar", "text", "¿Dónde es?", False, "Ej.: baño principal, pasillo del piso 3"),
    ("descripcion", "textarea", "Describe el problema", True, "Qué pasa y desde cuándo"),
    ("fotos", "photos", "Fotos (opcional)", False, f"Hasta {MAX_PHOTOS} fotos"),
]


def flow_data(types: list[tuple[str, str]], apartments: list[tuple[str, str]]) -> dict:
    """Datos con los que se abre el formulario para un residente concreto."""
    return {
        "tipos": [{"id": k, "title": name} for k, name in types],
        "apartamentos": [{"id": k, "title": name} for k, name in apartments],
        "varios_apartamentos": len(apartments) > 1,
    }


def flow_json() -> dict:
    options = {"type": "array", "items": {"type": "object", "properties": {
        "id": {"type": "string"}, "title": {"type": "string"}}}}
    return {
        "version": FLOW_JSON_VERSION,
        "screens": [{
            "id": SCREEN,
            "title": "Reportar una avería",
            "terminal": True,
            "success": True,
            "data": {
                "tipos": {**options, "__example__": [{"id": "agua", "title": "Fuga de agua o inundación"}]},
                "apartamentos": {**options, "__example__": [{"id": "a1", "title": "B-301"}]},
                "varios_apartamentos": {"type": "boolean", "__example__": False},
            },
            "layout": {"type": "SingleColumnLayout", "children": [
                {"type": "TextSubheading", "text": "Cuéntanos qué pasa y lo atenderemos lo antes posible."},
                {"type": "Dropdown", "name": "apartamento", "label": "Apartamento",
                 "data-source": "${data.apartamentos}", "required": False,
                 "visible": "${data.varios_apartamentos}"},
                {"type": "Dropdown", "name": "tipo", "label": "Tipo de avería",
                 "data-source": "${data.tipos}", "required": True},
                {"type": "TextInput", "name": "lugar", "label": "¿Dónde es?", "input-type": "text",
                 "required": False, "max-chars": 80, "helper-text": "Ej.: baño principal, pasillo del piso 3"},
                {"type": "TextArea", "name": "descripcion", "label": "Describe el problema", "required": True,
                 "max-length": 600, "helper-text": "Qué pasa y desde cuándo"},
                {"type": "PhotoPicker", "name": "fotos", "label": "Fotos (opcional)",
                 "description": f"Hasta {MAX_PHOTOS} fotos", "photo-source": "camera_gallery",
                 "min-uploaded-photos": 0, "max-uploaded-photos": MAX_PHOTOS, "max-file-size-kb": 10240},
                {"type": "Footer", "label": "Enviar reporte", "on-click-action": {
                    "name": "complete",
                    "payload": {
                        "apartamento": "${form.apartamento}", "tipo": "${form.tipo}", "lugar": "${form.lugar}",
                        "descripcion": "${form.descripcion}", "fotos": "${form.fotos}",
                    },
                }},
            ]},
        }],
    }


def flow_json_text() -> str:
    return json.dumps(flow_json(), ensure_ascii=False, indent=2)
