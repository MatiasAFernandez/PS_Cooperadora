"""Portada pública de Cooperadora."""

from django.conf import settings
from django.http import HttpRequest, HttpResponse
from django.shortcuts import redirect, render
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_safe


@require_safe
@never_cache
def portada(request: HttpRequest) -> HttpResponse:
    acceso_local = settings.LOCAL_IDENTITY_ENABLED
    if acceso_local and request.user.is_authenticated and hasattr(request.user, "cuenta_local"):
        return redirect("cuentas:inicio")

    return render(request, "identidad/portada.html", {"acceso_local": acceso_local})
