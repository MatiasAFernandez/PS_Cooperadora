/**
 * Editor de campos de formularios — PS_Cooperadora
 * Mejora progresiva sin dependencias:
 *  - Muestra/oculta el cuadro de opciones y el check «Obligatorio» según el tipo elegido.
 *  - Actualiza en vivo la vista previa del campo usando sólo APIs DOM seguras (sin innerHTML).
 *  - Conserva 100 % de la funcionalidad y una vista previa SSR útil sin JavaScript.
 */
(function () {
  'use strict';

  const TIPOS_CON_OPCIONES = new Set(['seleccion', 'multiple', 'radio']);

  function parseOpciones(texto) {
    const resultado = [];
    const lineas = (texto || '').split(/\r?\n/);
    for (const linea of lineas) {
      const limpia = linea.trim();
      if (!limpia) {
        continue;
      }
      const sep = limpia.indexOf('|');
      const etiqueta = sep >= 0 ? limpia.slice(sep + 1).trim() || limpia.slice(0, sep).trim() : limpia;
      resultado.push(etiqueta);
      if (resultado.length >= 6) {
        break;
      }
    }
    return resultado;
  }

  function crearElemento(tag, className, textContent) {
    const el = document.createElement(tag);
    if (className) {
      el.className = className;
    }
    if (textContent !== undefined) {
      el.textContent = textContent;
    }
    return el;
  }

  function initEditor() {
    const form = document.querySelector('[data-campo-editor]');
    if (!form) {
      return;
    }

    const esBase = form.dataset.campoBase === 'true';
    const requeridoInicial = form.dataset.campoRequerido === 'true';
    const esCatalogoCentros = form.dataset.catalogoCentros === 'true';
    const opcionesBaseVisibles = form.dataset.opcionesVisibles === 'true';

    const inputEtiqueta = form.querySelector('#id_etiqueta');
    const selectTipo = form.querySelector('#id_tipo');
    const textareaAyuda = form.querySelector('#id_ayuda');
    const textareaOpciones = form.querySelector('#id_opciones');
    const checkRequerido = form.querySelector('#id_requerido');
    const checkActivo = form.querySelector('#id_activo');

    const grupoOpciones = form.querySelector('[data-campo-opciones-group]');
    const grupoRequerido = form.querySelector('[data-campo-requerido-group]');
    const previewContainer = document.querySelector('[data-campo-preview]');
    const retiredBadge = document.querySelector('[data-preview-retired]');

    function tipoActual() {
      if (esBase) {
        return 'base';
      }
      return selectTipo ? selectTipo.value : 'texto';
    }

    function actualizarVisibilidad() {
      const tipo = tipoActual();
      const usaLista =
        TIPOS_CON_OPCIONES.has(tipo) || (tipo === 'base' && opcionesBaseVisibles);
      if (grupoOpciones) {
        grupoOpciones.hidden = !usaLista;
      }
      if (grupoRequerido) {
        grupoRequerido.hidden = tipo === 'seccion';
      }
    }

    function renderVistaPrevia() {
      if (!previewContainer) {
        return;
      }

      const tipo = tipoActual();
      const etiqueta = (inputEtiqueta ? inputEtiqueta.value : '').trim();
      const ayuda = (textareaAyuda ? textareaAyuda.value : '').trim();
      const esObligatorio = checkRequerido ? checkRequerido.checked : requeridoInicial;
      const esActivo = checkActivo ? checkActivo.checked : true;
      const opciones = parseOpciones(textareaOpciones ? textareaOpciones.value : '');

      if (retiredBadge) {
        retiredBadge.hidden = esActivo;
      }

      previewContainer.replaceChildren();

      if (tipo === 'seccion') {
        const box = crearElemento('div', 'gestion-preview-section');
        box.appendChild(
          crearElemento('p', 'gestion-preview-section-title', etiqueta || 'Título de la sección')
        );
        if (ayuda) {
          box.appendChild(crearElemento('p', 'gestion-preview-help', ayuda));
        }
        previewContainer.appendChild(box);
        return;
      }

      if (tipo === 'casilla') {
        const fila = crearElemento('div', 'gestion-preview-check');
        const box = crearElemento('span', 'gestion-preview-box');
        box.setAttribute('aria-hidden', 'true');
        const texto = crearElemento('span');
        texto.appendChild(document.createTextNode(etiqueta || 'Etiqueta de confirmación'));
        if (!esObligatorio) {
          texto.appendChild(document.createTextNode(' '));
          texto.appendChild(crearElemento('span', 'field-optional', '(Opcional)'));
        }
        fila.append(box, texto);
        previewContainer.appendChild(fila);
        if (ayuda) {
          previewContainer.appendChild(crearElemento('p', 'gestion-preview-help', ayuda));
        }
        return;
      }

      const wrap = crearElemento('div', 'gestion-preview-field');
      const label = crearElemento('p', 'gestion-preview-label');
      label.appendChild(document.createTextNode(etiqueta || 'Nombre del campo'));
      if (!esObligatorio) {
        label.appendChild(crearElemento('span', 'field-optional', '(Opcional)'));
      }
      wrap.appendChild(label);

      if (tipo === 'parrafo') {
        const ctrl = crearElemento(
          'div',
          'gestion-preview-control gestion-preview-textarea',
          'Texto descriptivo…'
        );
        ctrl.setAttribute('aria-hidden', 'true');
        wrap.appendChild(ctrl);
      } else if (
        tipo === 'seleccion' ||
        esCatalogoCentros ||
        (tipo === 'base' && opcionesBaseVisibles)
      ) {
        const ctrl = crearElemento('div', 'gestion-preview-control gestion-preview-select');
        ctrl.setAttribute('aria-hidden', 'true');
        ctrl.appendChild(crearElemento('span', '', opciones[0] || 'Seleccioná…'));
        wrap.appendChild(ctrl);
      } else if (tipo === 'multiple' || tipo === 'radio') {
        const lista = crearElemento('ul', 'gestion-preview-choices');
        lista.setAttribute('aria-hidden', 'true');
        const items = opciones.length ? opciones : ['Opción 1', 'Opción 2'];
        const marcador = tipo === 'multiple' ? 'gestion-preview-box' : 'gestion-preview-radio';
        for (const textoOpc of items) {
          const li = crearElemento('li');
          li.append(crearElemento('span', marcador), crearElemento('span', '', textoOpc));
          lista.appendChild(li);
        }
        wrap.appendChild(lista);
      } else if (tipo === 'documento') {
        const fileBox = crearElemento('div', 'gestion-preview-file');
        fileBox.setAttribute('aria-hidden', 'true');
        fileBox.appendChild(crearElemento('span', '', 'Adjuntar archivo · PDF, JPEG o PNG'));
        wrap.appendChild(fileBox);
      } else {
        const ctrl = crearElemento('div', 'gestion-preview-control', 'Respuesta del solicitante…');
        ctrl.setAttribute('aria-hidden', 'true');
        wrap.appendChild(ctrl);
      }

      if (ayuda) {
        wrap.appendChild(crearElemento('p', 'gestion-preview-help', ayuda));
      }
      previewContainer.appendChild(wrap);
    }

    function actualizarTodo() {
      actualizarVisibilidad();
      renderVistaPrevia();
    }

    for (const el of [inputEtiqueta, textareaAyuda, textareaOpciones]) {
      if (el) {
        el.addEventListener('input', renderVistaPrevia);
      }
    }
    for (const el of [selectTipo, checkRequerido, checkActivo]) {
      if (el) {
        el.addEventListener('change', actualizarTodo);
      }
    }

    actualizarTodo();
  }

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', initEditor);
  } else {
    initEditor();
  }
})();
