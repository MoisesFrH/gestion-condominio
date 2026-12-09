"""Datos de demostración.

    py -m app.demo              crea el residencial de demostración (2 torres, 24 apartamentos)
    py -m app.demo --grande     crea otro residencial de demostración grande
                                (40 edificios de 4 pisos con 2 apartamentos por piso: 320 apartamentos)
    py -m app.demo --si-vacia   solo si la base de datos está vacía (lo usa iniciar.bat)

Crea un residencial marcado como DEMO (``is_demo = True``) con edificios,
apartamentos, residentes, 12 meses de cuotas y pagos realistas. Todo pasa por
los mismos servicios que usa la aplicación (cuotas, pagos, libro mayor), así
que los saldos son coherentes. Nunca toca residenciales reales.

Si todavía no existe ningún usuario, crea también un administrador de prueba.
"""

from __future__ import annotations

import asyncio
import os
import random
import unicodedata
from dataclasses import dataclass
from datetime import date, timedelta

from sqlalchemy import func, select

from app.auth.service import create_first_admin, needs_setup
from app.db.enums import ApartmentStatus, ResidentRelation
from app.db.init import bootstrap
from app.db.models import (
    Apartment,
    ApartmentResident,
    Building,
    MonthlyFee,
    PaymentMethod,
    Resident,
    Residential,
    User,
)
from app.db.session import platform_session, tenant_session
from app.lib.dates import add_months, first_of_month, today_in
from app.modules.billing.service import generate_month, mark_overdue
from app.modules.payments.service import PaymentRequest, record_payment
from app.modules.residentials.service import (
    ResidentialData,
    create_residential,
    update_residential,
)

DEMO_NAME = "Residencial Las Palmeras (DEMO)"
BIG_DEMO_NAME = "Residencial Los Almendros (DEMO)"
DEMO_EMAIL = "admin@demo.local"
DEMO_PASSWORD = os.environ.get("DEMO_ADMIN_PASSWORD") or "demo123456"  # en Railway, una clave propia

FIRST = ["María", "José", "Ana", "Luis", "Carmen", "Juan", "Rosa", "Pedro", "Laura", "Miguel",
         "Yolanda", "Rafael", "Patricia", "Carlos", "Altagracia", "Ramón", "Daniela", "Francisco",
         "Isabel", "Manuel", "Elena", "Héctor", "Gabriela", "Andrés", "Lucía", "Fernando"]
LAST = ["Rodríguez", "Pérez", "Martínez", "García", "Gómez", "Fernández", "Díaz", "Santana",
        "Reyes", "Núñez", "Jiménez", "Peña", "Castillo", "Almonte", "Guzmán", "Mejía", "Vargas",
        "Cruz", "Ramírez", "Batista"]


def _ascii(text: str) -> str:
    return unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode()


@dataclass(frozen=True)
class DemoSpec:
    name: str
    short: str  # nombre corto para las instrucciones de pago
    address: str
    buildings: list[tuple[str, str]]  # (código, nombre)
    floors: int
    per_floor: int
    available: tuple[int, ...]  # índices de apartamentos desocupados
    maintenance: tuple[int, ...]
    varied_debt: bool = False  # los morosos dejan de pagar en meses distintos


SMALL = DemoSpec(
    name=DEMO_NAME, short="Las Palmeras", address="Av. San Vicente de Paúl 120",
    buildings=[("A", "Torre A"), ("B", "Torre B")], floors=3, per_floor=4,
    available=(5,), maintenance=(17,),
)
BIG = DemoSpec(
    name=BIG_DEMO_NAME, short="Los Almendros", address="Autopista de San Isidro km 9",
    buildings=[(f"{n:02d}", f"Edificio {n}") for n in range(1, 41)], floors=4, per_floor=2,
    available=(13, 58, 101, 150, 187, 230, 266, 301), maintenance=(44, 209), varied_debt=True,
)


