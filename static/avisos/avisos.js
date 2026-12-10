(function () {
    "use strict";

    const bandeja = document.querySelector(".avisos-page");
    if (!bandeja) return;

    function iniciarPreferencias() {
        const detalles = bandeja.querySelector("#avisos-preferencias");
        const dialogo = bandeja.querySelector("#avisos-preferencias-dialog");
        if (!detalles || !dialogo || typeof dialogo.showModal !== "function") return;

        const disparador = detalles.querySelector("summary");
        const formulario = detalles.querySelector(".avisos-preferencias-panel");
        const cancelar = formulario.querySelector("[data-avisos-cancelar]");
        const contenido = dialogo.querySelector(".avisos-dialog-contenido");
        const mensajes = bandeja.querySelector(".flash-messages");
        const reabrir = detalles.open && mensajes && mensajes.querySelector(".message-warning");
        let empezoEnFondo = false;

        function abrir() {
            if (dialogo.open) return;
            if (reabrir) contenido.append(mensajes);
            contenido.append(formulario);
            cancelar.hidden = false;
            dialogo.showModal();
        }

        detalles.open = false;
        disparador.setAttribute("aria-haspopup", "dialog");
        disparador.addEventListener("click", (evento) => {
            evento.preventDefault();
            abrir();
        });
        dialogo.querySelector("[data-avisos-cerrar]").addEventListener("click", () => dialogo.close());
        cancelar.addEventListener("click", () => dialogo.close());
        dialogo.addEventListener("pointerdown", (evento) => {
            empezoEnFondo = evento.target === dialogo;
        });
        dialogo.addEventListener("click", (evento) => {
            if (empezoEnFondo && evento.target === dialogo) dialogo.close();
            empezoEnFondo = false;
        });
        dialogo.addEventListener("close", () => {
            if (dialogo.open) return;
            empezoEnFondo = false;
            formulario.reset();
            cancelar.hidden = true;
            detalles.append(formulario);
            if (reabrir) detalles.closest(".avisos-head").after(mensajes);
            disparador.focus({ preventScroll: true });
        });
        if (reabrir) abrir();
    }

    iniciarPreferencias();
    if (typeof window.fetch !== "function") return;

    const soloNoLeidos = bandeja.dataset.avisosEstado === "no_leidos";
    const pestanaActiva = bandeja.querySelector('.avisos-tabs [aria-current="page"]');
    const contador = bandeja.querySelector(".avisos-tab-count");
    const formularioTodos = bandeja.querySelector("[data-avisos-leer-todos]");
    const lista = bandeja.querySelector(".avisos-lista");
    const avisosVisibles = lista?.querySelector(".avisos-lista-inicial");
    const avisosRestantes = lista?.querySelector(".avisos-lista-resto");
    const paginacion = bandeja.querySelector(".avisos-paginacion");
    const resumen = bandeja.querySelector(".avisos-resumen");
    const vacio = bandeja.querySelector(".avisos-vacio");
    const error = bandeja.querySelector("[data-avisos-error]");
    const live = bandeja.querySelector("[data-avisos-live]");
    let lecturasPendientes = 0;
    let cuentaConfirmada = Infinity;

    async function enviarLectura(formulario, url = formulario.action, keepalive = false) {
        if (lecturasPendientes === 0) cuentaConfirmada = Infinity;
        lecturasPendientes += 1;

        try {
            const respuesta = await fetch(url, {
                method: "POST",
                credentials: "same-origin",
                headers: { "X-Requested-With": "XMLHttpRequest", Accept: "application/json" },
                body: new FormData(formulario),
                keepalive,
            }).catch(() => null);
            if (!respuesta) {
                throw new Error("No se pudo conectar. Revisá tu conexión y volvé a intentar.");
            }

            const datos = await respuesta.json().catch(() => null);
            if (!respuesta.ok || !datos || !datos.ok || !Number.isInteger(datos.no_leidos)) {
                throw new Error(datos?.error || "No pudimos actualizar los avisos. Volvé a intentar.");
            }

            // Las lecturas simultáneas pueden responder fuera de orden.
            cuentaConfirmada = Math.min(cuentaConfirmada, datos.no_leidos);
            return { ...datos, no_leidos: cuentaConfirmada };
        } finally {
            lecturasPendientes -= 1;
        }
    }

    function actualizarContadores(no_leidos) {
        if (contador) {
            contador.textContent = String(no_leidos);
            contador.hidden = no_leidos === 0;
        }
        if (formularioTodos) formularioTodos.hidden = no_leidos === 0;
        window.dispatchEvent(new CustomEvent("avisos:contador", { detail: { no_leidos } }));
    }

    function marcarFila(fila) {
        fila.classList.remove("avisos-fila--no-leido");
        const estado = fila.querySelector(".status-pill");
        estado.classList.replace("status-info", "status-neutral");
        estado.textContent = "Leído";
        fila.querySelector(".avisos-acciones > a").removeAttribute("data-aviso-abrir-url");
        fila.querySelector(".avisos-leer-form")?.remove();
    }

    function actualizarFiltroNoLeidos(noLeidos) {
        resumen.textContent = noLeidos === 1 ? "1 aviso sin leer" : `${noLeidos} avisos sin leer`;
        if (noLeidos === 0) {
            if (lista) lista.hidden = true;
            if (paginacion) paginacion.hidden = true;
            vacio.hidden = false;
        } else if (avisosVisibles && !avisosVisibles.firstElementChild) {
            window.location.reload();
        }
    }

    function aplicarLectura(fila, datos, moverFoco) {
        actualizarContadores(datos.no_leidos);
        if (soloNoLeidos) {
            const esVisible = fila.parentElement === avisosVisibles;
            const filaVecina = fila.nextElementSibling
                || (esVisible && avisosRestantes?.firstElementChild)
                || fila.previousElementSibling
                || (!esVisible && avisosVisibles.lastElementChild);
            const enlaceVecino = datos.no_leidos > 0 && filaVecina?.querySelector(".avisos-acciones > a");
            fila.remove();
            if (esVisible && avisosRestantes?.firstElementChild) {
                avisosVisibles.append(avisosRestantes.firstElementChild);
            }
            if (!avisosRestantes?.firstElementChild) lista.removeAttribute("tabindex");
            actualizarFiltroNoLeidos(datos.no_leidos);
            if (moverFoco) (enlaceVecino || pestanaActiva).focus({ preventScroll: true });
        } else {
            marcarFila(fila);
            if (moverFoco) fila.querySelector(".avisos-acciones > a").focus({ preventScroll: true });
        }
        live.textContent = datos.actualizado
            ? "Marcaste el aviso como leído."
            : "El aviso ya estaba marcado como leído.";
    }

    function aplicarLecturaTotal(datos, moverFoco) {
        actualizarContadores(0);
        if (soloNoLeidos) {
            actualizarFiltroNoLeidos(0);
        } else {
            bandeja.querySelectorAll(".avisos-fila--no-leido").forEach(marcarFila);
        }
        if (moverFoco) pestanaActiva.focus({ preventScroll: true });
        live.textContent = datos.actualizados
            ? "Marcaste todos los avisos como leídos."
            : "No tenías avisos sin leer.";
    }

    function mostrarError(mensaje) {
        error.textContent = mensaje;
        error.hidden = false;
        const { top, bottom } = error.getBoundingClientRect();
        if (top < 0 || bottom > window.innerHeight) error.scrollIntoView({ block: "nearest" });
    }

    bandeja.addEventListener("submit", async (evento) => {
        const formulario = evento.target;
        if (!formulario.matches(".avisos-leer-form, [data-avisos-leer-todos]")) return;
        evento.preventDefault();

        const boton = formulario.querySelector('button[type="submit"]');
        if (boton.disabled) return;
        const teniaFoco = document.activeElement === boton;
        const fila = formulario.closest(".avisos-fila");
        boton.disabled = true;
        boton.setAttribute("aria-busy", "true");
        error.hidden = true;

        let datos;
        try {
            datos = await enviarLectura(formulario);
        } catch (fallo) {
            mostrarError(fallo.message);
        } finally {
            boton.disabled = false;
            boton.removeAttribute("aria-busy");
        }

        const foco = document.activeElement;
        const moverFoco = teniaFoco && (foco === boton || foco === document.body);
        if (!datos) {
            if (moverFoco) boton.focus({ preventScroll: true });
        } else if (fila) {
            aplicarLectura(fila, datos, moverFoco);
        } else {
            aplicarLecturaTotal(datos, moverFoco);
        }
    });

    async function abrirAviso(evento) {
        if (evento.defaultPrevented || (evento.type === "auxclick" && evento.button !== 1)) return;
        const enlace = evento.target.closest("[data-aviso-abrir-url]");
        if (!enlace) return;

        const fila = enlace.closest(".avisos-fila");
        const formulario = fila.querySelector(".avisos-leer-form");
        if (!formulario) return;

        const modificado = evento.metaKey || evento.ctrlKey || evento.shiftKey
            || evento.altKey || evento.button !== 0;
        if (!modificado) evento.preventDefault();
        const lectura = enviarLectura(formulario, enlace.dataset.avisoAbrirUrl, true);

        if (modificado) {
            const datos = await lectura.catch(() => null);
            if (datos) aplicarLectura(fila, datos, fila.contains(document.activeElement) && soloNoLeidos);
            return;
        }

        const limite = new Promise((resolver) => window.setTimeout(resolver, 250));
        await Promise.race([lectura.catch(() => null), limite]);
        window.location.assign(enlace.href);
    }

    bandeja.addEventListener("click", abrirAviso);
    bandeja.addEventListener("auxclick", abrirAviso);
})();
