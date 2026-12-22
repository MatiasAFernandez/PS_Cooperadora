import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import test from "node:test";
import vm from "node:vm";
import { createRequire } from "node:module";
import { fileURLToPath } from "node:url";

const require = createRequire(import.meta.url);
const __dirname = path.dirname(fileURLToPath(import.meta.url));
const REPO_ROOT = path.resolve(__dirname, "..", "..", "..");
const IMPORTE_JS_PATH = path.join(REPO_ROOT, "static", "js", "importe_monetario.js");
const PAGO_JS_PATH = path.join(REPO_ROOT, "static", "gastos", "js", "pago_externo.js");

const api = require(IMPORTE_JS_PATH);

/**
 * Simulador liviano pero fiel de <input>, <form> y eventos DOM para probar
 * cursor (selectionStart/selectionEnd), keydown, paste, input, blur y submit
 * en fase de captura/burbujeo contra el archivo real de producción.
 */
class MiniEventTarget {
  constructor() {
    this._listeners = { capture: new Map(), bubble: new Map() };
  }

  addEventListener(type, fn, capture = false) {
    const bucket = capture ? this._listeners.capture : this._listeners.bubble;
    if (!bucket.has(type)) bucket.set(type, []);
    bucket.get(type).push(fn);
  }

  removeEventListener(type, fn, capture = false) {
    const bucket = capture ? this._listeners.capture : this._listeners.bubble;
    const list = bucket.get(type);
    if (!list) return;
    const idx = list.indexOf(fn);
    if (idx !== -1) list.splice(idx, 1);
  }

  dispatchEvent(event) {
    const type = event.type;
    if (!(event instanceof Event) && !event.target) {
      event.target = this;
    }
    const cap = [...(this._listeners.capture.get(type) || [])];
    for (const fn of cap) fn.call(this, event);
    const bub = [...(this._listeners.bubble.get(type) || [])];
    for (const fn of bub) fn.call(this, event);
    return !event.defaultPrevented;
  }
}

class MiniElement extends MiniEventTarget {
  constructor(tagName, { id = "", value = "", dataset = {}, form = null } = {}) {
    super();
    this.tagName = tagName.toUpperCase();
    this.id = id;
    this.value = value;
    this.dataset = { ...dataset };
    this.form = form;
    this.hidden = false;
    this.disabled = false;
    this.checked = false;
    this.textContent = "";
    this.className = "";
    this.attributes = new Map();
    this.children = [];
    this.selectionStart = value.length;
    this.selectionEnd = value.length;
    this.classList = {
      contains: () => false,
    };
  }

  setSelectionRange(start, end) {
    this.selectionStart = start;
    this.selectionEnd = end;
  }

  setAttribute(name, val) {
    this.attributes.set(name, String(val));
  }

  getAttribute(name) {
    return this.attributes.has(name) ? this.attributes.get(name) : null;
  }

  removeAttribute(name) {
    this.attributes.delete(name);
  }

  replaceChildren(...nodes) {
    this.children = nodes;
    this.textContent = nodes.map((n) => (typeof n === "string" ? n : n.textContent || "")).join("");
  }

  append(...nodes) {
    this.children.push(...nodes);
    this.textContent += nodes.map((n) => (typeof n === "string" ? n : n.textContent || "")).join("");
  }

  querySelector() {
    return null;
  }

  querySelectorAll() {
    return [];
  }

  closest() {
    return null;
  }

  scrollIntoView() {}
  focus() {}
}

function crearEvento(type, extra = {}) {
  return {
    type,
    defaultPrevented: false,
    preventDefault() {
      this.defaultPrevented = true;
    },
    ...extra,
  };
}

function crearInput(valorInicial = "", opciones = {}) {
  const form = new MiniElement("form");
  const input = new MiniElement("input", {
    id: opciones.id || "id_monto_estimado",
    value: valorInicial,
    dataset: opciones.dataset || { importeMonetario: "true" },
    form,
  });
  const ctrl = api.vincularCampoImporte(input, opciones.vincular || undefined);
  return { input, form, ctrl };
}

function escribirTexto(input, texto) {
  for (const ch of texto) {
    const inicio = input.selectionStart;
    const fin = input.selectionEnd;
    const bi = crearEvento("beforeinput", {
      inputType: "insertText",
      data: ch,
      isComposing: false,
    });
    input.dispatchEvent(bi);
    if (bi.defaultPrevented) continue;
    input.value = input.value.slice(0, inicio) + ch + input.value.slice(fin);
    input.setSelectionRange(inicio + 1, inicio + 1);
    input.dispatchEvent(
      crearEvento("input", { inputType: "insertText", data: ch, isComposing: false })
    );
  }
}

function presionarBackspace(input, { soloMovil = false } = {}) {
  const inicio = input.selectionStart;
  const fin = input.selectionEnd;
  if (!soloMovil) {
    const kd = crearEvento("keydown", { key: "Backspace" });
    input.dispatchEvent(kd);
    if (kd.defaultPrevented) return;
  }
  const bi = crearEvento("beforeinput", {
    inputType: "deleteContentBackward",
    data: null,
    isComposing: false,
  });
  input.dispatchEvent(bi);
  if (bi.defaultPrevented) return;
  if (inicio !== fin) {
    input.value = input.value.slice(0, inicio) + input.value.slice(fin);
    input.setSelectionRange(inicio, inicio);
  } else if (inicio > 0) {
    input.value = input.value.slice(0, inicio - 1) + input.value.slice(inicio);
    input.setSelectionRange(inicio - 1, inicio - 1);
  } else {
    return;
  }
  input.dispatchEvent(
    crearEvento("input", { inputType: "deleteContentBackward", data: null, isComposing: false })
  );
}

function presionarDelete(input, { soloMovil = false } = {}) {
  const inicio = input.selectionStart;
  const fin = input.selectionEnd;
  if (!soloMovil) {
    const kd = crearEvento("keydown", { key: "Delete" });
    input.dispatchEvent(kd);
    if (kd.defaultPrevented) return;
  }
  const bi = crearEvento("beforeinput", {
    inputType: "deleteContentForward",
    data: null,
    isComposing: false,
  });
  input.dispatchEvent(bi);
  if (bi.defaultPrevented) return;
  if (inicio !== fin) {
    input.value = input.value.slice(0, inicio) + input.value.slice(fin);
    input.setSelectionRange(inicio, inicio);
  } else if (inicio < input.value.length) {
    input.value = input.value.slice(0, inicio) + input.value.slice(inicio + 1);
    input.setSelectionRange(inicio, inicio);
  } else {
    return;
  }
  input.dispatchEvent(
    crearEvento("input", { inputType: "deleteContentForward", data: null, isComposing: false })
  );
}

function pegarTexto(input, texto) {
  const ev = crearEvento("paste", {
    clipboardData: { getData: () => texto },
  });
  input.dispatchEvent(ev);
  if (!ev.defaultPrevented) {
    const inicio = input.selectionStart;
    const fin = input.selectionEnd;
    input.value = input.value.slice(0, inicio) + texto + input.value.slice(fin);
    const nuevaPos = inicio + texto.length;
    input.setSelectionRange(nuevaPos, nuevaPos);
    input.dispatchEvent(
      crearEvento("input", { inputType: "insertFromPaste", data: texto, isComposing: false })
    );
  }
}

function dispararBlur(input) {
  input.dispatchEvent(crearEvento("blur"));
}

function dispararSubmit(form) {
  const ev = crearEvento("submit");
  form.dispatchEvent(ev);
  return ev;
}

