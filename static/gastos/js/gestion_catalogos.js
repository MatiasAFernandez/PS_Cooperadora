/**
 * Gestión de Catálogos y Parámetros Operativos — PS_Cooperadora
 * Comportamiento nativo progresivo para Centros de Costo y Proveedores Frecuentes:
 *  - Búsqueda y filtrado reactivo reutilizable por nombre, código o CUIT/CUIL y estado.
 *  - Switches Activo/Inactivo progresivos vía fetch() + JSON con rollback limpio ante error
 *    y anuncio en región aria-live="polite" sin recargar ni perder scroll o filtros.
 *  - Diálogo modal <dialog> nativo para Crear y Editar centros y proveedores
 *    (guarda pointerdown en backdrop, Escape, foco inicial, retorno de foco y reapertura
 *    automática ante errores de validación del servidor).
 *  - Conserva 100 % de la funcionalidad mediante POST estándar sin JavaScript.
 */

(function () {
  'use strict';

  function focusSafe(el) {
    if (!el || !el.isConnected || typeof el.focus !== 'function') {
      return;
    }
    try {
      el.focus({ preventScroll: true });
    } catch (err) {
      el.focus();
    }
  }

  function normalizeText(text) {
    return (text || '')
      .toLowerCase()
      .normalize('NFD')
      .replace(/[\u0300-\u036f]/g, '')
      .trim();
  }

  function normalizeDigits(text) {
    return (text || '').replace(/\D+/g, '');
  }

  function applySwitchUI(form, row, isActive, itemName, entityKind) {
    const btn = form.querySelector('.catalog-switch');
    const labelEl = form.querySelector('.catalog-switch-label');
    const hiddenInput = form.querySelector('input[name="activo"]');
    const actionWord = isActive ? 'Desactivar' : 'Activar';
    const entityWord = entityKind === 'proveedor' ? 'proveedor' : 'centro';

    if (btn) {
      btn.setAttribute('aria-checked', isActive ? 'true' : 'false');
      btn.setAttribute('aria-label', `${actionWord} ${itemName}`);
      btn.setAttribute('title', `${actionWord} ${entityWord}`);
    }
    if (labelEl) {
      labelEl.textContent = isActive ? 'Activo' : 'Inactivo';
    }
    if (hiddenInput) {
      hiddenInput.value = isActive ? '0' : '1';
    }
    if (row) {
      row.setAttribute('data-status', isActive ? 'activo' : 'inactivo');
    }
  }

  function initCatalogSection(section) {
    const toolsContainer = section.querySelector('[data-catalog-tools]');
    const searchInput = section.querySelector('[data-catalog-search]');
    const statusSelect = section.querySelector('[data-catalog-status]');
    const countNotice = section.querySelector('[data-catalog-count]');
    const emptyNotice = section.querySelector('[data-catalog-empty]');
    const tableWrap = section.querySelector('[data-catalog-table-wrap]');
    const catalogTable = section.querySelector('[data-catalog-table]');
    const errorBox = section.querySelector('[data-catalog-error]');
    const liveRegion = section.querySelector('[data-catalog-live]');
    const rows = Array.from(
      section.querySelectorAll('tbody tr[data-catalog-row], tbody tr[data-proveedor-row]')
    );
    const singular = section.dataset.singular || 'registro';
    const plural = section.dataset.plural || 'registros';

    function showError(message) {
      if (!errorBox) {
        return;
      }
      errorBox.textContent = message;
      errorBox.hidden = false;
      errorBox.removeAttribute('hidden');
      if (
        typeof errorBox.getBoundingClientRect === 'function' &&
        typeof errorBox.scrollIntoView === 'function' &&
        errorBox.getBoundingClientRect().top < 0
      ) {
        errorBox.scrollIntoView({ block: 'nearest' });
      }
    }

    function clearError() {
      if (!errorBox) {
        return;
      }
      errorBox.textContent = '';
      errorBox.hidden = true;
      errorBox.setAttribute('hidden', '');
    }

    function announce(message) {
      if (!liveRegion || !message) {
        return;
      }
      liveRegion.textContent = message;
    }

    if (toolsContainer) {
      toolsContainer.hidden = false;
      toolsContainer.removeAttribute('hidden');
    }

    function updateCount(visibleCount, isFiltered) {
      if (!countNotice) {
        return;
      }
      const totalCount = rows.length;
      const totalActiveCount = rows.filter(
        (r) => r.getAttribute('data-status') === 'activo'
      ).length;
      const itemLabel = totalCount === 1 ? singular : plural;

      if (isFiltered) {
        countNotice.textContent = `Mostrando ${visibleCount} de ${totalCount} ${itemLabel}`;
      } else {
        const activeLabel = totalActiveCount === 1 ? 'activo' : 'activos';
        countNotice.textContent = `${totalCount} ${itemLabel} · ${totalActiveCount} ${activeLabel}`;
      }
    }

    function filterRows() {
      const rawQuery = searchInput ? searchInput.value : '';
      const queryNorm = normalizeText(rawQuery);
      const queryDigits = normalizeDigits(rawQuery);
      const isDigitQuery = queryDigits.length > 0 && /^[\d.\-\s/]+$/.test(rawQuery.trim());
      const filterStatus = statusSelect ? statusSelect.value : '';
      let visibleCount = 0;

      rows.forEach((row) => {
        const nameEl = row.querySelector('[data-catalog-name]');
        const nameText = normalizeText(nameEl ? nameEl.textContent : '');
        const codeText = normalizeText(row.getAttribute('data-catalog-code') || '');
        const cuitRaw = row.getAttribute('data-catalog-cuit') || '';
        const cuitText = normalizeText(cuitRaw);
        const cuitDigits = normalizeDigits(cuitRaw);
        const rowStatus = row.getAttribute('data-status') || '';

        const matchesQuery =
          !queryNorm ||
          nameText.includes(queryNorm) ||
          codeText.includes(queryNorm) ||
          cuitText.includes(queryNorm) ||
          (isDigitQuery && cuitDigits.includes(queryDigits));
        const matchesStatus = !filterStatus || rowStatus === filterStatus;

        if (matchesQuery && matchesStatus) {
          row.hidden = false;
          row.removeAttribute('hidden');
          visibleCount += 1;
        } else {
          row.hidden = true;
          row.setAttribute('hidden', '');
          const openDetails = row.querySelector('details[open]');
          if (openDetails) {
            openDetails.removeAttribute('open');
          }
        }
      });

      updateCount(visibleCount, Boolean(queryNorm || filterStatus));

      if (emptyNotice) {
        const containerToToggle = tableWrap || catalogTable;
        if (visibleCount === 0) {
          emptyNotice.hidden = false;
          emptyNotice.removeAttribute('hidden');
          if (containerToToggle) {
            containerToToggle.hidden = true;
            containerToToggle.setAttribute('hidden', '');
          }
        } else {
          emptyNotice.hidden = true;
          emptyNotice.setAttribute('hidden', '');
          if (containerToToggle) {
            containerToToggle.hidden = false;
            containerToToggle.removeAttribute('hidden');
          }
        }
      }
    }

    if (rows.length) {
      updateCount(rows.length, false);
    }

    if (searchInput) {
      searchInput.addEventListener('input', filterRows);
      searchInput.addEventListener('search', filterRows);
    }

    if (statusSelect) {
      statusSelect.addEventListener('change', filterRows);
    }

    // Switches Activo/Inactivo progresivos con fetch() + JSON y rollback limpio
    section.addEventListener('submit', async (event) => {
      const form = event.target.closest('form.catalog-switch-form');
      if (!form || !section.contains(form)) {
        return;
      }
      if (typeof window.fetch !== 'function' || typeof window.FormData !== 'function') {
        return;
      }

      event.preventDefault();

      const btn = form.querySelector('.catalog-switch');
      const hiddenInput = form.querySelector('input[name="activo"]');
      const row = form.closest('tr');
      if (!btn || !hiddenInput || btn.disabled || form.dataset.submitting === '1') {
        return;
      }

      const prevActive = btn.getAttribute('aria-checked') === 'true';
      const targetActive = hiddenInput.value === '1';
      const entityKind = form.dataset.entityKind || singular;
      const nameNode = row ? row.querySelector('[data-catalog-name]') : null;
      const itemName =
        (form.dataset.entityName || (nameNode ? nameNode.textContent : '') || '').trim() ||
        singular;

      const formData = new FormData(form);
      clearError();

      const hadFocus = document.activeElement === btn;
      form.dataset.submitting = '1';
      btn.disabled = true;
      btn.setAttribute('aria-busy', 'true');
      applySwitchUI(form, row, targetActive, itemName, entityKind);

      try {
        const response = await fetch(form.action, {
          method: 'POST',
          body: formData,
          headers: {
            'X-Requested-With': 'XMLHttpRequest',
            Accept: 'application/json',
          },
          credentials: 'same-origin',
        });

        let data = null;
        const contentType = response.headers.get('content-type') || '';
        if (contentType.toLowerCase().includes('application/json')) {
          try {
            data = await response.json();
          } catch (parseErr) {
            data = null;
          }
        }

        if (!response.ok || !data || data.ok !== true) {
          const errorMessage =
            (data && typeof data.error === 'string' && data.error.trim()) ||
            (response.status === 401
              ? 'Sesión expirada. Volvé a iniciar sesión.'
              : response.status === 403
                ? 'No tenés permiso para actualizar este registro.'
                : 'No se pudo actualizar el estado. Intentá nuevamente.');
          applySwitchUI(form, row, prevActive, itemName, entityKind);
          filterRows();
          showError(errorMessage);
          return;
        }

        const confirmedActive = Boolean(data.activo);
        const confirmedName =
          typeof data.nombre === 'string' && data.nombre.trim() ? data.nombre.trim() : itemName;
        form.dataset.entityName = confirmedName;
        applySwitchUI(form, row, confirmedActive, confirmedName, entityKind);
        filterRows();

        const liveMessage =
          typeof data.mensaje === 'string' && data.mensaje.trim()
            ? data.mensaje.trim()
            : `${confirmedName} ${confirmedActive ? 'activado' : 'desactivado'}.`;
        announce(liveMessage);
      } catch (networkErr) {
        applySwitchUI(form, row, prevActive, itemName, entityKind);
        filterRows();
        showError('No se pudo conectar con el servidor. Verificá tu red e intentá nuevamente.');
      } finally {
        delete form.dataset.submitting;
        btn.disabled = false;
        btn.removeAttribute('aria-busy');
        if (hadFocus && row && !row.hidden) {
          focusSafe(btn);
        }
      }
    });
  }

  function initModals() {
    const dialog = document.querySelector('[data-catalog-dialog]');
    const dialogTitle = dialog ? dialog.querySelector('[data-catalog-dialog-title]') : null;
    const dialogBody = dialog ? dialog.querySelector('[data-catalog-dialog-body]') : null;
    const dialogClose = dialog ? dialog.querySelector('[data-catalog-dialog-close]') : null;
    const modalSources = Array.from(document.querySelectorAll('[data-catalog-modal-source]'));

    if (dialog && dialogTitle && dialogBody && typeof dialog.showModal === 'function' && modalSources.length) {
      let activeSource = null;
      let activeForm = null;
      let activeTrigger = null;
      let startedOnBackdrop = false;

      function restoreMountedForm() {
        if (!activeForm || !activeSource) {
          return;
        }
        const hasErrors =
          Boolean(activeForm.querySelector('[aria-invalid="true"]')) ||
          Boolean(activeForm.querySelector('.errorlist'));
        if (!hasErrors && typeof activeForm.reset === 'function') {
          activeForm.reset();
        }
        const cancelBtn = activeForm.querySelector('[data-catalog-modal-cancel]');
        if (cancelBtn) {
          cancelBtn.hidden = true;
        }
        activeSource.appendChild(activeForm);
        activeSource.removeAttribute('open');
        activeForm = null;
        activeSource = null;
      }

      function openModal(sourceDetails, triggerEl) {
        const form = sourceDetails.querySelector('form.catalog-modal-form');
        if (!form) {
          return;
        }
        if (dialog.open) {
          dialog.close();
        }
        restoreMountedForm();

        sourceDetails.removeAttribute('open');
        activeSource = sourceDetails;
        activeForm = form;
        activeTrigger = triggerEl || sourceDetails.querySelector('summary');
        startedOnBackdrop = false;

        dialogTitle.textContent = sourceDetails.dataset.modalTitle || 'Catálogo';
        const cancelBtn = form.querySelector('[data-catalog-modal-cancel]');
        if (cancelBtn) {
          cancelBtn.hidden = false;
        }

        dialogBody.appendChild(form);
        dialog.showModal();

        const invalidInput = form.querySelector('[aria-invalid="true"]');
        if (invalidInput) {
          focusSafe(invalidInput);
          if (typeof invalidInput.select === 'function') {
            invalidInput.select();
          }
          return;
        }

        if (sourceDetails.dataset.catalogModalSource === 'editar') {
          const nameInput = form.querySelector('input[name="nombre"]');
          focusSafe(nameInput);
          if (nameInput && typeof nameInput.select === 'function') {
            nameInput.select();
          }
        } else if (sourceDetails.dataset.catalogModalSource === 'crear') {
          const firstInput = form.querySelector(
            'input:not([type="hidden"]):not([type="checkbox"]), select, textarea'
          );
          focusSafe(firstInput || cancelBtn || dialogClose);
        } else {
          focusSafe(cancelBtn || dialogClose);
        }
      }

      modalSources.forEach((sourceDetails) => {
        const summary = sourceDetails.querySelector('summary');
        if (!summary) {
          return;
        }
        summary.addEventListener('click', (event) => {
          event.preventDefault();
          openModal(sourceDetails, summary);
        });
      });

      if (dialogClose) {
        dialogClose.addEventListener('click', () => {
          if (dialog.open) {
            dialog.close();
          }
        });
      }

      dialogBody.addEventListener('click', (event) => {
        if (event.target.closest('[data-catalog-modal-cancel]') && dialog.open) {
          dialog.close();
        }
      });

      dialog.addEventListener('pointerdown', (event) => {
        startedOnBackdrop = event.target === dialog;
      });

      dialog.addEventListener('click', (event) => {
        if (startedOnBackdrop && event.target === dialog && dialog.open) {
          dialog.close();
        }
        startedOnBackdrop = false;
      });

      dialog.addEventListener('close', () => {
        if (dialog.open) {
          return;
        }
        const returnFocusTo = activeTrigger;
        activeTrigger = null;
        startedOnBackdrop = false;
        restoreMountedForm();
        focusSafe(returnFocusTo);
      });

      // Reabrir automáticamente el modal correspondiente ante error de validación del servidor
      const autoOpenSource = document.querySelector(
        '[data-catalog-modal-source][data-modal-auto-open="1"]'
      );
      if (autoOpenSource) {
        openModal(autoOpenSource, autoOpenSource.querySelector('summary'));
        return true;
      }
      return false;
    }

    // Respaldo progresivo si el navegador no soporta <dialog>.showModal()
    modalSources.forEach((details) => {
      const cancelBtn = details.querySelector('[data-catalog-modal-cancel]');
      const form = details.querySelector('form');
      if (cancelBtn) {
        cancelBtn.hidden = false;
        cancelBtn.addEventListener('click', () => {
          if (form && !form.querySelector('.errorlist') && typeof form.reset === 'function') {
            form.reset();
          }
          details.removeAttribute('open');
          focusSafe(details.querySelector('summary'));
        });
      }

      details.addEventListener('toggle', () => {
        if (!details.open) {
          return;
        }
        modalSources.forEach((other) => {
          if (other !== details && other.open) {
            other.removeAttribute('open');
          }
        });
        const firstInput =
          details.querySelector('[aria-invalid="true"]') ||
          details.querySelector(
            'input:not([type="hidden"]):not([type="checkbox"]), select, textarea'
          );
        focusSafe(firstInput);
        if (firstInput && details.dataset.catalogModalSource === 'editar' && typeof firstInput.select === 'function') {
          firstInput.select();
        }
      });
    });

    document.addEventListener('keydown', (event) => {
      if (event.key === 'Escape') {
        modalSources.forEach((details) => {
          if (details.open) {
            details.removeAttribute('open');
            focusSafe(details.querySelector('summary'));
          }
        });
      }
    });

    return false;
  }

  function initCatalogos() {
    document.querySelectorAll('[data-catalog-section]').forEach(initCatalogSection);
    const modalAutoOpened = initModals();

    if (!modalAutoOpened) {
      const firstInvalid = document.querySelector('.catalog-admin [aria-invalid="true"]');
      if (firstInvalid) {
        focusSafe(firstInvalid);
      }
    }
  }

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', initCatalogos);
  } else {
    initCatalogos();
  }
})();
