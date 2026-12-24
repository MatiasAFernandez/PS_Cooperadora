/**
 * Pruebas unitarias en Node.js del módulo static/gastos/js/solicitud_respaldo.js (Corte 7B).
 *
 * Verifica sin base de datos ni navegador:
 * - Sincronización de textos, obligatoriedad y visibilidad del selector de tipo.
 * - Apertura automática del panel en REINTEGRO.
 * - Limpieza de tipo residual y retiro explícito del archivo al cambiar de modalidad
 *   sin reclasificar silenciosamente presupuestos como facturas.
 * - Comportamiento cuando el actor no tiene permiso de aporte documental.
 */

import assert from 'node:assert/strict';
import { createRequire } from 'node:module';
import test from 'node:test';

const require = createRequire(import.meta.url);
const solicitudRespaldo = require('../../../static/gastos/js/solicitud_respaldo.js');

class FakeClassList {
    constructor(inicial = []) {
        this._set = new Set(inicial);
    }

    add(...clases) {
        for (const c of clases) {
            this._set.add(c);
        }
    }

    remove(...clases) {
        for (const c of clases) {
            this._set.delete(c);
        }
    }

    contains(c) {
        return this._set.has(c);
    }
}

class FakeElement {
    constructor(tagName, { id = '', name = '', value = '', classes = [], hidden = false } = {}) {
        this.tagName = tagName.toUpperCase();
        this.id = id;
        this.name = name;
        this.value = value;
        this.hidden = hidden;
        this.open = false;
        this.textContent = '';
        this.className = classes.join(' ');
        this.classList = new FakeClassList(classes);
        this._attrs = {};
        if (hidden) {
            this._attrs.hidden = '';
        }
        this._listeners = new Map();
        this._queries = new Map();
        this._queryAll = new Map();
        this._selectorComprobante = null;
        this.files = [];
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
        const tipo = typeof evento === 'string' ? evento : evento.type;
        const handlers = this._listeners.get(tipo) || [];
        for (const fn of handlers) {
            fn({ type: tipo, target: this });
        }
    }

    click() {
        this.dispatchEvent('click');
    }

    querySelector(selector) {
        return this._queries.get(selector) || null;
    }

    querySelectorAll(selector) {
        return this._queryAll.get(selector) || [];
    }
}

function crearEscenario({
    modalidadInicial = 'COMPRA_DIRECTA',
    tipoInicial = '',
    puedeAdjuntar = true,
    errorTipoInicial = false,
} = {}) {
    const selectModalidad = new FakeElement('select', {
        id: 'id_tipo_flujo',
        name: 'tipo_flujo',
        value: modalidadInicial,
    });
    const avisoSinPermiso = new FakeElement('section', {
        id: 'ns-reintegro-sin-permiso',
        hidden: modalidadInicial !== 'REINTEGRO',
    });

    const doc = new FakeElement('document');
    doc._queries.set('#id_tipo_flujo, select[name="tipo_flujo"]', selectModalidad);

    if (!puedeAdjuntar) {
        doc._queries.set('[data-reintegro-sin-permiso]', avisoSinPermiso);
        doc._queries.set('[data-respaldo-details]', null);
        return { doc, selectModalidad, avisoSinPermiso };
    }

    const panel = new FakeElement('details', { id: 'ns-respaldo-details' });
    const tituloEl = new FakeElement('span');
    const requisitoEl = new FakeElement('span');
    const contextoEl = new FakeElement('p');
    const tipoResumenEl = new FakeElement('span');
    const noJsEl = new FakeElement('p');
    const tipoGrupoEl = new FakeElement('div', {
        classes: errorTipoInicial ? ['has-error'] : [],
        hidden: modalidadInicial === 'REINTEGRO' && !errorTipoInicial,
    });
    const selectTipoRespaldo = new FakeElement('select', {
        id: 'id_tipo_respaldo',
        name: 'tipo_respaldo',
        value: tipoInicial,
    });

    const wrapper = new FakeElement('div', { id: 'ns-respaldo-selector' });
    const inputArchivo = new FakeElement('input');
    const tarjeta = new FakeElement('div', { hidden: true });
    const estadoEl = new FakeElement('p', { hidden: true });
    const botonQuitar = new FakeElement('button');

    const estadoSelector = {
        archivo: null,
        error: '',
        vecesQuitar: 0,
    };

    wrapper._selectorComprobante = {
        getFile: () => estadoSelector.archivo,
        setError: (msg) => {
            estadoSelector.error = msg;
            estadoEl.textContent = msg;
            estadoEl.setAttribute('role', 'alert');
            estadoEl.classList.add('sc-error');
            estadoEl.hidden = false;
        },
        clearError: () => {
            estadoSelector.error = '';
            estadoEl.textContent = '';
            estadoEl.setAttribute('role', 'status');
            estadoEl.classList.remove('sc-error');
            estadoEl.hidden = true;
        },
    };
    botonQuitar.addEventListener('click', () => {
        estadoSelector.vecesQuitar += 1;
        estadoSelector.archivo = null;
        inputArchivo.value = '';
        inputArchivo.files = [];
        tarjeta.hidden = true;
    });

    wrapper._queries.set('input[type="file"]', inputArchivo);
    wrapper._queries.set('[data-sc-card]', tarjeta);
    wrapper._queries.set('[data-sc-quitar]', botonQuitar);
    wrapper._queries.set('[data-sc-status]', estadoEl);

    panel._queryAll.set('[data-respaldo-nojs]', [noJsEl]);
    panel._queries.set('[data-respaldo-titulo]', tituloEl);
    panel._queries.set('[data-respaldo-requisito]', requisitoEl);
    panel._queries.set('[data-respaldo-contexto]', contextoEl);
    panel._queryAll.set('[data-respaldo-tipo], [data-respaldo-texto]', [tipoResumenEl]);
    panel._queries.set('[data-respaldo-tipo-grupo]', tipoGrupoEl);
    panel._queries.set('#id_tipo_respaldo, select[name="tipo_respaldo"]', selectTipoRespaldo);
    panel._queries.set('[data-selector-comprobante]', wrapper);

    doc._queries.set('[data-respaldo-details]', panel);
    doc._queries.set('[data-reintegro-sin-permiso]', null);

    return {
        doc,
        selectModalidad,
        panel,
        tituloEl,
        requisitoEl,
        contextoEl,
        tipoResumenEl,
        noJsEl,
        tipoGrupoEl,
        selectTipoRespaldo,
        wrapper,
        inputArchivo,
        tarjeta,
        estadoEl,
        botonQuitar,
        estadoSelector,
    };
}