// =========================================================================
// A. Caso original reportado por Franco y Codex
// =========================================================================
test("A: progresión en vivo 1..1.000.000 y edición 100.000,00 -> 1.000.000,00", () => {
  const { input, ctrl } = crearInput("");
  const progresion = [];
  for (const ch of "100000") {
    escribirTexto(input, ch);
    progresion.push(input.value);
  }
  assert.deepEqual(progresion, ["1", "10", "100", "1.000", "10.000", "100.000"]);

  dispararBlur(input);
  assert.equal(input.value, "100.000,00");

  // Posicionar cursor justo antes del primer punto: "100|.000,00"
  input.setSelectionRange(3, 3);
  escribirTexto(input, "0");
  assert.equal(input.value, "1.000.000,00");
  // Cursor lógico después de "1.000" (4 dígitos) => índice 5
  assert.equal(input.selectionStart, 5);

  dispararBlur(input);
  assert.equal(input.value, "1.000.000,00");
  const res = ctrl.obtenerResultado();
  assert.equal(res.valido, true);
  assert.equal(res.centavos, 100000000);
  assert.equal(res.canonico, "1000000.00");
});

// =========================================================================
// B. Eliminación de dígitos y Backspace / Delete junto a separadores
// =========================================================================
test("B: partir de 1.000.000,00 y eliminar un cero -> 100.000,00", () => {
  const { input } = crearInput("1.000.000,00");
  assert.equal(input.value, "1.000.000,00");

  // Cursor al final del segundo grupo "1.000|.000,00" (índice 5) -> Backspace
  input.setSelectionRange(5, 5);
  presionarBackspace(input);
  assert.equal(input.value, "100.000,00");
  assert.equal(input.selectionStart, 3);

  dispararBlur(input);
  assert.equal(input.value, "100.000,00");
});

test("B2: Backspace detrás de '.' y Delete delante de '.' no quedan trabados (escritorio y móvil)", () => {
  // Escritorio: Backspace detrás del 2.º punto en "1.000.|000,00"
  const { input } = crearInput("1.000.000,00");
  input.setSelectionRange(6, 6);
  presionarBackspace(input);
  assert.equal(input.value, "100.000,00");
  assert.equal(input.selectionStart, 3);

  // Escritorio: Delete delante del punto en "100|.000,00" (3 dígitos a la izq., 3 a la der.)
  // -> borra el primer '0' de la derecha => "10.0|00,00" (siguen 3 dígitos a la izq.: índice 4)
  input.setSelectionRange(3, 3);
  presionarDelete(input);
  assert.equal(input.value, "10.000,00");
  assert.equal(input.selectionStart, 4);

  // Escritorio: Delete delante del punto en "1|.000,00" -> "1|00,00" (índice 1)
  const { input: delUno } = crearInput("1.000,00");
  delUno.setSelectionRange(1, 1);
  presionarDelete(delUno);
  assert.equal(delUno.value, "100,00");
  assert.equal(delUno.selectionStart, 1);

  // Móvil (sin keydown Backspace): "1.000,00" con cursor detrás del punto (pos 2)
  const { input: movil } = crearInput("1.000,00");
  movil.setSelectionRange(2, 2);
  presionarBackspace(movil, { soloMovil: true });
  assert.equal(movil.value, "000,00");
  assert.equal(movil.selectionStart, 0);
  escribirTexto(movil, "2");
  assert.equal(movil.value, "2.000,00");
  assert.equal(movil.selectionStart, 1);

  // Borrar el último '0' de "1.000" produce "100", jamás "1.00" (1 peso)
  const { input: mil } = crearInput("");
  escribirTexto(mil, "1000");
  assert.equal(mil.value, "1.000");
  presionarBackspace(mil);
  assert.equal(mil.value, "100");
  dispararBlur(mil);
  assert.equal(mil.value, "100,00");
});

// =========================================================================
// C. Conservación y edición de centavos
// =========================================================================
test("C: 100.000,75 + insertar cero en parte entera -> 1.000.000,75 y edición natural de centavos", () => {
  const { input, ctrl } = crearInput("100.000,75");
  input.setSelectionRange(3, 3);
  escribirTexto(input, "0");
  assert.equal(input.value, "1.000.000,75");
  assert.equal(input.selectionStart, 5);
  assert.equal(ctrl.obtenerCentavos(), 100000075);

  // Seleccionar centavos "75" y escribir "5" sin forzar ",50" en cada tecla
  input.setSelectionRange(10, 12);
  escribirTexto(input, "5");
  assert.equal(input.value, "1.000.000,5");
  escribirTexto(input, "8");
  assert.equal(input.value, "1.000.000,58");
  assert.equal(ctrl.obtenerCentavos(), 100000058);

  // Al salir con un solo decimal completa el segundo cero
  input.setSelectionRange(11, 12);
  presionarBackspace(input);
  assert.equal(input.value, "1.000.000,5");
  dispararBlur(input);
  assert.equal(input.value, "1.000.000,50");
});

// =========================================================================
// D. Edición de dígitos intermedios, selección parcial/total y borrado completo
// =========================================================================
test("D: edición intermedia con cursor conservado, reemplazo parcial/total y borrado completo", () => {
  const { input } = crearInput("125.450,00");
  // "12|5.450,00" -> insertar "9" => "1.29|5.450,00" (índice 4)
  input.setSelectionRange(2, 2);
  escribirTexto(input, "9");
  assert.equal(input.value, "1.295.450,00");
  assert.equal(input.selectionStart, 4);

  // Selección parcial: reemplazar "295." (índices 2..6) por "8" => "18.450,00", cursor en 2
  input.setSelectionRange(2, 6);
  escribirTexto(input, "8");
  assert.equal(input.value, "18.450,00");
  assert.equal(input.selectionStart, 2);

  // Seleccionar todo y escribir un nuevo importe
  input.setSelectionRange(0, input.value.length);
  escribirTexto(input, "4250");
  assert.equal(input.value, "4.250");
  dispararBlur(input);
  assert.equal(input.value, "4.250,00");

  // Borrado completo -> queda vacío (jamás "0,00")
  input.setSelectionRange(0, input.value.length);
  presionarBackspace(input);
  assert.equal(input.value, "");
  dispararBlur(input);
  assert.equal(input.value, "");
});

// =========================================================================
// E. Pegado de formatos válidos argentinos y estándar
// =========================================================================
test("E: pegado de importes argentinos y estándar válidos", () => {
  const casos = [
    ["1000000", "1.000.000,00", 100000000],
    ["1000000,50", "1.000.000,50", 100000050],
    ["1.000.000,50", "1.000.000,50", 100000050],
    ["1000000.50", "1.000.000,50", 100000050],
    ["1,000,000.50", "1.000.000,50", 100000050],
    ["$ 1.000.000,50", "1.000.000,50", 100000050],
    ["  1.000.000  ", "1.000.000,00", 100000000],
  ];

  for (const [entrada, esperado, centavosEsperados] of casos) {
    const { input, ctrl } = crearInput("");
    input.setSelectionRange(0, 0);
    pegarTexto(input, entrada);
    assert.equal(input.value, esperado, `Entrada: ${entrada}`);
    assert.equal(ctrl.obtenerCentavos(), centavosEsperados, `Centavos: ${entrada}`);
    assert.equal(ctrl.esGestionado(), true, `Gestionado: ${entrada}`);
  }

  // Pegado parcial de dígitos puros dentro de un campo gestionado
  const { input: parcial, ctrl: ctrlParcial } = crearInput("100.000,00");
  parcial.setSelectionRange(8, 10);
  pegarTexto(parcial, "75");
  assert.equal(parcial.value, "100.000,75");
  assert.equal(ctrlParcial.obtenerCentavos(), 10000075);
});

