"""Catálogo oficial de centros de costo relevados del formulario de Gastos de Cooperadora."""

from gastos.models import CentroCosto

CENTROS_COSTO_OFICIALES: tuple[tuple[str, str], ...] = (
    ("alquiler", "Alquiler"),
    ("aula-magna", "Aula Magna"),
    ("auspicio", "Auspicio"),
    ("biblioteca", "Biblioteca"),
    ("biotec", "Biotec"),
    ("capacitacion", "Capacitación"),
    ("capacitacion-elearning", "Capacitación E-Learning"),
    ("cet", "CET"),
    ("cinaptic", "CINAPTIC"),
    ("cisco", "CISCO"),
    ("cooperadora", "Cooperadora"),
    ("evento", "Evento"),
    ("gestion-tecnologica", "Gestión Tecnológica"),
    ("gistaq", "GISTAQ"),
    ("gitea", "GITEA"),
    ("intecnor", "INTECNOR"),
    ("lab-fisica", "Lab Física"),
    ("lab-quimica", "Lab Química"),
    ("mantenimiento", "Mantenimiento"),
    ("posgrado", "Posgrado"),
    ("quimobi", "QUIMOBI"),
    ("quitex", "QUITEX"),
    ("radio", "Radio"),
    ("rrhh", "RRHH"),
    ("rrii", "RRII"),
    ("sacad", "SACAD"),
    ("sadmin", "SADMIN"),
    ("sau", "SAU"),
    ("sau-deportes", "SAU-Deportes"),
    ("scyt", "SCYT"),
    ("seu", "SEU"),
    ("sterceros", "STERCEROS"),
    ("utd", "UTD"),
    ("uvt", "UVT"),
)


def precargar_centros_costo_oficiales() -> tuple[int, int]:
    """Crea de forma idempotente los 34 centros oficiales sin sobreescribir los existentes."""
    creados = 0
    existentes = 0
    for codigo, nombre in CENTROS_COSTO_OFICIALES:
        _, creado = CentroCosto.objects.get_or_create(
            codigo=codigo,
            defaults={"nombre": nombre, "activo": True},
        )
        if creado:
            creados += 1
        else:
            existentes += 1
    return creados, existentes
