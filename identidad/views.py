"""Portada pública y acceso de demostración mediante las vistas de Django."""

from django.conf import settings
from django.contrib.auth.views import LoginView, LogoutView, redirect_to_login
from django.http import Http404, HttpRequest, HttpResponse
from django.shortcuts import redirect, render
from django.urls import reverse
from django.views import View
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_safe

from identidad.inicio import contexto_inicio
from identidad.services import resolve_actor


@require_safe
@never_cache
def portada(request: HttpRequest) -> HttpResponse:
    acceso_local = settings.LOCAL_IDENTITY_ENABLED
    cuenta_local = request.user.is_authenticated and hasattr(request.user, "cuenta_local")
    acceso_demo = settings.DEMO_IDENTITY_ENABLED and not cuenta_local

    if request.user.is_authenticated:
        if cuenta_local and acceso_local:
            return redirect("cuentas:inicio")
        if acceso_demo:
            return redirect("identidad:inicio")

    return render(
        request,
        "identidad/portada.html",
        {"acceso_local": acceso_local, "acceso_demo": acceso_demo},
    )


class DemoOnlyMixin:
    def dispatch(self, request: HttpRequest, *args: object, **kwargs: object) -> HttpResponse:
        if not settings.DEMO_IDENTITY_ENABLED:
            raise Http404
        return super().dispatch(request, *args, **kwargs)


class DemoLoginView(DemoOnlyMixin, LoginView):
    template_name = "identidad/login.html"
    redirect_authenticated_user = True

    def get_default_redirect_url(self) -> str:
        if settings.LOCAL_IDENTITY_ENABLED and getattr(self.request.user, "cuenta_local", None):
            return reverse("cuentas:inicio")
        return reverse("identidad:inicio")


class DemoLogoutView(LogoutView):
    # La salida permanece disponible si se apaga la demo con una sesión abierta.
    next_page = "identidad:login"

    def post(self, request: HttpRequest, *args: object, **kwargs: object) -> HttpResponse:
        response = super().post(request, *args, **kwargs)
        if not settings.DEMO_IDENTITY_ENABLED:
            return HttpResponse("Sesión cerrada.")
        return response


class DemoHomeView(DemoOnlyMixin, View):
    def get(self, request: HttpRequest) -> HttpResponse:
        actor = resolve_actor(request)
        if actor is None:
            login_url = reverse("identidad:login") if not request.user.is_authenticated else None
            return redirect_to_login(request.get_full_path(), login_url)
        return render(
            request,
            "identidad/inicio.html",
            contexto_inicio(request, actor, acceso_local=False),
        )
