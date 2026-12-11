"""Comprueba por HTTPS la sesión, el gasto y el PDF del corte restaurado."""

import json
import os
import ssl
import sys
from hashlib import sha256
from http.cookiejar import CookieJar
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import (
    HTTPCookieProcessor,
    HTTPRedirectHandler,
    HTTPSHandler,
    ProxyHandler,
    Request,
    build_opener,
)

ORIGEN_HTTPS = "https://127.0.0.1:18443"


class SinRedirecciones(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def acceder(cliente, ruta, *, campos=None):
    if not ruta.startswith("/") or ruta.startswith("//"):
        raise ValueError("Se esperaba una ruta de la aplicación.")
    url = ORIGEN_HTTPS + ruta
    datos = None
    cabeceras = {}
    if campos is not None:
        datos = urlencode(campos).encode()
        cabeceras = {"Origin": ORIGEN_HTTPS, "Referer": url}
    # La URL queda bajo el origen HTTPS de loopback y el cliente no sigue redirecciones.
    peticion = Request(url, data=datos, headers=cabeceras)  # noqa: S310
    try:
        return cliente.open(peticion, timeout=15)
    except HTTPError as respuesta:
        return respuesta


def cookie_segura(cookies, nombre):
    tokens = (cookie.value for cookie in cookies if cookie.name == nombre and cookie.secure)
    token = next(tokens, None)
    if not token:
        raise RuntimeError(f"No se recibió la cookie segura {nombre}.")
    return token


def verificar(manifiesto, certificado):
    contexto = ssl.create_default_context(cafile=str(certificado))
    cookies = CookieJar()
    cliente = build_opener(
        ProxyHandler({}),
        HTTPSHandler(context=contexto),
        HTTPCookieProcessor(cookies),
        SinRedirecciones(),
    )

    with acceder(cliente, manifiesto["archivo"]) as respuesta:
        if respuesta.status not in (403, 404):
            raise RuntimeError("La descarga debe estar protegida frente a usuarios anónimos.")
    with acceder(cliente, manifiesto["login"]) as respuesta:
        if respuesta.status != 200:
            raise RuntimeError(f"El formulario de acceso respondió HTTP {respuesta.status}.")

    token = cookie_segura(cookies, "csrftoken")
    with acceder(
        cliente,
        manifiesto["login"],
        campos={
            "csrfmiddlewaretoken": token,
            "username": manifiesto["email"],
            "password": os.environ["REHEARSAL_PASSWORD"],
            "next": manifiesto["gasto"],
        },
    ) as respuesta:
        if respuesta.status != 302 or respuesta.headers.get("Location") != manifiesto["gasto"]:
            raise RuntimeError(f"El ingreso no redirigió al gasto. HTTP {respuesta.status}.")
    cookie_segura(cookies, "sessionid")

    with acceder(cliente, manifiesto["gasto"]) as respuesta:
        concepto = manifiesto["concepto"].encode()
        if respuesta.status != 200 or concepto not in respuesta.read():
            raise RuntimeError(f"El gasto restaurado no se encontró. HTTP {respuesta.status}.")

    with acceder(cliente, manifiesto["archivo"]) as respuesta:
        if respuesta.status != 200 or respuesta.headers.get_content_type() != "application/pdf":
            raise RuntimeError(f"La descarga del PDF respondió HTTP {respuesta.status}.")
        sha_descargado = sha256(respuesta.read()).hexdigest()
    if sha_descargado != manifiesto["sha256"]:
        raise RuntimeError(
            f"SHA-256 distintos. Origen {manifiesto['sha256']}, descarga {sha_descargado}."
        )

    return sha_descargado


def main():
    ruta = Path(sys.argv[1])
    certificado = Path(sys.argv[2])
    manifiesto = json.loads(ruta.read_text(encoding="utf-8"))
    sha_descargado = verificar(manifiesto, certificado)
    print("- HTTPS con certificado validado, CSRF y sesión segura: OK.")
    print("- Gasto restaurado y descarga autenticada de su PDF: OK.")
    print(f"- SHA-256 del PDF en origen: {manifiesto['sha256']}")
    print(f"- SHA-256 del PDF descargado: {sha_descargado}")


if __name__ == "__main__":
    main()