// =========================================================================
// F. Pegado o ingreso de entradas ambiguas o inválidas sin reinterpretación silenciosa
// =========================================================================
test("F: pegado de formatos ambiguos o inválidos no se reinterpreta ni trunca", () => {
  const invalidos = [
    "1.234",
    "1,234",
    "12,345",
    "1.2.3",
    "1.2.3,45",
    "-100",
    "-1.000,50",
    "100,555",
    "10000000000",
    "10000000000,00",
    "1 2",
    "NaN",
    "Infinity",
    "abc",
  ];

  for (const texto of invalidos) {
    const { input, form, ctrl } = crearInput("");
    input.setSelectionRange(0, 0);
    pegarTexto(input, texto);
    assert.equal(input.value, texto, `No debe alterar al pegar: ${texto}`);
    assert.equal(ctrl.esGestionado(), false, `No gestionado: ${texto}`);
    assert.equal(ctrl.obtenerResultado().valido, false, `Inválido: ${texto}`);
    assert.equal(ctrl.obtenerCentavos(), null, `Sin centavos: ${texto}`);

    dispararBlur(input);
    assert.equal(input.value, texto, `Blur no debe alterar: ${texto}`);

    dispararSubmit(form);
    assert.equal(input.value, texto, `Submit no debe alterar: ${texto}`);
  }

  // Punto ingresado manualmente por teclado en "1.234" (1 + '.' + 2 + 3 + 4):
  // se conserva literal "1.234" (ambiguo, jamás se convierte en "1.234,00" ni en "1,234").
  const { input: manual, form: formManual, ctrl: ctrlManual } = crearInput("");
  escribirTexto(manual, "1.234");
  assert.equal(manual.value, "1.234");
  assert.equal(ctrlManual.esGestionado(), false);
  assert.equal(ctrlManual.obtenerResultado().valido, false);
  dispararBlur(manual);
  assert.equal(manual.value, "1.234");
  dispararSubmit(formManual);
  assert.equal(manual.value, "1.234");

  // En cambio, "100.50" ingresado con punto decimal se interpreta inequívocamente como 100,50
  const { input: ascii, ctrl: ctrlAscii } = crearInput("");
  escribirTexto(ascii, "100.50");
  assert.equal(ctrlAscii.obtenerCentavos(), 10050);
  dispararBlur(ascii);
  assert.equal(ascii.value, "100,50");
  assert.equal(ctrlAscii.esGestionado(), true);
});

// =========================================================================
// G. Envío mediante Enter sin blur previo (distinguiendo 1234 tipeado vs 1.234 pegado)
// =========================================================================
test("G: Enter sin blur finaliza '1.234' tipeado a '1.234,00', pero deja '1.234' pegado sin tocar", () => {
  // 1. Tipeado: 1234 -> muestra "1.234" -> Enter sin blur -> "1.234,00"
  const { input: tipeado, form: formTipeado, ctrl: ctrlTipeado } = crearInput("");
  escribirTexto(tipeado, "1234");
  assert.equal(tipeado.value, "1.234");
  assert.equal(ctrlTipeado.esGestionado(), true);
  assert.equal(ctrlTipeado.obtenerCentavos(), 123400);

  dispararSubmit(formTipeado);
  assert.equal(tipeado.value, "1.234,00");

  // 2. Pegado: "1.234" -> Enter sin blur -> sigue "1.234"
  const { input: pegado, form: formPegado, ctrl: ctrlPegado } = crearInput("");
  pegarTexto(pegado, "1.234");
  assert.equal(pegado.value, "1.234");
  assert.equal(ctrlPegado.esGestionado(), false);

  dispararSubmit(formPegado);
  assert.equal(pegado.value, "1.234");

  // 3. Coma colgada "100," en Enter sin blur no inventa centavos
  const { input: coma, form: formComa } = crearInput("");
  escribirTexto(coma, "100,");
  assert.equal(coma.value, "100,");
  dispararSubmit(formComa);
  assert.equal(coma.value, "100,");
});

// =========================================================================
// H. Recuperación tras error de validación del servidor
// =========================================================================
test("H: recuperación limpia desde valor inválido precargado por servidor", () => {
  const { input, ctrl } = crearInput("1.2.3");
  assert.equal(input.value, "1.2.3");
  assert.equal(ctrl.esGestionado(), false);
  assert.equal(ctrl.obtenerResultado().valido, false);

  // Seleccionar todo y escribir un valor correcto
  input.setSelectionRange(0, input.value.length);
  escribirTexto(input, "250000");
  assert.equal(input.value, "250.000");
  assert.equal(ctrl.esGestionado(), true);
  dispararBlur(input);
  assert.equal(input.value, "250.000,00");
  assert.equal(ctrl.obtenerCentavos(), 25000000);
});

// =========================================================================
// I. Montos límite, centavos, cero, vacío, negativos y sobreprecisión
// =========================================================================
test("I: límites exactos sin floats, cero condicional, sobreprecisión y sobre-límite sin truncar", () => {
  // Máximo exacto Decimal(12, 2): 9.999.999.999,99
  const { input: maxIn, ctrl: ctrlMax } = crearInput("");
  escribirTexto(maxIn, "9999999999,99");
  assert.equal(maxIn.value, "9.999.999.999,99");
  assert.equal(ctrlMax.obtenerResultado().valido, true);
  assert.equal(ctrlMax.obtenerCentavos(), 999999999999);
  assert.equal(ctrlMax.obtenerResultado().canonico, "9999999999.99");

  // Un dígito más NO se trunca y se marca excede_maximo; al borrar vuelve a ser válido
  maxIn.setSelectionRange(1, 1);
  escribirTexto(maxIn, "1");
  assert.equal(maxIn.value, "91.999.999.999,99");
  assert.equal(ctrlMax.obtenerResultado().valido, false);
  assert.equal(ctrlMax.obtenerResultado().codigo, "excede_maximo");
  presionarBackspace(maxIn);
  assert.equal(maxIn.value, "9.999.999.999,99");
  assert.equal(ctrlMax.obtenerResultado().valido, true);

  // Sobreprecisión decimal: escribir un 3.er decimal no redondea ni trunca; al borrar se recupera
  const { input: decIn, ctrl: ctrlDec } = crearInput("100,55");
  decIn.setSelectionRange(6, 6);
  escribirTexto(decIn, "9");
  assert.equal(decIn.value, "100,559");
  assert.equal(ctrlDec.obtenerResultado().valido, false);
  presionarBackspace(decIn);
  assert.equal(decIn.value, "100,55");
  assert.equal(ctrlDec.obtenerResultado().valido, true);
  assert.equal(ctrlDec.obtenerCentavos(), 10055);

  // Cero en campo positivo vs campo que admite cero
  const { input: posIn, ctrl: ctrlPos } = crearInput("");
  escribirTexto(posIn, "0");
  dispararBlur(posIn);
  assert.equal(posIn.value, "0,00");
  assert.equal(ctrlPos.obtenerResultado().valido, false);
  assert.equal(ctrlPos.obtenerResultado().codigo, "no_positivo");

  const { input: ceroOk, ctrl: ctrlCeroOk } = crearInput("", {
    vincular: { permitirCero: true },
  });
  escribirTexto(ceroOk, "0");
  dispararBlur(ceroOk);
  assert.equal(ceroOk.value, "0,00");
  assert.equal(ctrlCeroOk.obtenerResultado().valido, true);
  assert.equal(ctrlCeroOk.obtenerCentavos(), 0);

  // Mínimo positivo 0,01
  const { input: minIn, ctrl: ctrlMin } = crearInput("");
  escribirTexto(minIn, "0,01");
  assert.equal(ctrlMin.obtenerResultado().valido, true);
  assert.equal(ctrlMin.obtenerCentavos(), 1);
});

