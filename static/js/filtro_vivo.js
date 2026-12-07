/**
 * Filtrado dinámico en vivo — PS_Cooperadora
 * Mejora progresiva sin dependencias ni innerHTML para formularios GET:
 *  - Debounce (~250 ms) al escribir en campos de búsqueda.
 *  - Actualización inmediata al cambiar selectores <select>.
 *  - Cancelación de pedidos anteriores con AbortController.
 *  - Reemplazo seguro del DOM con DOMParser + replaceChildren (sin innerHTML).
 *  - Conserva foco, cursor, botón Filtrar y degradación segura ante 403/500/red.
 */
(function () {
  'use strict';

  const DEBOUNCE_MS = 250;
  const MENSAJE_ERROR_RED =
    'No se pudo actualizar el listado. Usá el botón Filtrar para reintentar.';

  function construirUrl(form) {
    const action = form.getAttribute('action') || window.location.pathname;
    const url = new URL(action, window.location.origin);
    const params = new URLSearchParams();
    const datos = new FormData(form);
    for (const [clave, valor] of datos.entries()) {
      const texto = String(valor).trim();
      if (texto) {
        params.set(clave, texto);
      }
    }
    url.search = params.toString();
    return url.pathname + url.search;
  }

  function esMismoOrigen(urlDestino) {
    try {
      return new URL(urlDestino, window.location.origin).origin === window.location.origin;
    } catch (_err) {
      return false;
    }
  }

  function anunciarTexto(texto) {
    const estado = document.querySelector('[data-live-status]');
    if (estado) {
      estado.textContent = texto;
    }
  }

  function sincronizarEnlaceLimpiar(form, doc, selectorObjetivo) {
    const accionesActual = form.querySelector('[data-live-actions]');
    if (!accionesActual) {
      return;
    }
    const formulariosDoc = Array.from(doc.querySelectorAll('form[data-live-filter]'));
    const formNuevo = formulariosDoc.find(function (candidato) {
      return candidato.dataset.liveTarget === selectorObjetivo;
    });
    const accionesNuevo = formNuevo ? formNuevo.querySelector('[data-live-actions]') : null;
    const enlaceActual = accionesActual.querySelector('a');
    const enlaceNuevo = accionesNuevo ? accionesNuevo.querySelector('a') : null;

    if (enlaceNuevo) {
      if (enlaceActual) {
        enlaceActual.setAttribute('href', enlaceNuevo.getAttribute('href') || '');
        enlaceActual.className = enlaceNuevo.className;
        enlaceActual.textContent = enlaceNuevo.textContent;
      } else {
        accionesActual.appendChild(document.importNode(enlaceNuevo, true));
      }
    } else if (enlaceActual) {
      enlaceActual.remove();
    }
  }

  function inicializarFormulario(form) {
    const selectorObjetivo = form.dataset.liveTarget;
    if (!selectorObjetivo) {
      return;
    }

    let timerId = null;
    let controller = null;

    function cancelarTimer() {
      if (timerId !== null) {
        window.clearTimeout(timerId);
        timerId = null;
      }
    }

    function anunciarResumen(contenedor) {
      if (!contenedor) {
        return;
      }
      const resumen = contenedor.querySelector('[data-live-summary]');
      if (resumen) {
        anunciarTexto((resumen.textContent || '').trim());
      }
    }

    async function ejecutarConsulta(opciones) {
      const manual = Boolean(opciones && opciones.manual);
      const objetivo = document.querySelector(selectorObjetivo);
      if (!objetivo) {
        return;
      }

      const url = construirUrl(form);
      if (controller) {
        controller.abort();
      }
      const controladorActual = new AbortController();
      controller = controladorActual;
      objetivo.setAttribute('aria-busy', 'true');

      try {
        const respuesta = await window.fetch(url, {
          headers: { 'X-Requested-With': 'XMLHttpRequest' },
          signal: controladorActual.signal,
          credentials: 'same-origin',
        });

        if (controladorActual.signal.aborted) {
          return;
        }

        if (respuesta.status === 403) {
          window.location.assign(url);
          return;
        }

        if (respuesta.status >= 500) {
          if (manual) {
            window.location.assign(url);
          } else {
            anunciarTexto(MENSAJE_ERROR_RED);
          }
          return;
        }

        const html = await respuesta.text();
        if (controladorActual.signal.aborted) {
          return;
        }

        const parser = new window.DOMParser();
        const doc = parser.parseFromString(html, 'text/html');
        const nuevoObjetivo = doc.querySelector(selectorObjetivo);
        if (!nuevoObjetivo) {
          if (respuesta.redirected && respuesta.url && esMismoOrigen(respuesta.url)) {
            window.location.assign(respuesta.url);
            return;
          }
          if (manual) {
            window.location.assign(url);
          } else {
            anunciarTexto(MENSAJE_ERROR_RED);
          }
          return;
        }

        objetivo.replaceChildren(...nuevoObjetivo.childNodes);
        sincronizarEnlaceLimpiar(form, doc, selectorObjetivo);

        if (respuesta.ok && window.history && window.history.replaceState) {
          window.history.replaceState(null, '', url);
        }
        anunciarResumen(objetivo);
      } catch (err) {
        if (err && err.name === 'AbortError') {
          return;
        }
        if (manual) {
          window.location.assign(url);
        } else {
          anunciarTexto(MENSAJE_ERROR_RED);
        }
      } finally {
        if (controller === controladorActual) {
          controller = null;
          const objetivoActual = document.querySelector(selectorObjetivo);
          if (objetivoActual) {
            objetivoActual.removeAttribute('aria-busy');
          }
        }
      }
    }

    function programarConsulta() {
      cancelarTimer();
      timerId = window.setTimeout(function () {
        timerId = null;
        ejecutarConsulta({ manual: false });
      }, DEBOUNCE_MS);
    }

    form.addEventListener('input', function (event) {
      const target = event.target;
      if (
        target instanceof HTMLInputElement &&
        (target.type === 'search' || target.type === 'text')
      ) {
        programarConsulta();
      }
    });

    form.addEventListener('search', function (event) {
      if (event.target instanceof HTMLInputElement) {
        cancelarTimer();
        ejecutarConsulta({ manual: false });
      }
    });

    form.addEventListener('change', function (event) {
      if (event.target instanceof HTMLSelectElement) {
        cancelarTimer();
        ejecutarConsulta({ manual: false });
      }
    });

    form.addEventListener('submit', function (event) {
      event.preventDefault();
      cancelarTimer();
      ejecutarConsulta({ manual: true });
    });
  }

  function init() {
    document
      .querySelectorAll('form[data-live-filter][data-live-target]')
      .forEach(inicializarFormulario);
  }

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', init);
  } else {
    init();
  }
})();