async def run(spec: DemoSpec = SMALL) -> None:
    await bootstrap()
    rng = random.Random(2026)

    demo_data = ResidentialData(
        name=spec.name, city="Santo Domingo Este", address=spec.address,
        payment_instructions="Transferencia a Banco Popular, cuenta corriente 000-000000-0 "
                             f"a nombre de Condominio {spec.short}. Indica tu apartamento.",
        contact_info="Administración: (809) 555-0100, de lunes a viernes de 9:00 a 17:00",
    )
    async with platform_session() as s:
        existing = await s.scalar(select(Residential).where(Residential.name == spec.name))
        if existing is not None:
            has_apartments = await s.scalar(
                select(func.count()).select_from(Apartment).where(Apartment.residential_id == existing.id))
            if has_apartments:
                print("El residencial de demostración ya existe. No se ha modificado nada.")
                return
            # Una carga anterior se interrumpió después de crear el residencial: se completa ahora.
            print("El residencial de demostración estaba vacío (una carga anterior no terminó). Completándolo...")
            admin = await s.scalar(select(User).where(User.is_platform_admin.is_(True)).limit(1))
            res = existing
        elif await needs_setup(s):
            # Base vacía: el usuario de prueba y el residencial demo son lo primero que se crea.
            admin = await create_first_admin(s, name="Administración Demo", email=DEMO_EMAIL,
                                             password=DEMO_PASSWORD, residential_name=spec.name)
            res = await s.scalar(select(Residential).where(Residential.name == spec.name))
            await update_residential(s, actor=admin, residential_id=res.id, data=demo_data)
            res.is_demo = True
            print(f"Usuario creado. Email: {DEMO_EMAIL}  Contraseña: {DEMO_PASSWORD}")
        else:
            admin = await s.scalar(select(User).where(User.is_platform_admin.is_(True)).limit(1))
            res = await create_residential(s, actor=admin, name=spec.name, data=demo_data,
                                           is_demo=True)
        residential_id, admin_id = res.id, admin.id

    today = today_in("America/Santo_Domingo")
    first_month = add_months(first_of_month(today), -11)

    async with tenant_session(residential_id) as s:
        apartments: list[Apartment] = []
        for code, name in spec.buildings:
            b = Building(residential_id=residential_id, code=code, name=name, floors=spec.floors)
            s.add(b)
            await s.flush()
            for floor in range(1, spec.floors + 1):
                for n in range(1, spec.per_floor + 1):
                    apartments.append(Apartment(
                        residential_id=residential_id, building_id=b.id, number=f"{code}-{floor}0{n}",
                        floor=floor, area_sqm=rng.choice([85, 95, 110, 125]),
                        status=ApartmentStatus.OCCUPIED, joined_at=date(2023, 1, 15),
                    ))
        for i in spec.available:
            apartments[i].status = ApartmentStatus.AVAILABLE
        for i in spec.maintenance:
            apartments[i].status = ApartmentStatus.MAINTENANCE
        s.add_all(apartments)
        await s.flush()

        used_phones: set[str] = set()
        responsible: dict = {}  # apartamento → residente responsable de pago
        for i, apt in enumerate(apartments):
            if apt.status != ApartmentStatus.OCCUPIED:
                continue
            fee = 420000 if apt.area_sqm and apt.area_sqm >= 110 else 350000  # RD$ 4,200 / 3,500
            s.add(MonthlyFee(residential_id=residential_id, apartment_id=apt.id, amount_cents=fee,
                             due_day=10, effective_from=first_month))
            people = 2 if i % 3 == 0 else 1
            for j in range(people):
                phone = f"+1809{rng.randint(2000000, 9999999)}"
                while phone in used_phones:
                    phone = f"+1809{rng.randint(2000000, 9999999)}"
                used_phones.add(phone)
                first, last = rng.choice(FIRST), rng.choice(LAST)
                r = Resident(
                    residential_id=residential_id, full_name=f"{first} {last} {rng.choice(LAST)}",
                    phone=phone, whatsapp_phone=phone,
                    email=_ascii(f"{first}.{last}{i}{j}@example.com".lower()),
                    whatsapp_opt_in=True, email_opt_in=True,
                    marketing_opt_in=(i + j) % 6 != 5,  # la mayoría acepta avisos generales
                )
                s.add(r)
                await s.flush()
                tenant = i % 4 == 1
                s.add(ApartmentResident(
                    residential_id=residential_id, apartment_id=apt.id, resident_id=r.id,
                    relation=(ResidentRelation.AUTHORIZED_FAMILY if j else
                              ResidentRelation.TENANT if tenant else ResidentRelation.OWNER),
                    is_primary_contact=j == 0, is_billing_responsible=j == 0,
                    can_view_financials=True, receives_communications=True, start_date=date(2023, 1, 15),
                ))
                if j == 0:
                    responsible[apt.id] = r
        await s.flush()

        methods = list((await s.scalars(select(PaymentMethod).where(
            PaymentMethod.residential_id == residential_id).order_by(PaymentMethod.sort_order))).all())

        # Perfil de pago de cada apartamento ocupado
        occupied = [a for a in apartments if a.status == ApartmentStatus.OCCUPIED]
        profile = {}
        for a in occupied:
            roll = rng.random()
            profile[a.id] = ("puntual" if roll < 0.68 else "tarde" if roll < 0.84
                             else "parcial" if roll < 0.92 else "moroso")
        # Mes desde el que deja de pagar cada moroso (en la demo pequeña, todos desde el mes 8)
        stop = {a.id: rng.randint(3, 10) if spec.varied_debt else 8 for a in occupied
                if profile[a.id] == "moroso"}

        # 12 meses: emitir cuotas y registrar pagos según el perfil
        for m in range(12):
            period = add_months(first_month, m)
            await generate_month(s, residential_id=residential_id, period=period,
                                 actor_user_id=None, issue_date=period)
            fees = {f.apartment_id: f.amount_cents for f in (await s.scalars(
                select(MonthlyFee).where(MonthlyFee.residential_id == residential_id))).all()}
            for a in occupied:
                kind, amount = profile[a.id], fees[a.id]
                if kind == "moroso" and m >= stop[a.id]:
                    continue  # dejó de pagar hace unos meses
                if kind == "puntual":
                    paid_at = period + timedelta(days=rng.randint(1, 9))
                elif kind == "tarde":
                    paid_at = period + timedelta(days=rng.randint(14, 40))
                elif kind == "parcial":
                    paid_at, amount = period + timedelta(days=rng.randint(3, 20)), amount // 2
                else:
                    paid_at = period + timedelta(days=rng.randint(1, 12))
                if paid_at > today:
                    continue
                await record_payment(s, PaymentRequest(
                    residential_id=residential_id, apartment_id=a.id, amount_cents=amount,
                    paid_at=paid_at, payment_method_id=rng.choices(methods, weights=[70, 20, 8, 2])[0].id,
                    idempotency_key=f"demo-{a.id}-{m}",
                    reference=f"TRX{rng.randint(100000, 999999)}",
                ), actor_user_id=admin_id, today=paid_at)
        await mark_overdue(s, residential_id=residential_id, today=today)
        n_cases = await _demo_cases(s, residential_id, admin_id, responsible, rng)
        n_projects = await _demo_projects(s, residential_id, admin_id)
        from app.demo_operations import add_operations

        ops = await add_operations(s, await s.get(Residential, residential_id), admin_id, today)

    print(f"Residencial de demostración creado: {spec.name}")
    print(f"  {len(apartments)} apartamentos con 12 meses de cuotas y pagos")
    print(f"  {n_cases} casos de averías en distintos estados")
    print(f"  {n_projects} proyectos y obras con sus avances")
    print(f"  {ops}")


