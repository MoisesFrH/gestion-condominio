"""Un residencial nunca puede ver ni tocar datos de otro."""

from __future__ import annotations

from sqlalchemy import text
from sqlalchemy.orm import Session

from tests.postgres.conftest import APP_ROLE
from tests.postgres.test_integridad_financiera import must_fail


def test_fk_compuesta_impide_mezclar_residenciales(engine, world):
    """Un apartamento de A no puede colgar de un edificio de B."""
    must_fail(engine, lambda s: s.execute(text("""
        INSERT INTO apartments (id, residential_id, building_id, number)
        VALUES (gen_random_uuid(), :a, :b_building, 'X-1')"""),
        {"a": world["A"]["res"], "b_building": world["B"]["building"]}),
        "fk_apartments_residential_id_building_id_buildings")


def _as_app(s: Session, residential_id) -> None:
    """Simula la conexión de producción: rol sin privilegios + residencial activo."""
    s.execute(text(f'SET LOCAL ROLE "{APP_ROLE}"'))
    s.execute(text("SELECT set_config('app.residential_id', :r, true)"), {"r": str(residential_id)})


def test_rls_solo_devuelve_filas_del_residencial_activo(engine, world):
    A, B = world["A"], world["B"]
    with Session(engine) as s, s.begin():
        _as_app(s, A["res"])
        ids = set(s.execute(text("SELECT id FROM apartments")).scalars())
        assert {A["apt1"], A["apt2"]} <= ids
        assert not ids & {B["apt1"], B["apt2"]}
        # Aunque se pida explícitamente un residente de B, no aparece
        assert s.execute(text("SELECT count(*) FROM residents WHERE id = :r"),
                         {"r": B["resident"]}).scalar() == 0


def test_rls_sin_residencial_activo_no_ve_nada(engine, world):
    with Session(engine) as s, s.begin():
        s.execute(text(f'SET LOCAL ROLE "{APP_ROLE}"'))
        assert s.execute(text("SELECT count(*) FROM apartments")).scalar() == 0


def test_rls_bloquea_escritura_en_otro_residencial(engine, world):
    def go(s):
        _as_app(s, world["A"]["res"])
        s.execute(text("""INSERT INTO buildings (id, residential_id, code, name)
                          VALUES (gen_random_uuid(), :b, 'Z', 'Intruso')"""),
                  {"b": world["B"]["res"]})

    must_fail(engine, go, "row-level security")
