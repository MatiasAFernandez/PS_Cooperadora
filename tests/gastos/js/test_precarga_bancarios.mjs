/**
 * Pruebas unitarias en Node.js del módulo static/gastos/js/precarga_bancarios.js (Issue #297).
 *
 * Verifica sin base de datos ni navegador:
 * - Visibilidad exclusiva en modalidad REINTEGRO (oculta en COMPRA_DIRECTA).
 * - Precarga editable por clic en los 4 campos mediante .value (sin innerHTML),
 *   con anuncio en aria-live="polite".
 * - Correo vacío en Mi cuenta se conserva vacío (nunca autocompleta correo de sesión).
 * - Limpieza automática al volver a COMPRA_DIRECTA si no se editó la precarga,
 *   y conservación si el usuario editó alguno de los campos.
 * - Operación en detalle de reintegro (sin selector de modalidad), estado
 *   data-precarga-aplicada="1", clics modificados y bloque vacío opcional.
 */

import assert from 'node:assert/strict';
import { createRequire } from 'node:module';
import test from 'node:test';

const require = createRequire(import.meta.url);
const precarga = require('../../../static/gastos/js/precarga_bancarios.js');

class FakeElement {
    constructor(tagName, { id = '', name = '', value = '', hidden = false, attrs = {} } = {}) {
        this.tagName = tagName.toUpperCase();
        this.id = id;
        this.name = name;
        this.value = value;
        this.hidden = hidden;
        this.textContent = '';
        this.dataset = {};
        this._attrs = { ...attrs };
        if (hidden) {
            this._attrs.hidden = '';
        }
        this._listeners = new Map();
        this._queries = new Map();
        this._queryAll = new Map();
        this._byId = new Map();
        this._closestResult = null;
    }

    setAttribute(nombre, valor) {
        this._attrs[nombre] = String(valor);
        if (nombre === 'hidden') {
            this.hidden = true;
        }
    }

    removeAttribute(nombre) {
        delete this._attrs[nombre];
        if (nombre === 'hidden') {
            this.hidden = false;
        }
    }

    getAttribute(nombre) {
        return Object.prototype.hasOwnProperty.call(this._attrs, nombre)
            ? this._attrs[nombre]
            : null;
    }

    addEventListener(evento, fn) {
        if (!this._listeners.has(evento)) {
            this._listeners.set(evento, []);
        }
        this._listeners.get(evento).push(fn);
    }

    dispatchEvent(evento) {
        const obj = typeof evento === 'string' ? { type: evento } : evento;
        const handlers = this._listeners.get(obj.type) || [];
        for (const fn of handlers) {
            fn(obj);
        }
    }

    closest() {
        return this._closestResult;
    }

    querySelector(selector) {
        return this._queries.get(selector) || null;
    }

    querySelectorAll(selector) {
        return this._queryAll.get(selector) || [];
    }

    getElementById(id) {
        return this._byId.get(id) || null;
    }
}

