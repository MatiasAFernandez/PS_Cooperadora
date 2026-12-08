/**
 * static/gastos/js/solicitud_respaldo.js
 *
 * Sincroniza el texto de tipo de respaldo según la modalidad de gasto en el alta
 * y, si cambia la modalidad con un archivo seleccionado, lo quita mediante el
 * componente compartido selector_comprobante.js y anuncia la reselección requerida.
 */

(function () {
    'use strict';

    var TEXTOS_MODALIDAD = {
        COMPRA_DIRECTA: 'Presupuesto o proforma',
        REINTEGRO: 'Factura o ticket factura'
    };

    function textoPorModalidad(valor) {
        return valor === 'REINTEGRO' ? TEXTOS_MODALIDAD.REINTEGRO : TEXTOS_MODALIDAD.COMPRA_DIRECTA;
    }

    function tieneArchivoSeleccionado(wrapper) {
        if (!wrapper) {
            return false;
        }
        if (
            wrapper._selectorComprobante &&
            typeof wrapper._selectorComprobante.getFile === 'function' &&
            wrapper._selectorComprobante.getFile()
        ) {
            return true;
        }
        var inputArchivo = wrapper.querySelector('input[type="file"]');
        if (inputArchivo) {
            if (inputArchivo.files && inputArchivo.files.length > 0) {
                return true;
            }
            if (inputArchivo.value) {
                return true;
            }
        }
        var tarjeta = wrapper.querySelector('[data-sc-card]');
        return Boolean(tarjeta && !tarjeta.hidden);
    }

    function init() {
        var panel = document.querySelector('[data-respaldo-details]');
        var selectModalidad = document.querySelector('#id_tipo_flujo, select[name="tipo_flujo"]');
        if (!panel || !selectModalidad) {
            return;
        }

        var noJsEls = panel.querySelectorAll('[data-respaldo-nojs]');
        for (var i = 0; i < noJsEls.length; i += 1) {
            noJsEls[i].hidden = true;
            noJsEls[i].setAttribute('hidden', '');
        }

        var tipoEls = panel.querySelectorAll('[data-respaldo-tipo], [data-respaldo-texto]');
        var wrapper = panel.querySelector('[data-selector-comprobante]');
        var botonQuitar = wrapper ? wrapper.querySelector('[data-sc-quitar]') : null;
        var estadoEl = wrapper ? wrapper.querySelector('[data-sc-status]') : null;

        function actualizarTexto(modalidad) {
            var texto = textoPorModalidad(modalidad);
            for (var j = 0; j < tipoEls.length; j += 1) {
                tipoEls[j].textContent = texto;
            }
            return texto;
        }

        var modalidadActual = selectModalidad.value || 'COMPRA_DIRECTA';
        actualizarTexto(modalidadActual);

        selectModalidad.addEventListener('change', function () {
            var nuevaModalidad = selectModalidad.value || 'COMPRA_DIRECTA';
            var cambioModalidad = nuevaModalidad !== modalidadActual;
            modalidadActual = nuevaModalidad;
            var textoRequerido = actualizarTexto(nuevaModalidad);

            if (cambioModalidad && tieneArchivoSeleccionado(wrapper)) {
                panel.open = true;
                if (botonQuitar) {
                    botonQuitar.click();
                }
                var mensaje = 'Cambiaste la modalidad. Seleccioná un archivo acorde (' + textoRequerido + ').';
                if (
                    wrapper &&
                    wrapper._selectorComprobante &&
                    typeof wrapper._selectorComprobante.setError === 'function'
                ) {
                    wrapper._selectorComprobante.setError(mensaje);
                } else if (estadoEl) {
                    estadoEl.textContent = mensaje;
                    estadoEl.setAttribute('role', 'alert');
                    estadoEl.classList.add('sc-error');
                    estadoEl.hidden = false;
                    estadoEl.removeAttribute('hidden');
                }
            } else if (cambioModalidad) {
                if (
                    wrapper &&
                    wrapper._selectorComprobante &&
                    typeof wrapper._selectorComprobante.clearError === 'function'
                ) {
                    wrapper._selectorComprobante.clearError();
                } else if (estadoEl) {
                    estadoEl.textContent = '';
                    estadoEl.setAttribute('role', 'status');
                    estadoEl.classList.remove('sc-error', 'rp-error');
                    estadoEl.hidden = true;
                    estadoEl.setAttribute('hidden', '');
                }
            }
        });
    }

    if (document.readyState === 'loading') {
        document.addEventListener('DOMContentLoaded', init);
    } else {
        init();
    }
}());
