/**
 * static/gastos/js/documento_aporte.js
 *
 * Interacciones auxiliares del formulario de aporte y reemplazo de respaldo:
 *   - Botón cancelar inline: [data-aporte-cancelar]
 *   - Filtro de versiones reemplazables por tipo documental: [data-aporte-reemplazo]
 * La selección de archivo local se delega a static/js/selector_comprobante.js.
 */

(function () {
    'use strict';

    /**
     * Vincula el comportamiento del botón cancelar inline:
     * Cierra el details#cargar-respaldo y enfoca el summary sin tocar valores del formulario.
     */
    function inicializarCancelarInline(raiz) {
        var contenedor = raiz || document;
        var botonesCancelar = contenedor.querySelectorAll('[data-aporte-cancelar]');
        for (var i = 0; i < botonesCancelar.length; i += 1) {
            (function (btn) {
                if (btn.dataset.cancelarInicializado === 'true') {
                    return;
                }
                btn.dataset.cancelarInicializado = 'true';

                btn.addEventListener('click', function (e) {
                    e.preventDefault();
                    var panel = document.getElementById('cargar-respaldo') || btn.closest('details');
                    if (!panel) {
                        return;
                    }
                    panel.open = false;
                    var summary = panel.querySelector('summary');
                    if (summary && typeof summary.focus === 'function') {
                        try {
                            summary.focus();
                        } catch (err) {}
                    }
                });
            }(botonesCancelar[i]));
        }
    }

    function inicializarFiltroReemplazo(grupo) {
        var formulario = grupo.closest('form');
        if (!formulario) {
            return;
        }
        var tipo = formulario.elements.namedItem('tipo');
        var reemplazo = formulario.elements.namedItem('reemplaza_id');
        if (!tipo || !reemplazo || !reemplazo.options || !reemplazo.options.length) {
            return;
        }
        var opcionNueva = reemplazo.options[0];
        var versiones = Array.from(reemplazo.options).slice(1);

        function filtrarVersiones() {
            var seleccion = reemplazo.value;
            var compatibles = versiones.filter(function (opcion) {
                return opcion.dataset.tipoDocumento === tipo.value;
            });
            reemplazo.replaceChildren(opcionNueva, ...compatibles);
            reemplazo.value = seleccion;
            if (reemplazo.selectedIndex < 0) {
                reemplazo.value = '';
            }
            grupo.hidden = compatibles.length === 0;
        }

        tipo.addEventListener('change', filtrarVersiones);
        filtrarVersiones();
    }

    function init() {
        document.querySelectorAll('[data-aporte-reemplazo]').forEach(inicializarFiltroReemplazo);
        inicializarCancelarInline(document);
    }

    if (document.readyState === 'loading') {
        document.addEventListener('DOMContentLoaded', init);
    } else {
        init();
    }
}());