test('Compra directa inicia opcional, con selector de tipo visible y actualiza resumen al elegir tipo', () => {
    const ui = crearEscenario({ modalidadInicial: 'COMPRA_DIRECTA' });
    solicitudRespaldo.init(ui.doc);

    assert.equal(ui.tituloEl.textContent, 'Respaldo comercial');
    assert.equal(ui.requisitoEl.textContent, '(Opcional al solicitar)');
    assert.equal(ui.requisitoEl.className, 'field-optional');
    assert.equal(ui.tipoResumenEl.textContent, 'Presupuesto, proforma o factura');
    assert.equal(ui.tipoGrupoEl.hidden, false);
    assert.equal(ui.noJsEl.hidden, true);
    assert.equal(ui.panel.open, false);

    ui.selectTipoRespaldo.value = 'FACTURA_PROVEEDOR';
    ui.selectTipoRespaldo.dispatchEvent('change');
    assert.equal(ui.tipoResumenEl.textContent, 'Factura del proveedor');

    ui.selectTipoRespaldo.value = 'PRESUPUESTO_PROFORMA';
    ui.selectTipoRespaldo.dispatchEvent('change');
    assert.equal(ui.tipoResumenEl.textContent, 'Presupuesto o proforma');
});

test('Cambiar de Compra directa con presupuesto adjunto a Reintegro retira archivo, limpia tipo y avisa sin reclasificar', () => {
    const ui = crearEscenario({
        modalidadInicial: 'COMPRA_DIRECTA',
        tipoInicial: 'PRESUPUESTO_PROFORMA',
    });
    solicitudRespaldo.init(ui.doc);

    // Simula archivo presupuesto ya cargado por el solicitante
    ui.estadoSelector.archivo = { name: 'presupuesto-proveedor.pdf' };
    ui.tarjeta.hidden = false;

    ui.selectModalidad.value = 'REINTEGRO';
    ui.selectModalidad.dispatchEvent('change');

    assert.equal(ui.panel.open, true);
    assert.equal(ui.tituloEl.textContent, 'Factura del proveedor');
    assert.equal(ui.requisitoEl.textContent, '(Obligatoria)');
    assert.equal(ui.requisitoEl.className, 'ns-field-required-note');
    assert.equal(ui.tipoGrupoEl.hidden, true);
    assert.equal(ui.selectTipoRespaldo.value, '');
    assert.equal(ui.estadoSelector.vecesQuitar, 1);
    assert.equal(ui.estadoSelector.archivo, null);
    assert.equal(ui.estadoEl.hidden, false);
    assert.match(ui.estadoEl.textContent, /Cambiaste la modalidad a Reintegro/);
    assert.match(ui.estadoEl.textContent, /no se reclasificó el archivo anterior/);

    // Al volver a Compra directa sin archivo cargado, limpia el aviso previo y muestra selector de tipo vacío
    ui.selectModalidad.value = 'COMPRA_DIRECTA';
    ui.selectModalidad.dispatchEvent('change');

    assert.equal(ui.tipoGrupoEl.hidden, false);
    assert.equal(ui.selectTipoRespaldo.value, '');
    assert.equal(ui.estadoEl.hidden, true);
    assert.equal(ui.estadoEl.textContent, '');
});

