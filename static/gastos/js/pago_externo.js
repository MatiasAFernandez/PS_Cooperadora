(() => {
  "use strict";

  const root = document.querySelector(".registro-pago");
  if (!root) return;

  const form = root.querySelector("form[data-pago-form]");
  const modo = form?.dataset.mode || "alta";

  const $ = (id) => document.getElementById(id);
  const brutoInput = $("id_monto_bruto");
  const retencionInput = $("id_monto_retencion_atp");
  const fechaInput = $("id_fecha_pago");
  const netoInput = $("rp-neto");
  const errores = $("rp-errores");
  const avisoAtp = $("rp-aviso-atp");
  const selectores = {
    banco: $("rp-banco-selector"),
    atp: $("rp-atp-selector"),
  };

  const estado = {
    banco: null,
    bancoError: "",
    atp: null,
    atpError: "",
    sugerencia: null,
    baseEditada: false,
  };

  const importeApi = window.CooperadoraImporteMonetario || null;

  const baseInput = $("rp-base");
  if (importeApi) {
    if (brutoInput) importeApi.vincularCampoImporte(brutoInput, { permitirCero: false });
    if (retencionInput) importeApi.vincularCampoImporte(retencionInput, { permitirCero: true });
    if (baseInput) importeApi.vincularCampoImporte(baseInput, { permitirCero: false });
  }

  function leerCentavosCampo(input, permitirCero = true) {
    if (!input || !importeApi) return null;
    return importeApi.obtenerCentavos(input, { permitirCero });
  }

  function establecerCentavosCampo(input, centavos) {
    if (!input || !importeApi) return;
    importeApi.establecerCentavos(input, centavos);
  }

  const baseImponibleCentavos =
    (importeApi && importeApi.parsearACentavos(form?.dataset.baseImponible, { permitirCero: true })) ||
    0;

  function formatMoneyEsAR(centavos) {
    if (!importeApi || centavos === null || !Number.isSafeInteger(centavos)) return "";
    return importeApi.formatearCentavosEsAR(centavos);
  }

  function money(centavos) {
    return centavos === null || !Number.isSafeInteger(centavos) ? "—" : `$ ${formatMoneyEsAR(centavos)}`;
  }

  function canonicoCentavos(centavos, fallbackRaw) {
    if (!importeApi || centavos === null || !Number.isSafeInteger(centavos)) {
      return String(fallbackRaw ?? "");
    }
    return importeApi.centavosACanonico(centavos);
  }

  function fechaLegible(valor) {
    if (!valor) return "—";
    const partes = String(valor).split("-");
    return partes.length === 3 ? `${partes[2]}/${partes[1]}/${partes[0]}` : valor;
  }

  function setEstadoDocumento(kind, texto, esError) {
    const api = selectores[kind]?._selectorComprobante;
    if (!api) return;
    if (esError && texto) api.setError(texto);
    else api.clearError();
  }

  function limpiarSelector(kind, restaurarFocoEl) {
    const selectorEl = selectores[kind];
    if (selectorEl?._selectorComprobante?.getFile?.()) {
      selectorEl.querySelector("[data-sc-quitar]")?.click();
      if (restaurarFocoEl && document.activeElement !== restaurarFocoEl) {
        try {
          restaurarFocoEl.focus({ preventScroll: true });
        } catch (e) {
          restaurarFocoEl.focus();
        }
      }
      return;
    }
    setEstadoDocumento(kind, "", false);
    estado[kind] = null;
    estado[`${kind}Error`] = "";
  }

  function actualizarResumen() {
    if (modo !== "alta" && modo !== "rectificacion") return;
    const bruto = leerCentavosCampo(brutoInput, false);
    const retencion = leerCentavosCampo(retencionInput, true);

    const inlineError = $("rp-retencion-inline-error");
    let neto = null;
    if (bruto !== null && retencion !== null) {
      if (retencion >= bruto) {
        if (inlineError) {
          inlineError.hidden = false;
          inlineError.textContent = "La retención debe ser menor que el monto bruto.";
          inlineError.dataset.errorTipo = "logico";
        }
        if (retencionInput) {
          retencionInput.setAttribute("aria-invalid", "true");
          retencionInput.setAttribute("aria-describedby", "rp-retencion-inline-error");
        }
        neto = null;
      } else {
        if (inlineError && inlineError.dataset.errorTipo !== "formato") {
          inlineError.hidden = true;
          inlineError.textContent = "";
          delete inlineError.dataset.errorTipo;
          if (retencionInput) retencionInput.removeAttribute("aria-invalid");
        }
        neto = bruto - retencion;
      }
    } else {
      if (inlineError && inlineError.dataset.errorTipo === "logico") {
        inlineError.hidden = true;
        inlineError.textContent = "";
        delete inlineError.dataset.errorTipo;
        if (retencionInput) retencionInput.removeAttribute("aria-invalid");
      }
    }

    if (netoInput) {
      netoInput.value = neto === null ? "—" : money(neto);
    }
    const sum = (id, valor) => {
      const nodo = $(id);
      if (nodo) nodo.textContent = valor;
    };
    const sumBadge = (id, clase, texto) => {
      const nodo = $(id);
      if (!nodo) return;
      const badge = document.createElement("span");
      badge.className = `badge ${clase}`;
      badge.textContent = texto;
      nodo.replaceChildren(badge);
    };
    sum("rp-sum-fecha", fechaLegible(fechaInput?.value));
    sum("rp-sum-bruto", money(bruto));
    sum("rp-sum-retencion", money(retencion));
    sum("rp-sum-neto", neto === null ? "—" : money(neto));
    if (estado.banco) {
      sumBadge("rp-sum-banco", "badge-success", "Seleccionado");
    } else {
      sumBadge("rp-sum-banco", "badge-warning", "Falta adjuntar");
    }

    const cardAtp = $("rp-atp-card");
    const refAtpInput = $("id_referencia_atp");
    const atpFileInput = $("id_constancia_atp");
    const pendienteAtp = $("rp-atp-pending");
    const atpErrorActions = $("rp-atp-error-actions");

    if (cardAtp) {
      cardAtp.removeAttribute("data-oculto-inicial");
      const tieneErrorAtpServidor = Boolean(
        cardAtp.querySelector?.(
          '[data-field-error="constancia_atp"]:not([hidden]), [data-field-error="referencia_atp"]:not([hidden])'
        )
      );

      if (retencion === null) {
        cardAtp.hidden = !tieneErrorAtpServidor;
        if (refAtpInput) refAtpInput.disabled = !tieneErrorAtpServidor;
        if (atpFileInput) atpFileInput.disabled = !tieneErrorAtpServidor;
        if (atpErrorActions) atpErrorActions.hidden = true;
        sum("rp-sum-atp", "Por definir");
      } else if (retencion === 0) {
        if (!tieneErrorAtpServidor) {
          estado.atpError = "";
          setEstadoDocumento("atp", "", false);
        }
        cardAtp.hidden = !tieneErrorAtpServidor;
        if (refAtpInput) refAtpInput.disabled = !tieneErrorAtpServidor;
        if (atpFileInput) atpFileInput.disabled = !tieneErrorAtpServidor;
        if (atpErrorActions) atpErrorActions.hidden = true;
        sum("rp-sum-atp", "No aplica");
      } else {
        cardAtp.hidden = false;
        if (refAtpInput) refAtpInput.disabled = false;
        if (atpFileInput) atpFileInput.disabled = false;
        const adjunta = Boolean(estado.atp);
        if (pendienteAtp) pendienteAtp.hidden = adjunta;
        if (atpErrorActions) atpErrorActions.hidden = !estado.atpError;
        if (adjunta) {
          sumBadge("rp-sum-atp", "badge-success", "Seleccionada");
        } else {
          sumBadge("rp-sum-atp", "badge-warning", "Pendiente de aporte");
        }
      }
    }

    const respaldoSelect = $("id_referencia_documental");
    if (!respaldoSelect || !respaldoSelect.options || respaldoSelect.options.length === 0) {
      sumBadge("rp-sum-respaldo", "badge-warning", "Falta cargar");
    } else {
      const idx = respaldoSelect.selectedIndex >= 0 ? respaldoSelect.selectedIndex : 0;
      const opt = respaldoSelect.options[idx];
      const texto = opt ? opt.text : "";
      const sumEl = $("rp-sum-respaldo");
      if (sumEl) sumEl.textContent = texto;
    }

    if (avisoAtp) {
      const aplica = bruto !== null && baseImponibleCentavos > 0 && bruto >= baseImponibleCentavos;
      avisoAtp.hidden = !aplica;
    }
  }

  function invalidarSugerencia() {
    estado.sugerencia = null;
    const usar = $("rp-use");
    const resultado = $("rp-rate-result");
    if (usar) usar.hidden = true;
    if (resultado) {
      resultado.textContent = "";
      resultado.className = "rp-calc-feedback";
      resultado.hidden = true;
    }
  }

  function calcularPorcentaje() {
    const base = leerCentavosCampo(baseInput, false);
    const tasaRaw = String($("rp-rate")?.value || "").trim().replace(",", ".");
    const resultado = $("rp-rate-result");
    const usar = $("rp-use");
    if (base === null || base <= 0 || !/^\d{1,3}(?:\.\d{1,4})?$/.test(tasaRaw)) {
      if (resultado) {
        resultado.className = "rp-calc-feedback rp-calc-warning";
        resultado.textContent = "Revisá la base y el porcentaje (0 a 100, hasta cuatro decimales).";
        resultado.hidden = false;
      }
      if (usar) usar.hidden = true;
      estado.sugerencia = null;
      return;
    }
    const [entero, decimales = ""] = tasaRaw.split(".");
    const tasaEscalada = BigInt(entero) * 10000n + BigInt(decimales.padEnd(4, "0"));
    if (tasaEscalada > 1000000n) {
      if (resultado) {
        resultado.className = "rp-calc-feedback rp-calc-warning";
        resultado.textContent = "El porcentaje debe estar entre 0 y 100.";
        resultado.hidden = false;
      }
      if (usar) usar.hidden = true;
      estado.sugerencia = null;
      return;
    }
    const sugerencia = Number((BigInt(base) * tasaEscalada + 500000n) / 1000000n);
    estado.sugerencia = sugerencia;
    if (resultado) {
      resultado.className = "rp-calc-feedback rp-calc-success";
      const importeEl = document.createElement("strong");
      importeEl.textContent = money(sugerencia);
      resultado.replaceChildren(
        document.createTextNode("Sugerencia aritmética: "),
        importeEl,
        document.createTextNode(". Confirmá que coincida con ATP.")
      );
      resultado.hidden = false;
    }
    if (usar) usar.hidden = false;
  }

  function vincularSelector(kind) {
    const selectorEl = selectores[kind];
    if (!selectorEl) return;
    selectorEl.addEventListener("selector-comprobante:change", (evento) => {
      const file = evento.detail?.file || null;
      const errorArchivo = evento.detail?.error || "";
      estado[kind] = file
        ? { nombre: file.name, tamano: file.size, file }
        : null;
      estado[`${kind}Error`] = errorArchivo;
      actualizarResumen();
      sincronizarAvisoAlCorregir(kind);
    });
    const archivoActual = selectorEl._selectorComprobante?.getFile?.() || null;
    if (archivoActual) {
      estado[kind] = {
        nombre: archivoActual.name,
        tamano: archivoActual.size,
        file: archivoActual,
      };
    }
  }

  vincularSelector("banco");
  vincularSelector("atp");

  if (brutoInput) {
    brutoInput.addEventListener("input", () => {
      if (modo === "alta") {
        const inlineError = $("rp-bruto-inline-error");
        if (inlineError && !inlineError.hidden) {
          inlineError.hidden = true;
          inlineError.textContent = "";
          brutoInput.removeAttribute("aria-invalid");
        }
      }
      if (!estado.baseEditada && baseInput) {
        const brutoCentavos = leerCentavosCampo(brutoInput, false);
        if (brutoCentavos !== null) {
          establecerCentavosCampo(baseInput, brutoCentavos);
        } else {
          baseInput.value = brutoInput.value;
        }
      }
      invalidarSugerencia();
      actualizarResumen();
      sincronizarAvisoAlCorregir("atp");
    });
    brutoInput.addEventListener("blur", () => {
      const raw = brutoInput.value.trim();
      const inlineError = $("rp-bruto-inline-error");
      if (raw) {
        const centavos = leerCentavosCampo(brutoInput, false);
        if (centavos !== null && centavos > 0) {
          if (inlineError) {
            inlineError.hidden = true;
            inlineError.textContent = "";
          }
          brutoInput.removeAttribute("aria-invalid");
        } else if (modo === "alta") {
          if (inlineError) {
            inlineError.hidden = false;
            inlineError.textContent = "Formato no válido. Ingresá un importe en pesos (ej.: 150.000,00).";
          }
          brutoInput.setAttribute("aria-invalid", "true");
          brutoInput.setAttribute("aria-describedby", "rp-bruto-inline-error");
        }
      } else {
        if (inlineError) {
          inlineError.hidden = true;
          inlineError.textContent = "";
        }
        brutoInput.removeAttribute("aria-invalid");
      }
      actualizarResumen();
    });
  }

  if (retencionInput) {
    retencionInput.addEventListener("input", () => {
      if (modo === "alta") {
        const inlineError = $("rp-retencion-inline-error");
        if (inlineError && inlineError.dataset.errorTipo === "formato") {
          inlineError.hidden = true;
          inlineError.textContent = "";
          delete inlineError.dataset.errorTipo;
          retencionInput.removeAttribute("aria-invalid");
        }
      }
      invalidarSugerencia();
      actualizarResumen();
      sincronizarAvisoAlCorregir("atp");
    });
    retencionInput.addEventListener("blur", () => {
      const raw = retencionInput.value.trim();
      const inlineError = $("rp-retencion-inline-error");
      if (raw) {
        const centavos = leerCentavosCampo(retencionInput, true);
        if (centavos !== null && centavos >= 0) {
          if (inlineError && inlineError.dataset.errorTipo === "formato") {
            inlineError.hidden = true;
            inlineError.textContent = "";
            delete inlineError.dataset.errorTipo;
            retencionInput.removeAttribute("aria-invalid");
          }
        } else if (modo === "alta") {
          if (inlineError) {
            inlineError.hidden = false;
            inlineError.textContent = "Formato no válido. Ingresá un importe en pesos (ej.: 3.500,00 o 0).";
            inlineError.dataset.errorTipo = "formato";
          }
          retencionInput.setAttribute("aria-invalid", "true");
          retencionInput.setAttribute("aria-describedby", "rp-retencion-inline-error");
        }
      } else {
        if (inlineError && inlineError.dataset.errorTipo === "formato") {
          inlineError.hidden = true;
          inlineError.textContent = "";
          delete inlineError.dataset.errorTipo;
          retencionInput.removeAttribute("aria-invalid");
        }
      }
      actualizarResumen();
    });
  }

  if (fechaInput) {
    const alCambiarFecha = () => {
      actualizarResumen();
      sincronizarAvisoAlCorregir("fecha_pago");
    };
    fechaInput.addEventListener("input", alCambiarFecha);
    fechaInput.addEventListener("change", alCambiarFecha);
  }

  const respaldoSelect = $("id_referencia_documental");
  if (respaldoSelect) {
    respaldoSelect.addEventListener("change", actualizarResumen);
  }

  if (baseInput) {
    baseInput.addEventListener("input", () => {
      estado.baseEditada = true;
      invalidarSugerencia();
    });
  }

  const rateInput = $("rp-rate");
  if (rateInput) rateInput.addEventListener("input", invalidarSugerencia);

  const calc = $("rp-calc");
  if (calc) calc.addEventListener("click", calcularPorcentaje);

  const usar = $("rp-use");
  if (usar) {
    usar.addEventListener("click", () => {
      if (estado.sugerencia === null || !retencionInput) return;
      establecerCentavosCampo(retencionInput, estado.sugerencia);
      invalidarSugerencia();
      actualizarResumen();
      sincronizarAvisoAlCorregir("atp");
    });
  }

  const continuarSinPdfBtn = $("rp-atp-continuar-sin-pdf");
  if (continuarSinPdfBtn) {
    continuarSinPdfBtn.addEventListener("click", () => {
      estado.atpError = "";
      limpiarSelector("atp", $("rp-atp-label") || $("id_constancia_atp"));
      actualizarResumen();
      sincronizarAvisoAlCorregir("atp");
    });
  }

  const refAtpInputListener = $("id_referencia_atp");
  if (refAtpInputListener) {
    refAtpInputListener.addEventListener("input", () => {
      sincronizarAvisoAlCorregir("referencia_atp");
      actualizarResumen();
    });
  }

  function validarAlta() {
    const problemas = [];
    const marcar = (id, mensaje) => problemas.push({ id, mensaje });
    if (!fechaInput?.value) marcar("id_fecha_pago", "Indicá la fecha del pago.");
    const bruto = leerCentavosCampo(brutoInput, false);
    const retencion = leerCentavosCampo(retencionInput, true);
    if (bruto === null || bruto <= 0) {
      marcar("id_monto_bruto", "Ingresá un bruto positivo, con hasta dos decimales.");
    }
    if (retencion === null || retencion < 0 || (bruto !== null && retencion >= bruto)) {
      marcar("id_monto_retencion_atp", "La retención debe ser menor que el monto bruto.");
    }
    if (!estado.banco) {
      marcar(
        "id_comprobante_bancario",
        estado.bancoError || "Seleccioná el comprobante bancario (PDF o imagen)."
      );
    }
    if (retencion !== null && retencion > 0 && estado.atpError) {
      marcar("id_constancia_atp", estado.atpError);
    }
    return problemas;
  }

  function validarBasica() {
    const problemas = [];
    const marcar = (id, mensaje) => problemas.push({ id, mensaje });
    if (!fechaInput?.value) marcar("id_fecha_pago", "Indicá la fecha del pago.");
    const bruto = leerCentavosCampo(brutoInput, false);
    const retencion = leerCentavosCampo(retencionInput, true);
    if (bruto === null || bruto <= 0) marcar("id_monto_bruto", "Ingresá un bruto positivo.");
    if (retencion === null || retencion < 0 || (bruto !== null && retencion >= bruto)) {
      marcar("id_monto_retencion_atp", "La retención debe ser menor que el bruto.");
    }
    const refAtp = $("id_referencia_atp");
    if (retencion === 0 && refAtp && refAtp.value.trim()) {
      marcar(
        "id_referencia_atp",
        "Con retención cero no corresponde informar una referencia ATP."
      );
    }
    const motivo = $("id_motivo");
    if (motivo && !motivo.value.trim()) marcar("id_motivo", "El motivo es obligatorio.");
    return problemas;
  }

  let submitInvalidoOcurrido = Boolean(
    modo === "alta" && form?.dataset.hasServerErrors === "true"
  );

  function actualizarAvisoSubmit(problemas) {
    if (modo !== "alta") return;
    const aviso = $("rp-submit-error-notice");
    if (!aviso) return;
    if (!problemas || !problemas.length) {
      aviso.hidden = true;
      aviso.textContent = "";
      return;
    }
    aviso.hidden = false;
    aviso.textContent = problemas.length === 1
      ? `Falta revisar: ${problemas[0].mensaje}`
      : `Revisá los ${problemas.length} campos observados antes de registrar el pago.`;
  }

  function obtenerErroresActuales() {
    if (modo !== "alta") return [];
    const problemasCliente = validarAlta();

    const problemasServidor = [];
    const serverErrorEls = form.querySelectorAll(
      ".rp-error:not(#rp-errores):not(#rp-submit-error-notice):not(#rp-aviso-respaldo-faltante):not([hidden])"
    );
    serverErrorEls.forEach((errEl) => {
      const container = errEl.parentElement;
      const input = container?.querySelector?.("input, select, textarea");
      const txt = errEl.textContent.trim();
      if (input && txt) {
        if (!problemasCliente.some((p) => p.id === input.id)) {
          problemasServidor.push({ id: input.id, mensaje: txt });
        }
      }
    });

    return [...problemasCliente, ...problemasServidor];
  }

  function sincronizarAvisoAlCorregir(campo) {
    if (modo !== "alta" || !submitInvalidoOcurrido) return;

    if (campo === "fecha_pago" && fechaInput?.value) {
      fechaInput.removeAttribute("aria-invalid");
      const errEl = fechaInput.closest?.("div")?.querySelector?.(".rp-error:not(#rp-errores)");
      if (errEl) errEl.hidden = true;
    }

    if (campo === "banco" && estado.banco) {
      setEstadoDocumento("banco", "", false);
      const input = $("id_comprobante_bancario");
      if (input) input.removeAttribute("aria-invalid");
      const errEl = selectores.banco?.parentElement?.querySelector?.(
        ".rp-error:not(#rp-errores):not(#rp-banco-status)"
      );
      if (errEl) errEl.hidden = true;
    }

    if (campo === "atp") {
      const retencion = leerCentavosCampo(retencionInput, true);
      if (!estado.atpError || retencion === 0) {
        setEstadoDocumento("atp", "", false);
        const input = $("id_constancia_atp");
        if (input) input.removeAttribute("aria-invalid");
        const errEl = $("rp-atp-card")?.querySelector?.('[data-field-error="constancia_atp"]');
        if (errEl) errEl.hidden = true;
      }
      if (retencion !== null && retencion > 0) {
        const refErrEl = $("rp-atp-card")?.querySelector?.('[data-field-error="referencia_atp"]');
        if (refErrEl) refErrEl.hidden = true;
        const refInput = $("id_referencia_atp");
        if (refInput) refInput.removeAttribute("aria-invalid");
      }
    }

    if (campo === "referencia_atp") {
      const refInput = $("id_referencia_atp");
      const retencion = leerCentavosCampo(retencionInput, true);
      if ((refInput && !refInput.value.trim()) || (retencion !== null && retencion > 0)) {
        if (refInput) refInput.removeAttribute("aria-invalid");
        const refErrEl = $("rp-atp-card")?.querySelector?.('[data-field-error="referencia_atp"]');
        if (refErrEl) refErrEl.hidden = true;
      }
    }

    if (errores && !errores.hidden) {
      const items = errores.querySelectorAll?.("li") || [];
      items.forEach((item) => {
        const link = item.querySelector("a");
        const href = link?.getAttribute("href");
        if (
          (campo === "fecha_pago" && href === "#id_fecha_pago" && fechaInput?.value) ||
          (campo === "banco" && href === "#id_comprobante_bancario" && estado.banco) ||
          (campo === "atp" && href === "#id_constancia_atp" && !estado.atpError) ||
          (campo === "referencia_atp" && href === "#id_referencia_atp")
        ) {
          item.remove();
        }
      });
      if ((errores.querySelectorAll?.("li") || []).length === 0) {
        errores.hidden = true;
        errores.replaceChildren();
      }
    }

    const problemas = obtenerErroresActuales();
    actualizarAvisoSubmit(problemas);
  }

  function enfocarYDesplazarPrimerError(primerElemento) {
    if (!primerElemento) return;
    const parentDetails = primerElemento.closest("details");
    if (parentDetails && !parentDetails.open) {
      parentDetails.open = true;
    }
    const prefersReducedMotion = window.matchMedia("(prefers-reduced-motion: reduce)").matches;

    let elementoScroll = primerElemento;
    let elementoFoco = primerElemento;

    if (
      primerElemento.classList?.contains("rp-file-input") ||
      primerElemento.type === "file" ||
      primerElemento.id === "id_comprobante_bancario" ||
      primerElemento.id === "id_constancia_atp"
    ) {
      const dropzone =
        primerElemento.closest(".sc-dropzone") ||
        (primerElemento.id === "id_comprobante_bancario"
          ? $("rp-banco-drop")
          : $("rp-atp-drop"));
      if (dropzone) {
        elementoScroll = dropzone;
        const labelBtn = dropzone.querySelector(
          `label[for="${primerElemento.id}"], [data-sc-trigger], button`
        );
        if (labelBtn) {
          elementoFoco = labelBtn;
        }
      }
    }

    elementoScroll.scrollIntoView({
      behavior: prefersReducedMotion ? "auto" : "smooth",
      block: "center",
    });
    try {
      elementoFoco.focus({ preventScroll: true });
    } catch (e) {
      if (typeof elementoFoco.focus === "function") elementoFoco.focus();
    }
  }

  function mostrarProblemas(problemas) {
    if (!errores) return;
    errores.replaceChildren();
    if (!problemas.length) {
      errores.hidden = true;
      actualizarAvisoSubmit([]);
      return;
    }
    errores.hidden = false;
    const titulo = document.createElement("p");
    titulo.textContent = "Revisá estos datos antes de continuar:";
    const lista = document.createElement("ul");
    problemas.forEach(({ id, mensaje }) => {
      const item = document.createElement("li");
      const enlace = document.createElement("a");
      enlace.href = `#${id}`;
      enlace.textContent = mensaje;
      item.append(enlace);
      lista.append(item);
      const campo = document.getElementById(id);
      if (campo) campo.setAttribute("aria-invalid", "true");
    });
    errores.append(titulo, lista);
    actualizarAvisoSubmit(problemas);
    const primero = document.getElementById(problemas[0].id) || errores;
    enfocarYDesplazarPrimerError(primero);
  }

  if (form && modo === "alta") {
    form.addEventListener("invalid", (e) => {
      const target = e.target;
      if (!target) return;
      actualizarAvisoSubmit([{ id: target.id, mensaje: target.validationMessage || "Revisá este campo." }]);
      enfocarYDesplazarPrimerError(target);
    }, true);
  }

  if (form && (modo === "alta" || modo === "rectificacion" || modo === "atp")) {
    form.addEventListener("submit", (event) => {
      form.querySelectorAll("[aria-invalid]").forEach((nodo) => nodo.removeAttribute("aria-invalid"));
      const problemas = modo === "atp" ? validarAtp() : modo === "alta" ? validarAlta() : validarBasica();
      if (problemas.length) {
        event.preventDefault();
        submitInvalidoOcurrido = true;
        if (modo === "alta") {
          if (!estado.banco) {
            setEstadoDocumento(
              "banco",
              estado.bancoError || "Seleccioná el comprobante bancario (PDF o imagen).",
              true
            );
          }
          const retencion = leerCentavosCampo(retencionInput, true);
          if (retencion !== null && retencion > 0 && estado.atpError) {
            setEstadoDocumento("atp", estado.atpError, true);
          }
        } else if (modo === "atp") {
          if (!estado.atp) {
            setEstadoDocumento("atp", "Seleccioná el PDF de la constancia ATP.", true);
          }
        }
        mostrarProblemas(problemas);
        return;
      }
      submitInvalidoOcurrido = false;
      mostrarProblemas([]);

      if (modo === "alta") {
        const retencion = leerCentavosCampo(retencionInput, true);
        if (!retencion || retencion === 0) {
          const atpRef = $("id_referencia_atp");
          if (atpRef) atpRef.disabled = true;
          const atpFile = $("id_constancia_atp");
          if (atpFile) atpFile.disabled = true;
        }
      }

      if (brutoInput) {
        const brutoCentavos = leerCentavosCampo(brutoInput, false);
        brutoInput.value = canonicoCentavos(brutoCentavos, brutoInput.value);
      }
      if (retencionInput) {
        const retCentavos = leerCentavosCampo(retencionInput, true);
        retencionInput.value = canonicoCentavos(retCentavos, retencionInput.value);
      }
      const boton = form.querySelector('button[type="submit"]');
      if (boton) setTimeout(() => { boton.disabled = true; }, 0);
    });
  }

  function validarAtp() {
    const problemas = [];
    if (!estado.atp) {
      problemas.push({ id: "id_constancia_atp", mensaje: "Seleccioná el PDF de la constancia ATP." });
    }
    const motivo = $("id_motivo");
    if (motivo && !motivo.value.trim()) {
      problemas.push({ id: "id_motivo", mensaje: "El motivo del aporte es obligatorio." });
    }
    return problemas;
  }

  // Foco/scroll ante errores devueltos por el servidor (POST) en alta; no enfocar en GET normal
  if (modo === "alta" && form?.dataset.hasServerErrors === "true") {
    const errorContainers = form.querySelectorAll(".rp-error:not(#rp-errores):not(#rp-submit-error-notice):not([hidden])");
    let primerCampo = null;
    const fallosServidor = [];
    errorContainers.forEach((errEl) => {
      const container = errEl.parentElement;
      const input = container?.querySelector?.("input, select, textarea");
      const txt = errEl.textContent.trim();
      if (input && !primerCampo) primerCampo = input;
      if (input && txt) fallosServidor.push({ id: input.id, mensaje: txt });
    });
    if (!primerCampo) primerCampo = $("rp-errores");
    if (primerCampo) {
      enfocarYDesplazarPrimerError(primerCampo);
    }
    if (fallosServidor.length) {
      actualizarAvisoSubmit(fallosServidor);
    }
  }

  actualizarResumen();
})();