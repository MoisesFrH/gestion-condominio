"""Recorridos de la interfaz con el simulador de usuario de NiceGUI."""

from __future__ import annotations

from nicegui.testing import User


async def _setup(user: User) -> None:
    await user.open("/")
    await user.should_see("Configuración inicial")
    user.find(marker="setup-name").type("Ana Admin")
    user.find(marker="setup-email").type("ana@test.local")
    user.find(marker="setup-password").type("contrasena-segura")
    user.find(marker="setup-residential").type("Residencial Uno")
    user.find(marker="setup-submit").click()
    await user.should_see("Este residencial aún no tiene apartamentos.")  # ya en el panel


async def test_primer_arranque_crea_admin_y_entra_al_panel(user: User) -> None:
    await _setup(user)
    await user.should_see(marker="residential-select")


async def test_sin_sesion_redirige_al_login_y_valida_credenciales(user: User) -> None:
    await _setup(user)
    user.find(marker="user-menu").click()
    user.find(marker="logout").click()
    await user.should_see("Iniciar sesión")
    user.find(marker="login-email").type("ana@test.local")
    user.find(marker="login-password").type("equivocada-123")
    user.find(marker="login-submit").click()
    await user.should_see("Email o contraseña incorrectos.")
    user.find(marker="login-password").clear().type("contrasena-segura")
    user.find(marker="login-submit").click()
    await user.should_see("Este residencial aún no tiene apartamentos.")


async def test_crear_residencial_desde_la_lista(user: User) -> None:
    await _setup(user)
    await user.open("/residenciales")
    await user.should_see("Los residenciales que administras desde esta cuenta.")
    user.find(marker="new-residential").click()
    user.find(marker="res-name").type("Torres del Mar")
    user.find(marker="res-save").click()
    await user.should_see("Torres del Mar")


async def test_dashboard_con_datos_muestra_el_mapa_de_cobro(user: User) -> None:
    from datetime import date

    from sqlalchemy import select

    from app.db.enums import ApartmentStatus
    from app.db.models import Apartment, Building, MonthlyFee, Residential
    from app.db.session import platform_session, tenant_session
    from app.lib.dates import first_of_month
    from app.modules.billing.service import generate_month

    await _setup(user)
    async with platform_session() as s:
        res = await s.scalar(select(Residential))
        b = Building(residential_id=res.id, code="A", name="Torre A")
        s.add(b)
        await s.flush()
        apt = Apartment(residential_id=res.id, building_id=b.id, number="A-101", floor=1,
                        status=ApartmentStatus.OCCUPIED)
        s.add(apt)
        await s.flush()
        s.add(MonthlyFee(residential_id=res.id, apartment_id=apt.id, amount_cents=350000,
                         due_day=28, effective_from=first_of_month(date.today())))
    async with tenant_session(res.id) as s:
        await generate_month(s, residential_id=res.id, period=date.today(), actor_user_id=None)
    await user.open("/")
    await user.should_see(marker="collection-rate")
    await user.should_see("0 %")
    await user.should_see("Debe, sin vencer")


async def test_dashboard_con_muchos_edificios_usa_el_mapa_compacto(user: User) -> None:
    from datetime import date

    from sqlalchemy import select

    from app.db.enums import ApartmentStatus
    from app.db.models import Apartment, Building, MonthlyFee, Residential
    from app.db.session import platform_session, tenant_session
    from app.lib.dates import add_months, first_of_month
    from app.modules.billing.service import generate_month, mark_overdue
    from app.modules.dashboard.service import build_dashboard

    await _setup(user)
    start = add_months(first_of_month(date.today()), -2)
    async with platform_session() as s:
        res = await s.scalar(select(Residential))
        for n in range(1, 8):  # 7 edificios de 4 pisos con 2 apartamentos por piso
            b = Building(residential_id=res.id, code=f"{n:02d}", name=f"Edificio {n}")
            s.add(b)
            await s.flush()
            for floor in range(1, 5):
                for k in (1, 2):
                    apt = Apartment(residential_id=res.id, building_id=b.id, number=f"{n:02d}-{floor}0{k}",
                                    floor=floor, status=ApartmentStatus.OCCUPIED)
                    s.add(apt)
                    await s.flush()
                    s.add(MonthlyFee(residential_id=res.id, apartment_id=apt.id, amount_cents=350000,
                                     due_day=1, effective_from=start))
    async with tenant_session(res.id) as s:
        for m in range(2):
            await generate_month(s, residential_id=res.id, period=add_months(start, m), actor_user_id=None)
        await mark_overdue(s, residential_id=res.id, today=date.today())
        d = await build_dashboard(s, res.id, date.today())
    debtor = next(u for u in d.units if u.number == "01-401")
    assert debtor.overdue == 700000 and debtor.overdue_count == 2 and debtor.overdue_since == start.replace(day=1)

    await user.open("/")
    await user.should_see(marker="compact-map")
    await user.should_see("7 edificios, 56 apartamentos")
    await user.should_see("A quién cobrar")
    await user.should_see("56 apartamentos con cuotas vencidas; aquí los 10 que más deben")
    await user.should_see(marker="remind-all")
    user.find(marker="legend-overdue").click()  # la leyenda filtra por estado
    await user.should_see("Quitar filtro")
    user.find(marker="bldg-select").click()
    user.find("Edificio 1").click()  # el detalle del edificio se abre debajo del mapa
    await user.should_see(marker="bldg-detail")
    await user.should_see("Recordatorio a sus 8 morosos")
    await user.should_see("01-401")


