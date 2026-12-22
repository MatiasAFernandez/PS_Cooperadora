/* Mejora progresiva para alternar campos de Mes calendario vs Rango de fechas.
   Sin JavaScript ambos grupos permanecen visibles y operativos vía GET/POST. */

const form = document.querySelector("[data-rendicion-form]");
if (form) {
  const selectorModo = form.querySelector('select[name="modo_periodo"]');
  const grupoMes = form.querySelector('[data-periodo-grupo="mes"]');
  const grupoRango = form.querySelector('[data-periodo-grupo="rango"]');

  const sincronizarPeriodo = () => {
    if (!selectorModo || !grupoMes || !grupoRango) {
      return;
    }
    const esRango = selectorModo.value === "rango";
    grupoMes.hidden = esRango;
    grupoRango.hidden = !esRango;
  };

  sincronizarPeriodo();
  if (selectorModo) {
    selectorModo.addEventListener("change", sincronizarPeriodo);
  }
}
