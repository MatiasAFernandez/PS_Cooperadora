/**
 * Selector progresivo de proveedor frecuente en el alta de gasto.
 *
 * Oculta los campos manuales de transferencia cuando el solicitante elige un
 * proveedor frecuente del catálogo. Sin JavaScript el formulario sigue siendo
 * completamente funcional por POST estándar. No contiene ni expone CBU/alias.
 */

(function () {
  'use strict';

  function initProveedorFrecuente() {
    const select = document.getElementById('id_proveedor_frecuente');
    const manualBox = document.querySelector('[data-transfer-manual]');
    const noteBox = document.querySelector('[data-prov-note]');
    if (!select || !manualBox) {
      return;
    }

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
        const hasManualData = manualInputs.some((input) => (input.value || '').trim() !== '');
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

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', initProveedorFrecuente);
  } else {
    initProveedorFrecuente();
  }
})();