async def test_recordatorio_solo_a_los_morosos_de_un_edificio(user: User) -> None:
    from datetime import date

    from sqlalchemy import select

    from app.db.enums import ApartmentStatus
    from app.db.models import Apartment, Building, MonthlyFee, Residential
    from app.db.session import platform_session, tenant_session
    from app.lib.dates import add_months, first_of_month
    from app.modules.billing.service import generate_month
    from app.modules.communications.service import Audience, build_audience
    from app.modules.residents.service import LinkData, ResidentData, link_resident, save_resident

    await _setup(user)
    start = add_months(first_of_month(date.today()), -1)
    async with platform_session() as s:
        res = await s.scalar(select(Residential))
        from app.db.models import User as DbUser
        admin = await s.scalar(select(DbUser))
    ids = {}
    async with tenant_session(res.id) as s:
        for code in ("A", "B"):
            b = Building(residential_id=res.id, code=code, name=f"Edificio {code}")
            s.add(b)
            await s.flush()
            ids[code] = b.id
            apt = Apartment(residential_id=res.id, building_id=b.id, number=f"{code}-101", floor=1,
                            status=ApartmentStatus.OCCUPIED)
            s.add(apt)
            await s.flush()
            s.add(MonthlyFee(residential_id=res.id, apartment_id=apt.id, amount_cents=350000, due_day=1,
                             effective_from=start))
            r = await save_resident(s, residential_id=res.id, actor_id=admin.id,
                                    data=ResidentData(full_name=f"Persona {code}",
                                                      phone="809555010" + ("1" if code == "A" else "2"),
                                                      whatsapp_opt_in=True))
            await link_resident(s, residential_id=res.id, actor_id=admin.id, apartment_id=apt.id,
                                resident_id=r.id, data=LinkData("owner", True, True, True, True), today=date.today())
        await generate_month(s, residential_id=res.id, period=start, actor_user_id=None)
        both = await build_audience(s, res.id, Audience("overdue"), "Hola {nombre}", "billing", date.today())
        only_b = await build_audience(s, res.id, Audience("overdue", building_id=ids["B"].hex), "Hola {nombre}",
                                      "billing", date.today())
    assert len(both.recipients) == 2
    assert [r.name for r in only_b.recipients] == ["Persona B"]

    await user.open(f"/whatsapp/nuevo?audiencia=overdue&edificio={ids['B'].hex}&plantilla=vencido")
    await user.should_see("1 mensaje listo para enviar")


async def test_panel_en_una_fecha_de_corte_pasada(user: User) -> None:
    from datetime import date

    from sqlalchemy import select

    from app.db.enums import ApartmentStatus
    from app.db.models import Apartment, Building, MonthlyFee, PaymentMethod, Residential
    from app.db.models import User as DbUser
    from app.db.session import platform_session, tenant_session
    from app.lib.dates import add_months, first_of_month
    from app.modules.billing.service import generate_month
    from app.modules.dashboard.service import build_dashboard
    from app.modules.payments.service import PaymentRequest, record_payment

    await _setup(user)
    today = date.today()
    m2 = add_months(first_of_month(today), -2)
    m1 = add_months(m2, 1)
    async with platform_session() as s:
        res = await s.scalar(select(Residential))
        admin = await s.scalar(select(DbUser))
    async with tenant_session(res.id) as s:
        b = Building(residential_id=res.id, code="A", name="Torre A")
        s.add(b)
        await s.flush()
        apt = Apartment(residential_id=res.id, building_id=b.id, number="A-101", floor=1,
                        status=ApartmentStatus.OCCUPIED)
        s.add(apt)
        await s.flush()
        s.add(MonthlyFee(residential_id=res.id, apartment_id=apt.id, amount_cents=350000, due_day=5,
                         effective_from=m2))
        for period in (m2, m1, first_of_month(today)):
            await generate_month(s, residential_id=res.id, period=period, actor_user_id=None)
        method = await s.scalar(select(PaymentMethod))
        await record_payment(s, PaymentRequest(res.id, apt.id, 350000, m1.replace(day=20), method.id, "p-1"),
                             actor_user_id=admin.id, today=today)

    async with tenant_session(res.id) as s:
        before = await build_dashboard(s, res.id, m2.replace(day=20), historic=True)
        after = await build_dashboard(s, res.id, m1.replace(day=25), historic=True)
    # 20 del mes M-2: solo existía la cuota de M-2, vencida el día 5 y sin pagar.
    assert before.kpis.outstanding == 350000 and before.kpis.overdue == 350000
    assert before.units[0].state == "overdue" and before.kpis.collected_month == 0
    # 25 del mes M-1: el pago del día 20 cubrió M-2; la de M-1 (vence el 5) queda vencida.
    assert after.kpis.outstanding == 350000 and after.units[0].overdue_count == 1
    assert after.kpis.collected_month == 350000

    await user.open(f"/?fecha={m2.replace(day=20).isoformat()}")
    await user.should_see(marker="historic-banner")
    await user.should_see(marker="back-to-today")
    await user.open("/?fecha=2999-01-01")  # una fecha futura se ignora
    await user.should_not_see(marker="historic-banner")
