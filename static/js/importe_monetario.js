/**
 * Componente compartido de edición y normalización de importes monetarios (ARS).
 *
 * - Agrupa miles en vivo durante ediciones conocidas (punto de miles, coma decimal).
 * - Preserva la posición lógica del cursor al insertar, borrar o reemplazar dígitos
 *   y al usar Backspace/Delete junto a separadores automáticos.
 * - Distingue separadores generados por el propio componente de texto externo pegado,
 *   ambiguo o malformado (por ejemplo "1.234", "1,234", "12,345", "1.2.3"), sin
 *   reinterpretar, truncar ni redondear silenciosamente.
 * - Opera íntegramente con cadenas y centavos enteros seguros (sin aritmética float).
 * - Activación explícita por campo mediante `data-importe-monetario`.
 */
(function (root, factory) {
  const api = factory();
  if (typeof module === "object" && module.exports) {
    module.exports = api;
  }
  if (root && typeof root === "object") {
    root.CooperadoraImporteMonetario = api;
  }
  if (typeof document !== "undefined") {
    if (document.readyState === "loading") {
      document.addEventListener("DOMContentLoaded", function () {
        api.inicializarImportesMonetarios(document);
      });
    } else {
      api.inicializarImportesMonetarios(document);
    }
  }
})(typeof globalThis !== "undefined" ? globalThis : this, function () {
  "use strict";

  const MAX_ENTEROS_DEFECTO = 10; // Decimal(12, 2) => 9.999.999.999,99

  // Gramática estricta equivalente 1:1 a gastos.forms_pagos.normalizar_importe_monetario.
  const RE_ASCII_SIN_SEPARADORES = /^[+-]?\d+(?:\.\d{1,2})?$/;
  const RE_ASCII_CON_MILES = /^[+-]?\d{1,3}(?:,\d{3})+\.\d{1,2}$/;
  const RE_ASCII_SOLO_MILES = /^[+-]?\d{1,3}(?:,\d{3}){2,}$/;
  const RE_ES_AR_SIN_MILES = /^[+-]?\d+,\d{1,2}$/;
  const RE_ES_AR_CON_MILES = /^[+-]?\d{1,3}(?:\.\d{3})+,\d{1,2}$/;
  const RE_ES_AR_SOLO_MILES = /^[+-]?\d{1,3}(?:\.\d{3}){2,}$/;

  const RE_SOLO_DIGITOS_Y_COMA = /^\d+(?:,\d{0,2})?$/;
  const RE_ES_AR_EDITABLE = /^\d{1,3}(?:\.\d{3})+,\d{0,2}$/;
  const RE_CARACTERES_GESTIONADOS = /^[0-9.,]*$/;
  const RE_EXCESO_DECIMALES_EXPLICITO =
    /^(?:\+?\d{1,3}(?:\.\d{3})+,\d{3,}|\+?\d{1,3}(?:,\d{3})+\.\d{3,}|\+?\d{4,}[.,]\d{3,}|\+?\d+[.,]\d{4,})$/;

  const controladoresPorInput = new WeakMap();

  function formatearEnteroConMiles(digitos) {
    if (!digitos) return "";
    return String(digitos).replace(/\B(?=(\d{3})+(?!\d))/g, ".");
  }

  function quitarCerosIzquierda(digitos) {
    const limpio = String(digitos || "").replace(/^0+/, "");
    return limpio === "" ? "0" : limpio;
  }

  function formatearCentavosEsAR(centavos) {
    if (!Number.isSafeInteger(centavos)) return "";
    const negativo = centavos < 0;
    const abs = Math.abs(centavos);
    const enteros = String(Math.floor(abs / 100));
    const decimales = String(abs % 100).padStart(2, "0");
    return (negativo ? "-" : "") + formatearEnteroConMiles(enteros) + "," + decimales;
  }

  function centavosACanonico(centavos) {
    if (!Number.isSafeInteger(centavos)) return "";
    const negativo = centavos < 0;
    const abs = Math.abs(centavos);
    const enteros = String(Math.floor(abs / 100));
    const decimales = String(abs % 100).padStart(2, "0");
    return (negativo ? "-" : "") + enteros + "." + decimales;
  }

  function normalizarOpciones(input, opciones) {
    const opts = opciones || {};
    const dataset = input && input.dataset ? input.dataset : {};
    let permitirCero = false;
    if (typeof opts.permitirCero === "boolean") {
      permitirCero = opts.permitirCero;
    } else if (dataset.importePermitirCero === "true") {
      permitirCero = true;
    }
    let maxEnteros = MAX_ENTEROS_DEFECTO;
    if (Number.isInteger(opts.maxEnteros) && opts.maxEnteros > 0) {
      maxEnteros = opts.maxEnteros;
    } else if (dataset.importeMaxEnteros) {
      const parsed = Number.parseInt(dataset.importeMaxEnteros, 10);
      if (Number.isInteger(parsed) && parsed > 0 && parsed <= 13) {
        maxEnteros = parsed;
      }
    }
    const inlineErrorId =
      typeof opts.inlineErrorId === "string"
        ? opts.inlineErrorId
        : dataset.importeInlineError || "";
    return { permitirCero, maxEnteros, inlineErrorId };
  }

  function construirResultadoDesdePartes(enteroRaw, decRaw, opciones) {
    const permitirCero = Boolean(opciones && opciones.permitirCero);
    const maxEnteros =
      opciones && Number.isInteger(opciones.maxEnteros) && opciones.maxEnteros > 0
        ? opciones.maxEnteros
        : MAX_ENTEROS_DEFECTO;

    if (!enteroRaw || !/^\d+$/.test(enteroRaw)) {
      return {
        valido: false,
        vacio: false,
        codigo: "invalido",
        entero: "",
        decimales: "",
        centavos: null,
        canonico: "",
        formateado: "",
      };
    }

    const decStr = decRaw || "";
    if (decStr && !/^\d+$/.test(decStr)) {
      return {
        valido: false,
        vacio: false,
        codigo: "invalido",
        entero: "",
        decimales: "",
        centavos: null,
        canonico: "",
        formateado: "",
      };
    }

    if (decStr.length > 2) {
      return {
        valido: false,
        vacio: false,
        codigo: "exceso_decimales",
        entero: quitarCerosIzquierda(enteroRaw),
        decimales: decStr,
        centavos: null,
        canonico: "",
        formateado: "",
      };
    }

    const entero = quitarCerosIzquierda(enteroRaw);
    const decimales = decStr.padEnd(2, "0");

    if (entero.length > maxEnteros) {
      return {
        valido: false,
        vacio: false,
        codigo: "excede_maximo",
        entero,
        decimales,
        centavos: null,
        canonico: "",
        formateado: "",
      };
    }

    const centavos = Number(entero) * 100 + Number(decimales);
    const formateado = formatearEnteroConMiles(entero) + "," + decimales;
    const canonico = entero + "." + decimales;

    if (!permitirCero && centavos <= 0) {
      return {
        valido: false,
        vacio: false,
        codigo: "no_positivo",
        entero,
        decimales,
        centavos: 0,
        canonico,
        formateado,
      };
    }

    return {
      valido: true,
      vacio: false,
      codigo: "ok",
      entero,
      decimales,
      centavos,
      canonico,
      formateado,
    };
  }

  function parsearImporteEstricto(raw, opciones) {
    if (raw === null || raw === undefined) {
      return {
        valido: false,
        vacio: true,
        codigo: "vacio",
        entero: "",
        decimales: "",
        centavos: null,
        canonico: "",
        formateado: "",
      };
    }

    const texto = String(raw).trim();
    if (!texto) {
      return {
        valido: false,
        vacio: true,
        codigo: "vacio",
        entero: "",
        decimales: "",
        centavos: null,
        canonico: "",
        formateado: "",
      };
    }

    let sinPrefijo = texto;
    if (sinPrefijo.startsWith("$")) {
      sinPrefijo = sinPrefijo.slice(1).trim();
    }
    if (!sinPrefijo) {
      return {
        valido: false,
        vacio: false,
        codigo: "invalido",
        entero: "",
        decimales: "",
        centavos: null,
        canonico: "",
        formateado: "",
      };
    }

    if (sinPrefijo.startsWith("-")) {
      return {
        valido: false,
        vacio: false,
        codigo: "negativo",
        entero: "",
        decimales: "",
        centavos: null,
        canonico: "",
        formateado: "",
      };
    }

    let ascii = null;
    if (RE_ASCII_SIN_SEPARADORES.test(sinPrefijo)) {
      ascii = sinPrefijo;
    } else if (RE_ASCII_CON_MILES.test(sinPrefijo) || RE_ASCII_SOLO_MILES.test(sinPrefijo)) {
      ascii = sinPrefijo.replace(/,/g, "");
    } else if (RE_ES_AR_SIN_MILES.test(sinPrefijo)) {
      ascii = sinPrefijo.replace(",", ".");
    } else if (RE_ES_AR_CON_MILES.test(sinPrefijo) || RE_ES_AR_SOLO_MILES.test(sinPrefijo)) {
      ascii = sinPrefijo.replace(/\./g, "").replace(",", ".");
    }

    if (ascii === null) {
      const codigo = RE_EXCESO_DECIMALES_EXPLICITO.test(sinPrefijo)
        ? "exceso_decimales"
        : "ambiguo_o_invalido";
      return {
        valido: false,
        vacio: false,
        codigo,
        entero: "",
        decimales: "",
        centavos: null,
        canonico: "",
        formateado: "",
      };
    }

    if (ascii.startsWith("+")) {
      ascii = ascii.slice(1);
    }
    const partes = ascii.split(".");
    return construirResultadoDesdePartes(partes[0], partes[1] || "", opciones);
  }

  function parsearACentavos(raw, opciones) {
    const res = parsearImporteEstricto(raw, opciones);
    return res.valido ? res.centavos : null;
  }

  function contarCaracter(texto, caracter) {
    let total = 0;
    for (let i = 0; i < texto.length; i += 1) {
      if (texto[i] === caracter) total += 1;
    }
    return total;
  }

  function contarTokensAntes(texto, indiceCursor) {
    const limite = Math.max(0, Math.min(indiceCursor, texto.length));
    let tokens = 0;
    for (let i = 0; i < limite; i += 1) {
      const ch = texto[i];
      if ((ch >= "0" && ch <= "9") || ch === ",") {
        tokens += 1;
      }
    }
    return tokens;
  }

  function indiceDesdeTokens(texto, cantidadTokens) {
    if (cantidadTokens <= 0) return 0;
    let vistos = 0;
    for (let i = 0; i < texto.length; i += 1) {
      const ch = texto[i];
      if ((ch >= "0" && ch <= "9") || ch === ",") {
        vistos += 1;
        if (vistos === cantidadTokens) {
          return i + 1;
        }
      }
    }
    return texto.length;
  }

  function fijarCursorSeguro(input, posicion) {
    if (typeof input.setSelectionRange !== "function") return;
    const pos = Math.max(0, Math.min(posicion, input.value.length));
    try {
      input.setSelectionRange(pos, pos);
    } catch (_err) {
      // Algunos entornos o tipos de input no permiten setSelectionRange sin foco.
    }
  }

  function leerSeleccion(input) {
    const largo = input.value.length;
    const inicio = typeof input.selectionStart === "number" ? input.selectionStart : largo;
    const fin = typeof input.selectionEnd === "number" ? input.selectionEnd : inicio;
    return { inicio, fin };
  }

  function despacharInputSintetico(input) {
    if (typeof input.dispatchEvent !== "function") return;
    if (typeof Event === "function") {
      input.dispatchEvent(new Event("input", { bubbles: true }));
    }
  }

  function vincularCampoImporte(input, opciones) {
    if (!input) return null;
    const existente = controladoresPorInput.get(input);
    if (existente) {
      if (opciones) {
        existente.actualizarOpciones(opciones);
      }
      return existente;
    }

    let config = normalizarOpciones(input, opciones);
    const estado = {
      gestionado: false,
      ultimoValorGestionado: "",
      vieneDePegado: false,
      ignorandoInputInterno: false,
      componiendo: false,
      seleccionPrevia: null,
      excesoDecimalesEnEdicion: false,
    };

    function resolverErrorInline() {
      if (!config.inlineErrorId || typeof document === "undefined") return null;
      return document.getElementById(config.inlineErrorId);
    }

    function actualizarErrorInline(mostrarEnVacio) {
      const errorBox = resolverErrorInline();
      if (!errorBox) return;
      const res = obtenerResultado();
      if (res.valido) {
        errorBox.hidden = true;
        if (typeof input.removeAttribute === "function") {
          input.removeAttribute("aria-invalid");
        }
      } else if (mostrarEnVacio || !res.vacio) {
        errorBox.hidden = false;
        if (typeof input.setAttribute === "function") {
          input.setAttribute("aria-invalid", "true");
        }
      }
    }

    function inicializarValorActual() {
      const actual = input.value || "";
      if (actual.trim() === "") {
        estado.gestionado = true;
        estado.ultimoValorGestionado = "";
        return;
      }
      const res = parsearImporteEstricto(actual, config);
      if (res.valido || res.codigo === "no_positivo") {
        input.value = res.formateado;
        estado.gestionado = true;
        estado.ultimoValorGestionado = res.formateado;
      } else {
        // Conserva intacto un valor inválido o ambiguo devuelto por servidor.
        estado.gestionado = false;
        estado.ultimoValorGestionado = "";
      }
    }

    function obtenerResultado() {
      const valor = input.value || "";
      if (valor.trim() === "") {
        return {
          valido: false,
          vacio: true,
          codigo: "vacio",
          entero: "",
          decimales: "",
          centavos: null,
          canonico: "",
          formateado: "",
        };
      }

      if (estado.gestionado && valor === estado.ultimoValorGestionado) {
        const partes = valor.split(",");
        if (partes.length > 2) {
          return {
            valido: false,
            vacio: false,
            codigo: "invalido",
            entero: "",
            decimales: "",
            centavos: null,
            canonico: "",
            formateado: "",
          };
        }
        const tieneComa = partes.length === 2;
        const enteroDigitos = partes[0].replace(/\./g, "");
        const decRaw = tieneComa ? partes[1] : "";
        if (!enteroDigitos) {
          return {
            valido: false,
            vacio: false,
            codigo: "entero_vacio",
            entero: "",
            decimales: decRaw,
            centavos: null,
            canonico: "",
            formateado: "",
          };
        }
        if (tieneComa && decRaw === "") {
          return {
            valido: false,
            vacio: false,
            codigo: "decimal_incompleto",
            entero: quitarCerosIzquierda(enteroDigitos),
            decimales: "",
            centavos: null,
            canonico: "",
            formateado: "",
          };
        }
        return construirResultadoDesdePartes(enteroDigitos, decRaw, config);
      }

      const resEstricto = parsearImporteEstricto(valor, config);
      if (
        !resEstricto.valido &&
        estado.excesoDecimalesEnEdicion &&
        resEstricto.codigo === "ambiguo_o_invalido"
      ) {
        return Object.assign({}, resEstricto, { codigo: "exceso_decimales" });
      }
      return resEstricto;
    }

    function aplicarFormatoGestionado(valorCandidato, tokensCursor) {
      if (valorCandidato === "") {
        input.value = "";
        estado.gestionado = true;
        estado.ultimoValorGestionado = "";
        estado.excesoDecimalesEnEdicion = false;
        fijarCursorSeguro(input, 0);
        return true;
      }

      if (!RE_CARACTERES_GESTIONADOS.test(valorCandidato)) {
        estado.gestionado = false;
        estado.ultimoValorGestionado = "";
        estado.excesoDecimalesEnEdicion = false;
        return false;
      }

      const comas = contarCaracter(valorCandidato, ",");
      if (comas > 1) {
        estado.gestionado = false;
        estado.ultimoValorGestionado = "";
        estado.excesoDecimalesEnEdicion = false;
        return false;
      }

      const partes = valorCandidato.split(",");
      const tieneComa = partes.length === 2;
      const parteEnteraRaw = partes[0];
      const parteDecimalRaw = tieneComa ? partes[1] : "";

      if (parteDecimalRaw.includes(".") || parteDecimalRaw.length > 2) {
        estado.gestionado = false;
        estado.ultimoValorGestionado = "";
        estado.excesoDecimalesEnEdicion =
          !parteDecimalRaw.includes(".") && parteDecimalRaw.length > 2;
        return false;
      }

      const enteroDigitos = parteEnteraRaw.replace(/\./g, "");
      const enteroFormateado = formatearEnteroConMiles(enteroDigitos);
      const nuevoValor = tieneComa ? enteroFormateado + "," + parteDecimalRaw : enteroFormateado;

      input.value = nuevoValor;
      estado.gestionado = true;
      estado.ultimoValorGestionado = nuevoValor;
      estado.excesoDecimalesEnEdicion = false;
      fijarCursorSeguro(input, indiceDesdeTokens(nuevoValor, tokensCursor));
      return true;
    }

    function borrarCaracterGestionadoEn(indiceCaracter, tokensObjetivo) {
      const actual = input.value;
      if (indiceCaracter < 0 || indiceCaracter >= actual.length) return;
      const sinCaracter = actual.slice(0, indiceCaracter) + actual.slice(indiceCaracter + 1);
      aplicarFormatoGestionado(sinCaracter, tokensObjetivo);
      estado.ignorandoInputInterno = true;
      try {
        despacharInputSintetico(input);
      } finally {
        estado.ignorandoInputInterno = false;
      }
    }

    function detectarBorradoDeSeparadorMovil(
      valorAnterior,
      valorActual,
      cursorActual,
      inputType,
      seleccionPrevia
    ) {
      // Sólo aplica si antes del borrado el cursor estaba estrictamente colapsado
      // junto al separador automático; si el usuario seleccionó el separador, se conserva el monto.
      if (!seleccionPrevia || seleccionPrevia.valor !== valorAnterior) return null;
      if (seleccionPrevia.inicio !== seleccionPrevia.fin) return null;
      if (valorAnterior.length !== valorActual.length + 1) return null;
      if (inputType !== "deleteContentBackward" && inputType !== "deleteContentForward") {
        return null;
      }
      if (
        cursorActual < 0 ||
        cursorActual >= valorAnterior.length ||
        valorAnterior[cursorActual] !== "."
      ) {
        return null;
      }
      const reconstruido =
        valorAnterior.slice(0, cursorActual) + valorAnterior.slice(cursorActual + 1);
      if (reconstruido !== valorActual) return null;
      if (inputType === "deleteContentBackward") {
        if (seleccionPrevia.inicio !== cursorActual + 1) return null;
        // El usuario pulsó Backspace con cursor colapsado justo detrás de un separador de miles:
        // borrar el dígito inmediatamente anterior al separador.
        const idxDigito = cursorActual - 1;
        if (idxDigito >= 0 && valorActual[idxDigito] >= "0" && valorActual[idxDigito] <= "9") {
          const tokens = contarTokensAntes(valorActual, idxDigito);
          return {
            valor: valorActual.slice(0, idxDigito) + valorActual.slice(idxDigito + 1),
            tokens,
          };
        }
      } else if (inputType === "deleteContentForward") {
        if (seleccionPrevia.inicio !== cursorActual) return null;
        // El usuario pulsó Delete con cursor colapsado justo delante de un separador de miles:
        // borrar el dígito inmediatamente posterior al separador.
        if (
          cursorActual < valorActual.length &&
          valorActual[cursorActual] >= "0" &&
          valorActual[cursorActual] <= "9"
        ) {
          const tokens = contarTokensAntes(valorActual, cursorActual);
          return {
            valor: valorActual.slice(0, cursorActual) + valorActual.slice(cursorActual + 1),
            tokens,
          };
        }
      }
      return null;
    }

    function onBeforeInput() {
      if (!estado.gestionado || estado.componiendo) {
        estado.seleccionPrevia = null;
        return;
      }
      const actual = input.value;
      if (actual !== estado.ultimoValorGestionado) {
        estado.seleccionPrevia = null;
        return;
      }
      const sel = leerSeleccion(input);
      estado.seleccionPrevia = { inicio: sel.inicio, fin: sel.fin, valor: actual };
    }

    function onKeyDown(event) {
      if (!estado.gestionado || estado.componiendo) return;
      if (event.ctrlKey || event.metaKey || event.altKey) return;
      if (event.key !== "Backspace" && event.key !== "Delete") return;

      const actual = input.value;
      if (actual !== estado.ultimoValorGestionado) return;
      const sel = leerSeleccion(input);
      estado.seleccionPrevia = { inicio: sel.inicio, fin: sel.fin, valor: actual };
      if (sel.inicio !== sel.fin) return;

      const posComa = actual.indexOf(",");
      const limiteEntero = posComa === -1 ? actual.length : posComa;

      if (event.key === "Backspace" && sel.inicio >= 2 && sel.inicio <= limiteEntero) {
        if (actual[sel.inicio - 1] === ".") {
          const idxDigito = sel.inicio - 2;
          if (actual[idxDigito] >= "0" && actual[idxDigito] <= "9") {
            event.preventDefault();
            estado.seleccionPrevia = null;
            const tokensObjetivo = contarTokensAntes(actual, idxDigito);
            borrarCaracterGestionadoEn(idxDigito, tokensObjetivo);
          }
        }
      } else if (event.key === "Delete" && sel.inicio >= 0 && sel.inicio < limiteEntero) {
        if (actual[sel.inicio] === ".") {
          const idxDigito = sel.inicio + 1;
          if (idxDigito < limiteEntero && actual[idxDigito] >= "0" && actual[idxDigito] <= "9") {
            event.preventDefault();
            estado.seleccionPrevia = null;
            const tokensObjetivo = contarTokensAntes(actual, sel.inicio);
            borrarCaracterGestionadoEn(idxDigito, tokensObjetivo);
          }
        }
      }
    }

    function onPaste(event) {
      const clipboard =
        (event && event.clipboardData) ||
        (typeof window !== "undefined" ? window.clipboardData : null);
      if (!clipboard || typeof clipboard.getData !== "function") {
        estado.vieneDePegado = true;
        estado.gestionado = false;
        estado.ultimoValorGestionado = "";
        return;
      }

      const textoPegado = clipboard.getData("text");
      if (typeof textoPegado !== "string") {
        estado.vieneDePegado = true;
        estado.gestionado = false;
        estado.ultimoValorGestionado = "";
        return;
      }

      const sel = leerSeleccion(input);
      const actual = input.value;
      const reemplazaTodo = sel.inicio === 0 && sel.fin === actual.length;

      if (reemplazaTodo) {
        const res = parsearImporteEstricto(textoPegado, config);
        if (res.valido || res.codigo === "no_positivo") {
          event.preventDefault();
          input.value = res.formateado;
          estado.gestionado = true;
          estado.ultimoValorGestionado = res.formateado;
          estado.vieneDePegado = false;
          fijarCursorSeguro(input, res.formateado.length);
          estado.ignorandoInputInterno = true;
          try {
            despacharInputSintetico(input);
          } finally {
            estado.ignorandoInputInterno = false;
          }
          const errorBox = resolverErrorInline();
          if (errorBox && !errorBox.hidden && res.valido) {
            actualizarErrorInline(false);
          }
          return;
        }

        // Pegado ambiguo o inválido: conservar literal sin reinterpretar ni truncar.
        estado.vieneDePegado = true;
        estado.gestionado = false;
        estado.ultimoValorGestionado = "";
        estado.excesoDecimalesEnEdicion = false;
        return;
      }

      // Pegado parcial dentro de contenido existente.
      const digitosPegados = textoPegado.trim();
      if (estado.gestionado && actual === estado.ultimoValorGestionado && /^\d+$/.test(digitosPegados)) {
        const combinado = actual.slice(0, sel.inicio) + digitosPegados + actual.slice(sel.fin);
        const tokensObjetivo = contarTokensAntes(actual, sel.inicio) + digitosPegados.length;
        event.preventDefault();
        const aplicado = aplicarFormatoGestionado(combinado, tokensObjetivo);
        if (!aplicado) {
          input.value = combinado;
          fijarCursorSeguro(input, sel.inicio + digitosPegados.length);
        }
        estado.ignorandoInputInterno = true;
        try {
          despacharInputSintetico(input);
        } finally {
          estado.ignorandoInputInterno = false;
        }
        return;
      }

      const combinado = actual.slice(0, sel.inicio) + textoPegado + actual.slice(sel.fin);
      const resCombinado = parsearImporteEstricto(combinado, config);
      if (resCombinado.valido || resCombinado.codigo === "no_positivo") {
        event.preventDefault();
        input.value = resCombinado.formateado;
        estado.gestionado = true;
        estado.ultimoValorGestionado = resCombinado.formateado;
        estado.vieneDePegado = false;
        fijarCursorSeguro(input, resCombinado.formateado.length);
        estado.ignorandoInputInterno = true;
        try {
          despacharInputSintetico(input);
        } finally {
          estado.ignorandoInputInterno = false;
        }
        return;
      }

      estado.vieneDePegado = true;
      estado.gestionado = false;
      estado.ultimoValorGestionado = "";
    }

    function onInput(event) {
      if (estado.ignorandoInputInterno) return;
      if (event && event.isComposing) return;

      const seleccionPrevia = estado.seleccionPrevia;
      estado.seleccionPrevia = null;
      const valorActual = input.value || "";

      if (estado.vieneDePegado) {
        estado.vieneDePegado = false;
        estado.gestionado = false;
        estado.ultimoValorGestionado = "";
        estado.excesoDecimalesEnEdicion = false;
        return;
      }

      const sel = leerSeleccion(input);
      const inputType = event && typeof event.inputType === "string" ? event.inputType : "";
      const data = event && typeof event.data === "string" ? event.data : "";

      if (inputType === "insertFromPaste") {
        // Fallback cuando un navegador dispara insertFromPaste sin evento paste previo.
        const res = parsearImporteEstricto(valorActual, config);
        if (res.valido || res.codigo === "no_positivo") {
          input.value = res.formateado;
          estado.gestionado = true;
          estado.ultimoValorGestionado = res.formateado;
          estado.excesoDecimalesEnEdicion = false;
          fijarCursorSeguro(input, res.formateado.length);
        } else {
          estado.gestionado = false;
          estado.ultimoValorGestionado = "";
          estado.excesoDecimalesEnEdicion = false;
        }
        return;
      }

      if (valorActual === "") {
        estado.gestionado = true;
        estado.ultimoValorGestionado = "";
        estado.excesoDecimalesEnEdicion = false;
        return;
      }

      if (estado.gestionado) {
        const valorAnterior = estado.ultimoValorGestionado;
        const puntosAntes = contarCaracter(valorAnterior, ".");
        const puntosAhora = contarCaracter(valorActual, ".");
        const insertoUnPunto =
          data === "." ||
          (!data &&
            inputType.startsWith("insert") &&
            (puntosAhora === puntosAntes + 1 || valorActual === "."));
        const usuarioIngresoPunto =
          data.includes(".") ||
          puntosAhora > puntosAntes ||
          (valorActual === "." && !inputType.startsWith("delete"));

        if (insertoUnPunto && !valorActual.includes(",")) {
          // El usuario ingresó '.' manualmente en modo gestionado (sin coma previa).
          // Jamás se muta '.' a ',': se retiran únicamente los separadores de miles
          // automáticos previos para preservar intacta la entrada manual del usuario
          // (tanto "1234.56"/"1234.567" como "1.234,56"/"1.234,567"/"12.345,678").
          const idxPunto = sel.inicio - 1;
          if (idxPunto >= 0 && valorActual[idxPunto] === ".") {
            const antesDelPunto = valorActual.slice(0, idxPunto).replace(/\./g, "");
            const despuesDelPunto = valorActual.slice(idxPunto + 1).replace(/\./g, "");
            const valorLiteral = antesDelPunto + "." + despuesDelPunto;
            if (valorLiteral !== valorActual) {
              input.value = valorLiteral;
              fijarCursorSeguro(input, antesDelPunto.length + 1);
            }
          }
          estado.gestionado = false;
          estado.ultimoValorGestionado = "";
          estado.excesoDecimalesEnEdicion = false;
        } else if (usuarioIngresoPunto) {
          if (valorActual === valorAnterior) {
            return;
          }
          // Segundo punto o punto en un valor que ya posee coma decimal: dejar sin reinterpretar.
          estado.gestionado = false;
          estado.ultimoValorGestionado = "";
          estado.excesoDecimalesEnEdicion = false;
        } else {
          const borradoSeparador = detectarBorradoDeSeparadorMovil(
            valorAnterior,
            valorActual,
            sel.inicio,
            inputType,
            seleccionPrevia
          );
          if (borradoSeparador) {
            aplicarFormatoGestionado(borradoSeparador.valor, borradoSeparador.tokens);
          } else {
            const tokensAntes = contarTokensAntes(valorActual, sel.inicio);
            aplicarFormatoGestionado(valorActual, tokensAntes);
          }
        }
      } else if (RE_SOLO_DIGITOS_Y_COMA.test(valorActual)) {
        // Recuperación limpia: texto sin puntos ambiguos vuelve a modo gestionado.
        const tokensAntes = contarTokensAntes(valorActual, sel.inicio);
        aplicarFormatoGestionado(valorActual, tokensAntes);
      } else if (RE_ES_AR_EDITABLE.test(valorActual)) {
        // Recuperación limpia al corregir un exceso de decimales sobre un importe es-AR.
        estado.gestionado = true;
        estado.ultimoValorGestionado = valorActual;
        estado.excesoDecimalesEnEdicion = false;
      } else if (!valorActual.includes(",")) {
        estado.excesoDecimalesEnEdicion = false;
      }

      const errorBox = resolverErrorInline();
      if (errorBox && !errorBox.hidden && obtenerResultado().valido) {
        actualizarErrorInline(false);
      }
    }

    function finalizar() {
      const valor = input.value || "";
      if (valor.trim() === "") {
        input.value = "";
        estado.gestionado = true;
        estado.ultimoValorGestionado = "";
        actualizarErrorInline(true);
        return obtenerResultado();
      }

      const res = obtenerResultado();
      if (res.valido || res.codigo === "no_positivo") {
        input.value = res.formateado;
        estado.gestionado = true;
        estado.ultimoValorGestionado = res.formateado;
      } else if (res.codigo !== "excede_maximo") {
        estado.gestionado = false;
        estado.ultimoValorGestionado = "";
      }

      actualizarErrorInline(true);
      return res;
    }

    function prepararEnvio() {
      const valor = input.value || "";
      if (valor.trim() === "") return;
      const res = obtenerResultado();
      if (res.valido) {
        input.value = res.formateado;
        estado.gestionado = true;
        estado.ultimoValorGestionado = res.formateado;
        estado.excesoDecimalesEnEdicion = false;
      } else if (
        estado.gestionado &&
        valor === estado.ultimoValorGestionado &&
        res.codigo === "no_positivo"
      ) {
        input.value = res.formateado;
        estado.ultimoValorGestionado = res.formateado;
      }
    }

    function establecerCentavos(centavos) {
      if (!Number.isSafeInteger(centavos) || centavos < 0) {
        input.value = "";
        estado.gestionado = true;
        estado.ultimoValorGestionado = "";
        return;
      }
      const formateado = formatearCentavosEsAR(centavos);
      input.value = formateado;
      estado.gestionado = true;
      estado.ultimoValorGestionado = formateado;
    }

    function onCompositionStart() {
      estado.componiendo = true;
    }

    function onCompositionEnd(event) {
      estado.componiendo = false;
      onInput(event);
    }

    function onBlur() {
      finalizar();
    }

    const formulario = input.form || null;
    function onFormSubmit() {
      prepararEnvio();
    }

    input.addEventListener("beforeinput", onBeforeInput);
    input.addEventListener("keydown", onKeyDown);
    input.addEventListener("paste", onPaste);
    input.addEventListener("input", onInput);
    input.addEventListener("blur", onBlur);
    input.addEventListener("compositionstart", onCompositionStart);
    input.addEventListener("compositionend", onCompositionEnd);
    if (formulario && typeof formulario.addEventListener === "function") {
      // Fase de captura: normaliza valores gestionados (p. ej. "1.234" -> "1.234,00")
      // antes de validadores de submit y del envío nativo por Enter.
      formulario.addEventListener("submit", onFormSubmit, true);
    }

    inicializarValorActual();

    const controlador = {
      input,
      obtenerResultado,
      obtenerCentavos: function () {
        const res = obtenerResultado();
        return res.valido ? res.centavos : null;
      },
      establecerCentavos,
      finalizar,
      prepararEnvio,
      esGestionado: function () {
        return estado.gestionado && input.value === estado.ultimoValorGestionado;
      },
      actualizarOpciones: function (nuevas) {
        config = normalizarOpciones(input, Object.assign({}, config, nuevas));
      },
      destruir: function () {
        input.removeEventListener("beforeinput", onBeforeInput);
        input.removeEventListener("keydown", onKeyDown);
        input.removeEventListener("paste", onPaste);
        input.removeEventListener("input", onInput);
        input.removeEventListener("blur", onBlur);
        input.removeEventListener("compositionstart", onCompositionStart);
        input.removeEventListener("compositionend", onCompositionEnd);
        if (formulario && typeof formulario.removeEventListener === "function") {
          formulario.removeEventListener("submit", onFormSubmit, true);
        }
        controladoresPorInput.delete(input);
      },
    };

    controladoresPorInput.set(input, controlador);
    if (input.dataset) {
      input.dataset.importeMonetarioInit = "1";
    }
    return controlador;
  }

  function obtenerControlador(input) {
    if (!input) return null;
    return controladoresPorInput.get(input) || null;
  }

  function obtenerResultado(input, opciones) {
    const ctrl = obtenerControlador(input);
    if (ctrl) return ctrl.obtenerResultado();
    return parsearImporteEstricto(input ? input.value : "", normalizarOpciones(input, opciones));
  }

  function obtenerCentavos(input, opciones) {
    const res = obtenerResultado(input, opciones);
    return res.valido ? res.centavos : null;
  }

  function establecerCentavos(input, centavos) {
    const ctrl = obtenerControlador(input);
    if (ctrl) {
      ctrl.establecerCentavos(centavos);
      return;
    }
    if (input) {
      input.value = Number.isSafeInteger(centavos) && centavos >= 0
        ? formatearCentavosEsAR(centavos)
        : "";
    }
  }

  function inicializarImportesMonetarios(raiz) {
    const contenedor = raiz || (typeof document !== "undefined" ? document : null);
    if (!contenedor || typeof contenedor.querySelectorAll !== "function") return [];
    const campos = contenedor.querySelectorAll("[data-importe-monetario]");
    const vinculados = [];
    for (let i = 0; i < campos.length; i += 1) {
      const ctrl = vincularCampoImporte(campos[i]);
      if (ctrl) vinculados.push(ctrl);
    }
    return vinculados;
  }

  return {
    MAX_ENTEROS_DEFECTO,
    formatearEnteroConMiles,
    formatearCentavosEsAR,
    centavosACanonico,
    parsearImporteEstricto,
    parsearACentavos,
    vincularCampoImporte,
    obtenerControlador,
    obtenerResultado,
    obtenerCentavos,
    establecerCentavos,
    inicializarImportesMonetarios,
  };
});
