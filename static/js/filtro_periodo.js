/**
 * Visibilidad progresiva de subcampos de período y cortes de reportes.
 * Sin JavaScript, todos los controles permanecen visibles y habilitados para GET.
 */
(function () {
    "use strict";

    const SUBCAMPOS_PERIODO = [
        "dia",
        "mes",
        "trimestre",
        "cuatrimestre",
        "semestre",
        "anio",
        "fecha_desde",
        "fecha_hasta",
    ];

    const ACTIVOS_POR_PERIODO = {
        dia: ["dia"],
        mes: ["mes", "anio"],
        trimestre: ["trimestre", "anio"],
        cuatrimestre: ["cuatrimestre", "anio"],
        semestre: ["semestre", "anio"],
        anio: ["anio"],
        rango: ["fecha_desde", "fecha_hasta"],
    };

    const SUBCAMPOS_CORTE = ["mes", "dia", "fecha_desde", "fecha_hasta"];
    const ACTIVOS_POR_CORTE = {
        MES: ["mes"],
        DIA: ["dia"],
        RANGO: ["fecha_desde", "fecha_hasta"],
    };

    function sincronizarGrupo(raiz, selectorControl, nombres, mapaActivos) {
        const control = raiz.querySelector(selectorControl);
        if (!control) return;

        function actualizar() {
            const activos = mapaActivos[control.value] || [];
            nombres.forEach((nombre) => {
                const campo = raiz.querySelector(`[name="${nombre}"]`);
                if (!campo) return;
                const inactivo = !activos.includes(nombre);
                campo.disabled = inactivo;
                const contenedor = campo.closest("[data-periodo-subcampo], .form-group, .fld");
                if (contenedor) contenedor.hidden = inactivo;
            });
        }

        control.addEventListener("change", actualizar);
        actualizar();
    }

    function init() {
        document.querySelectorAll(".filter-fields, [data-filtro-periodo]").forEach((grupo) => {
            if (grupo.dataset.periodoInicializado === "1") return;
            grupo.dataset.periodoInicializado = "1";
            sincronizarGrupo(grupo, '[name="periodo"]', SUBCAMPOS_PERIODO, ACTIVOS_POR_PERIODO);
        });

        document.querySelectorAll("[data-reporte-corte]").forEach((grupo) => {
            if (grupo.dataset.corteInicializado === "1") return;
            grupo.dataset.corteInicializado = "1";
            sincronizarGrupo(grupo, '[name="corte"]', SUBCAMPOS_CORTE, ACTIVOS_POR_CORTE);
        });
    }

    if (document.readyState === "loading") {
        document.addEventListener("DOMContentLoaded", init);
    } else {
        init();
    }
})();