function crearEscenario({
    conSelectorModalidad = true,
    modalidadInicial = 'COMPRA_DIRECTA',
    datosGuardados = {
        titular_nombre: 'Ana Gómez Sintética',
        identificacion: '27-30111222-3',
        cbu_alias: 'ana.gomez.alias.297',
        correo_comprobante: 'ana.comprobantes@ejemplo.test',
    },
    precargaAplicadaInicial = false,
    valoresIniciales = {},
} = {}) {
    const doc = new FakeElement('document');
    const scope = new FakeElement('div');
    const selectModalidad = conSelectorModalidad
        ? new FakeElement('select', {
              id: 'id_tipo_flujo',
              name: 'tipo_flujo',
              value: modalidadInicial,
          })
        : null;

    if (selectModalidad) {
        doc._queries.set('#id_tipo_flujo, select[name="tipo_flujo"]', selectModalidad);
    }

    const inputs = {};
    for (const campo of precarga.CAMPOS_BANCARIOS) {
        const input = new FakeElement('input', {
            name: campo,
            value: valoresIniciales[campo] || '',
        });
        inputs[campo] = input;
        scope._queries.set(`input[name="${campo}"]`, input);
    }

    const attrs = {};
    if (datosGuardados) {
        attrs['data-precarga-script'] = 'datos-bancarios-json';
    }
    if (precargaAplicadaInicial) {
        attrs['data-precarga-aplicada'] = '1';
    }

    const bloque = new FakeElement('div', {
        hidden: conSelectorModalidad && modalidadInicial !== 'REINTEGRO',
        attrs,
    });
    bloque._closestResult = scope;

    let trigger = null;
    let statusEl = null;
    if (datosGuardados) {
        trigger = new FakeElement('a');
        statusEl = new FakeElement('p');
        const scriptEl = new FakeElement('script', { id: 'datos-bancarios-json' });
        scriptEl.textContent = JSON.stringify(datosGuardados);

        bloque._queries.set('[data-precarga-bancarios-trigger]', trigger);
        bloque._queries.set('[data-precarga-bancarios-status]', statusEl);
        doc._byId.set('datos-bancarios-json', scriptEl);
    }

    doc._queryAll.set('[data-precarga-bancarios-bloque]', [bloque]);

    return { doc, scope, selectModalidad, bloque, trigger, statusEl, inputs };
}

test('En alta: oculto en COMPRA_DIRECTA, visible en REINTEGRO, precarga 4 campos y limpia si vuelve sin editar', () => {
    const ui = crearEscenario({ modalidadInicial: 'COMPRA_DIRECTA' });
    precarga.init(ui.doc);

    assert.equal(ui.bloque.hidden, true);

    // Cambiar a REINTEGRO muestra la barra
    ui.selectModalidad.value = 'REINTEGRO';
    ui.selectModalidad.dispatchEvent('change');
    assert.equal(ui.bloque.hidden, false);

    // Clic en precarga previene navegación, rellena los 4 campos y anuncia en status
    let prevenido = false;
    ui.trigger.dispatchEvent({
        type: 'click',
        button: 0,
        preventDefault: () => {
            prevenido = true;
        },
    });
    assert.equal(prevenido, true);
    assert.equal(ui.inputs.titular_nombre.value, 'Ana Gómez Sintética');
    assert.equal(ui.inputs.identificacion.value, '27-30111222-3');
    assert.equal(ui.inputs.cbu_alias.value, 'ana.gomez.alias.297');
    assert.equal(ui.inputs.correo_comprobante.value, 'ana.comprobantes@ejemplo.test');
    assert.equal(ui.statusEl.textContent, precarga.MENSAJE_PRECARGA_COMPLETA);

    // Volver a COMPRA_DIRECTA sin editar limpia los 4 campos precargados y oculta el bloque
    ui.selectModalidad.value = 'COMPRA_DIRECTA';
    ui.selectModalidad.dispatchEvent('change');
    assert.equal(ui.bloque.hidden, true);
    for (const campo of precarga.CAMPOS_BANCARIOS) {
        assert.equal(ui.inputs[campo].value, '');
    }
    assert.equal(ui.statusEl.textContent, '');
});

test('Si el usuario edita un campo tras precargar, cambiar a COMPRA_DIRECTA conserva sus cambios', () => {
    const ui = crearEscenario({ modalidadInicial: 'REINTEGRO' });
    precarga.init(ui.doc);

    ui.trigger.dispatchEvent({
        type: 'click',
        button: 0,
        preventDefault: () => {},
    });
    assert.equal(ui.inputs.titular_nombre.value, 'Ana Gómez Sintética');

    // Edición manual del usuario
    ui.inputs.titular_nombre.value = 'Proveedor Manual S.R.L.';
    ui.inputs.titular_nombre.dispatchEvent('input');

    ui.selectModalidad.value = 'COMPRA_DIRECTA';
    ui.selectModalidad.dispatchEvent('change');

    assert.equal(ui.bloque.hidden, true);
    assert.equal(ui.inputs.titular_nombre.value, 'Proveedor Manual S.R.L.');
    assert.equal(ui.inputs.cbu_alias.value, 'ana.gomez.alias.297');
});

