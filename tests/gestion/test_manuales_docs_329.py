"""Verificación estática sin BD de enlaces, anclas e imágenes de Issue #329."""

from __future__ import annotations

import re
import struct
import unicodedata
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
GUIDES_DIR = REPO_ROOT / "docs" / "guides"
IMG_DIR = GUIDES_DIR / "manuales-img"

DOCS_329: tuple[Path, ...] = (
    GUIDES_DIR / "manual-solicitante.md",
    GUIDES_DIR / "manual-operario.md",
    GUIDES_DIR / "manual-contabilidad.md",
    GUIDES_DIR / "manual-administrador.md",
    GUIDES_DIR / "despliegue-produccion-utn.md",
    GUIDES_DIR / "integracion-xubio-sistemas.md",
)

MANUALES_USUARIO: tuple[Path, ...] = (
    GUIDES_DIR / "manual-solicitante.md",
    GUIDES_DIR / "manual-operario.md",
    GUIDES_DIR / "manual-contabilidad.md",
    GUIDES_DIR / "manual-administrador.md",
)

CAPTURAS_ESPERADAS: tuple[str, ...] = (
    "hero-inicio-cooperadora.png",
    "solicitante.png",
    "solicitante-gasto-nuevo.png",
    "solicitante-facturacion-nueva.png",
    "solicitante-mi-cuenta-bancarios.png",
    "solicitante-movil.png",
    "operario.png",
    "operario-gasto-detalle.png",
    "operario-facturacion-bandeja.png",
    "operario-facturacion-detalle.png",
    "operario-eventos.png",
    "operario-movil.png",
    "contabilidad-bandeja.png",
    "contabilidad-ejecucion-gastos.png",
    "contabilidad-historicos-ipc.png",
    "contabilidad-reporte-facturacion.png",
    "administrador.png",
    "administrador-perfiles.png",
    "administrador-parametros.png",
    "administrador-historicos.png",
)

_RE_BLOQUE_CODIGO = re.compile(r"```.*?```", re.DOTALL)
_RE_CODIGO_INLINE = re.compile(r"`[^`]+`")
_RE_ENLACE = re.compile(r"(!?)\[([^\]]*)\]\(([^)]+)\)")
_RE_ENCABEZADO = re.compile(r"^(#{1,6})\s+(.+?)\s*$", re.MULTILINE)
_PNG_FIRMA = b"\x89PNG\r\n\x1a\n"


def _github_slug(encabezado: str) -> str:
    """Genera el ancla estilo GitHub Flavored Markdown para un encabezado."""
    texto = encabezado.strip()
    texto = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", texto)
    texto = texto.replace("`", "").replace("*", "")
    texto = texto.lower()
    caracteres: list[str] = []
    for ch in texto:
        if ch == " ":
            caracteres.append("-")
        elif ch in {"-", "_"}:
            caracteres.append(ch)
        else:
            cat = unicodedata.category(ch)
            if cat[0] in {"L", "N"}:
                caracteres.append(ch)
    return "".join(caracteres)


def _extraer_anclas_markdown(ruta: Path) -> set[str]:
    contenido = _RE_BLOQUE_CODIGO.sub("", ruta.read_text(encoding="utf-8"))
    anclas: set[str] = set()
    conteo: dict[str, int] = {}
    for match in _RE_ENCABEZADO.finditer(contenido):
        base = _github_slug(match.group(2))
        idx = conteo.get(base, 0)
        conteo[base] = idx + 1
        anclas.add(base if idx == 0 else f"{base}-{idx}")
    return anclas


def _leer_dimensiones_png(ruta: Path) -> tuple[int, int]:
    datos = ruta.read_bytes()
    assert datos[:8] == _PNG_FIRMA, f"{ruta.name} no posee firma PNG válida."
    assert len(datos) >= 24, f"{ruta.name} está truncado."
    ancho, alto = struct.unpack(">II", datos[16:24])
    return ancho, alto


