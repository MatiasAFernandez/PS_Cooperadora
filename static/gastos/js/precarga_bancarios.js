/**
 * static/gastos/js/precarga_bancarios.js
 *
 * Precarga opcional y editable de datos bancarios personales guardados en Mi
 * cuenta para solicitudes de reintegro (alta y detalle editable).
 *
 * Garantías:
 * - Opera únicamente mediante .value y .textContent (sin innerHTML).
 * - Lee los datos desde un bloque json_script del propio documento.
 * - Si correo_comprobante quedó vacío en Mi cuenta, deja el campo vacío sin
 *   autocompletar el correo de sesión.
 * - En el alta, oculta el bloque en COMPRA_DIRECTA y limpia los campos
 *   precargados si el usuario vuelve a COMPRA_DIRECTA sin haberlos editado.
 * - Sin JavaScript, el mismo control funciona como enlace GET al servidor.
 */

(function (root, factory) {
    'use strict';
    var api = factory();
    if (typeof module !== 'undefined' && module.exports) {
        module.exports = api;
    }
    if (root && typeof root.document !== 'undefined') {
        root.PSPrecargaBancarios = api;
        if (root.document.readyState === 'loading') {
            root.document.addEventListener('DOMContentLoaded', function () {
                api.init(root.document);
            });
        } else {
            api.init(root.document);
        }
    }
}(typeof globalThis !== 'undefined' ? globalThis : window, function () {
    'use strict';

    var CAMPOS_BANCARIOS = [
        'titular_nombre',
        'identificacion',
        'cbu_alias',
        'correo_comprobante',
    ];

    var MENSAJE_PRECARGA_COMPLETA =
        'Se precargaron tus datos bancarios guardados. Son editables para este trámite y los cambios no modifican Mi cuenta.';
    var MENSAJE_PRECARGA_SIN_CORREO =
        'Se precargaron tus datos bancarios guardados (sin correo para el comprobante). Son editables para este trámite y los cambios no modifican Mi cuenta.';

    function setVisibilidad(el, visible) {
        if (!el) {
            return;
        }
        el.hidden = !visible;
        if (visible) {
            el.removeAttribute('hidden');
        } else {
            el.setAttribute('hidden', '');
        }
    }

    function esClicModificado(evento, trigger) {
        if (!evento) {
            return false;
        }
        if (evento.defaultPrevented) {
            return true;
        }
        if (evento.button !== undefined && evento.button !== 0) {
            return true;
        }
        if (evento.metaKey || evento.ctrlKey || evento.shiftKey || evento.altKey) {
            return true;
        }
        if (trigger && trigger.target && String(trigger.target).toLowerCase() !== '_self') {
            return true;
        }
        return false;
    }

    function leerDatosBancarios(bloque, doc) {
        var scriptId = bloque.getAttribute('data-precarga-script') || '';
        var scriptEl = null;
        if (scriptId && doc && typeof doc.getElementById === 'function') {
            scriptEl = doc.getElementById(scriptId);
        }
        if (!scriptEl && typeof bloque.querySelector === 'function') {
            scriptEl = bloque.querySelector('script[type="application/json"]');
        }
        if (!scriptEl || !scriptEl.textContent) {
            return null;
        }
        try {
            var parsed = JSON.parse(scriptEl.textContent);
            return parsed && typeof parsed === 'object' ? parsed : null;
        } catch (_err) {
            return null;
        }
    }

    function obtenerInputsBancarios(scope) {
        var inputs = {};
        if (!scope || typeof scope.querySelector !== 'function') {
            return inputs;
        }
        for (var i = 0; i < CAMPOS_BANCARIOS.length; i += 1) {
            var campo = CAMPOS_BANCARIOS[i];
            var el = scope.querySelector('input[name="' + campo + '"]');
            if (el) {
                inputs[campo] = el;
            }
        }
        return inputs;
    }

    function bindBloque(bloque, doc) {
        if (!bloque) {
            return;
        }
        if (bloque.dataset && bloque.dataset.precargaBound === '1') {
            return;
        }
        if (bloque.dataset) {
            bloque.dataset.precargaBound = '1';
        }

        var documento = doc || document;
        var selectModalidad = documento.querySelector('#id_tipo_flujo, select[name="tipo_flujo"]');
        var scope =
            (bloque.closest &&
                bloque.closest('[data-transfer-container], #ns-transfer-details, form')) ||
            documento;
        var trigger = bloque.querySelector('[data-precarga-bancarios-trigger]');
        var statusEl = bloque.querySelector('[data-precarga-bancarios-status]');
        var datos = leerDatosBancarios(bloque, documento);
        var inputs = obtenerInputsBancarios(scope);

        var precargaActiva = bloque.getAttribute('data-precarga-aplicada') === '1';
        var editadoTrasPrecarga = false;

        function anunciar(texto) {
            if (!statusEl) {
                return;
            }
            statusEl.textContent = texto || '';
        }

        function marcarEditado() {
            if (precargaActiva) {
                editadoTrasPrecarga = true;
            }
        }

        for (var i = 0; i < CAMPOS_BANCARIOS.length; i += 1) {
            var inputEl = inputs[CAMPOS_BANCARIOS[i]];
            if (inputEl && typeof inputEl.addEventListener === 'function') {
                inputEl.addEventListener('input', marcarEditado);
                inputEl.addEventListener('change', marcarEditado);
            }
        }

        function aplicarPrecarga() {
            if (!datos) {
                return false;
            }
            if (selectModalidad && selectModalidad.value !== 'REINTEGRO') {
                return false;
            }
            for (var j = 0; j < CAMPOS_BANCARIOS.length; j += 1) {
                var campo = CAMPOS_BANCARIOS[j];
                var el = inputs[campo];
                if (el) {
                    var valor =
                        typeof datos[campo] === 'string' ? datos[campo] : '';
                    el.value = valor;
                }
            }
            precargaActiva = true;
            editadoTrasPrecarga = false;
            var tieneCorreo =
                typeof datos.correo_comprobante === 'string' &&
                datos.correo_comprobante.trim() !== '';
            anunciar(
                tieneCorreo ? MENSAJE_PRECARGA_COMPLETA : MENSAJE_PRECARGA_SIN_CORREO
            );
            return true;
        }

        function limpiarPrecargaSinEditar() {
            if (!precargaActiva || editadoTrasPrecarga) {
                return false;
            }
            for (var j = 0; j < CAMPOS_BANCARIOS.length; j += 1) {
                var el = inputs[CAMPOS_BANCARIOS[j]];
                if (el) {
                    el.value = '';
                }
            }
            precargaActiva = false;
            anunciar('');
            return true;
        }

        if (trigger && datos) {
            trigger.addEventListener('click', function (evento) {
                if (esClicModificado(evento, trigger)) {
                    return;
                }
                if (evento && typeof evento.preventDefault === 'function') {
                    evento.preventDefault();
                }
                aplicarPrecarga();
            });
        }

        function sincronizarModalidad(esCambio) {
            if (!selectModalidad) {
                return;
            }
            var esReintegro = selectModalidad.value === 'REINTEGRO';
            setVisibilidad(bloque, esReintegro);
            if (esCambio && !esReintegro) {
                limpiarPrecargaSinEditar();
            }
        }

        if (selectModalidad) {
            sincronizarModalidad(false);
            selectModalidad.addEventListener('change', function () {
                sincronizarModalidad(true);
            });
        }
    }

    function init(doc) {
        var documento = doc || document;
        var bloques = documento.querySelectorAll('[data-precarga-bancarios-bloque]');
        for (var i = 0; i < bloques.length; i += 1) {
            bindBloque(bloques[i], documento);
        }
    }

    return {
        CAMPOS_BANCARIOS: CAMPOS_BANCARIOS,
        MENSAJE_PRECARGA_COMPLETA: MENSAJE_PRECARGA_COMPLETA,
        MENSAJE_PRECARGA_SIN_CORREO: MENSAJE_PRECARGA_SIN_CORREO,
        bindBloque: bindBloque,
        init: init,
    };
}));
