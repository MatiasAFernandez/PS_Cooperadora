"""Conservación de pertenencias y permisos en el renombrado de grupos operativos."""

from importlib import import_module

import pytest
from django.db import connection
from django.db.migrations.executor import MigrationExecutor

MIGRACION_ANTERIOR = ("identidad", "0009_indice_cambio_bloqueo_presentacion")
MIGRACION_GRUPOS = ("identidad", "0010_renombrar_grupos_operativos")


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("con_colision", [False, True], ids=["renombrado", "colision"])
def test_renombrado_reversible_conserva_usuarios_y_permisos(con_colision):
    migracion = import_module(f"identidad.migrations.{MIGRACION_GRUPOS[1]}")
    nombres_anteriores = {nuevo: anterior for anterior, nuevo in migracion.RENOMBRES_GRUPOS}
    nombre_nuevo = "gastos_operacion"
    nombre_anterior = nombres_anteriores[nombre_nuevo]

    executor = MigrationExecutor(connection)
    finales = executor.loader.graph.leaf_nodes()
    try:
        apps = executor.migrate([MIGRACION_ANTERIOR]).apps
        Group = apps.get_model("auth", "Group")
        Permission = apps.get_model("auth", "Permission")
        User = apps.get_model("auth", "User")

        origen = Group.objects.create(name=nombre_anterior)
        usuario_origen = User.objects.create(username="migracion_grupo_origen")
        permiso_origen = Permission.objects.get(
            content_type__app_label="auth", codename="add_group"
        )
        origen.user_set.add(usuario_origen)
        origen.permissions.add(permiso_origen)

        pk_esperada = origen.pk
        usuarios = {usuario_origen.pk}
        permisos = {permiso_origen.pk}
        if con_colision:
            destino = Group.objects.create(name=nombre_nuevo)
            usuario_destino = User.objects.create(username="migracion_grupo_destino")
            permiso_destino = Permission.objects.get(
                content_type__app_label="auth", codename="change_group"
            )
            destino.user_set.add(usuario_destino)
            destino.permissions.add(permiso_destino)
            pk_esperada = destino.pk
            usuarios.add(usuario_destino.pk)
            permisos.add(permiso_destino.pk)

        for objetivo, presente, ausente in (
            (MIGRACION_GRUPOS, nombre_nuevo, nombre_anterior),
            (MIGRACION_ANTERIOR, nombre_anterior, nombre_nuevo),
        ):
            MigrationExecutor(connection).migrate([objetivo])

            grupo = Group.objects.get(name=presente)
            assert grupo.pk == pk_esperada
            assert set(grupo.user_set.values_list("pk", flat=True)) == usuarios
            assert set(grupo.permissions.values_list("pk", flat=True)) == permisos
            assert not Group.objects.filter(name=ausente).exists()
    finally:
        MigrationExecutor(connection).migrate(finales)