test('Si correo_comprobante quedó vacío en Mi cuenta, lo deja vacío y anuncia aviso sin autocompletar', () => {
    const ui = crearEscenario({
        modalidadInicial: 'REINTEGRO',
        datosGuardados: {
            titular_nombre: 'Luis Sin Correo',
            identificacion: '20-29111222-7',
            cbu_alias: 'luis.sin.correo.297',
            correo_comprobante: '',
        },
        valoresIniciales: {
            correo_comprobante: 'correo.previo@ejemplo.test',
        },
    });
    precarga.init(ui.doc);

    ui.trigger.dispatchEvent({
        type: 'click',
        button: 0,
        preventDefault: () => {},
    });

    assert.equal(ui.inputs.titular_nombre.value, 'Luis Sin Correo');
    assert.equal(ui.inputs.identificacion.value, '20-29111222-7');
    assert.equal(ui.inputs.cbu_alias.value, 'luis.sin.correo.297');
    assert.equal(ui.inputs.correo_comprobante.value, '');
    assert.equal(ui.statusEl.textContent, precarga.MENSAJE_PRECARGA_SIN_CORREO);
});

test('Precarga inicial desde servidor (data-precarga-aplicada=1) también se limpia al volver a COMPRA_DIRECTA sin editar', () => {
    const ui = crearEscenario({
        modalidadInicial: 'REINTEGRO',
        precargaAplicadaInicial: true,
        valoresIniciales: {
            titular_nombre: 'Ana Gómez Sintética',
            identificacion: '27-30111222-3',
            cbu_alias: 'ana.gomez.alias.297',
            correo_comprobante: 'ana.comprobantes@ejemplo.test',
        },
    });
    precarga.init(ui.doc);

    ui.selectModalidad.value = 'COMPRA_DIRECTA';
    ui.selectModalidad.dispatchEvent('change');

    for (const campo of precarga.CAMPOS_BANCARIOS) {
        assert.equal(ui.inputs[campo].value, '');
    }
});

test('En detalle de reintegro (sin selector de modalidad) precarga en el lugar e ignora clics modificados', () => {
    const ui = crearEscenario({ conSelectorModalidad: false });
    precarga.init(ui.doc);

    // Ctrl+clic no debe interceptarse
    let prevenidoCtrl = false;
    ui.trigger.dispatchEvent({
        type: 'click',
        button: 0,
        ctrlKey: true,
        preventDefault: () => {
            prevenidoCtrl = true;
        },
    });
    assert.equal(prevenidoCtrl, false);
    assert.equal(ui.inputs.cbu_alias.value, '');

    // Clic normal precarga los 4 campos
    let prevenido = false;
    ui.trigger.dispatchEvent({
        type: 'click',
        button: 0,
        preventDefault: () => {
            prevenido = true;
        },
    });
    assert.equal(prevenido, true);
    assert.equal(ui.inputs.titular_nombre.value, 'Ana Gómez Sintética');
    assert.equal(ui.inputs.cbu_alias.value, 'ana.gomez.alias.297');
    assert.equal(ui.statusEl.textContent, precarga.MENSAJE_PRECARGA_COMPLETA);
});

test('Nota opcional sin datos guardados también se oculta en COMPRA_DIRECTA y aparece en REINTEGRO', () => {
    const ui = crearEscenario({
        modalidadInicial: 'COMPRA_DIRECTA',
        datosGuardados: null,
    });
    precarga.init(ui.doc);

    assert.equal(ui.bloque.hidden, true);
    ui.selectModalidad.value = 'REINTEGRO';
    ui.selectModalidad.dispatchEvent('change');
    assert.equal(ui.bloque.hidden, false);
    ui.selectModalidad.value = 'COMPRA_DIRECTA';
    ui.selectModalidad.dispatchEvent('change');
    assert.equal(ui.bloque.hidden, true);
});
