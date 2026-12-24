/**
 * static/gastos/js/solicitud_respaldo.js
 *
 * Sincroniza textos, obligatoriedad y selector de tipo de respaldo según la
 * modalidad de gasto en el alta (COMPRA_DIRECTA vs REINTEGRO). Al cambiar de
 * modalidad limpia selecciones residuales incompatibles y, si había un archivo
 * cargado, lo retira mediante selector_comprobante.js anunciando la reselección
 * sin reclasificar silenciosamente un documento previo.
 */

(function (root, factory) {
    'use strict';
    var api = factory();
    if (typeof module !== 'undefined' && module.exports) {
        module.exports = api;
    }
    if (root && typeof root.document !== 'undefined') {
        root.PSSolicitudRespaldo = api;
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

    var COPIA_MODALIDAD = {
        COMPRA_DIRECTA: {
            titulo: 'Respaldo comercial',
            requisito: '(Opcional al solicitar)',
            esObligatorio: false,
            resumenPorDefecto: 'Presupuesto, proforma o factura',
            contexto:
                'Podés adjuntar un presupuesto, una proforma o una factura emitida por el ' +
                'proveedor. Si todavía no tenés el documento, podés incorporarlo después; ' +
                'si se aprueba la solicitud, será obligatorio contar con respaldo para emitir ' +
                'el pago. Adjuntar una factura emitida no acredita el pago ni su revisión documental.',
            etiquetaTipo: {
                PRESUPUESTO_PROFORMA: 'Presupuesto o proforma',
                FACTURA_PROVEEDOR: 'Factura del proveedor',
            },
            transferenciaRequisito: '(Opcional al solicitar)',
            transferenciaObligatoria: false,
            transferenciaContexto:
                'Presentar la solicitud no implica pago inmediato. Si resulta aprobada, ' +
                'estos datos serán obligatorios para realizar la transferencia.',
            transferenciaManualContexto:
                'El titular o beneficiario de la cuenta puede ser distinto de quien solicita. ' +
                'Si informás estos datos manualmente, completá los cuatro campos.',
        },
        REINTEGRO: {
            titulo: 'Factura del proveedor',
            requisito: '(Obligatoria)',
            esObligatorio: true,
            resumenPorDefecto: 'Factura del proveedor',
            contexto:
                'Adjuntá la factura correspondiente al gasto por el que solicitás el reintegro. ' +
                'No se admiten presupuestos, proformas ni tickets no fiscales.',
            etiquetaTipo: {
                FACTURA_PROVEEDOR: 'Factura del proveedor',
            },
            transferenciaRequisito: '(Obligatorios)',
            transferenciaObligatoria: true,
            transferenciaContexto:
                'En un reintegro es obligatorio informar los datos completos de la cuenta destino. ' +
                'Podés cargar tu propia cuenta o la de un beneficiario distinto; la titularidad ' +
                'del trámite se conserva siempre a tu nombre.',
            transferenciaManualContexto:
                'Completá los cuatro campos de la cuenta del solicitante o de un beneficiario ' +
                'distinto. La titularidad de la solicitud se conserva siempre en tu cuenta.',
        },
    };

    function configuracionModalidad(valor) {
        return valor === 'REINTEGRO' ? COPIA_MODALIDAD.REINTEGRO : COPIA_MODALIDAD.COMPRA_DIRECTA;
    }

    function resumenTipo(modalidad, tipoRespaldo) {
        var cfg = configuracionModalidad(modalidad);
        if (modalidad === 'REINTEGRO') {
            return cfg.resumenPorDefecto;
        }
        return cfg.etiquetaTipo[tipoRespaldo] || cfg.resumenPorDefecto;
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

    function init(doc) {
        var documento = doc || document;
        var selectModalidad = documento.querySelector('#id_tipo_flujo, select[name="tipo_flujo"]');
        if (!selectModalidad) {
            return;
        }

        var avisoSinPermiso = documento.querySelector('[data-reintegro-sin-permiso]');
        var panel = documento.querySelector('[data-respaldo-details]');
        var transferPanel = documento.querySelector('#ns-transfer-details, [data-transfer-details]');
        if (!panel && !avisoSinPermiso && !transferPanel) {
            return;
        }

        var transferRequisitoEl = transferPanel
            ? transferPanel.querySelector('[data-transfer-requisito]') ||
              transferPanel.querySelector('[data-transfer-summary-left] > span:nth-child(2)')
            : null;
        var transferContextoEl = transferPanel
            ? transferPanel.querySelector('[data-transfer-contexto]')
            : null;
        var transferManualContextoEl = transferPanel
            ? transferPanel.querySelector('[data-transfer-manual-contexto]')
            : null;
        var provSectionEl = transferPanel
            ? transferPanel.querySelector('[data-prov-section]')
            : null;
        var selectProveedor = transferPanel
            ? transferPanel.querySelector('select[name="proveedor_frecuente"]')
            : null;

        if (transferPanel) {
            var transferNoJsEls = transferPanel.querySelectorAll('[data-transfer-nojs]');
            for (var k = 0; k < transferNoJsEls.length; k += 1) {
                setVisibilidad(transferNoJsEls[k], false);
            }
        }

        function dispararChange(el) {
            if (!el) {
                return;
            }
            if (typeof Event === 'function') {
                el.dispatchEvent(new Event('change', { bubbles: true }));
            } else {
                el.dispatchEvent('change');
            }
        }

        function aplicarModalidadTransferencia(modalidad) {
            if (!transferPanel) {
                return;
            }
            var cfg = configuracionModalidad(modalidad);
            if (transferRequisitoEl) {
                transferRequisitoEl.textContent = cfg.transferenciaRequisito;
                transferRequisitoEl.className = cfg.transferenciaObligatoria
                    ? 'ns-field-required-note'
                    : 'field-optional';
            }
            if (transferContextoEl) {
                transferContextoEl.textContent = cfg.transferenciaContexto;
            }
            if (transferManualContextoEl) {
                transferManualContextoEl.textContent = cfg.transferenciaManualContexto;
            }
            if (modalidad === 'REINTEGRO') {
                transferPanel.open = true;
                setVisibilidad(provSectionEl, false);
                if (selectProveedor && selectProveedor.value) {
                    selectProveedor.value = '';
                    dispararChange(selectProveedor);
                }
            } else {
                setVisibilidad(provSectionEl, true);
            }
        }

        function sincronizarSinPermiso(modalidad) {
            if (!avisoSinPermiso) {
                return;
            }
            setVisibilidad(avisoSinPermiso, modalidad === 'REINTEGRO');
        }

        if (!panel) {
            var modalidadInicialSinPanel = selectModalidad.value || 'COMPRA_DIRECTA';
            sincronizarSinPermiso(modalidadInicialSinPanel);
            aplicarModalidadTransferencia(modalidadInicialSinPanel);
            selectModalidad.addEventListener('change', function () {
                var nueva = selectModalidad.value || 'COMPRA_DIRECTA';
                sincronizarSinPermiso(nueva);
                aplicarModalidadTransferencia(nueva);
            });
            return;
        }

        var noJsEls = panel.querySelectorAll('[data-respaldo-nojs]');
        for (var i = 0; i < noJsEls.length; i += 1) {
            setVisibilidad(noJsEls[i], false);
        }

        var tituloEl = panel.querySelector('[data-respaldo-titulo]');
        var requisitoEl = panel.querySelector('[data-respaldo-requisito]');
        var contextoEl = panel.querySelector('[data-respaldo-contexto]');
        var labelArchivoEl = panel.querySelector('label[for="id_respaldo_archivo"]');
        var tipoEls = panel.querySelectorAll('[data-respaldo-tipo], [data-respaldo-texto]');
        var tipoGrupoEl = panel.querySelector('[data-respaldo-tipo-grupo]');
        var selectTipoRespaldo = panel.querySelector('#id_tipo_respaldo, select[name="tipo_respaldo"]');
        var wrapper = panel.querySelector('[data-selector-comprobante]');
        var botonQuitar = wrapper ? wrapper.querySelector('[data-sc-quitar]') : null;
        var estadoEl = wrapper ? wrapper.querySelector('[data-sc-status]') : null;

        function anunciarError(mensaje) {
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
                setVisibilidad(estadoEl, true);
            }
        }

        function limpiarError() {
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
                setVisibilidad(estadoEl, false);
            }
        }

        function actualizarResumenTipo(modalidad) {
            var valorTipo = selectTipoRespaldo ? selectTipoRespaldo.value : '';
            var texto = resumenTipo(modalidad, valorTipo);
            for (var j = 0; j < tipoEls.length; j += 1) {
                tipoEls[j].textContent = texto;
            }
            return texto;
        }

        function aplicarModalidad(modalidad, opciones) {
            var opts = opciones || {};
            var cfg = configuracionModalidad(modalidad);
            if (tituloEl) {
                tituloEl.textContent = cfg.titulo;
            }
            if (requisitoEl) {
                requisitoEl.textContent = cfg.requisito;
                requisitoEl.className = cfg.esObligatorio
                    ? 'ns-field-required-note'
                    : 'field-optional';
            }
            if (contextoEl) {
                contextoEl.textContent = cfg.contexto;
            }
            if (labelArchivoEl) {
                labelArchivoEl.textContent = cfg.titulo + ' ' + cfg.requisito;
            }
            if (modalidad === 'REINTEGRO') {
                panel.open = true;
                var tieneErrorTipo = Boolean(
                    tipoGrupoEl && tipoGrupoEl.classList.contains('has-error') && !opts.porCambio
                );
                setVisibilidad(tipoGrupoEl, tieneErrorTipo);
                if (selectTipoRespaldo && opts.porCambio) {
                    selectTipoRespaldo.value = '';
                }
            } else {
                setVisibilidad(tipoGrupoEl, true);
                if (selectTipoRespaldo && opts.porCambio) {
                    selectTipoRespaldo.value = '';
                }
            }
            return actualizarResumenTipo(modalidad);
        }

        var modalidadActual = selectModalidad.value || 'COMPRA_DIRECTA';
        aplicarModalidad(modalidadActual, { porCambio: false });
        aplicarModalidadTransferencia(modalidadActual);

        if (selectTipoRespaldo) {
            selectTipoRespaldo.addEventListener('change', function () {
                actualizarResumenTipo(selectModalidad.value || 'COMPRA_DIRECTA');
            });
        }

        selectModalidad.addEventListener('change', function () {
            var nuevaModalidad = selectModalidad.value || 'COMPRA_DIRECTA';
            var cambioModalidad = nuevaModalidad !== modalidadActual;
            modalidadActual = nuevaModalidad;
            var textoRequerido = aplicarModalidad(nuevaModalidad, { porCambio: cambioModalidad });
            aplicarModalidadTransferencia(nuevaModalidad);

            if (cambioModalidad && tieneArchivoSeleccionado(wrapper)) {
                panel.open = true;
                if (botonQuitar) {
                    botonQuitar.click();
                } else {
                    var inputArchivo = wrapper ? wrapper.querySelector('input[type="file"]') : null;
                    if (inputArchivo) {
                        inputArchivo.value = '';
                    }
                }
                var mensaje =
                    nuevaModalidad === 'REINTEGRO'
                        ? 'Cambiaste la modalidad a Reintegro. Seleccioná la factura del proveedor correspondiente (no se reclasificó el archivo anterior).'
                        : 'Cambiaste la modalidad a Compra directa. Si deseás adjuntar un respaldo, volvé a seleccionarlo e indicá su tipo (' +
                          textoRequerido +
                          ').';
                anunciarError(mensaje);
            } else if (cambioModalidad) {
                limpiarError();
            }
        });
    }

    return {
        COPIA_MODALIDAD: COPIA_MODALIDAD,
        configuracionModalidad: configuracionModalidad,
        resumenTipo: resumenTipo,
        init: init,
    };
}));
