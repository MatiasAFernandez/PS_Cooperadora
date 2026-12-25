/* Panel emergente modal de avisos recientes sobre la vista actual (G11). */
(function () {
    "use strict";

    const dialogo = document.getElementById("avisos-panel-dialog");
    if (!dialogo || typeof dialogo.showModal !== "function" || typeof window.fetch !== "function") {
        return;
    }

    const triggers = Array.prototype.slice.call(
        document.querySelectorAll("[data-avisos-panel-trigger]")
    );
    if (!triggers.length) return;

    const btnCerrar = dialogo.querySelector("[data-avisos-panel-cerrar]");
    const resumenEl = dialogo.querySelector("[data-avisos-panel-resumen]");
    const toolbarEl = dialogo.querySelector("[data-avisos-panel-toolbar]");
    const btnLeerTodos = dialogo.querySelector("[data-avisos-panel-leer-todos]");
    const liveEl = dialogo.querySelector("[data-avisos-panel-live]");
    const bodyEl = dialogo.querySelector("[data-avisos-panel-body]");
    const cargandoEl = dialogo.querySelector("[data-avisos-panel-cargando]");
    const errorEl = dialogo.querySelector("[data-avisos-panel-error]");
    const errorTextoEl = dialogo.querySelector("[data-avisos-panel-error-texto]");
    const btnReintentar = dialogo.querySelector("[data-avisos-panel-reintentar]");
    const vacioEl = dialogo.querySelector("[data-avisos-panel-vacio]");
    const listaEl = dialogo.querySelector("[data-avisos-panel-lista]");
    const historialLink = dialogo.querySelector("[data-avisos-panel-historial]");

    let ultimoDisparador = null;
    let ultimaUrlRecientes = "";
    let leerTodosUrl = dialogo.dataset.avisosLeerTodosUrl || "";
    let empezoEnFondo = false;
    let controladorCarga = null;
    let contadorActual = 0;

    function obtenerTokenCsrf() {
        const input = dialogo.querySelector('input[name="csrfmiddlewaretoken"]');
        return input ? input.value : "";
    }

    function crearFormDataCsrf() {
        const fd = new FormData();
        const token = obtenerTokenCsrf();
        if (token) fd.append("csrfmiddlewaretoken", token);
        return fd;
    }

    function emitirContador(noLeidos) {
        if (!Number.isInteger(noLeidos) || noLeidos < 0) return;
        contadorActual = noLeidos;
        if (resumenEl) {
            if (noLeidos === 0) {
                resumenEl.textContent = "Sin avisos pendientes";
            } else if (noLeidos === 1) {
                resumenEl.textContent = "1 aviso sin leer";
            } else {
                resumenEl.textContent = noLeidos + " avisos sin leer";
            }
        }
        if (toolbarEl) {
            toolbarEl.hidden = noLeidos === 0;
        }
        window.dispatchEvent(new CustomEvent("avisos:contador", { detail: { no_leidos: noLeidos } }));
    }

    function anunciar(mensaje) {
        if (!liveEl) return;
        liveEl.textContent = "";
        window.setTimeout(function () {
            liveEl.textContent = mensaje;
        }, 20);
    }

    function mostrarEstadoCargando() {
        if (bodyEl) bodyEl.setAttribute("aria-busy", "true");
        if (cargandoEl) cargandoEl.hidden = false;
        if (errorEl) errorEl.hidden = true;
        if (vacioEl) vacioEl.hidden = true;
        if (listaEl) {
            listaEl.hidden = true;
            listaEl.replaceChildren();
        }
        if (toolbarEl) toolbarEl.hidden = true;
    }

    function mostrarEstadoError(mensaje) {
        if (bodyEl) bodyEl.removeAttribute("aria-busy");
        if (cargandoEl) cargandoEl.hidden = true;
        if (vacioEl) vacioEl.hidden = true;
        if (listaEl) listaEl.hidden = true;
        if (toolbarEl) toolbarEl.hidden = true;
        if (errorTextoEl) errorTextoEl.textContent = mensaje;
        if (errorEl) errorEl.hidden = false;
    }

    function marcarItemVisualmenteLeido(li) {
        li.classList.remove("avisos-panel-item--no-leido");
        const pill = li.querySelector(".status-pill");
        if (pill) {
            pill.classList.remove("status-info");
            pill.classList.add("status-neutral");
            pill.textContent = "Leído";
        }
        const btnMarcar = li.querySelector("[data-avisos-panel-marcar]");
        if (btnMarcar) btnMarcar.remove();
        const enlace = li.querySelector("[data-avisos-panel-abrir]");
        if (enlace) {
            enlace.removeAttribute("data-avisos-panel-leer-url");
        }
    }

    async function enviarPostJson(url, keepalive) {
        const respuesta = await fetch(url, {
            method: "POST",
            credentials: "same-origin",
            headers: {
                "X-Requested-With": "XMLHttpRequest",
                Accept: "application/json",
            },
            body: crearFormDataCsrf(),
            keepalive: Boolean(keepalive),
        }).catch(function () {
            return null;
        });
        if (!respuesta) {
            throw new Error("No se pudo conectar. Revisá tu conexión y volvé a intentar.");
        }
        const datos = await respuesta.json().catch(function () {
            return null;
        });
        if (!respuesta.ok || !datos || !datos.ok) {
            throw new Error(
                (datos && datos.error) || "No pudimos actualizar los avisos. Volvé a intentar."
            );
        }
        return datos;
    }

    function construirElementoAviso(item) {
        const li = document.createElement("li");
        li.className = item.leido
            ? "avisos-panel-item"
            : "avisos-panel-item avisos-panel-item--no-leido";
        li.dataset.avisoId = String(item.id);

        const cabecera = document.createElement("div");
        cabecera.className = "avisos-panel-item-head";

        const titulo = document.createElement("h3");
        titulo.className = "avisos-panel-item-titulo";
        titulo.textContent = item.titulo || "";
        cabecera.appendChild(titulo);

        const estado = document.createElement("span");
        estado.className = item.leido ? "status-pill status-neutral" : "status-pill status-info";
        estado.textContent = item.leido ? "Leído" : "No leído";
        cabecera.appendChild(estado);

        li.appendChild(cabecera);

        if (item.detalle) {
            const detalle = document.createElement("p");
            detalle.className = "avisos-panel-item-detalle";
            detalle.textContent = item.detalle;
            li.appendChild(detalle);
        }

        if (item.fecha_texto) {
            const fecha = document.createElement("time");
            fecha.className = "avisos-panel-item-fecha font-tabular";
            if (item.fecha_iso) fecha.setAttribute("datetime", item.fecha_iso);
            fecha.textContent = item.fecha_texto;
            li.appendChild(fecha);
        }

        const acciones = document.createElement("div");
        acciones.className = "avisos-panel-item-acciones";

        if (!item.leido && item.leer_url) {
            const btnMarcar = document.createElement("button");
            btnMarcar.type = "button";
            btnMarcar.className = "btn btn-ghost btn-row";
            btnMarcar.textContent = "Marcar como leído";
            btnMarcar.setAttribute("data-avisos-panel-marcar", "");
            btnMarcar.addEventListener("click", async function () {
                if (btnMarcar.disabled) return;
                const teniaFoco = document.activeElement === btnMarcar;
                btnMarcar.disabled = true;
                btnMarcar.setAttribute("aria-busy", "true");
                if (errorEl) errorEl.hidden = true;
                try {
                    const datos = await enviarPostJson(item.leer_url, false);
                    marcarItemVisualmenteLeido(li);
                    emitirContador(datos.no_leidos);
                    anunciar("Marcaste el aviso como leído.");
                    if (teniaFoco) {
                        const enlaceItem = li.querySelector("[data-avisos-panel-abrir]");
                        if (enlaceItem) enlaceItem.focus({ preventScroll: true });
                    }
                } catch (err) {
                    btnMarcar.disabled = false;
                    btnMarcar.removeAttribute("aria-busy");
                    mostrarEstadoError(err.message);
                }
            });
            acciones.appendChild(btnMarcar);
        }

        const enlace = document.createElement("a");
        enlace.className = "btn btn-secondary btn-row";
        enlace.href = item.url || (dialogo.dataset.avisosListaUrl || "/avisos/");
        enlace.textContent = item.cta_texto || "Ver solicitud";
        enlace.setAttribute("data-avisos-panel-abrir", "");
        if (!item.leido && item.leer_url) {
            enlace.setAttribute("data-avisos-panel-leer-url", item.leer_url);
        }
        acciones.appendChild(enlace);

        li.appendChild(acciones);
        return li;
    }

    function renderizarItems(datos) {
        if (bodyEl) bodyEl.removeAttribute("aria-busy");
        if (cargandoEl) cargandoEl.hidden = true;
        if (errorEl) errorEl.hidden = true;

        if (datos.leer_todos_url) leerTodosUrl = datos.leer_todos_url;
        if (historialLink && datos.lista_url) historialLink.href = datos.lista_url;

        emitirContador(Number.isInteger(datos.no_leidos) ? datos.no_leidos : 0);

        const items = Array.isArray(datos.items) ? datos.items : [];
        if (!items.length) {
            if (listaEl) {
                listaEl.replaceChildren();
                listaEl.hidden = true;
            }
            if (vacioEl) vacioEl.hidden = false;
            return;
        }

        if (vacioEl) vacioEl.hidden = true;
        const fragmento = document.createDocumentFragment();
        items.forEach(function (item) {
            fragmento.appendChild(construirElementoAviso(item));
        });
        if (listaEl) {
            listaEl.replaceChildren(fragmento);
            listaEl.hidden = false;
        }
    }

    async function cargarRecientes(url) {
        if (controladorCarga) controladorCarga.abort();
        controladorCarga = typeof AbortController === "function" ? new AbortController() : null;
        mostrarEstadoCargando();

        try {
            const respuesta = await fetch(url, {
                method: "GET",
                credentials: "same-origin",
                cache: "no-store",
                headers: {
                    Accept: "application/json",
                    "X-Requested-With": "XMLHttpRequest",
                },
                signal: controladorCarga ? controladorCarga.signal : undefined,
            });
            const datos = await respuesta.json().catch(function () {
                return null;
            });
            if (!respuesta.ok || !datos || !datos.ok) {
                throw new Error(
                    (datos && datos.error) ||
                        "No se pudieron cargar los avisos recientes. Podés reintentar o abrir la bandeja completa."
                );
            }
            renderizarItems(datos);
        } catch (err) {
            if (err && err.name === "AbortError") return;
            mostrarEstadoError(
                (err && err.message) ||
                    "No se pudo conectar. Revisá tu conexión y volvé a intentar."
            );
        }
    }

    function abrirPanel(trigger) {
        const url = trigger.getAttribute("data-avisos-recientes-url");
        if (!url) return;

        // Cerrar drawer móvil si estaba abierto antes de abrir el <dialog> modal.
        if (document.documentElement.getAttribute("data-nav-open") === "true") {
            window.dispatchEvent(new CustomEvent("app:nav-close"));
        }

        ultimoDisparador = trigger;
        ultimaUrlRecientes = url;
        if (!dialogo.open) {
            dialogo.showModal();
        }
        cargarRecientes(url);
    }

    triggers.forEach(function (trigger) {
        trigger.setAttribute("aria-haspopup", "dialog");
        trigger.addEventListener("click", function (event) {
            if (
                event.defaultPrevented ||
                event.metaKey ||
                event.ctrlKey ||
                event.shiftKey ||
                event.altKey ||
                event.button !== 0
            ) {
                return;
            }
            if (trigger.getAttribute("aria-current") === "page") {
                return;
            }
            event.preventDefault();
            abrirPanel(trigger);
        });
    });

    if (btnCerrar) {
        btnCerrar.addEventListener("click", function () {
            dialogo.close();
        });
    }

    if (btnReintentar) {
        btnReintentar.addEventListener("click", function () {
            if (ultimaUrlRecientes) cargarRecientes(ultimaUrlRecientes);
        });
    }

    if (btnLeerTodos) {
        btnLeerTodos.addEventListener("click", async function () {
            if (btnLeerTodos.disabled || !leerTodosUrl) return;
            btnLeerTodos.disabled = true;
            btnLeerTodos.setAttribute("aria-busy", "true");
            try {
                await enviarPostJson(leerTodosUrl, false);
                if (listaEl) {
                    listaEl
                        .querySelectorAll(".avisos-panel-item--no-leido")
                        .forEach(marcarItemVisualmenteLeido);
                }
                emitirContador(0);
                anunciar("Marcaste todos los avisos como leídos.");
                if (btnCerrar) btnCerrar.focus({ preventScroll: true });
            } catch (err) {
                mostrarEstadoError(err.message);
            } finally {
                btnLeerTodos.disabled = false;
                btnLeerTodos.removeAttribute("aria-busy");
            }
        });
    }

    async function manejarAperturaEnlace(event) {
        if (event.defaultPrevented || (event.type === "auxclick" && event.button !== 1)) return;
        const enlace = event.target.closest("[data-avisos-panel-leer-url]");
        if (!enlace) return;

        const urlLectura = enlace.getAttribute("data-avisos-panel-leer-url");
        if (!urlLectura) return;

        const li = enlace.closest(".avisos-panel-item");
        const modificado =
            event.metaKey || event.ctrlKey || event.shiftKey || event.altKey || event.button !== 0;

        if (!modificado) {
            event.preventDefault();
        }

        const lectura = enviarPostJson(urlLectura, true).catch(function () {
            return null;
        });

        if (modificado) {
            const datos = await lectura;
            if (datos) {
                if (li) marcarItemVisualmenteLeido(li);
                emitirContador(datos.no_leidos);
            }
            return;
        }

        const limite = new Promise(function (resolver) {
            window.setTimeout(resolver, 250);
        });
        await Promise.race([lectura, limite]);
        window.location.assign(enlace.href);
    }

    if (listaEl) {
        listaEl.addEventListener("click", manejarAperturaEnlace);
        listaEl.addEventListener("auxclick", manejarAperturaEnlace);
    }

    dialogo.addEventListener("pointerdown", function (event) {
        empezoEnFondo = event.target === dialogo;
    });

    dialogo.addEventListener("click", function (event) {
        if (empezoEnFondo && event.target === dialogo) {
            dialogo.close();
        }
        empezoEnFondo = false;
    });

    dialogo.addEventListener("close", function () {
        empezoEnFondo = false;
        if (controladorCarga) {
            controladorCarga.abort();
            controladorCarga = null;
        }
        if (ultimoDisparador && document.body.contains(ultimoDisparador)) {
            if (ultimoDisparador.offsetParent !== null) {
                ultimoDisparador.focus({ preventScroll: true });
            } else {
                const menuBtn = document.getElementById("app-menu-btn");
                if (menuBtn && menuBtn.offsetParent !== null) {
                    menuBtn.focus({ preventScroll: true });
                }
            }
        }
    });

    window.addEventListener("avisos:contador", function (event) {
        if (event.detail && Number.isInteger(event.detail.no_leidos)) {
            contadorActual = event.detail.no_leidos;
        }
    });
})();