// =========================================================================
// J. Integración real con pago_externo.js (bruto, retención, neto, base ATP, porcentaje)
// =========================================================================
test("J: pago_externo.js mantiene coherencia exacta entre bruto, retención, neto, base ATP y submit", () => {
  const form = new MiniElement("form", {
    id: "pago-externo-form",
    dataset: { mode: "alta", baseImponible: "90000.00" },
  });
  const elementos = new Map();
  const registrar = (tag, id, extra = {}) => {
    const el = new MiniElement(tag, { id, form, ...extra });
    elementos.set(id, el);
    return el;
  };

  const brutoInput = registrar("input", "id_monto_bruto", {
    value: "100.000,00",
    dataset: { importeMonetario: "true" },
  });
  const retencionInput = registrar("input", "id_monto_retencion_atp", {
    value: "0,00",
    dataset: { importeMonetario: "true", importePermitirCero: "true" },
  });
  const fechaInput = registrar("input", "id_fecha_pago", { value: "2026-12-16" });
  const netoInput = registrar("input", "rp-neto", { value: "$ 100.000,00" });
  const baseInput = registrar("input", "rp-base", {
    value: "100.000,00",
    dataset: { importeMonetario: "true" },
  });
  const rateInput = registrar("input", "rp-rate", { value: "" });
  const calcBtn = registrar("button", "rp-calc");
  const usarBtn = registrar("button", "rp-use");
  const rateResult = registrar("p", "rp-rate-result");
  const errores = registrar("div", "rp-errores");
  const avisoAtp = registrar("p", "rp-aviso-atp");
  const brutoErr = registrar("div", "rp-bruto-inline-error");
  brutoErr.hidden = true;
  const retErr = registrar("div", "rp-retencion-inline-error");
  retErr.hidden = true;
  const sumBruto = registrar("dd", "rp-sum-bruto");
  const sumRet = registrar("dd", "rp-sum-retencion");
  const sumNeto = registrar("dd", "rp-sum-neto");
  const sumFecha = registrar("dd", "rp-sum-fecha");
  const sumBanco = registrar("dd", "rp-sum-banco");
  const sumAtp = registrar("dd", "rp-sum-atp");
  const sumRespaldo = registrar("dd", "rp-sum-respaldo");
  const atpCard = registrar("section", "rp-atp-card");
  const refAtpInput = registrar("input", "id_referencia_atp", { value: "" });
  const atpFileInput = registrar("input", "id_constancia_atp");
  const pendienteAtp = registrar("p", "rp-atp-pending");
  const atpErrorActions = registrar("div", "rp-atp-error-actions");
  const bancoSelector = registrar("div", "rp-banco-selector");
  bancoSelector._selectorComprobante = {
    getFile: () => ({ name: "comprobante.pdf", size: 1234 }),
    setError() {},
    clearError() {},
  };
  const atpSelector = registrar("div", "rp-atp-selector");
  atpSelector._selectorComprobante = {
    getFile: () => ({ name: "atp.pdf", size: 567 }),
    setError() {},
    clearError() {},
  };
  const respaldoSelect = registrar("select", "id_referencia_documental");
  respaldoSelect.options = [{ text: "Factura 1" }];
  respaldoSelect.selectedIndex = 0;

  const rootDiv = new MiniElement("div");
  rootDiv.querySelector = (sel) => (sel === "form[data-pago-form]" ? form : null);
  form.querySelector = () => null;
  form.querySelectorAll = () => [];

  const doc = {
    readyState: "complete",
    activeElement: null,
    getElementById: (id) => elementos.get(id) || null,
    querySelector: (sel) => {
      if (sel === ".registro-pago") return rootDiv;
      return null;
    },
    querySelectorAll: (sel) => {
      if (sel === "[data-importe-monetario]") return [brutoInput, retencionInput, baseInput];
      return [];
    },
    createElement: (tag) => new MiniElement(tag),
    createTextNode: (text) => ({ textContent: text }),
  };

  const sandbox = {
    document: doc,
    window: {
      CooperadoraImporteMonetario: api,
      matchMedia: () => ({ matches: true }),
    },
    Event: class MockEvent {
      constructor(type, opts = {}) {
        this.type = type;
        this.bubbles = Boolean(opts.bubbles);
        this.defaultPrevented = false;
      }
      preventDefault() {
        this.defaultPrevented = true;
      }
    },
    BigInt,
    Number,
    String,
    Boolean,
    Math,
    setTimeout: () => {},
  };
  sandbox.globalThis = sandbox;

  // Ejecutar pago_externo.js real con el componente compartido real
  api.inicializarImportesMonetarios(doc);
  vm.runInNewContext(fs.readFileSync(PAGO_JS_PATH, "utf-8"), sandbox, {
    filename: PAGO_JS_PATH,
  });

  // Estado inicial (retención 0 -> tarjeta ATP oculta e inputs deshabilitados)
  assert.equal(netoInput.value, "$ 100.000,00");
  assert.equal(avisoAtp.hidden, false); // 100.000 >= 90.000
  assert.equal(atpCard.hidden, true);
  assert.equal(refAtpInput.disabled, true);
  assert.equal(atpFileInput.disabled, true);
  assert.equal(sumAtp.textContent, "No aplica");

  // 1. Caso original sobre monto_bruto: insertar '0' antes del punto en 100.000,00
  brutoInput.setSelectionRange(3, 3);
  escribirTexto(brutoInput, "0");
  assert.equal(brutoInput.value, "1.000.000,00");
  assert.equal(netoInput.value, "$ 1.000.000,00");
  assert.equal(sumBruto.textContent, "$ 1.000.000,00");
  assert.equal(sumNeto.textContent, "$ 1.000.000,00");
  assert.equal(baseInput.value, "1.000.000,00");
  assert.equal(brutoErr.hidden, true);

  // 2. Calculadora de porcentaje sobre base 1.000.000,00 con 3,5% (rp-rate NO es monetario)
  rateInput.value = "3,5";
  calcBtn.dispatchEvent(crearEvento("click"));
  assert.equal(rateResult.hidden, false);
  assert.match(rateResult.textContent, /\$ 35\.000,00/);
  usarBtn.dispatchEvent(crearEvento("click"));
  assert.equal(retencionInput.value, "35.000,00");
  assert.equal(netoInput.value, "$ 965.000,00");
  assert.equal(sumRet.textContent, "$ 35.000,00");
  assert.equal(sumNeto.textContent, "$ 965.000,00");
  assert.equal(atpCard.hidden, false);
  assert.equal(refAtpInput.disabled, false);
  assert.equal(atpFileInput.disabled, false);
  assert.equal(sumAtp.textContent, "Seleccionada");
  assert.equal(pendienteAtp.hidden, true);
  assert.equal(atpErrorActions.hidden, true);

  // 3. Editar la retención sugerida (35.000,00 -> insertar '0' antes del punto => 350.000,00)
  retencionInput.setSelectionRange(2, 2);
  escribirTexto(retencionInput, "0");
  assert.equal(retencionInput.value, "350.000,00");
  assert.equal(netoInput.value, "$ 650.000,00");
  assert.equal(sumNeto.textContent, "$ 650.000,00");

  // 4. Pegar "1.234" ambiguo en bruto -> neto pasa a "—", error inline en blur, submit bloqueado
  brutoInput.setSelectionRange(0, brutoInput.value.length);
  pegarTexto(brutoInput, "1.234");
  assert.equal(brutoInput.value, "1.234");
  assert.equal(netoInput.value, "—");
  dispararBlur(brutoInput);
  assert.equal(brutoErr.hidden, false);
  const evBloqueado = dispararSubmit(form);
  assert.equal(evBloqueado.defaultPrevented, true);
  assert.equal(brutoInput.value, "1.234");

  // 5. Escribir "500000" (bruto) y "5000" (retención) y enviar por Enter sin blur previo
  brutoInput.setSelectionRange(0, brutoInput.value.length);
  escribirTexto(brutoInput, "500000");
  assert.equal(brutoInput.value, "500.000");
  retencionInput.setSelectionRange(0, retencionInput.value.length);
  escribirTexto(retencionInput, "5000");
  assert.equal(retencionInput.value, "5.000");
  assert.equal(netoInput.value, "$ 495.000,00");
  assert.equal(fechaInput.value, "2026-12-16");

  const evOk = dispararSubmit(form);
  assert.equal(evOk.defaultPrevented, false);
  assert.equal(brutoInput.value, "500000.00");
  assert.equal(retencionInput.value, "5000.00");
  assert.equal(errores.hidden, true);

  // 6. B1 en pago_externo.js: escribir 1234.56 actualiza neto; 1234.567 bloquea submit
  retencionInput.setSelectionRange(0, retencionInput.value.length);
  escribirTexto(retencionInput, "0");
  brutoInput.setSelectionRange(0, brutoInput.value.length);
  escribirTexto(brutoInput, "1234.56");
  assert.equal(netoInput.value, "$ 1.234,56");
  dispararBlur(brutoInput);
  assert.equal(brutoInput.value, "1.234,56");

  brutoInput.setSelectionRange(0, brutoInput.value.length);
  escribirTexto(brutoInput, "1234.567");
  assert.equal(netoInput.value, "—");
  const evExceso = dispararSubmit(form);
  assert.equal(evExceso.defaultPrevented, true);
  assert.notEqual(brutoInput.value, "1.234.567,00");
  assert.notEqual(brutoInput.value, "1234567.00");

  // 6b. B3 en pago_externo.js: escribir 1.234,56 actualiza neto; 1.234,567 bloquea submit
  brutoInput.setSelectionRange(0, brutoInput.value.length);
  escribirTexto(brutoInput, "1.234,56");
  assert.equal(brutoInput.value, "1.234,56");
  assert.equal(netoInput.value, "$ 1.234,56");

  brutoInput.setSelectionRange(0, brutoInput.value.length);
  escribirTexto(brutoInput, "1.234,567");
  assert.equal(brutoInput.value, "1.234,567");
  assert.equal(netoInput.value, "—");
  const evExcesoAr = dispararSubmit(form);
  assert.equal(evExcesoAr.defaultPrevented, true);
  assert.equal(brutoInput.value, "1.234,567");

  // 7. B2 en pago_externo.js: seleccionar y borrar '.' en 12.345,67 conserva monto y neto
  brutoInput.setSelectionRange(0, brutoInput.value.length);
  escribirTexto(brutoInput, "12345,67");
  assert.equal(brutoInput.value, "12.345,67");
  assert.equal(netoInput.value, "$ 12.345,67");
  brutoInput.setSelectionRange(2, 3);
  presionarBackspace(brutoInput);
  assert.equal(brutoInput.value, "12.345,67");
  assert.equal(netoInput.value, "$ 12.345,67");
});

