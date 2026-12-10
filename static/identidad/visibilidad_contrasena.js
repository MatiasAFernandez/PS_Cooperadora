"use strict";

for (const boton of document.querySelectorAll("[data-cuentas-clave-toggle]")) {
    const campo = document.getElementById(boton.getAttribute("aria-controls"));
    if (!(campo instanceof HTMLInputElement) || campo.type !== "password" || !campo.form) {
        continue;
    }

    campo.spellcheck = false;
    campo.setAttribute("autocapitalize", "off");
    campo.setAttribute("autocorrect", "off");

    function cambiarVisibilidad(visible) {
        campo.type = visible ? "text" : "password";
        boton.setAttribute("aria-pressed", String(visible));
    }

    boton.addEventListener("click", () => cambiarVisibilidad(campo.type === "password"));
    campo.form.addEventListener("submit", () => cambiarVisibilidad(false));
    boton.hidden = false;
}