test('Cambiar de Reintegro con factura adjunta a Compra directa retira archivo y exige elegir tipo', () => {
    const ui = crearEscenario({ modalidadInicial: 'REINTEGRO' });
    solicitudRespaldo.init(ui.doc);

    assert.equal(ui.panel.open, true);
    assert.equal(ui.tipoGrupoEl.hidden, true);

    ui.estadoSelector.archivo = { name: 'factura-a-0001.pdf' };
    ui.tarjeta.hidden = false;

    ui.selectModalidad.value = 'COMPRA_DIRECTA';
    ui.selectModalidad.dispatchEvent('change');

    assert.equal(ui.tipoGrupoEl.hidden, false);
    assert.equal(ui.selectTipoRespaldo.value, '');
    assert.equal(ui.estadoSelector.vecesQuitar, 1);
    assert.equal(ui.estadoEl.hidden, false);
    assert.match(ui.estadoEl.textContent, /Cambiaste la modalidad a Compra directa/);
    assert.match(ui.estadoEl.textContent, /indicá su tipo/);
});

test('En Reintegro con error de servidor sobre tipo_respaldo mantiene visible el campo hasta cambiar de modalidad', () => {
    const ui = crearEscenario({
        modalidadInicial: 'REINTEGRO',
        tipoInicial: 'PRESUPUESTO_PROFORMA',
        errorTipoInicial: true,
    });
    solicitudRespaldo.init(ui.doc);

    assert.equal(ui.panel.open, true);
    assert.equal(ui.tipoGrupoEl.hidden, false);

    ui.selectModalidad.value = 'COMPRA_DIRECTA';
    ui.selectModalidad.dispatchEvent('change');
    assert.equal(ui.selectTipoRespaldo.value, '');

    ui.selectModalidad.value = 'REINTEGRO';
    ui.selectModalidad.dispatchEvent('change');
    assert.equal(ui.tipoGrupoEl.hidden, true);
});

test('Sin permiso de aporte documental muestra aviso operativo sólo al elegir Reintegro', () => {
    const ui = crearEscenario({ modalidadInicial: 'COMPRA_DIRECTA', puedeAdjuntar: false });
    solicitudRespaldo.init(ui.doc);

    assert.equal(ui.avisoSinPermiso.hidden, true);

    ui.selectModalidad.value = 'REINTEGRO';
    ui.selectModalidad.dispatchEvent('change');
    assert.equal(ui.avisoSinPermiso.hidden, false);

    ui.selectModalidad.value = 'COMPRA_DIRECTA';
    ui.selectModalidad.dispatchEvent('change');
    assert.equal(ui.avisoSinPermiso.hidden, true);
});

test('Al cambiar a Reintegro abre transferencia obligatoria, oculta/limpia proveedor frecuente y restaura al volver a Compra directa', () => {
    const ui = crearEscenario({ modalidadInicial: 'COMPRA_DIRECTA' });
    const transferPanel = new FakeElement('details', { id: 'ns-transfer-details' });
    const transferRequisitoEl = new FakeElement('span', { classes: ['field-optional'] });
    const transferContextoEl = new FakeElement('p');
    const transferManualContextoEl = new FakeElement('p');
    const transferNoJsEl = new FakeElement('p');
    const provSectionEl = new FakeElement('div', { hidden: false });
    const selectProveedor = new FakeElement('select', {
        name: 'proveedor_frecuente',
        value: '7',
    });
    let cambiosProveedor = 0;
    selectProveedor.addEventListener('change', () => {
        cambiosProveedor += 1;
    });

    transferPanel._queries.set('[data-transfer-requisito]', transferRequisitoEl);
    transferPanel._queries.set('[data-transfer-contexto]', transferContextoEl);
    transferPanel._queries.set('[data-transfer-manual-contexto]', transferManualContextoEl);
    transferPanel._queries.set('[data-prov-section]', provSectionEl);
    transferPanel._queries.set('select[name="proveedor_frecuente"]', selectProveedor);
    transferPanel._queryAll.set('[data-transfer-nojs]', [transferNoJsEl]);
    ui.doc._queries.set('#ns-transfer-details, [data-transfer-details]', transferPanel);

    solicitudRespaldo.init(ui.doc);

    assert.equal(transferNoJsEl.hidden, true);
    assert.equal(transferRequisitoEl.textContent, '(Opcional al solicitar)');
    assert.equal(transferRequisitoEl.className, 'field-optional');
    assert.equal(provSectionEl.hidden, false);
    assert.equal(selectProveedor.value, '7');

    // Cambiar a REINTEGRO
    ui.selectModalidad.value = 'REINTEGRO';
    ui.selectModalidad.dispatchEvent('change');

    assert.equal(transferPanel.open, true);
    assert.equal(transferRequisitoEl.textContent, '(Obligatorios)');
    assert.equal(transferRequisitoEl.className, 'ns-field-required-note');
    assert.match(transferContextoEl.textContent, /beneficiario distinto/i);
    assert.equal(provSectionEl.hidden, true);
    assert.equal(selectProveedor.value, '');
    assert.equal(cambiosProveedor, 1);

    // Volver a COMPRA_DIRECTA
    ui.selectModalidad.value = 'COMPRA_DIRECTA';
    ui.selectModalidad.dispatchEvent('change');

    assert.equal(transferRequisitoEl.textContent, '(Opcional al solicitar)');
    assert.equal(transferRequisitoEl.className, 'field-optional');
    assert.equal(provSectionEl.hidden, false);
});
