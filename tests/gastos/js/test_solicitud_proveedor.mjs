/**
 * Pruebas unitarias en Node.js del módulo static/gastos/js/solicitud_proveedor.js (G04 / #296).
 *
 * Verifica:
 * - Al seleccionar un proveedor frecuente en compra directa, oculta campos manuales y
 *   muestra el panel de verificación con nombre, CUIT/CUIL, CBU o alias y correo.
 * - Al limpiar la selección, restaura campos manuales y oculta/reinicia el panel.
 * - Ante datos manuales presentes en la carga inicial (error de conflicto), mantiene
 *   visible el bloque manual y oculto el panel.
 */

import assert from 'node:assert/strict';
import { createRequire } from 'node:module';
import test from 'node:test';

const require = createRequire(import.meta.url);
const solicitudProveedor = require('../../../static/gastos/js/solicitud_proveedor.js');

class FakeNode {
  constructor(tag, { value = '', hidden = false, textContent = '', attrs = {} } = {}) {
    this.tagName = tag.toUpperCase();
    this.value = value;
    this.hidden = hidden;
    this.textContent = textContent;
    this.dataset = {};
    this._attrs = { ...attrs };
    this._listeners = new Map();
    this._queries = new Map();
    this._queryAll = new Map();
    this._closest = new Map();
  }

  getAttribute(name) {
    return Object.prototype.hasOwnProperty.call(this._attrs, name)
      ? this._attrs[name]
      : null;
  }

  addEventListener(type, fn) {
    if (!this._listeners.has(type)) {
      this._listeners.set(type, []);
    }
    this._listeners.get(type).push(fn);
  }

  dispatchEvent(evento) {
    const type = typeof evento === 'string' ? evento : evento.type;
    for (const fn of this._listeners.get(type) || []) {
      fn({ type, target: this });
    }
  }

  closest(selector) {
    return this._closest.get(selector) || null;
  }

  querySelector(selector) {
    return this._queries.get(selector) || null;
  }

  querySelectorAll(selector) {
    return this._queryAll.get(selector) || [];
  }
}

function crearEscenario({
  valorInicial = '',
  manualInicial = '',
  catalogo = {
    '10': {
      nombre: 'Ferretería Norte S.R.L.',
      identificacion: '30-70965354-3',
      cbu_alias: 'ferreteria.norte.coop',
      correo_comprobante: 'cobros@ferreteria.test',
    },
  },
} = {}) {
  const select = new FakeNode('select', { value: valorInicial });
  const scope = new FakeNode('div');
  const provSection = new FakeNode('div', {
    attrs: { 'data-prov-catalog': 'ns-proveedores-frecuentes-datos' },
  });
  const manualBox = new FakeNode('div');
  const panelBox = new FakeNode('div', { hidden: true });
  const camposPanel = {
    nombre: new FakeNode('dd', { textContent: '—' }),
    identificacion: new FakeNode('dd', { textContent: '—' }),
    cbu_alias: new FakeNode('dd', { textContent: '—' }),
    correo_comprobante: new FakeNode('dd', { textContent: '—' }),
  };
  for (const [clave, nodo] of Object.entries(camposPanel)) {
    panelBox._queries.set(`[data-prov-field="${clave}"]`, nodo);
  }

  const inputTitular = new FakeNode('input', { value: manualInicial });
  const inputCbu = new FakeNode('input', { value: '' });
  manualBox._queryAll.set('input[type="text"], input[type="email"]', [
    inputTitular,
    inputCbu,
  ]);

  const scriptJson = new FakeNode('script', {
    textContent: JSON.stringify(catalogo),
  });

  select._closest.set(
    '[data-transfer-container], #ns-transfer-details, form',
    scope
  );
  select._closest.set('[data-prov-catalog]', provSection);

  scope._queries.set('[data-transfer-manual]', manualBox);
  scope._queries.set('[data-prov-panel], [data-prov-note]', panelBox);
  scope._queries.set('[data-prov-catalog]', provSection);

  const doc = {
    getElementById(id) {
      return id === 'ns-proveedores-frecuentes-datos' ? scriptJson : null;
    },
    querySelectorAll(selector) {
      return selector === 'select[name="proveedor_frecuente"]' ? [select] : [];
    },
  };

  return {
    doc,
    select,
    manualBox,
    panelBox,
    camposPanel,
    inputTitular,
    inputCbu,
  };
}

test('Seleccionar proveedor frecuente muestra los 4 datos de verificación y limpia al deseleccionar', () => {
  const ui = crearEscenario();
  solicitudProveedor.init(ui.doc);

  assert.equal(ui.manualBox.hidden, false);
  assert.equal(ui.panelBox.hidden, true);

  ui.inputTitular.value = 'Manual previo';
  ui.select.value = '10';
  ui.select.dispatchEvent('change');

  assert.equal(ui.inputTitular.value, '');
  assert.equal(ui.manualBox.hidden, true);
  assert.equal(ui.panelBox.hidden, false);
  assert.equal(ui.camposPanel.nombre.textContent, 'Ferretería Norte S.R.L.');
  assert.equal(ui.camposPanel.identificacion.textContent, '30-70965354-3');
  assert.equal(ui.camposPanel.cbu_alias.textContent, 'ferreteria.norte.coop');
  assert.equal(
    ui.camposPanel.correo_comprobante.textContent,
    'cobros@ferreteria.test'
  );

  // Limpiar selección vuelve a modo manual y limpia el panel
  ui.select.value = '';
  ui.select.dispatchEvent('change');

  assert.equal(ui.manualBox.hidden, false);
  assert.equal(ui.panelBox.hidden, true);
  assert.equal(ui.camposPanel.nombre.textContent, '—');
  assert.equal(ui.camposPanel.cbu_alias.textContent, '—');
});

test('Con proveedor y datos manuales simultáneos al cargar conserva visible el bloque manual', () => {
  const ui = crearEscenario({
    valorInicial: '10',
    manualInicial: 'Titular en conflicto',
  });
  solicitudProveedor.init(ui.doc);

  assert.equal(ui.manualBox.hidden, false);
  assert.equal(ui.panelBox.hidden, true);
});
