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

PALABRAS_CLAVE_CENTROS_COSTO: dict[str, str] = {
    "alquiler": "alquileres locacion salon espacios",
    "aula-magna": "auditorio actos conferencias salon",
    "auspicio": "auspicios patrocinio sponsor",
    "biblioteca": "libros bibliografia hemeroteca lectura",
    "biotec": "biotecnologia biologia laboratorio grupo investigacion",
    "capacitacion": "cursos talleres formacion diplomaturas",
    "capacitacion-elearning": "e-learning elearning virtual distancia cursos online campus",
    "cet": "centro estudios tecnologicos energia transporte",
    "cinaptic": "centro investigacion aplicada tic informatica sistemas software",
    "cisco": "academia redes networking ccna telecomunicaciones",
    "cooperadora": "asociacion cooperadora administracion general utn frre",
    "evento": "eventos jornadas congresos seminarios actos",
    "gestion-tecnologica": "vinculacion transferencia tecnologia innovacion",
    "gistaq": "grupo investigacion servicios tecnologia alimentos quimica",
    "gitea": "grupo investigacion tecnologias energeticas apropiadas energia",
    "intecnor": "instituto tecnologias regionales investigacion desarrollo",
    "lab-fisica": "laboratorio fisica mecanica optica electricidad",
    "lab-quimica": "laboratorio quimica reactivos ensayos analisis",
    "mantenimiento": "infraestructura edilicio reparaciones obras servicios generales",
    "posgrado": "maestrias especializaciones doctorados carreras posgrado",
    "quimobi": "quimica organica biologica investigacion laboratorio",
    "quitex": "quimica teorica experimental investigacion laboratorio",
    "radio": "radio universidad emisora fm comunicacion prensa",
    "rrhh": "recursos humanos personal sueldos docentes nodocentes",
    "rrii": "relaciones institucionales internacionales comunicacion protocolo",
    "sacad": "secretaria academica alumnos bedelia catedras carreras",
    "sadmin": "secretaria administrativa administracion finanzas compras contable",
    "sau": "secretaria asuntos universitarios estudiantes becas bienestar",
    "sau-deportes": "deportes educacion fisica gimnasio torneos bienestar estudiantil",
    "scyt": "secretaria ciencia tecnologia investigacion proyectos",
    "seu": "secretaria extension universitaria cultura cursos comunidad",
    "sterceros": "servicios terceros trabajos asesorias consultoria ensayos",
    "utd": "unidad transformacion digital sistemas informatica ti",
    "uvt": "unidad vinculacion tecnologica proyectos transferencia convenios",
}


def palabras_clave_centro_costo(codigo: str | None) -> str:
    """Devuelve código y sinónimos de búsqueda para un centro de costo."""
    clave = (codigo or "").strip().lower()
    if not clave:
        return ""
    normalizada = clave.replace("_", "-")
    sinonimos = PALABRAS_CLAVE_CENTROS_COSTO.get(
        clave,
        PALABRAS_CLAVE_CENTROS_COSTO.get(normalizada, ""),
    )
    return f"{clave} {sinonimos}".strip()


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
