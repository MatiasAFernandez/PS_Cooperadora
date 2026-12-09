"""Identidad local sintética para las pruebas de los circuitos."""

from django.utils import timezone

from identidad.models import CuentaLocal


def activar_identidad_local(settings):
    settings.LOCAL_IDENTITY_ENABLED = True
    settings.LOGIN_URL = "cuentas:login"
    settings.LOGIN_REDIRECT_URL = "cuentas:inicio"


def asegurar_cuenta_local(user, *, email=None, nombre_completo=None) -> CuentaLocal:
    correo = (email or user.email or f"{user.username}@example.invalid").strip().lower()
    if not user.email:
        user.email = correo
        user.save(update_fields=["email"])

    cuenta, _ = CuentaLocal.objects.get_or_create(
        user=user,
        defaults={
            "email": correo,
            "estado": CuentaLocal.Estado.APROBADA,
            "email_verificado_en": timezone.now(),
            "nombre_completo": nombre_completo or user.get_full_name() or user.username,
        },
    )
    # Actualizar el descriptor incluso si este User había cacheado la ausencia de cuenta.
    user.cuenta_local = cuenta
    return cuenta
