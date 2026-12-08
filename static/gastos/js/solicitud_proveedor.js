/**
 * Selector progresivo de proveedor frecuente en alta y detalle de gasto.
 *
 * Oculta los campos manuales de transferencia cuando el solicitante elige un
 * proveedor frecuente del catálogo. Sin JavaScript el formulario sigue siendo
 * completamente funcional por POST estándar. No contiene ni expone CBU/alias.
 */

(function () {
  'use strict';

  function bindProveedorFrecuente(select) {
    if (!select || select.dataset.provBound === '1') {
      return;
    }
    const scope =
      select.closest('[data-transfer-container], #ns-transfer-details, form') ||
      document;
    const manualBox = scope.querySelector('[data-transfer-manual]');
    const noteBox = scope.querySelector('[data-prov-note]');
    if (!manualBox) {
      return;
    }
    select.dataset.provBound = '1';

    const manualInputs = Array.from(
      manualBox.querySelectorAll('input[type="text"], input[type="email"]')
    );

    function sync(clearManualOnSelect) {
      const hasProveedor = Boolean((select.value || '').trim());
      if (hasProveedor) {
        if (clearManualOnSelect) {
          manualInputs.forEach((input) => {
            input.value = '';
          });
        }
        const hasManualData = manualInputs.some(
          (input) => (input.value || '').trim() !== ''
        );
        if (!hasManualData) {
          manualBox.hidden = true;
          if (noteBox) {
            noteBox.hidden = false;
          }
          return;
        }
      }
      manualBox.hidden = false;
      if (noteBox) {
        noteBox.hidden = true;
      }
    }

    select.addEventListener('change', () => sync(true));
    sync(false);
  }

  function initProveedorFrecuente() {
    document
      .querySelectorAll('select[name="proveedor_frecuente"]')
      .forEach(bindProveedorFrecuente);
  }

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', initProveedorFrecuente);
  } else {
    initProveedorFrecuente();
  }
})();