# (tipo, lugar, descripción, horas desde que se abrió, estado final, horas hasta la respuesta)
DEMO_CASES = [
    ("agua", "Baño principal", "Sale agua por debajo del lavamanos y ya llegó al pasillo.", 6, None, None),
    ("electricidad", "Cocina", "Se fue la luz solo en la cocina; el breaker no sube.", 1, None, None),
    ("seguridad", "Portón principal", "El portón eléctrico no cierra del todo y queda abierto de noche.", 20,
     "in_progress", 3),
    ("plomeria", "Baño de visitas", "El inodoro se queda corriendo todo el día.", 50, None, None),
    ("areas_comunes", "Parqueo", "Una lámpara del parqueo lleva una semana apagada.", 30, "in_progress", 10),
    ("limpieza", "Escaleras", "No han recogido la basura del piso 3 desde el lunes.", 200, "resolved", 30),
    ("ruido", None, "Música alta todas las noches en el apartamento de arriba, hasta la 1:00 a. m.", 330,
     "closed", 190),
    ("comprobante", None, "Comprobante enviado por WhatsApp.", 3, None, None),
]
DEMO_REPLIES = {
    "seguridad": "Gracias por avisar. El técnico del portón viene mañana a las 9:00 a. m.",
    "areas_comunes": "Ya pedimos la lámpara; la cambiamos esta semana.",
    "limpieza": "Hablamos con el equipo de limpieza; desde hoy pasan también por la tarde.",
    "ruido": "Hablamos con los vecinos del piso de arriba y nos aseguraron que bajarán el volumen.",
}


