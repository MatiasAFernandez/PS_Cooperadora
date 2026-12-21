// Mejora progresiva opcional para el Centro de Lotes Xubio (#255).
// Toda la selección, previsualización y confirmación funciona sin JS mediante HTML nativo.
(function () {
    const form = document.querySelector("[data-lote-preparar-form]");
    if (!form) {
        return;
    }
    const checkTodos = form.querySelector("[data-lote-seleccionar-todos]");
    const checks = Array.from(form.querySelectorAll("[data-lote-item-check]"));
    const contador = form.querySelector("[data-lote-contador-seleccion]");

    function actualizarEstado() {
        const marcadas = checks.filter((el) => el.checked);
        if (contador) {
            const n = marcadas.length;
            contador.textContent = n === 1 ? "1 solicitud seleccionada" : `${n} solicitudes seleccionadas`;
        }
        if (checkTodos) {
            checkTodos.checked = checks.length > 0 && marcadas.length === checks.length;
            checkTodos.indeterminate = marcadas.length > 0 && marcadas.length < checks.length;
        }
    }

    if (checkTodos) {
        checkTodos.addEventListener("change", () => {
            for (const el of checks) {
                el.checked = checkTodos.checked;
            }
            actualizarEstado();
        });
    }
    for (const el of checks) {
        el.addEventListener("change", actualizarEstado);
    }
    actualizarEstado();
})();
