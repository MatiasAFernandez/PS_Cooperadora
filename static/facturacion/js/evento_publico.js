/* Mejora progresiva del formulario público de Eventos / Congresos (#290).
   Todo el flujo funciona completamente sin JavaScript. */
(function () {
    const formulario = document.querySelector("[data-evpub-form]");
    if (!formulario) return;

    const checkMismoCorreo = document.getElementById("id_mismo_correo_factura");
    const grupoEmailFactura = formulario.querySelector("[data-evpub-email-factura]");
    const inputEmailFactura = document.getElementById("id_email_envio_factura");
    const selectorPago = document.getElementById("id_presento_comprobante_pago");
    const gruposPago = formulario.querySelectorAll("[data-evpub-pago-declarado]");
    const inputFecha = document.getElementById("id_fecha_operacion_declarada");
    const inputImporteFactura = document.getElementById("id_importe_factura");
    const selectCategoria = document.getElementById("id_categoria_importe");
    const inputImporteOperacion = document.getElementById("id_importe_operacion_declarado");
    const inputArchivo = document.getElementById("id_archivo_comprobante");
    const selectorArchivo = document.getElementById("fac-evpub-comprobante-selector");

    const fechaHoy = formulario.dataset.fechaHoy || "";
    const modoImporte = formulario.dataset.modoImporte || "";
    const importeFijoCentavos = parseInt(formulario.dataset.importeFijoCentavos || "", 10);
    const pagoObligatorio = formulario.dataset.pagoObligatorio === "1";
    const documentoActual = formulario.dataset.documentoActual === "1";

    let importeEditadoPorUsuario = Boolean(
        inputImporteOperacion && inputImporteOperacion.value.trim()
    );

    if (inputImporteOperacion) {
        inputImporteOperacion.addEventListener("input", function () {
            importeEditadoPorUsuario = Boolean(inputImporteOperacion.value.trim());
        });
    }

    function actualizarCorreoFactura() {
        if (!checkMismoCorreo || !grupoEmailFactura || !inputEmailFactura) return;
        const mismo = checkMismoCorreo.checked;
        grupoEmailFactura.hidden = mismo;
        inputEmailFactura.disabled = mismo;
        inputEmailFactura.required = !mismo;
    }

    function obtenerCentavosSugeridos() {
        if (modoImporte === "FIJO" && Number.isFinite(importeFijoCentavos) && importeFijoCentavos > 0) {
            return importeFijoCentavos;
        }
        if (modoImporte === "CATEGORIAS" && selectCategoria) {
            const opcion = selectCategoria.options[selectCategoria.selectedIndex];
            if (opcion && opcion.dataset.importeCentavos) {
                const centavos = parseInt(opcion.dataset.importeCentavos, 10);
                if (Number.isFinite(centavos) && centavos > 0) return centavos;
            }
            return null;
        }
        if (modoImporte === "LIBRE" && inputImporteFactura && inputImporteFactura.value.trim()) {
            const api = window.CooperadoraImporteMonetario;
            if (api && typeof api.obtenerCentavos === "function") {
                const centavos = api.obtenerCentavos(inputImporteFactura);
                if (centavos !== null && centavos > 0) return centavos;
            }
        }
        return null;
    }

    function precargarImporteOperacion(forzarSiNoEditado) {
        if (!inputImporteOperacion) return;
        if (!forzarSiNoEditado && inputImporteOperacion.value.trim()) return;
        if (forzarSiNoEditado && importeEditadoPorUsuario) return;
        const centavos = obtenerCentavosSugeridos();
        if (centavos === null) return;
        const api = window.CooperadoraImporteMonetario;
        if (api && typeof api.establecerCentavos === "function") {
            api.establecerCentavos(inputImporteOperacion, centavos);
        } else {
            const pesos = Math.floor(centavos / 100);
            const dec = String(centavos % 100).padStart(2, "0");
            inputImporteOperacion.value = pesos.toLocaleString("es-AR") + "," + dec;
        }
    }

    function actualizarBloquePago(sugerirValores) {
        const visible = pagoObligatorio || (selectorPago && selectorPago.value === "True");
        gruposPago.forEach(function (grupo) {
            grupo.hidden = !visible;
            grupo.querySelectorAll("input, select").forEach(function (campo) {
                campo.disabled = !visible;
                campo.required = visible && !(documentoActual && campo === inputArchivo);
            });
        });
        if (sugerirValores && visible) {
            if (inputFecha && fechaHoy && !inputFecha.value) {
                inputFecha.value = fechaHoy;
            }
            precargarImporteOperacion(false);
        }
    }

    if (checkMismoCorreo) {
        checkMismoCorreo.addEventListener("change", actualizarCorreoFactura);
        actualizarCorreoFactura();
    }

    if (selectorPago) {
        selectorPago.addEventListener("change", function () {
            actualizarBloquePago(true);
        });
    }

    if (selectCategoria) {
        selectCategoria.addEventListener("change", function () {
            precargarImporteOperacion(true);
        });
    }

    if (inputImporteFactura) {
        inputImporteFactura.addEventListener("blur", function () {
            precargarImporteOperacion(true);
        });
    }

    actualizarBloquePago(pagoObligatorio);

    if (inputArchivo) {
        inputArchivo.addEventListener("invalid", function (evento) {
            const api = selectorArchivo && selectorArchivo._selectorComprobante;
            if (!api) return;
            evento.preventDefault();
            api.setError("Adjuntá el comprobante del pago declarado.");
            if (!inputArchivo.form || inputArchivo.form.querySelector(":invalid") === inputArchivo) {
                api.focusControl();
            }
        });
    }
})();
