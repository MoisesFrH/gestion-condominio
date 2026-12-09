"""Identidad visual.

Paleta inspirada en un residencial del Caribe a pie de calle: verde palmera
como color de marca, tinta verde oscura para el texto y la barra lateral, un
gris menta muy claro de fondo. El estado de pago usa tres colores con
significado fijo en toda la app: verde (al día), mango (pendiente sin vencer)
y hibisco (vencido).
"""

from __future__ import annotations

from nicegui import ui

INK = "#17302B"  # texto principal y barra lateral
PALM = "#0E6B5C"  # marca, acciones, "al día"
MANGO = "#D99A1E"  # pendiente sin vencer
HIBISCUS = "#B8324B"  # vencido / moroso
MIST = "#F2F5F4"  # fondo
LINE = "#DCE3E1"  # bordes
MUTED = "#5E6E6B"  # texto secundario
VACANT = "#C9D2D0"  # disponible / sin cuota

# Colores del estado de cada apartamento (mapa del panel y leyenda). Verde y rojo separados en tono
# y luminosidad para que se distingan bien, también con daltonismo (validados: ΔE ≥ 10 en deuteranopía).
STATUS_COLORS = {"paid": "#1F9E89", "pending": "#E8A317", "overdue": "#E4253F", "vacant": VACANT,
                 "maintenance": "#8E9C99"}

FONT_HTML = """
<link rel="preconnect" href="https://fonts.googleapis.com">
<link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
<link href="https://fonts.googleapis.com/css2?family=Hanken+Grotesk:wght@400;500;600;700&display=swap" rel="stylesheet">
"""

CSS = f"""
:root {{ --ink: {INK}; --palm: {PALM}; --mango: {MANGO}; --hibiscus: {HIBISCUS};
        --mist: {MIST}; --line: {LINE}; --muted: {MUTED}; }}
body {{ font-family: 'Hanken Grotesk', system-ui, sans-serif; color: var(--ink);
       background: var(--mist); font-feature-settings: 'tnum' 1; }}
.num {{ font-variant-numeric: tabular-nums; }}
.muted {{ color: var(--muted); }}
.panel {{ background: #fff; border: 1px solid var(--line); border-radius: 14px; }}
.panel-flat {{ background: #fff; border: 1px solid var(--line); border-radius: 8px; }}
.q-drawer {{ background: var(--ink) !important; color: #E6EEEC; }}
.nav-item {{ border-radius: 8px; color: #C9D8D4; padding: 8px 12px; display: flex; gap: 12px;
            align-items: center; text-decoration: none; font-weight: 500; }}
.nav-item:hover {{ background: rgba(255,255,255,.06); color: #fff; }}
.nav-item.active {{ background: rgba(255,255,255,.10); color: #fff; }}
.nav-item.soon {{ color: #7F9893; cursor: default; }}
.nav-item.soon:hover {{ background: transparent; color: #7F9893; }}
.unit {{ width: 44px; height: 30px; border-radius: 4px; display: flex; align-items: center;
        justify-content: center; font-size: 11px; font-weight: 600; color: #fff; }}
.unit.light {{ color: var(--ink); }}
.bldg-grid {{ display: grid; grid-template-columns: repeat(auto-fill, minmax(58px, 1fr)); gap: 14px 10px; }}
.bldg {{ display: flex; flex-direction: column; gap: 4px; }}
.bldg.dim {{ opacity: .35; }}
.bldg .cells {{ display: grid; gap: 2px; }}
.bldg .cell {{ display: block; height: 11px; border-radius: 2px; }}
.bldg .cell:hover {{ outline: 2px solid var(--ink); outline-offset: 1px; }}
.bldg .lbl {{ display: flex; align-items: center; justify-content: space-between; font-size: 11px;
             color: var(--muted); font-variant-numeric: tabular-nums; background: none; border: 0;
             padding: 1px 2px; margin: 0 -2px; border-radius: 4px; cursor: pointer; font-family: inherit; }}
.bldg .lbl:hover {{ background: var(--line); color: var(--ink); }}
.bldg.chosen .cells {{ outline: 2px solid var(--ink); outline-offset: 3px; border-radius: 2px; }}
.bldg.chosen .lbl {{ color: var(--ink); font-weight: 700; }}
.sim-upload .q-uploader__subtitle {{ display: none; }}
.legend-chip {{ padding: 4px 10px; border-radius: 999px; border: 1px solid transparent; cursor: pointer;
               user-select: none; }}
.legend-chip:hover {{ background: var(--mist); }}
.legend-chip.on {{ background: #fff; border-color: var(--ink); }}
.bldg .badge {{ background: {HIBISCUS}; color: #fff; border-radius: 8px; padding: 0 5px; font-size: 10px;
               font-weight: 700; line-height: 15px; }}
.legend-dot {{ width: 10px; height: 10px; border-radius: 3px; display: inline-block; }}
a:focus-visible, button:focus-visible, .q-field--focused {{ outline: 2px solid var(--palm);
        outline-offset: 2px; }}
@media (prefers-reduced-motion: reduce) {{ * {{ transition: none !important; animation: none !important; }} }}
"""


def install_shared_assets() -> None:
    """Se llama una vez al arrancar: fuentes y estilos para todas las páginas."""
    ui.add_head_html(FONT_HTML, shared=True)
    ui.add_css(CSS, shared=True)
    # Botones en minúscula normal (Quasar los pone en mayúsculas por defecto)
    ui.button.default_props("no-caps")


def apply_page_theme() -> None:
    ui.colors(primary=PALM, secondary=INK, positive=PALM, negative=HIBISCUS, warning=MANGO,
              dark=INK)
