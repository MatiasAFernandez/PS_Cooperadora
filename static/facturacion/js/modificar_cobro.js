const formularioCobro = document.querySelector("[data-modificar-cobro]");
const avisoRectificacion = formularioCobro?.querySelector("[data-aviso-rectificacion]");

if (avisoRectificacion) {
    const campos = [...formularioCobro.querySelectorAll("[data-valor-original]")];
    const boton = formularioCobro.querySelector('button[type="submit"]');

    function importeCambio(valorActual, original) {
        const api = window.CooperadoraImporteMonetario;
        if (api && typeof api.parsearImporteEstricto === "function") {
            const actualRes = api.parsearImporteEstricto(valorActual, { permitirCero: true });
            const origRes = api.parsearImporteEstricto(original, { permitirCero: true });
            if (actualRes.valido && origRes.valido) {
                return actualRes.canonico !== origRes.canonico;
            }
            return valorActual.trim() !== original.trim();
        }
        return valorActual.trim() !== original.trim();
    }

    function actualizarAviso() {
        const cambios = campos.some((campo) => {
            const original = campo.dataset.valorOriginal;
            if (campo.dataset.importeMonetario === "true") {
                return importeCambio(campo.value, original);
            }
            if (campo.type === "number" && campo.value !== "") {
                return campo.valueAsNumber !== Number(original);
            }
            return campo.value.trim() !== original;
        });
        avisoRectificacion.hidden = !cambios;
        boton.textContent = cambios ? "Rectificar y guardar corrección" : "Guardar cambios";
    }

    formularioCobro.addEventListener("input", actualizarAviso);
    formularioCobro.addEventListener("change", actualizarAviso);
    actualizarAviso();
}
