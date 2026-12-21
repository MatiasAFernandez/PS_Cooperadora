// Mejora progresiva opcional para la vista de Conciliación Masiva Xubio (#256).
// Toda la selección, confirmaciones y envío funcionan sin JS mediante HTML nativo.
(function () {
    const form = document.querySelector("[data-conciliar-preview-form]");
    if (!form) {
        return;
    }
    const maxSeleccion = Number(form.dataset.maxSeleccion) || 0;
    const checkTodos = form.querySelector("[data-conc-seleccionar-todos]");
    const checks = Array.from(form.querySelectorAll("[data-conc-item-check]"));
    const contador = form.querySelector("[data-conc-contador-seleccion]");

    function actualizarEstado() {
        const marcadas = checks.filter((el) => el.checked);
        const n = marcadas.length;
        if (contador) {
            if (maxSeleccion > 0) {
                contador.textContent =
                    n > maxSeleccion
                        ? `${n} / ${maxSeleccion} seleccionados (supera el tope por tanda API)`
                        : `${n} / ${maxSeleccion} comprobante${n === 1 ? "" : "s"} seleccionado${n === 1 ? "" : "s"}`;
            } else {
                contador.textContent =
                    n === 1 ? "1 comprobante seleccionado" : `${n} comprobantes seleccionados`;
            }
        }
        if (checkTodos) {
            const limite = maxSeleccion > 0 ? Math.min(checks.length, maxSeleccion) : checks.length;
            checkTodos.checked = checks.length > 0 && n >= limite && n > 0;
            checkTodos.indeterminate = n > 0 && n < limite;
        }
    }

    if (checkTodos) {
        checkTodos.addEventListener("change", () => {
            if (checkTodos.checked) {
                let marcados = 0;
                for (const el of checks) {
                    if (maxSeleccion > 0 && marcados >= maxSeleccion) {
                        el.checked = false;
                    } else {
                        el.checked = true;
                        marcados += 1;
                    }
                }
            } else {
                for (const el of checks) {
                    el.checked = false;
                }
            }
            actualizarEstado();
        });
    }

    for (const el of checks) {
        el.addEventListener("change", actualizarEstado);
    }
    actualizarEstado();
})();
