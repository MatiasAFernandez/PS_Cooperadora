/**
 * Selector progresivo de proveedor frecuente en alta y detalle de gasto (G04).
 *
 * Oculta los campos manuales de transferencia y muestra el panel de verificación
 * del destino (nombre/razón social, CUIT/CUIL, CBU o alias y correo para
 * comprobantes) cuando el solicitante elige un proveedor frecuente del catálogo
 * activo en compra directa. Sin JavaScript el formulario sigue siendo operativo
 * por POST estándar y el detalle muestra los datos confirmados al titular.
 */

(function (root, factory) {
  'use strict';
  var api = factory();
  if (typeof module !== 'undefined' && module.exports) {
    module.exports = api;
  }
  if (root && typeof root.document !== 'undefined') {
    root.PSSolicitudProveedor = api;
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

  var CAMPOS_VERIFICACION = ['nombre', 'identificacion', 'cbu_alias', 'correo_comprobante'];

  function leerCatalogo(select, scope, doc) {
    var contenedorCatalogo =
      (select.closest && select.closest('[data-prov-catalog]')) ||
      (scope && scope.querySelector && scope.querySelector('[data-prov-catalog]')) ||
      null;
    var scriptId = contenedorCatalogo
      ? contenedorCatalogo.getAttribute('data-prov-catalog')
      : '';
    var scriptEl = null;
    if (scriptId && doc && typeof doc.getElementById === 'function') {
      scriptEl = doc.getElementById(scriptId);
    }
    if (!scriptEl && scope && typeof scope.querySelector === 'function') {
      scriptEl = scope.querySelector('script[type="application/json"]');
    }
    if (!scriptEl || !scriptEl.textContent) {
      return {};
    }
    try {
      var parsed = JSON.parse(scriptEl.textContent);
      return parsed && typeof parsed === 'object' ? parsed : {};
    } catch (_err) {
      return {};
    }
  }

  function actualizarPanel(panelBox, proveedor) {
    if (!panelBox) {
      return;
    }
    for (var i = 0; i < CAMPOS_VERIFICACION.length; i += 1) {
      var clave = CAMPOS_VERIFICACION[i];
      var campoEl = panelBox.querySelector('[data-prov-field="' + clave + '"]');
      if (campoEl) {
        var valor = proveedor && proveedor[clave] ? String(proveedor[clave]).trim() : '';
        campoEl.textContent = valor || '—';
      }
    }
  }

  function bindProveedorFrecuente(select, doc) {
    if (!select || select.dataset.provBound === '1') {
      return;
    }
    var documento = doc || document;
    var scope =
      (select.closest &&
        select.closest('[data-transfer-container], #ns-transfer-details, form')) ||
      documento;
    var manualBox = scope.querySelector('[data-transfer-manual]');
    var noteBox = scope.querySelector('[data-prov-panel], [data-prov-note]');
    if (!manualBox) {
      return;
    }
    select.dataset.provBound = '1';

    var catalogo = leerCatalogo(select, scope, documento);
    var manualInputs = Array.from(
      manualBox.querySelectorAll('input[type="text"], input[type="email"]')
    );

    function sync(clearManualOnSelect) {
      var provId = String(select.value || '').trim();
      var hasProveedor = Boolean(provId);
      if (hasProveedor) {
        if (clearManualOnSelect) {
          manualInputs.forEach(function (input) {
            input.value = '';
          });
        }
        var hasManualData = manualInputs.some(function (input) {
          return String(input.value || '').trim() !== '';
        });
        if (!hasManualData) {
          manualBox.hidden = true;
          if (noteBox) {
            actualizarPanel(noteBox, catalogo[provId] || null);
            noteBox.hidden = false;
          }
          return;
        }
      }
      manualBox.hidden = false;
      if (noteBox) {
        actualizarPanel(noteBox, null);
        noteBox.hidden = true;
      }
    }

    select.addEventListener('change', function () {
      sync(true);
    });
    sync(false);
  }

  function init(doc) {
    var documento = doc || document;
    documento
      .querySelectorAll('select[name="proveedor_frecuente"]')
      .forEach(function (select) {
        bindProveedorFrecuente(select, documento);
      });
  }

  return {
    CAMPOS_VERIFICACION: CAMPOS_VERIFICACION,
    bindProveedorFrecuente: bindProveedorFrecuente,
    init: init,
  };
}));