// =========================================================================
// K. Adaptador solicitud_importe.js (#monto-inline-error) y rectificación de pago
// =========================================================================
test("K: solicitud_importe.js gestiona #monto-inline-error y aria-invalid sin script inline", () => {
  const SOLICITUD_JS_PATH = path.join(REPO_ROOT, "static", "gastos", "js", "solicitud_importe.js");
  const form = new MiniElement("form");
  const input = new MiniElement("input", {
    id: "id_monto_estimado",
    value: "100.000,00",
    dataset: { importeMonetario: "true", importeInlineError: "monto-inline-error" },
    form,
  });
  const errorBox = new MiniElement("div", { id: "monto-inline-error" });
  errorBox.hidden = true;

  const prevDoc = globalThis.document;
  globalThis.document = {
    readyState: "complete",
    getElementById: (id) => {
      if (id === "id_monto_estimado") return input;
      if (id === "monto-inline-error") return errorBox;
      return null;
    },
  };
  try {
    const sandbox = {
      document: globalThis.document,
      window: { CooperadoraImporteMonetario: api },
    };
    vm.runInNewContext(fs.readFileSync(SOLICITUD_JS_PATH, "utf-8"), sandbox, {
      filename: SOLICITUD_JS_PATH,
    });

    // Editar 100.000,00 -> insertar '0' antes del punto => válido y sin error inline
    input.setSelectionRange(3, 3);
    escribirTexto(input, "0");
    assert.equal(input.value, "1.000.000,00");
    dispararBlur(input);
    assert.equal(errorBox.hidden, true);
    assert.equal(input.getAttribute("aria-invalid"), null);

    // Pegar "1.234" ambiguo -> blur muestra error inline y aria-invalid="true"
    input.setSelectionRange(0, input.value.length);
    pegarTexto(input, "1.234");
    dispararBlur(input);
    assert.equal(input.value, "1.234");
    assert.equal(errorBox.hidden, false);
    assert.equal(input.getAttribute("aria-invalid"), "true");

    // Corregir escribiendo "2500" -> limpia error inline reactivamente en input
    input.setSelectionRange(0, input.value.length);
    escribirTexto(input, "2500");
    assert.equal(input.value, "2.500");
    assert.equal(errorBox.hidden, true);
    assert.equal(input.getAttribute("aria-invalid"), null);
  } finally {
    globalThis.document = prevDoc;
  }
});

test("K2: rectificación de pago edita bruto precargado y envía valores canónicos exactos", () => {
  const form = new MiniElement("form", { dataset: { mode: "rectificacion" } });
  const elementos = new Map();
  const registrar = (tag, id, extra = {}) => {
    const el = new MiniElement(tag, { id, form, ...extra });
    elementos.set(id, el);
    return el;
  };
  const brutoInput = registrar("input", "id_monto_bruto", {
    value: "100.000,00",
    dataset: { importeMonetario: "true" },
  });
  const retencionInput = registrar("input", "id_monto_retencion_atp", {
    value: "0,00",
    dataset: { importeMonetario: "true", importePermitirCero: "true" },
  });
  registrar("input", "id_fecha_pago", { value: "2026-12-16" });
  registrar("textarea", "id_motivo", { value: "Corrección de importe bruto" });
  const netoInput = registrar("input", "rp-neto", { value: "$ 100.000,00" });
  const errores = registrar("div", "rp-errores");

  const rootDiv = new MiniElement("div");
  rootDiv.querySelector = (sel) => (sel === "form[data-pago-form]" ? form : null);
  form.querySelector = () => null;
  form.querySelectorAll = () => [];

  const doc = {
    readyState: "complete",
    getElementById: (id) => elementos.get(id) || null,
    querySelector: (sel) => (sel === ".registro-pago" ? rootDiv : null),
    querySelectorAll: (sel) =>
      sel === "[data-importe-monetario]" ? [brutoInput, retencionInput] : [],
    createElement: (tag) => new MiniElement(tag),
    createTextNode: (text) => ({ textContent: text }),
  };

  const sandbox = {
    document: doc,
    window: { CooperadoraImporteMonetario: api, matchMedia: () => ({ matches: true }) },
    Event,
    BigInt,
    Number,
    String,
    Boolean,
    Math,
    setTimeout: () => {},
  };
  sandbox.globalThis = sandbox;

  api.inicializarImportesMonetarios(doc);
  vm.runInNewContext(fs.readFileSync(PAGO_JS_PATH, "utf-8"), sandbox, {
    filename: PAGO_JS_PATH,
  });

  // Insertar '0' antes del primer punto en 100.000,00 y enviar directo sin blur
  brutoInput.setSelectionRange(3, 3);
  escribirTexto(brutoInput, "0");
  assert.equal(brutoInput.value, "1.000.000,00");
  assert.equal(netoInput.value, "$ 1.000.000,00");

  const ev = dispararSubmit(form);
  assert.equal(ev.defaultPrevented, false);
  assert.equal(brutoInput.value, "1000000.00");
  assert.equal(retencionInput.value, "0.00");
  assert.equal(errores.hidden, true);
});

