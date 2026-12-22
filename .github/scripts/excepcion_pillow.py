"""Excepción temporal de #271 para el informe JSON de pip-audit."""

import json
import sys
from datetime import UTC, date, datetime

VENCIMIENTO = date(2027, 1, 5)
EXCEPCION = ("pillow", "13.0.0", "CVE-2026-137940")


def verificar(informe, hoy):
    hallazgos = []
    for paquete in informe["dependencies"]:
        if "skip_reason" in paquete:
            sys.exit("Auditoría incompleta. No se admite la excepción de #271.")
        for vulnerabilidad in paquete["vulns"]:
            hallazgo = (paquete["name"], paquete["version"], vulnerabilidad["id"])
            hallazgos.append(hallazgo)
            print(*hallazgo, "Correcciones disponibles", vulnerabilidad["fix_versions"])

    if hoy >= VENCIMIENTO or hallazgos != [EXCEPCION]:
        sys.exit("La auditoría de dependencias falló.")
    print(f"::warning::#271 admite solo {' '.join(EXCEPCION)} hasta {VENCIMIENTO} 00:00 UTC.")


if __name__ == "__main__":
    verificar(json.load(sys.stdin), datetime.now(UTC).date())