@pytest.mark.parametrize("doc_path", DOCS_329, ids=lambda p: p.name)
def test_documento_existe_y_sin_enlaces_ni_imagenes_rotas(doc_path: Path) -> None:
    assert doc_path.is_file(), f"Falta documento esperado: {doc_path}"
    texto = doc_path.read_text(encoding="utf-8")
    assert texto.strip(), f"El documento está vacío: {doc_path}"

    sin_codigo = _RE_BLOQUE_CODIGO.sub("", texto)
    sin_codigo = _RE_CODIGO_INLINE.sub("", sin_codigo)
    anclas_cache: dict[Path, set[str]] = {doc_path: _extraer_anclas_markdown(doc_path)}

    for es_imagen, _alt, destino_raw in _RE_ENLACE.findall(sin_codigo):
        destino = destino_raw.strip().split()[0]
        if destino.startswith(("http://", "https://", "mailto:")):
            continue

        if destino.startswith("#"):
            ancla = destino[1:]
            assert ancla in anclas_cache[doc_path], (
                f"Ancla interna rota #{ancla} en {doc_path.name}"
            )
            continue

        ruta_rel, _, ancla = destino.partition("#")
        objetivo = (doc_path.parent / ruta_rel).resolve()
        assert objetivo.exists(), f"Enlace roto '{destino}' en {doc_path.name} -> {objetivo}"

        if es_imagen == "!":
            assert objetivo.suffix.lower() == ".png", (
                f"Se esperaba imagen PNG en {doc_path.name}: {destino}"
            )
            ancho, alto = _leer_dimensiones_png(objetivo)
            assert ancho >= 320 and alto >= 320, (
                f"Imagen PNG con dimensiones inválidas ({ancho}x{alto}): {objetivo.name}"
            )
        elif ancla and objetivo.suffix.lower() == ".md":
            if objetivo not in anclas_cache:
                anclas_cache[objetivo] = _extraer_anclas_markdown(objetivo)
            assert ancla in anclas_cache[objetivo], (
                f"Ancla externa rota '{destino}' en {doc_path.name}"
            )


def test_capturas_sinteticas_completas_y_validas() -> None:
    for nombre in CAPTURAS_ESPERADAS:
        archivo = IMG_DIR / nombre
        assert archivo.is_file(), f"Falta captura sintética esperada: {nombre}"
        ancho, alto = _leer_dimensiones_png(archivo)
        if nombre.endswith("-movil.png"):
            assert ancho >= 390 and alto >= 800, (
                f"Captura móvil inesperada {nombre}: {ancho}x{alto}"
            )
        else:
            assert ancho == 1280 and alto == 800, (
                f"Captura escritorio esperada 1280x800 en {nombre}, obtenida {ancho}x{alto}"
            )

    texto_manuales = "\n".join(p.read_text(encoding="utf-8") for p in MANUALES_USUARIO)
    for nombre in CAPTURAS_ESPERADAS:
        if nombre == "hero-inicio-cooperadora.png":
            continue
        assert f"manuales-img/{nombre}" in texto_manuales, (
            f"La captura {nombre} no está embebida en ninguno de los 4 manuales de usuario."
        )


def test_coherencia_contenidos_clave_329() -> None:
    admin_md = (GUIDES_DIR / "manual-administrador.md").read_text(encoding="utf-8")
    assert "17 perfiles" in admin_md
    assert "Contabilidad" in admin_md
    assert "Solicitudes de cuenta" in admin_md
    assert "Plazos de rendición" in admin_md

    cont_md = (GUIDES_DIR / "manual-contabilidad.md").read_text(encoding="utf-8")
    assert "Pesos constantes (IPC)" in cont_md
    assert "Comparativa por modalidad" in cont_md
    assert "correo normalizado" in cont_md.lower()
    assert "ZIP" in cont_md

    despliegue_md = (GUIDES_DIR / "despliegue-produccion-utn.md").read_text(encoding="utf-8")
    for token in (
        "integracion-xubio-sistemas.md",
        "GASTOS_RECORDATORIO_MANUAL_COOLDOWN_HORAS",
        "EVENTO_SEGUIMIENTO_TTL_DIAS",
        "POSTGRES_DISABLE_SERVER_SIDE_CURSORS",
        "AVISOS_EMAIL_ENABLED",
        "AVISOS_PUBLIC_BASE_URL",
        "XUBIO_PERMITIR_SIN_CAE",
        "poblar_demo_sintetica",
        "17 perfiles",
        "Contabilidad",
    ):
        assert token in despliegue_md, (
            f"Falta referencia clave '{token}' en despliegue-produccion-utn.md"
        )

    xubio_md = (GUIDES_DIR / "integracion-xubio-sistemas.md").read_text(encoding="utf-8")
    assert "Contabilidad" in xubio_md
    assert "#319" in xubio_md and "#320" in xubio_md

    # Nunca versionar PDFs binarios dentro de docs/guides/
    assert not list(GUIDES_DIR.rglob("*.pdf")), (
        "No debe haber PDFs binarios dentro de docs/guides/."
    )
