/**
 * Gestión de Catálogos y Parámetros Operativos — PS_Cooperadora
 * Comportamiento nativo progresivo para la administración de Centros de Costo:
 *  - Búsqueda y filtrado reactivo por código, nombre y estado.
 *  - Panel «+ Nuevo centro» con botón Cancelar, cierre con Escape y retorno de foco.
 *  - Diálogo modal <dialog> progresivo para Editar y Desactivar centros de costo
 *    (con guarda pointerdown en backdrop, tecla Escape, retorno de foco y reapertura
 *    automática ante errores de servidor).
 *  - Conserva 100% de la funcionalidad mediante POST estándar sin JavaScript.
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

  function initCatalogos() {
    const toolsContainer = document.querySelector('[data-catalog-tools]');
    const searchInput = document.getElementById('catalog-search');
    const statusSelect = document.getElementById('catalog-status');
    const countNotice = document.querySelector('[data-catalog-count]');
    const emptyNotice = document.querySelector('[data-catalog-empty]');
    const catalogTable =
      document.querySelector('[data-catalog-centros-table]') ||
      document.querySelector('.catalog-table');
    const rows = Array.from(document.querySelectorAll('[data-catalog-row]'));
    const totalCount = rows.length;
    const totalActiveCount = rows.filter((r) => r.getAttribute('data-status') === 'activo').length;

    // 1. Mostrar herramientas de búsqueda y filtrado al disponer de JavaScript
    if (toolsContainer) {
      toolsContainer.hidden = false;
      toolsContainer.removeAttribute('hidden');
    }

    function updateCount(visibleCount, isFiltered) {
      if (!countNotice) {
        return;
      }
      if (isFiltered) {
        countNotice.textContent = `Mostrando ${visibleCount} de ${totalCount} ${totalCount === 1 ? 'centro' : 'centros'}`;
      } else {
        const label = totalCount === 1 ? 'centro' : 'centros';
        const actLabel = totalActiveCount === 1 ? 'activo' : 'activos';
        countNotice.textContent = `${totalCount} ${label} · ${totalActiveCount} ${actLabel}`;
      }
    }

    function normalize(text) {
      return (text || '')
        .toLowerCase()
        .normalize('NFD')
        .replace(/[\u0300-\u036f]/g, '')
        .trim();
    }

    // 2. Filtrado reactivo en cliente (búsqueda textual + estado activo/inactivo)
    function filterRows() {
      const query = searchInput ? normalize(searchInput.value) : '';
      const filterStatus = statusSelect ? statusSelect.value : '';
      let visibleCount = 0;

      rows.forEach((row) => {
        const codeEl = row.querySelector('[data-catalog-code]');
        const nameEl = row.querySelector('[data-catalog-name]');
        const codeRaw = row.getAttribute('data-catalog-code') || (codeEl ? codeEl.textContent : '');
        const codeText = normalize(codeRaw);
        const nameText = nameEl ? normalize(nameEl.textContent) : '';
        const rowStatus = row.getAttribute('data-status') || '';

        const matchesQuery = !query || codeText.includes(query) || nameText.includes(query);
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

      updateCount(visibleCount, Boolean(query || filterStatus));

      if (emptyNotice) {
        if (visibleCount === 0) {
          emptyNotice.hidden = false;
          emptyNotice.removeAttribute('hidden');
          if (catalogTable) {
            catalogTable.style.display = 'none';
          }
        } else {
          emptyNotice.hidden = true;
          emptyNotice.setAttribute('hidden', '');
          if (catalogTable) {
            catalogTable.style.display = '';
          }
        }
      }
    }

    if (rows.length) {
      updateCount(totalCount, false);
    }

    if (searchInput) {
      searchInput.addEventListener('input', filterRows);
      searchInput.addEventListener('search', filterRows);
    }

    if (statusSelect) {
      statusSelect.addEventListener('change', filterRows);
    }

    // 3. Paneles de alta («+ Nuevo centro» / «+ Nuevo proveedor frecuente») con Cancelar, Escape y foco inicial
    document.querySelectorAll('[data-catalog-create]').forEach((createDetails) => {
      const createSummary = createDetails.querySelector('summary');
      const createForm = createDetails.querySelector('form');
      const cancelCreateBtn = createDetails.querySelector('[data-catalog-cancel-create]');

      function closeCreatePanel() {
        if (createForm && !createForm.querySelector('.errorlist') && typeof createForm.reset === 'function') {
          createForm.reset();
        }
        createDetails.removeAttribute('open');
        focusSafe(createSummary);
      }

      if (cancelCreateBtn) {
        cancelCreateBtn.hidden = false;
        cancelCreateBtn.addEventListener('click', closeCreatePanel);
      }

      createDetails.addEventListener('toggle', () => {
        if (!createDetails.open) {
          return;
        }
        const invalid = createDetails.querySelector('[aria-invalid="true"]');
        const firstInput =
          invalid ||
          createDetails.querySelector('input:not([type="hidden"]):not([type="checkbox"]), select, textarea');
        focusSafe(firstInput);
      });

      createDetails.addEventListener('keydown', (event) => {
        if (event.key === 'Escape' && createDetails.open) {
          event.preventDefault();
          closeCreatePanel();
        }
      });
    });

    // 4. Diálogo modal nativo (<dialog>) para Editar y Desactivar centros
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
        if (!activeForm.querySelector('[aria-invalid="true"]') && typeof activeForm.reset === 'function') {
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

        dialogTitle.textContent = sourceDetails.dataset.modalTitle || 'Centro de costo';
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
        const returnFocusTo = activeTrigger;
        activeTrigger = null;
        startedOnBackdrop = false;
        restoreMountedForm();
        focusSafe(returnFocusTo);
      });

      // Reabrir automáticamente el modal correspondiente ante error de validación del servidor
      const autoOpenSource = document.querySelector('[data-catalog-modal-source][data-modal-auto-open="1"]');
      if (autoOpenSource) {
        openModal(autoOpenSource, autoOpenSource.querySelector('summary'));
        return;
      }
    } else {
      // Respaldo progresivo si el navegador no soporta <dialog>.showModal()
      modalSources.forEach((details) => {
        details.addEventListener('toggle', () => {
          if (details.open) {
            modalSources.forEach((other) => {
              if (other !== details && other.open) {
                other.removeAttribute('open');
              }
            });
            const nameInput = details.querySelector('input[name="nombre"]');
            if (nameInput) {
              focusSafe(nameInput);
              nameInput.select();
            }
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

      document.addEventListener('click', (event) => {
        modalSources.forEach((details) => {
          if (details.open && !details.contains(event.target)) {
            details.removeAttribute('open');
          }
        });
      });
    }

    // 5. Foco accesible en errores del servidor fuera de modal (p. ej. alta o parámetros ATP)
    const firstInvalid = document.querySelector('[aria-invalid="true"]');
    if (firstInvalid) {
      focusSafe(firstInvalid);
    }
  }

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', initCatalogos);
  } else {
    initCatalogos();
  }
})();