// =========================================================================
// B1 (revisión Codex): Escritura progresiva con punto decimal y exceso de decimales
// =========================================================================
test("B1: escritura progresiva con punto decimal y coma decimal (1, 2 y 3 separadores)", () => {
  const casos = [
    ["1234.56", "1.234,56", 123456, "1234.56"],
    ["1234567.89", "1.234.567,89", 123456789, "1234567.89"],
    ["1234567890.12", "1.234.567.890,12", 123456789012, "1234567890.12"],
    ["1234,56", "1.234,56", 123456, "1234.56"],
    ["1234567,89", "1.234.567,89", 123456789, "1234567.89"],
    ["1234567890,12", "1.234.567.890,12", 123456789012, "1234567890.12"],
    ["0.50", "0,50", 50, "0.50"],
  ];

  for (const [tecleado, esperado, centavos, canonico] of casos) {
    // Verificación con blur
    const { input, ctrl } = crearInput("");
    escribirTexto(input, tecleado);
    assert.equal(ctrl.obtenerResultado().valido, true, `Válido en vivo para ${tecleado}`);
    assert.equal(ctrl.obtenerCentavos(), centavos, `Centavos para ${tecleado}`);
    assert.equal(ctrl.obtenerResultado().canonico, canonico, `Canónico para ${tecleado}`);
    dispararBlur(input);
    assert.equal(input.value, esperado, `Tras blur para ${tecleado}`);

    // Verificación con Enter / submit directo sin blur
    const { input: inSub, form: formSub, ctrl: ctrlSub } = crearInput("");
    escribirTexto(inSub, tecleado);
    dispararSubmit(formSub);
    assert.equal(inSub.value, esperado, `Tras submit para ${tecleado}`);
    assert.equal(ctrlSub.obtenerResultado().canonico, canonico);
  }

  // Reemplazar ",56" seleccionado escribiendo ".75"
  const { input: reemplazo, ctrl: ctrlReemplazo } = crearInput("1.234,56");
  reemplazo.setSelectionRange(5, 8);
  escribirTexto(reemplazo, ".75");
  assert.equal(ctrlReemplazo.obtenerCentavos(), 123475);
  dispararBlur(reemplazo);
  assert.equal(reemplazo.value, "1.234,75");

  // Un decimal con punto ("1234.5") + Enter sin blur -> "1.234,50"; punto colgado ("1234.") rechazado
  const { input: unDec, form: formUnDec } = crearInput("");
  escribirTexto(unDec, "1234.5");
  dispararSubmit(formUnDec);
  assert.equal(unDec.value, "1.234,50");

  const { input: sinDec, form: formSinDec, ctrl: ctrlSinDec } = crearInput("");
  escribirTexto(sinDec, "1234.");
  assert.equal(ctrlSinDec.obtenerResultado().valido, false);
  dispararSubmit(formSinDec);
  assert.equal(ctrlSinDec.obtenerResultado().valido, false);
});

test("B1-exceso: 1234.567 y 1234567.891 nunca se interpretan como miles (blur, Enter y submit)", () => {
  for (const [tecleado, visibleEsperado] of [
    ["1234.567", "1234.567"],
    ["1234567.891", "1234567.891"],
    ["1234567890.123", "1234567890.123"],
  ]) {
    const { input, form, ctrl } = crearInput("");
    escribirTexto(input, tecleado);
    assert.equal(input.value, visibleEsperado, `Visible en vivo para ${tecleado}`);
    assert.equal(ctrl.obtenerResultado().valido, false, `Inválido en vivo para ${tecleado}`);
    assert.equal(ctrl.obtenerResultado().codigo, "exceso_decimales");
    assert.equal(ctrl.obtenerCentavos(), null);
    assert.equal(ctrl.obtenerResultado().canonico, "");

    dispararBlur(input);
    assert.equal(input.value, visibleEsperado, `Blur no convierte a miles: ${tecleado}`);
    assert.equal(ctrl.obtenerResultado().valido, false);

    dispararSubmit(form);
    assert.equal(input.value, visibleEsperado, `Submit no convierte a miles: ${tecleado}`);
    assert.equal(ctrl.obtenerResultado().valido, false);

    // Recuperación al borrar el tercer decimal sobrante
    input.setSelectionRange(input.value.length, input.value.length);
    presionarBackspace(input);
    assert.equal(ctrl.obtenerResultado().valido, true, `Recupera tras borrar 3.er decimal: ${tecleado}`);
  }

  // Diferencia explícita entre escribir y pegar "1234.567" / "1.234"
  const { input: pegadoExceso, form: fPeg, ctrl: cPeg } = crearInput("");
  pegarTexto(pegadoExceso, "1234.567");
  assert.equal(pegadoExceso.value, "1234.567");
  assert.equal(cPeg.obtenerResultado().valido, false);
  dispararBlur(pegadoExceso);
  dispararSubmit(fPeg);
  assert.equal(pegadoExceso.value, "1234.567");
});

// =========================================================================
// B3 (revisión Codex): Escritura manual de formato argentino (válidos y exceso)
// =========================================================================
test("B3: escritura manual de formato argentino 1.234,56 y 1.234.567,89", () => {
  const validos = [
    ["1234", "1.234,00", 123400, "1234.00"],
    ["1234,56", "1.234,56", 123456, "1234.56"],
    ["1234.56", "1.234,56", 123456, "1234.56"],
    ["1.234,56", "1.234,56", 123456, "1234.56"],
    ["12.345,67", "12.345,67", 1234567, "12345.67"],
    ["123.456,78", "123.456,78", 12345678, "123456.78"],
    ["1.234.567,89", "1.234.567,89", 123456789, "1234567.89"],
    ["1.234.567.890,12", "1.234.567.890,12", 123456789012, "1234567890.12"],
    ["1,234.56", "1.234,56", 123456, "1234.56"],
  ];

  for (const [tecleado, esperado, centavos, canonico] of validos) {
    const { input, ctrl } = crearInput("");
    escribirTexto(input, tecleado);
    assert.equal(ctrl.obtenerResultado().valido, true, `Válido en vivo: ${tecleado}`);
    assert.equal(ctrl.obtenerCentavos(), centavos, `Centavos: ${tecleado}`);
    assert.equal(ctrl.obtenerResultado().canonico, canonico, `Canónico: ${tecleado}`);
    dispararBlur(input);
    assert.equal(input.value, esperado, `Blur: ${tecleado}`);

    const { input: inSub, form: formSub, ctrl: ctrlSub } = crearInput("");
    escribirTexto(inSub, tecleado);
    dispararSubmit(formSub);
    assert.equal(inSub.value, esperado, `Enter/submit: ${tecleado}`);
    assert.equal(ctrlSub.obtenerResultado().canonico, canonico);
  }
});

