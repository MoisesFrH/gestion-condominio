"""Genera las claves secretas para producción (Railway).

Se ejecuta con generar_claves.bat. Imprime líneas VARIABLE=valor listas para pegar en
Railway → servicio → Variables → Raw Editor. No las compartas con nadie ni las pegues en chats.
"""

import base64
import os
import secrets

WORDS = ["palma", "cisterna", "portón", "jardín", "ascensor", "terraza", "lobby", "piscina",
         "parqueo", "azotea", "pasillo", "balcón", "conserje", "medidor", "bomba", "cancha"]


def b64_32() -> str:
    return base64.b64encode(os.urandom(32)).decode()


def demo_password() -> str:
    words = [secrets.choice(WORDS).replace("ó", "o").replace("í", "i") for _ in range(3)]
    return "-".join(words) + "-" + str(secrets.randbelow(9000) + 1000)


if __name__ == "__main__":
    print()
    print("Copia TODAS estas líneas y pégalas en Railway (Variables → Raw Editor):")
    print("-" * 70)
    print(f"APP_SECRET_KEY={secrets.token_urlsafe(48)}")
    print(f"APP_ENCRYPTION_KEY={b64_32()}")
    print(f"APP_HMAC_KEY={b64_32()}")
    print(f"DEMO_ADMIN_PASSWORD={demo_password()}")
    print("-" * 70)
    print("Guarda también DEMO_ADMIN_PASSWORD: es la contraseña de admin@demo.local en Railway.")
    print("Si pierdes APP_ENCRYPTION_KEY o APP_HMAC_KEY, los datos cifrados no se pueden recuperar.")
    print()
