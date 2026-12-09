"use strict";

for (const boton of document.querySelectorAll("[data-cuentas-ocultar-clave]")) {
    const campo = document.getElementById(boton.getAttribute("aria-controls"));
    if (!(campo instanceof HTMLInputElement) || campo.type !== "password" || !campo.form) {
        continue;
    }

    const etiquetaMostrar = boton.getAttribute("aria-label");
    const etiquetaOcultar = boton.dataset.cuentasOcultarClave;

    campo.spellcheck = false;
    campo.setAttribute("autocapitalize", "off");
    campo.setAttribute("autocorrect", "off");

    function cambiarVisibilidad(visible) {
        campo.type = visible ? "text" : "password";
        boton.setAttribute("aria-pressed", String(visible));
        boton.setAttribute("aria-label", visible ? etiquetaOcultar : etiquetaMostrar);
    }

    boton.addEventListener("click", () => cambiarVisibilidad(campo.type === "password"));
    campo.form.addEventListener("submit", () => cambiarVisibilidad(false));
    boton.hidden = false;
}