async def _demo_cases(s, residential_id, admin_id, responsible, rng) -> int:
    """Casos de ejemplo con fechas relativas a hoy, para que «Casos» y el simulador tengan contenido."""
    from datetime import UTC, datetime

    from sqlalchemy import update

    from app.db.enums import TicketStatus
    from app.db.models import TicketEvent
    from app.modules.cases import service as cases
    from app.modules.chatbot import service as chat

    res = await s.get(Residential, residential_id)
    channel = await chat.simulator_channel(s, residential_id)
    now = datetime.now(UTC).replace(second=0, microsecond=0)
    apts = sorted(responsible, key=lambda a: a.hex)
    for key, place, text, hours_ago, final, reply_after in DEMO_CASES:
        apt_id = rng.choice(apts)
        resident = responsible[apt_id]
        contact = await chat.ensure_contact(s, residential_id, resident.whatsapp_phone.lstrip("+"), None)
        conv = await chat.ensure_conversation(s, residential_id, channel.id, contact)
        opened = now - timedelta(hours=hours_ago)
        case = await cases.open_case(s, residential=res, category=key, description=text, location=place,
                                     resident_id=resident.id, apartment_id=apt_id, channel="whatsapp",
                                     conversation_id=conv.id, now=opened)
        case.created_at = opened
        await s.execute(update(TicketEvent).where(TicketEvent.ticket_id == case.id).values(created_at=opened))
        if reply_after is not None:
            at = opened + timedelta(hours=reply_after)
            ev = await cases.record_reply(s, residential_id=residential_id, actor_id=admin_id, case_id=case.id,
                                          body=DEMO_REPLIES[key], delivered=True, now=at)
            ev.created_at = at
        if final:
            at = opened + timedelta(hours=(reply_after or 1) + 2)
            await cases.change_status(s, residential_id=residential_id, actor_id=admin_id, case_id=case.id,
                                      status=TicketStatus(final), now=at)
            await s.flush()
            await s.execute(update(TicketEvent).where(TicketEvent.ticket_id == case.id, TicketEvent.kind == "status")
                            .values(created_at=at))
    return len(DEMO_CASES)


# (nombre, lugar, edificio (índice) o None, estado, avance, días desde el inicio, días hasta el fin previsto,
#  contratista, presupuesto RD$, descripción, [(días atrás, avance, texto)])
DEMO_PROJECTS = [
    ("Pintura de los edificios", "Fachadas", None, "in_progress", 60, 45, 30, "Pinturas del Caribe, SRL",
     1_850_000, "Pintura exterior de todas las fachadas con el color aprobado en la asamblea de agosto.",
     [(40, 10, "Empezamos el lunes. Durante la obra habrá andamios frente a las entradas; por favor, "
                "no estacionen pegado a las fachadas."),
      (20, 35, "Terminamos el primer edificio. El color quedó tal como se aprobó en la asamblea."),
      (3, 60, "Vamos por la mitad. La lluvia de la semana pasada nos atrasó dos días, pero seguimos en fecha.")]),
    ("Remodelación del parque infantil", "Parque infantil", None, "in_progress", 35, 25, 50,
     "Construcciones Mejía", 650_000, "Piso de goma, columpios nuevos, bancos y sombra para los padres.",
     [(22, 10, "El parque queda cerrado mientras dure la obra. Ya retiramos los juegos viejos."),
      (6, 35, "Ya está el piso de goma. La semana que viene llegan los columpios.")]),
    ("Cambio de la bomba de agua", "Cisterna", None, "in_progress", 80, 30, -5, "Hidráulica Santana",
     240_000, "Sustitución de la bomba principal y del tablero de control de la cisterna.",
     [(12, 50, "Llegó la bomba nueva. El jueves se corta el agua de 9:00 a 12:00 para instalarla."),
      (4, 80, "La bomba ya funciona. Falta terminar el tablero de control; el proveedor espera una pieza.")]),
    ("Impermeabilización de techos", "Techo", 0, "planned", 0, -20, 40, None, 980_000,
     "Impermeabilización completa del techo antes de la temporada de lluvias.", []),
    ("Cámaras de seguridad en el parqueo", "Parqueo", None, "done", 100, 70, -20, "Seguridad Total RD",
     320_000, "Ocho cámaras nuevas con grabación de 30 días y monitor en la caseta.",
     [(55, 30, "Ya están pasados los cables de las cámaras."),
      (18, 100, "Listo: las 8 cámaras ya graban y la caseta de seguridad tiene el monitor.")]),
]


