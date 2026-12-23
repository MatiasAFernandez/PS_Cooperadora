/**
 * Mejora progresiva del formulario ABM de Eventos / Congresos de facturación (#289).
 * Sin JS todas las secciones, filas de categorías y opciones de código siguen operativas.
 */
(function () {
    "use strict";

    const form = document.querySelector("[data-evento-form]");
    if (!form) return;

    const modoSelect = document.getElementById("id_modo_importe");
    const bloqueFijo = document.querySelector("[data-evento-bloque-fijo]");
    const bloqueCategorias = document.querySelector("[data-evento-bloque-categorias]");
    const bloqueLibreNota = document.querySelector("[data-evento-bloque-libre]");
    const inputImporteFijo = document.getElementById("id_importe_fijo");

    function tieneErrores(elemento) {
        return Boolean(elemento && elemento.querySelector(".fac-field-error, .errorlist"));
    }

    function actualizarModoImporte() {
        if (!modoSelect) return;
        const modo = modoSelect.value;
        if (bloqueFijo) {
            const mostrarFijo = modo === "FIJO" || tieneErrores(bloqueFijo);
            bloqueFijo.hidden = !mostrarFijo;
            if (inputImporteFijo) {
                inputImporteFijo.disabled = !mostrarFijo;
            }
        }
        if (bloqueCategorias) {
            bloqueCategorias.hidden = !(modo === "CATEGORIAS" || tieneErrores(bloqueCategorias));
        }
        if (bloqueLibreNota) {
            bloqueLibreNota.hidden = modo !== "LIBRE";
        }
    }

    if (modoSelect) {
        modoSelect.addEventListener("change", actualizarModoImporte);
        actualizarModoImporte();
    }

    // Código de acceso: en edición, mostrar campo sólo cuando se elige "establecer"
    const radiosCodigo = form.querySelectorAll('input[name="accion_codigo"][type="radio"]');
    const bloqueCodigoInput = document.querySelector("[data-evento-codigo-input]");
    const inputCodigo = document.getElementById("id_codigo_acceso");

    function actualizarBloqueCodigo() {
        if (!radiosCodigo.length || !bloqueCodigoInput) return;
        const activo = form.querySelector('input[name="accion_codigo"]:checked');
        const mostrar =
            (activo && activo.value === "establecer") || tieneErrores(bloqueCodigoInput);
        bloqueCodigoInput.hidden = !mostrar;
        if (inputCodigo) {
            inputCodigo.disabled = !mostrar;
        }
    }

    if (radiosCodigo.length) {
        radiosCodigo.forEach(function (radio) {
            radio.addEventListener("change", actualizarBloqueCodigo);
        });
        actualizarBloqueCodigo();
    }

    // Sugerencia automática de slug en alta mientras el usuario no lo edite manualmente
    const esEdicion = form.dataset.eventoEdicion === "1";
    const inputNombre = document.getElementById("id_nombre");
    const inputSlug = document.getElementById("id_slug");
    if (!esEdicion && inputNombre && inputSlug) {
        let slugManual = Boolean(inputSlug.value.trim());
        inputSlug.addEventListener("input", function () {
            slugManual = Boolean(inputSlug.value.trim());
        });
        inputNombre.addEventListener("input", function () {
            if (slugManual) return;
            const sugerido = inputNombre.value
                .normalize("NFD")
                .replace(/[\u0300-\u036f]/g, "")
                .toLowerCase()
                .replace(/[^a-z0-9]+/g, "-")
                .replace(/^-+|-+$/g, "")
                .slice(0, 120);
            inputSlug.value = sugerido;
        });
    }

    // Agregar fila extra de categoría desde <template> con soporte de importe_monetario.js
    const btnAgregar = document.querySelector("[data-evento-agregar-categoria]");
    const contenedorFilas = document.querySelector("[data-evento-categorias-body]");
    const plantilla = document.getElementById("evento-categoria-empty-template");
    const totalFormsInput = document.getElementById("id_categorias-TOTAL_FORMS");

    if (btnAgregar && contenedorFilas && plantilla && totalFormsInput) {
        btnAgregar.hidden = false;
        btnAgregar.addEventListener("click", function () {
            const indice = Number.parseInt(totalFormsInput.value, 10) || 0;
            const html = plantilla.innerHTML.replaceAll("__prefix__", String(indice));
            const temp = document.createElement("tbody");
            temp.innerHTML = html.trim();
            const nuevaFila = temp.firstElementChild;
            if (!nuevaFila) return;
            contenedorFilas.appendChild(nuevaFila);
            totalFormsInput.value = String(indice + 1);
            const apiImporte = window.CooperadoraImporteMonetario;
            if (apiImporte && typeof apiImporte.inicializarImportesMonetarios === "function") {
                apiImporte.inicializarImportesMonetarios(nuevaFila);
            }
            const primerCampo = nuevaFila.querySelector("input[type='text']");
            if (primerCampo) primerCampo.focus();
        });
    }
})();