test("B3-exceso: 1.234,567, 12.345,678, 1234,567 y combinaciones mixtas nunca se convierten en otro importe", () => {
  const rechazados = [
    "1234.567",
    "1234,567",
    "1.234,567",
    "12.345,678",
    "123.456,789",
    "1.234.567,891",
    "1234567.891",
    "1.234",
    "1,234",
    "12,345",
    "1.234.56",
    "1,234.567",
  ];

  for (const tecleado of rechazados) {
    const { input, form, ctrl } = crearInput("");
    escribirTexto(input, tecleado);
    assert.equal(ctrl.obtenerResultado().valido, false, `Debe ser inválido en vivo: ${tecleado}`);
    assert.equal(ctrl.obtenerCentavos(), null, `Sin centavos: ${tecleado}`);
    assert.equal(ctrl.obtenerResultado().canonico, "", `Sin canónico: ${tecleado}`);

    const antesBlur = input.value;
    dispararBlur(input);
    assert.equal(input.value, antesBlur, `Blur no debe mutar inválido: ${tecleado}`);
    assert.equal(ctrl.obtenerResultado().valido, false, `Inválido tras blur: ${tecleado}`);

    dispararSubmit(form);
    assert.equal(input.value, antesBlur, `Submit no debe mutar inválido: ${tecleado}`);
    assert.equal(ctrl.obtenerResultado().valido, false, `Inválido tras submit: ${tecleado}`);
  }
});

test("B3-matriz: combinaciones de dígitos enteros/decimales y edición posterior a blur", () => {
  const matrizValida = [
    ["5", "5,00", "5.00"],
    ["5,5", "5,50", "5.50"],
    ["5.5", "5,50", "5.50"],
    ["12,34", "12,34", "12.34"],
    ["12.34", "12,34", "12.34"],
    ["123,45", "123,45", "123.45"],
    ["123.45", "123,45", "123.45"],
    ["1.234,5", "1.234,50", "1234.50"],
    ["12345,67", "12.345,67", "12345.67"],
    ["12345.67", "12.345,67", "12345.67"],
    ["123456,78", "123.456,78", "123456.78"],
    ["123456.78", "123.456,78", "123456.78"],
    ["12345678,9", "12.345.678,90", "12345678.90"],
    ["12345678.9", "12.345.678,90", "12345678.90"],
    ["1,234,567.89", "1.234.567,89", "1234567.89"],
  ];

  for (const [tecleado, esperado, canonico] of matrizValida) {
    const { input, form, ctrl } = crearInput("");
    escribirTexto(input, tecleado);
    assert.equal(ctrl.obtenerResultado().valido, true, `Válido: ${tecleado}`);
    assert.equal(ctrl.obtenerResultado().canonico, canonico, `Canónico: ${tecleado}`);
    dispararSubmit(form);
    assert.equal(input.value, esperado, `Submit: ${tecleado}`);
  }

  const matrizInvalida = [
    "1.23,45",
    "1000.000,00",
    "1,234,56",
    "1.234,56,7",
    "1234,5678",
    "1234.5678",
    "1.234.567,8912",
    "123.456,789",
  ];
  for (const tecleado of matrizInvalida) {
    const { input, form, ctrl } = crearInput("");
    escribirTexto(input, tecleado);
    assert.equal(ctrl.obtenerResultado().valido, false, `Inválido: ${tecleado}`);
    dispararBlur(input);
    dispararSubmit(form);
    assert.equal(ctrl.obtenerResultado().valido, false, `Sigue inválido tras submit: ${tecleado}`);
  }

  // Escribir 1234.56 -> blur (1.234,56) -> insertar '0' antes del punto => 10.234,56
  const { input: postBlur, ctrl: ctrlPost } = crearInput("");
  escribirTexto(postBlur, "1234.56");
  dispararBlur(postBlur);
  assert.equal(postBlur.value, "1.234,56");
  postBlur.setSelectionRange(1, 1);
  escribirTexto(postBlur, "0");
  assert.equal(postBlur.value, "10.234,56");
  assert.equal(postBlur.selectionStart, 2);
  assert.equal(ctrlPost.obtenerCentavos(), 1023456);
});

// =========================================================================
// B2 (revisión Codex): Selección exclusiva de separadores y selecciones parciales
// =========================================================================
test("B2: seleccionar exclusivamente el separador '.' y borrarlo conserva 12.345,67", () => {
  // Backspace sobre '.' seleccionado (escritorio)
  const { input: bs, ctrl: ctrlBs } = crearInput("12.345,67");
  bs.setSelectionRange(2, 3);
  presionarBackspace(bs);
  assert.equal(bs.value, "12.345,67");
  assert.equal(ctrlBs.obtenerCentavos(), 1234567);

  // Delete sobre '.' seleccionado (escritorio)
  const { input: del, ctrl: ctrlDel } = crearInput("12.345,67");
  del.setSelectionRange(2, 3);
  presionarDelete(del);
  assert.equal(del.value, "12.345,67");
  assert.equal(ctrlDel.obtenerCentavos(), 1234567);

  // Backspace y Delete sobre '.' seleccionado (eventos móviles sin keydown)
  const { input: bsMov } = crearInput("12.345,67");
  bsMov.setSelectionRange(2, 3);
  presionarBackspace(bsMov, { soloMovil: true });
  assert.equal(bsMov.value, "12.345,67");

  const { input: delMov } = crearInput("12.345,67");
  delMov.setSelectionRange(2, 3);
  presionarDelete(delMov, { soloMovil: true });
  assert.equal(delMov.value, "12.345,67");

  // Importe con dos separadores: borrar sólo el 1.º o el 2.º separador seleccionado
  const { input: dos } = crearInput("1.234.567,89");
  dos.setSelectionRange(1, 2);
  presionarBackspace(dos);
  assert.equal(dos.value, "1.234.567,89");
  dos.setSelectionRange(5, 6);
  presionarDelete(dos);
  assert.equal(dos.value, "1.234.567,89");
});

test("B2-selecciones: selecciones que atraviesan grupos de miles y reemplazos parciales", () => {
  // Seleccionar "2.3" (1..4) en "12.345,67" y borrar con Backspace -> "145,67", cursor en 1
  const { input: a } = crearInput("12.345,67");
  a.setSelectionRange(1, 4);
  presionarBackspace(a);
  assert.equal(a.value, "145,67");
  assert.equal(a.selectionStart, 1);

  // Seleccionar "2.3" (1..4) en "12.345,67" y borrar con Delete -> "145,67", cursor en 1
  const { input: b } = crearInput("12.345,67");
  b.setSelectionRange(1, 4);
  presionarDelete(b);
  assert.equal(b.value, "145,67");
  assert.equal(b.selectionStart, 1);

  // Seleccionar "2.3" (1..4) en "12.345,67" y reemplazar por "9" -> "1.945,67", cursor en 3
  const { input: c } = crearInput("12.345,67");
  c.setSelectionRange(1, 4);
  escribirTexto(c, "9");
  assert.equal(c.value, "1.945,67");
  assert.equal(c.selectionStart, 3);

  // Seleccionar "34.56" (3..8) en "1.234.567,89" y reemplazar por "0" -> "1.207,89", cursor en 4
  const { input: d } = crearInput("1.234.567,89");
  d.setSelectionRange(3, 8);
  escribirTexto(d, "0");
  assert.equal(d.value, "1.207,89");
  assert.equal(d.selectionStart, 4);

  // Cursor colapsado junto al separador sigue borrando el dígito adyacente (móvil y escritorio)
  const { input: colBs } = crearInput("12.345,67");
  colBs.setSelectionRange(3, 3);
  presionarBackspace(colBs, { soloMovil: true });
  assert.equal(colBs.value, "1.345,67");
  assert.equal(colBs.selectionStart, 1);

  const { input: colDel } = crearInput("12.345,67");
  colDel.setSelectionRange(2, 2);
  presionarDelete(colDel, { soloMovil: true });
  assert.equal(colDel.value, "1.245,67");
  assert.equal(colDel.selectionStart, 3);
});