async def _demo_projects(s, residential_id, admin_id) -> int:
    from datetime import UTC, datetime

    from app.db.models import ProjectUpdate, ResidentialProject

    today = today_in("America/Santo_Domingo")
    now = datetime.now(UTC).replace(second=0, microsecond=0)
    buildings = (await s.scalars(select(Building).where(Building.residential_id == residential_id)
                                 .order_by(Building.code))).all()
    for name, place, b_idx, status, progress, started, ends, contractor, budget, desc, updates in DEMO_PROJECTS:
        p = ResidentialProject(
            residential_id=residential_id, name=name, location=place, status=status, progress=progress,
            building_id=buildings[b_idx].id if b_idx is not None and buildings else None,
            contractor=contractor, budget_cents=budget * 100, description=desc,
            start_date=today - timedelta(days=started), end_date=today + timedelta(days=ends),
            finished_on=today - timedelta(days=18) if status == "done" else None, created_by_id=admin_id,
            created_at=now - timedelta(days=max(started, 0) + 5))
        s.add(p)
        await s.flush()
        for days_ago, pct, text in updates:
            s.add(ProjectUpdate(residential_id=residential_id, project_id=p.id, body=text, progress=pct,
                                status="done" if pct == 100 else ("in_progress" if pct == updates[0][1] else None),
                                actor_user_id=admin_id, created_at=now - timedelta(days=days_ago, hours=3)))
    await s.flush()
    return len(DEMO_PROJECTS)


async def run_if_empty() -> None:
    """Carga la demostración solo si la base de datos no tiene ningún usuario."""
    await bootstrap()
    async with platform_session() as s:
        empty = await needs_setup(s)
    if empty:
        await run()
    else:
        await add_cases_to_old_demos()


async def add_cases_to_old_demos() -> None:
    """Residenciales de demostración creados antes de existir los casos: se les añaden los de ejemplo."""
    from app.db.models import SupportTicket, User

    async with platform_session() as s:
        demos = (await s.scalars(select(Residential).where(Residential.is_demo.is_(True)))).all()
        admin = await s.scalar(select(User).where(User.email == DEMO_EMAIL)) or await s.scalar(
            select(User).where(User.is_platform_admin.is_(True)).limit(1))
    for res in demos:
        async with tenant_session(res.id) as s:
            if await s.scalar(select(func.count()).select_from(SupportTicket).where(
                    SupportTicket.residential_id == res.id, SupportTicket.number > 0)):
                continue
            rows = (await s.execute(select(ApartmentResident.apartment_id, Resident).join(
                Resident, Resident.id == ApartmentResident.resident_id).where(
                ApartmentResident.residential_id == res.id, ApartmentResident.is_billing_responsible.is_(True),
                ApartmentResident.end_date.is_(None), Resident.whatsapp_phone.is_not(None)))).all()
            if not rows or admin is None:
                continue
            n = await _demo_cases(s, res.id, admin.id, {a: r for a, r in rows}, random.Random(7))
        print(f"Añadidos {n} casos de ejemplo a {res.name}")
    await add_projects_to_old_demos(demos, admin)
    from app.demo_operations import add_operations_to_old_demos

    await add_operations_to_old_demos(demos, admin)


async def add_projects_to_old_demos(demos, admin) -> None:
    """Residenciales de demostración creados antes de existir los proyectos."""
    from app.db.models import ResidentialProject

    for res in demos:
        if admin is None:
            return
        async with tenant_session(res.id) as s:
            if await s.scalar(select(func.count()).select_from(ResidentialProject).where(
                    ResidentialProject.residential_id == res.id)):
                continue
            n = await _demo_projects(s, res.id, admin.id)
            # Demos anteriores: nadie aceptaba avisos generales y los avances no llegarían a nadie.
            residents = (await s.scalars(select(Resident).where(Resident.residential_id == res.id)
                                         .order_by(Resident.created_at, Resident.id))).all()
            if residents and not any(r.marketing_opt_in for r in residents):
                for k, r in enumerate(residents):
                    r.marketing_opt_in = k % 6 != 5
        print(f"Añadidos {n} proyectos de ejemplo a {res.name}")


if __name__ == "__main__":
    import sys

    if "--si-vacia" in sys.argv:
        asyncio.run(run_if_empty())
    else:
        asyncio.run(run(BIG if "--grande" in sys.argv else SMALL))
