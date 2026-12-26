"""Contrato interno de identidad y capacidades para los circuitos de la aplicación."""

from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any

from django.conf import settings
from django.contrib.auth import get_user, get_user_model
from django.db.models import QuerySet
from django.http import HttpRequest

GROUP_CAPABILITIES: dict[str, frozenset[str]] = {
    "gestion_configuracion": frozenset({"gestion.configurar"}),
    "gastos_solicitante": frozenset({"gastos.presentar", "gastos.consultar_propias"}),
    "gastos_operacion": frozenset({"gastos.consultar_todas", "gastos.decidir"}),
    "gastos_lectura": frozenset({"gastos.consultar_todas", "gastos.consultar_adjuntos"}),
    "gastos_excepciones": frozenset({"gastos.gestionar_excepciones_deuda"}),
    "gastos_pago": frozenset({"gastos.registrar_pago"}),
    "gastos_cierre": frozenset({"gastos.cerrar"}),
    "facturacion_solicitante": frozenset(
        {
            "facturacion.presentar",
            "facturacion.consultar_propias",
            "facturacion.corregir",
            "facturacion.informar_cobro",
        }
    ),
    "facturacion_lectura": frozenset({"facturacion.consultar_todas"}),
    "facturacion_operacion": frozenset(
        {
            "facturacion.consultar_todas",
            "facturacion.observar",
            "facturacion.registrar_factura_externa",
            "facturacion.registrar_cobro",
        }
    ),
    "documentos_aporte": frozenset({"documentos.incorporar"}),
    "documentos_revision": frozenset({"documentos.revisar"}),
    "facturacion_verificacion_cobros": frozenset({"facturacion.verificar_cobro"}),
    "facturacion_resolucion": frozenset(
        {
            "facturacion.cerrar",
            "facturacion.anular",
            "facturacion.actualizar_respaldo",
        }
    ),
    "documentos_metadatos": frozenset(
        {"documentos.consultar_metadatos", "documentos.ver_metadatos"}
    ),
    "documentos_descarga": frozenset(
        {"documentos.recuperar_contenido", "documentos.descargar"}
    ),
    "local_solicitante": frozenset(
        {
            "gastos.presentar",
            "gastos.consultar_propias",
            "facturacion.presentar",
            "facturacion.consultar_propias",
            "facturacion.corregir",
            "facturacion.informar_cobro",
            "documentos.incorporar",
            "documentos.consultar_metadatos",
            "documentos.ver_metadatos",
            "documentos.recuperar_contenido",
            "documentos.descargar",
        }
    ),
    "contabilidad": frozenset(
        {
            "gastos.consultar_todas",
            "gastos.consultar_adjuntos",
            "facturacion.consultar_todas",
            "documentos.consultar_metadatos",
            "documentos.ver_metadatos",
            "documentos.recuperar_contenido",
            "documentos.descargar",
        }
    ),
    "local_administracion": frozenset({"identidad.administrar_cuentas"}),
}
KNOWN_CAPABILITIES = frozenset().union(*GROUP_CAPABILITIES.values())


@dataclass(frozen=True, slots=True)
class Actor:
    """Sujeto local y capacidades calculadas para una petición."""

    subject_id: int
    capabilities: frozenset[str]
    email_registrado: str | None = None


def capacidades_para_grupos(group_names: Iterable[str]) -> frozenset[str]:
    """Resolver las capacidades de los grupos asignados en Cooperadora."""
    return frozenset().union(
        *(GROUP_CAPABILITIES[name] for name in group_names if name in GROUP_CAPABILITIES)
    )


def actor_para_usuario(
    user: Any,
    *,
    group_names: Iterable[str] | None = None,
) -> Actor | None:
    """Construir un Actor para un usuario activo con una cuenta local habilitada."""
    if not getattr(settings, "LOCAL_IDENTITY_ENABLED", False):
        return None

    if (
        user is None
        or not getattr(user, "is_authenticated", False)
        or not getattr(user, "is_active", False)
    ):
        return None

    # Import diferido de CuentaLocal para evitar dependencias circulares.
    from identidad.models import CuentaLocal

    # El descriptor reverso conserva la cuenta en este usuario durante la petición.
    cuenta = getattr(user, "cuenta_local", None)
    if (
        cuenta is None
        or cuenta.estado != CuentaLocal.Estado.APROBADA
        or cuenta.email_verificado_en is None
    ):
        return None

    resolved_group_names = (
        user.groups.values_list("name", flat=True) if group_names is None else group_names
    )
    return Actor(
        subject_id=user.pk,
        capabilities=capacidades_para_grupos(resolved_group_names),
        email_registrado=cuenta.email.strip() or None,
    )


def resolve_actor(request: HttpRequest) -> Actor | None:
    """Resolver el actor de una sesión Django válida con el acceso local habilitado."""
    if not getattr(settings, "LOCAL_IDENTITY_ENABLED", False) or not hasattr(request, "session"):
        return None

    # get_user comprueba el backend y el hash de sesión; no acepta request.actor
    # ni valores enviados en parámetros, formularios o cabeceras.
    user = get_user(request)
    if not user.is_authenticated or not user.is_active:
        return None

    # Reutilizar en la misma petición el usuario ya verificado evita otra consulta
    # cuando la plantilla accede a request.user.
    request.user = user
    return actor_para_usuario(user)


def has_capability(actor: Actor | None, code: str) -> bool:
    """Comprobar un código conocido sin permisos implícitos de staff o superusuario."""
    return (
        isinstance(actor, Actor)
        and isinstance(code, str)
        and code in KNOWN_CAPABILITIES
        and code in actor.capabilities
    )


def usuarios_con_capacidad(capacidad: str) -> QuerySet:
    """Usuarios activos que obtendrían la capacidad por su cuenta local aprobada."""
    usuarios = get_user_model().objects.filter(is_active=True)
    if (
        not getattr(settings, "LOCAL_IDENTITY_ENABLED", False)
        or capacidad not in KNOWN_CAPABILITIES
    ):
        return usuarios.none()

    from identidad.models import CuentaLocal

    grupos = [
        nombre for nombre, capacidades in GROUP_CAPABILITIES.items() if capacidad in capacidades
    ]
    return usuarios.filter(
        cuenta_local__estado=CuentaLocal.Estado.APROBADA,
        cuenta_local__email_verificado_en__isnull=False,
        groups__name__in=grupos,
    ).distinct()