// =========================================================================
// Issue #246: constancia ATP opcional sin radiogroup ahora/después
// =========================================================================
test("Issue #246: pago_externo.js permite enviar sin PDF ATP, deshabilita con retención 0 y bloquea archivo ATP inválido", () => {
  const form = new MiniElement("form", {
    dataset: { mode: "alta", baseImponible: "90000.00" },
  });
  const elementos = new Map();
  const registrar = (tag, id, extra = {}) => {
    const el = new MiniElement(tag, { id, form, ...extra });
    elementos.set(id, el);
    return el;
  };

  const brutoInput = registrar("input", "id_monto_bruto", {
    value: "150.000,00",
    dataset: { importeMonetario: "true" },
  });
  const retencionInput = registrar("input", "id_monto_retencion_atp", {
    value: "0,00",
    dataset: { importeMonetario: "true", importePermitirCero: "true" },
  });
  registrar("input", "id_fecha_pago", { value: "2026-12-16" });
  registrar("input", "rp-neto", { value: "$ 150.000,00" });
  const errores = registrar("div", "rp-errores");
  const submitNotice = registrar("div", "rp-submit-error-notice");
  const sumAtp = registrar("dd", "rp-sum-atp");
  const atpCard = registrar("section", "rp-atp-card");
  atpCard.setAttribute("data-oculto-inicial", "true");
  const refAtpInput = registrar("input", "id_referencia_atp", { value: "" });
  const atpFileInput = registrar("input", "id_constancia_atp");
  const pendienteAtp = registrar("p", "rp-atp-pending");
  const atpErrorActions = registrar("div", "rp-atp-error-actions");
  const continuarSinPdfBtn = registrar("button", "rp-atp-continuar-sin-pdf");
  const bancoSelector = registrar("div", "rp-banco-selector");
  bancoSelector._selectorComprobante = {
    getFile: () => ({ name: "banco.pdf", size: 1000 }),
    setError() {},
    clearError() {},
  };
  let ultimoErrorAtp = "";
  const atpSelector = registrar("div", "rp-atp-selector");
  atpSelector._selectorComprobante = {
    getFile: () => null,
    setError(txt) {
      ultimoErrorAtp = txt;
    },
    clearError() {
      ultimoErrorAtp = "";
    },
  };
  const respaldoSelect = registrar("select", "id_referencia_documental");
  respaldoSelect.options = [{ text: "Factura 1" }];
  respaldoSelect.selectedIndex = 0;

  const rootDiv = new MiniElement("div");
  rootDiv.querySelector = (sel) => (sel === "form[data-pago-form]" ? form : null);
  form.querySelector = () => null;
  form.querySelectorAll = () => [];

  const doc = {
    readyState: "complete",
    activeElement: null,
    getElementById: (id) => elementos.get(id) || null,
    querySelector: (sel) => (sel === ".registro-pago" ? rootDiv : null),
    querySelectorAll: (sel) =>
      sel === "[data-importe-monetario]" ? [brutoInput, retencionInput] : [],
    createElement: (tag) => new MiniElement(tag),
    createTextNode: (text) => ({ textContent: text }),
  };

  class MockEvent {
    constructor(type, opts = {}) {
      this.type = type;
      this.bubbles = Boolean(opts.bubbles);
      this.detail = opts.detail;
      this.defaultPrevented = false;
    }
    preventDefault() {
      this.defaultPrevented = true;
    }
  }

  const sandbox = {
    document: doc,
    window: {
      CooperadoraImporteMonetario: api,
      matchMedia: () => ({ matches: true }),
    },
    Event: MockEvent,
    BigInt,
    Number,
    String,
    Boolean,
    Math,
    setTimeout: () => {},
  };
  sandbox.globalThis = sandbox;

  api.inicializarImportesMonetarios(doc);
  vm.runInNewContext(fs.readFileSync(PAGO_JS_PATH, "utf-8"), sandbox, {
    filename: PAGO_JS_PATH,
  });

  // 1. Retención 0: tarjeta oculta, inputs deshabilitados, resumen "No aplica"
  assert.equal(atpCard.getAttribute("data-oculto-inicial"), null);
  assert.equal(atpCard.hidden, true);
  assert.equal(refAtpInput.disabled, true);
  assert.equal(atpFileInput.disabled, true);
  assert.equal(sumAtp.textContent, "No aplica");

  // 2. Retención > 0 sin PDF: tarjeta visible, inputs habilitados, resumen "Pendiente de aporte", submit permitido
  retencionInput.setSelectionRange(0, retencionInput.value.length);
  escribirTexto(retencionInput, "5250");
  assert.equal(atpCard.hidden, false);
  assert.equal(refAtpInput.disabled, false);
  assert.equal(atpFileInput.disabled, false);
  assert.equal(pendienteAtp.hidden, false);
  assert.equal(sumAtp.textContent, "Pendiente de aporte");

  refAtpInput.value = "CERT-246-JS";
  const evSinPdf = dispararSubmit(form);
  assert.equal(evSinPdf.defaultPrevented, false);
  assert.equal(errores.hidden, true);

  // Restaurar formatos para seguir probando en la misma instancia
  brutoInput.value = "150.000,00";
  retencionInput.value = "5.250,00";
  retencionInput.dispatchEvent(crearEvento("input"));

  // 3. Archivo ATP inválido: bloquea submit y muestra acción para continuar sin PDF
  atpSelector.dispatchEvent(
    new MockEvent("selector-comprobante:change", {
      detail: { file: null, valid: false, error: "El archivo debe tener extensión .pdf." },
    })
  );
  assert.equal(atpErrorActions.hidden, false);
  const evInvalido = dispararSubmit(form);
  assert.equal(evInvalido.defaultPrevented, true);
  assert.equal(ultimoErrorAtp, "El archivo debe tener extensión .pdf.");
  assert.equal(submitNotice.hidden, false);

  // 4. Descartar error para continuar sin PDF -> vuelve a permitir submit
  continuarSinPdfBtn.dispatchEvent(crearEvento("click"));
  assert.equal(atpErrorActions.hidden, true);
  assert.equal(ultimoErrorAtp, "");
  const evTrasDescartar = dispararSubmit(form);
  assert.equal(evTrasDescartar.defaultPrevented, false);

  // 5. Seleccionar PDF válido -> "Seleccionada" y oculta aviso de pendiente
  brutoInput.value = "150.000,00";
  retencionInput.value = "5.250,00";
  retencionInput.dispatchEvent(crearEvento("input"));
  atpSelector.dispatchEvent(
    new MockEvent("selector-comprobante:change", {
      detail: { file: { name: "atp.pdf", size: 900 }, valid: true, error: "" },
    })
  );
  assert.equal(sumAtp.textContent, "Seleccionada");
  assert.equal(pendienteAtp.hidden, true);

  // 6. Volver retención a 0 -> oculta tarjeta y deshabilita referencia y archivo para no enviar residuales
  retencionInput.setSelectionRange(0, retencionInput.value.length);
  escribirTexto(retencionInput, "0");
  assert.equal(atpCard.hidden, true);
  assert.equal(refAtpInput.disabled, true);
  assert.equal(atpFileInput.disabled, true);
  assert.equal(sumAtp.textContent, "No aplica");
});
