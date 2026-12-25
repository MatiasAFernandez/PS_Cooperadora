"""Rutas HTTP para la bandeja de avisos web internos."""

from django.urls import path

from avisos import views

app_name = "avisos"

urlpatterns = [
    path("", views.lista, name="lista"),
    path("recientes/", views.recientes, name="recientes"),
    path("preferencias/", views.guardar_preferencias, name="guardar_preferencias"),
    path("contador/", views.contador, name="contador"),
    path("leer-todos/", views.leer_todos, name="leer_todos"),
    path("<int:pk>/leer/", views.leer, name="leer"),
]
