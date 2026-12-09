/**
 * Combobox buscable progresivo para selectores de opción única (UX-06).
 *
 * Mejora progresivamente todo <select data-combobox="true"> visible manteniendo
 * su id, name y value nativos para formularios POST/GET y listeners existentes
 * (solicitud_proveedor.js, filtros_reporte.js). Sin JS, el <select> estándar
 * sigue operativo sin cambios.
 */

(function () {
  'use strict';

  const SVG_NS = 'http://www.w3.org/2000/svg';
  let seq = 0;

  function crearSvg(className, paths, strokeWidth) {
    const svg = document.createElementNS(SVG_NS, 'svg');
    svg.setAttribute('class', className);
    svg.setAttribute('viewBox', '0 0 24 24');
    svg.setAttribute('fill', 'none');
    svg.setAttribute('stroke', 'currentColor');
    svg.setAttribute('stroke-width', String(strokeWidth || 1.75));
    svg.setAttribute('stroke-linecap', 'round');
    svg.setAttribute('stroke-linejoin', 'round');
    svg.setAttribute('aria-hidden', 'true');
    svg.setAttribute('focusable', 'false');
    paths.forEach((d) => {
      const path = document.createElementNS(SVG_NS, 'path');
      path.setAttribute('d', d);
      svg.appendChild(path);
    });
    return svg;
  }

  function normalizarTexto(texto) {
    return String(texto || '')
      .normalize('NFD')
      .replace(/[\u0300-\u036f]/g, '')
      .toLowerCase()
      .replace(/[^a-z0-9]+/g, ' ')
      .trim();
  }

  function normalizarPalabras(texto) {
    const norm = normalizarTexto(texto);
    return norm ? norm.split(' ') : [];
  }

  function normalizarDigitos(texto) {
    return String(texto || '').replace(/[^0-9]/g, '');
  }

  function esTokenNumerico(token) {
    const limpio = token.trim();
    return Boolean(limpio) && /^[0-9.\-/\s]+$/.test(limpio) && /[0-9]/.test(limpio);
  }

  /**
   * Distancia Damerau-Levenshtein (OSA) acotada a maxDist.
   * Devuelve un valor > maxDist cuando la distancia excede el umbral.
   */
  function distanciaEdicionAcotada(a, b, maxDist) {
    const la = a.length;
    const lb = b.length;
    if (Math.abs(la - lb) > maxDist) {
      return maxDist + 1;
    }
    if (a === b) {
      return 0;
    }

    let prev2 = null;
    let prev = new Array(lb + 1);
    for (let j = 0; j <= lb; j += 1) {
      prev[j] = j;
    }

    for (let i = 1; i <= la; i += 1) {
      const curr = new Array(lb + 1);
      curr[0] = i;
      let minFila = i;
      const ca = a.charCodeAt(i - 1);

      for (let j = 1; j <= lb; j += 1) {
        const costo = ca === b.charCodeAt(j - 1) ? 0 : 1;
        let val = Math.min(
          prev[j] + 1,
          curr[j - 1] + 1,
          prev[j - 1] + costo
        );
        if (
          prev2 !== null &&
          i > 1 &&
          j > 1 &&
          ca === b.charCodeAt(j - 2) &&
          a.charCodeAt(i - 2) === b.charCodeAt(j - 1)
        ) {
          val = Math.min(val, prev2[j - 2] + 1);
        }
        curr[j] = val;
        if (val < minFila) {
          minFila = val;
        }
      }

      if (minFila > maxDist) {
        return maxDist + 1;
      }
      prev2 = prev;
      prev = curr;
    }
    return prev[lb];
  }

  function mejorDistanciaAproximada(token, palabras) {
    if (token.length < 4) {
      return Infinity;
    }
    const maxDist = token.length >= 7 ? 2 : 1;
    let mejor = Infinity;

    for (let i = 0; i < palabras.length; i += 1) {
      const palabra = palabras[i];
      if (palabra.length < 4) {
        continue;
      }
      let dist = distanciaEdicionAcotada(token, palabra, maxDist);
      if (dist > maxDist && palabra.length > token.length + 1) {
        const dPref1 = distanciaEdicionAcotada(
          token,
          palabra.slice(0, token.length),
          maxDist
        );
        const dPref2 = distanciaEdicionAcotada(
          token,
          palabra.slice(0, token.length + 1),
          maxDist
        );
        dist = Math.min(dPref1, dPref2);
      }
      if (dist <= maxDist && dist < mejor) {
        mejor = dist;
        if (mejor === 1) {
          return 1;
        }
      }
    }
    return mejor;
  }

  function evaluarOpcion(opcion, queryRaw, queryNorm, tokens) {
    if (opcion.isEmpty) {
      return null;
    }

    // Prioridad 1: coincidencia exacta o prefijo exacto del nombre visible.
    if (queryNorm && opcion.labelNorm.startsWith(queryNorm)) {
      const sub = opcion.labelNorm === queryNorm ? 0 : 1;
      return [1, sub, 0, opcion.index];
    }

    let todosExactos = true;
    let todosEnLabel = true;
    let distanciaTotal = 0;
    let fuzzyEnKeywords = 0;
    let coincidenciasInicioPalabra = 0;

    for (let i = 0; i < tokens.length; i += 1) {
      const tok = tokens[i];
      if (tok.numerico) {
        if (opcion.digits && opcion.digits.includes(tok.digitos)) {
          if (!opcion.labelDigits.includes(tok.digitos)) {
            todosEnLabel = false;
          }
          continue;
        }
        return null;
      }

      const subTokens = tok.partes;
      for (let j = 0; j < subTokens.length; j += 1) {
        const parte = subTokens[j];
        const enLabel = opcion.labelNorm.includes(parte);
        const enTodo = enLabel || opcion.searchNorm.includes(parte);

        if (enTodo) {
          if (!enLabel) {
            todosEnLabel = false;
          }
          if (opcion.searchWords.some((w) => w.startsWith(parte))) {
            coincidenciasInicioPalabra += 1;
          }
          continue;
        }

        // Prioridad 3: coincidencia aproximada acotada (1-2 typos en tokens >= 4 chars).
        todosExactos = false;
        const dLabel = mejorDistanciaAproximada(parte, opcion.labelWords);
        if (Number.isFinite(dLabel)) {
          distanciaTotal += dLabel;
          continue;
        }
        const dTodo = mejorDistanciaAproximada(parte, opcion.searchWords);
        if (Number.isFinite(dTodo)) {
          todosEnLabel = false;
          fuzzyEnKeywords += 1;
          distanciaTotal += dTodo;
          continue;
        }
        return null;
      }
    }

    if (todosExactos) {
      const sub = todosEnLabel ? 0 : coincidenciasInicioPalabra > 0 ? 1 : 2;
      return [2, sub, 0, opcion.index];
    }
    return [3, fuzzyEnKeywords, distanciaTotal, opcion.index];
  }

  function compararRangos(a, b) {
    for (let i = 0; i < a.length; i += 1) {
      if (a[i] !== b[i]) {
        return a[i] - b[i];
      }
    }
    return 0;
  }

  function filtrarOpciones(opciones, queryRaw) {
    const limpia = String(queryRaw || '').trim();
    if (!limpia) {
      return opciones.slice();
    }

    const queryNorm = normalizarTexto(limpia);
    const rawParts = limpia.split(/\s+/).filter(Boolean);
    const tokens = [];
    for (let i = 0; i < rawParts.length; i += 1) {
      const raw = rawParts[i];
      if (esTokenNumerico(raw)) {
        const digitos = normalizarDigitos(raw);
        if (digitos) {
          tokens.push({ numerico: true, digitos });
        }
      } else {
        const partes = normalizarPalabras(raw);
        if (partes.length > 0) {
          tokens.push({ numerico: false, partes });
        }
      }
    }

    if (tokens.length === 0) {
      return opciones.slice();
    }

    const puntuadas = [];
    for (let i = 0; i < opciones.length; i += 1) {
      const rango = evaluarOpcion(opciones[i], limpia, queryNorm, tokens);
      if (rango !== null) {
        puntuadas.push({ opcion: opciones[i], rango });
      }
    }
    puntuadas.sort((a, b) => compararRangos(a.rango, b.rango));
    return puntuadas.map((item) => item.opcion);
  }

  function escaparSelectorId(id) {
    if (typeof CSS !== 'undefined' && typeof CSS.escape === 'function') {
      return CSS.escape(id);
    }
    return String(id).replace(/([ !"#$%&'()*+,./:;<=>?@[\\\]^`{|}~])/g, '\\$1');
  }

  function inicializarCombobox(select) {
    if (
      !select ||
      select.dataset.gcbInitialized === '1' ||
      select.hidden ||
      select.multiple
    ) {
      return;
    }
    select.dataset.gcbInitialized = '1';
    seq += 1;

    const baseId = select.id || `gcb_${seq}`;
    const inputId = `${baseId}_combobox`;
    const listId = `${baseId}_listbox`;
    const placeholder =
      select.getAttribute('data-combobox-placeholder') || 'Buscar…';

    const opciones = Array.from(select.options).map((opt, index) => {
      const label = (opt.textContent || '').trim();
      const keywords = (opt.getAttribute('data-keywords') || '').trim();
      const combinado = keywords ? `${label} ${keywords}` : label;
      return {
        value: opt.value,
        label,
        keywords,
        disabled: opt.disabled,
        isEmpty: opt.value === '',
        index,
        labelNorm: normalizarTexto(label),
        labelWords: normalizarPalabras(label),
        labelDigits: normalizarDigitos(label),
        searchNorm: normalizarTexto(combinado),
        searchWords: normalizarPalabras(combinado),
        digits: normalizarDigitos(combinado),
      };
    });

    const tieneOpcionVacia = opciones.some((o) => o.isEmpty && !o.disabled);

    const root = document.createElement('div');
    root.className = 'gcb';

    const control = document.createElement('div');
    control.className = 'gcb-control';

    const input = document.createElement('input');
    input.type = 'text';
    input.id = inputId;
    input.className = 'gcb-input';
    input.setAttribute('role', 'combobox');
    input.setAttribute('aria-expanded', 'false');
    input.setAttribute('aria-autocomplete', 'list');
    input.setAttribute('aria-controls', listId);
    input.setAttribute('aria-haspopup', 'listbox');
    input.setAttribute('autocomplete', 'off');
    input.setAttribute('spellcheck', 'false');
    input.placeholder = placeholder;
    input.disabled = select.disabled;

    const invalidDesdeServidor = select.getAttribute('aria-invalid') === 'true';
    if (invalidDesdeServidor) {
      input.setAttribute('aria-invalid', 'true');
    }
    if (select.required) {
      input.setAttribute('aria-required', 'true');
    }
    const describedBy = select.getAttribute('aria-describedby');
    if (describedBy) {
      input.setAttribute('aria-describedby', describedBy);
    }

    const clearBtn = document.createElement('button');
    clearBtn.type = 'button';
    clearBtn.className = 'gcb-clear';
    clearBtn.setAttribute('aria-label', 'Limpiar selección');
    clearBtn.hidden = true;
    clearBtn.disabled = select.disabled;
    clearBtn.appendChild(crearSvg('gcb-icon', ['M18 6 6 18', 'm6 6 12 12'], 1.75));

    const toggleBtn = document.createElement('button');
    toggleBtn.type = 'button';
    toggleBtn.className = 'gcb-toggle';
    toggleBtn.tabIndex = -1;
    toggleBtn.setAttribute('aria-label', 'Desplegar opciones');
    toggleBtn.disabled = select.disabled;
    toggleBtn.appendChild(crearSvg('gcb-chevron', ['m6 9 6 6 6-6'], 1.75));

    const list = document.createElement('ul');
    list.id = listId;
    list.className = 'gcb-list';
    list.setAttribute('role', 'listbox');
    list.hidden = true;

    // Reconectar el <label for="..."> al input visible y vincularlo al listbox.
    if (select.id) {
      const label = document.querySelector(
        `label[for="${escaparSelectorId(select.id)}"]`
      );
      if (label) {
        if (!label.id) {
          label.id = `${select.id}_label`;
        }
        label.htmlFor = inputId;
        list.setAttribute('aria-labelledby', label.id);
      } else {
        list.setAttribute('aria-label', placeholder);
      }

      // Enlaces del resumen de errores (#id_campo) enfocan el combobox visible.
      document
        .querySelectorAll(`a[href="#${escaparSelectorId(select.id)}"]`)
        .forEach((enlace) => {
          enlace.addEventListener('click', (event) => {
            event.preventDefault();
            input.focus();
            input.scrollIntoView({ block: 'center', behavior: 'auto' });
          });
        });
    } else {
      list.setAttribute('aria-label', placeholder);
    }

    // Reemplazar en el DOM manteniendo el <select> nativo oculto dentro de .gcb.
    select.parentNode.insertBefore(root, select);
    select.classList.add('gcb-native');
    select.setAttribute('aria-hidden', 'true');
    select.tabIndex = -1;
    root.appendChild(select);
    control.appendChild(input);
    control.appendChild(clearBtn);
    control.appendChild(toggleBtn);
    root.appendChild(control);
    root.appendChild(list);

    let abierto = false;
    let visibles = opciones.slice();
    let indiceActivo = -1;
    let escribiendo = false;
    let cambioInterno = false;
    let errorValidacion;

    function opcionActual() {
      return opciones.find((o) => o.value === select.value) || null;
    }

    function sincronizarDesdeSelect() {
      const actual = opcionActual();
      const tieneValor = Boolean(actual && !actual.isEmpty);
      input.value = tieneValor ? actual.label : '';
      clearBtn.hidden = !tieneValor || !tieneOpcionVacia || select.disabled;
      root.classList.toggle('gcb--has-value', !clearBtn.hidden);
      if (errorValidacion && select.validity.valid) {
        errorValidacion.hidden = true;
        if (!invalidDesdeServidor) {
          input.removeAttribute('aria-invalid');
        }
        if (describedBy) {
          input.setAttribute('aria-describedby', describedBy);
        } else {
          input.removeAttribute('aria-describedby');
        }
      }
    }

    function actualizarPosicionPanel() {
      const rect = control.getBoundingClientRect();
      const espacioAbajo = window.innerHeight - rect.bottom;
      const espacioArriba = rect.top;
      const abrirArriba = espacioAbajo < 220 && espacioArriba > espacioAbajo;
      root.classList.toggle('gcb--dropup', abrirArriba);
    }

    function actualizarActivo(nuevoIndice, hacerScroll) {
      const items = list.querySelectorAll('.gcb-option');
      if (items.length === 0) {
        indiceActivo = -1;
        input.removeAttribute('aria-activedescendant');
        return;
      }
      const acotado = Math.max(0, Math.min(nuevoIndice, items.length - 1));
      indiceActivo = acotado;
      items.forEach((item, idx) => {
        item.classList.toggle('gcb-option--active', idx === acotado);
      });
      const activo = items[acotado];
      input.setAttribute('aria-activedescendant', activo.id);
      if (hacerScroll && typeof activo.scrollIntoView === 'function') {
        activo.scrollIntoView({ block: 'nearest' });
      }
    }

    function renderizarOpciones(lista, queryMostrada) {
      visibles = lista.filter((o) => !o.disabled);
      list.textContent = '';

      if (visibles.length === 0) {
        const vacio = document.createElement('li');
        vacio.className = 'gcb-empty';
        vacio.setAttribute('role', 'presentation');
        vacio.textContent = `Sin resultados para «${queryMostrada}»`;
        list.appendChild(vacio);
        indiceActivo = -1;
        input.removeAttribute('aria-activedescendant');
        return;
      }

      const valorSeleccionado = select.value;
      let idxSeleccionado = -1;

      visibles.forEach((opt, idx) => {
        const li = document.createElement('li');
        li.id = `${listId}_opt_${opt.index}`;
        li.className = 'gcb-option';
        if (opt.isEmpty) {
          li.classList.add('gcb-option--empty-choice');
        }
        li.setAttribute('role', 'option');
        const esSeleccionado = opt.value === valorSeleccionado;
        li.setAttribute('aria-selected', esSeleccionado ? 'true' : 'false');
        li.dataset.value = opt.value;

        const span = document.createElement('span');
        span.className = 'gcb-option-text';
        span.textContent = opt.label;
        li.appendChild(span);

        if (esSeleccionado && !opt.isEmpty) {
          li.appendChild(crearSvg('gcb-option-check', ['M20 6 9 17l-5-5'], 2));
        }

        li.addEventListener('mousedown', (event) => {
          event.preventDefault();
        });
        li.addEventListener('click', () => {
          seleccionarValor(opt.value, true);
        });
        li.addEventListener('mousemove', () => {
          if (indiceActivo !== idx) {
            actualizarActivo(idx, false);
          }
        });

        list.appendChild(li);
        if (esSeleccionado) {
          idxSeleccionado = idx;
        }
      });

      const inicial = escribiendo
        ? 0
        : idxSeleccionado >= 0
          ? idxSeleccionado
          : 0;
      actualizarActivo(inicial, true);
    }

    function abrir(usarFiltro) {
      if (select.disabled) {
        return;
      }
      abierto = true;
      root.classList.add('gcb--open');
      input.setAttribute('aria-expanded', 'true');
      list.hidden = false;
      actualizarPosicionPanel();

      const consulta = usarFiltro ? input.value : '';
      const filtradas = usarFiltro ? filtrarOpciones(opciones, consulta) : opciones;
      renderizarOpciones(filtradas, consulta.trim());
    }

    function cerrar(reconciliarTexto) {
      if (!abierto && !reconciliarTexto) {
        return;
      }
      abierto = false;
      escribiendo = false;
      root.classList.remove('gcb--open');
      root.classList.remove('gcb--dropup');
      input.setAttribute('aria-expanded', 'false');
      input.removeAttribute('aria-activedescendant');
      list.hidden = true;

      if (reconciliarTexto) {
        if (input.value.trim() === '' && tieneOpcionVacia && select.value !== '') {
          seleccionarValor('', false);
        } else {
          sincronizarDesdeSelect();
        }
      }
    }

    function seleccionarValor(nuevoValor, cerrarPanel) {
      const previo = select.value;
      select.value = nuevoValor;
      sincronizarDesdeSelect();
      if (cerrarPanel) {
        cerrar(false);
      }
      if (nuevoValor !== previo) {
        cambioInterno = true;
        try {
          select.dispatchEvent(new Event('change', { bubbles: true }));
        } finally {
          cambioInterno = false;
        }
      }
    }

    // Evita que eventos change del <input> auxiliar disparen auto-submit del form
    // (p. ej. filtros_reporte.js en /gestion/reportes/gastos/).
    input.addEventListener('change', (event) => {
      event.stopPropagation();
    });

    input.addEventListener('focus', () => {
      if (!abierto) {
        escribiendo = false;
        abrir(false);
      }
    });

    input.addEventListener('click', () => {
      if (!abierto) {
        escribiendo = false;
        abrir(false);
      }
    });

    input.addEventListener('input', () => {
      escribiendo = true;
      const consulta = input.value;
      if (!abierto) {
        abrir(true);
        return;
      }
      renderizarOpciones(filtrarOpciones(opciones, consulta), consulta.trim());
    });

    input.addEventListener('keydown', (event) => {
      switch (event.key) {
        case 'ArrowDown':
          event.preventDefault();
          if (!abierto) {
            const actual = opcionActual();
            const tieneConsulta = Boolean(
              input.value.trim() &&
                (!actual || actual.isEmpty || input.value.trim() !== actual.label)
            );
            escribiendo = tieneConsulta;
            abrir(tieneConsulta);
          } else if (visibles.length > 0) {
            const sig = indiceActivo < visibles.length - 1 ? indiceActivo + 1 : 0;
            actualizarActivo(sig, true);
          }
          break;
        case 'ArrowUp':
          event.preventDefault();
          if (!abierto) {
            const actual = opcionActual();
            const tieneConsulta = Boolean(
              input.value.trim() &&
                (!actual || actual.isEmpty || input.value.trim() !== actual.label)
            );
            escribiendo = tieneConsulta;
            abrir(tieneConsulta);
          } else if (visibles.length > 0) {
            const ant = indiceActivo > 0 ? indiceActivo - 1 : visibles.length - 1;
            actualizarActivo(ant, true);
          }
          break;
        case 'Home':
          if (abierto && visibles.length > 0) {
            event.preventDefault();
            actualizarActivo(0, true);
          }
          break;
        case 'End':
          if (abierto && visibles.length > 0) {
            event.preventDefault();
            actualizarActivo(visibles.length - 1, true);
          }
          break;
        case 'Enter':
          if (abierto) {
            event.preventDefault();
            event.stopPropagation();
            if (indiceActivo >= 0 && indiceActivo < visibles.length) {
              seleccionarValor(visibles[indiceActivo].value, true);
            } else {
              cerrar(true);
            }
          }
          break;
        case 'Escape':
          if (abierto) {
            event.preventDefault();
            sincronizarDesdeSelect();
            cerrar(false);
          } else {
            sincronizarDesdeSelect();
          }
          break;
        case 'Tab':
          cerrar(true);
          break;
        default:
          break;
      }
    });

    input.addEventListener('blur', () => {
      window.requestAnimationFrame(() => {
        if (!root.contains(document.activeElement)) {
          cerrar(true);
        }
      });
    });

    clearBtn.addEventListener('mousedown', (event) => {
      event.preventDefault();
    });
    clearBtn.addEventListener('click', () => {
      seleccionarValor('', true);
      input.focus();
    });

    toggleBtn.addEventListener('mousedown', (event) => {
      event.preventDefault();
    });
    toggleBtn.addEventListener('click', () => {
      if (abierto) {
        cerrar(true);
      } else {
        input.focus();
        if (!abierto) {
          escribiendo = false;
          abrir(false);
        }
      }
    });

    document.addEventListener('pointerdown', (event) => {
      if (abierto && !root.contains(event.target)) {
        cerrar(true);
      }
    });

    select.addEventListener('change', () => {
      if (!cambioInterno) {
        sincronizarDesdeSelect();
      }
    });

    select.addEventListener('invalid', (event) => {
      event.preventDefault();
      if (!errorValidacion) {
        errorValidacion = document.createElement('p');
        errorValidacion.className = 'gcb-error';
        errorValidacion.id = `${baseId}_combobox_error`;
        root.appendChild(errorValidacion);
      }
      errorValidacion.textContent = select.validity.valueMissing
        ? 'Seleccioná una opción de la lista.'
        : select.validationMessage;
      errorValidacion.hidden = false;
      input.setAttribute('aria-invalid', 'true');
      const descripcion = describedBy ? `${describedBy} ${errorValidacion.id}` : errorValidacion.id;
      input.setAttribute('aria-describedby', descripcion);
      const primeroInvalido = select.form?.querySelector('input:invalid, select:invalid, textarea:invalid');
      if (!select.form || primeroInvalido === select) {
        input.focus();
      }
    });

    sincronizarDesdeSelect();
  }

  function iniciarTodos() {
    document
      .querySelectorAll('select[data-combobox="true"]')
      .forEach(inicializarCombobox);
  }

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', iniciarTodos);
  } else {
    iniciarTodos();
  }
})();
