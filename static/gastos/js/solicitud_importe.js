/**
 * Adaptador de importe estimado para los formularios de solicitud de gasto.
 * Delega el formateo, edición con cursor y normalización al componente compartido
 * `static/js/importe_monetario.js` (`window.CooperadoraImporteMonetario`).
 */
(function () {
  "use strict";

  function iniciar() {
    const api = window.CooperadoraImporteMonetario;
    const campo = document.getElementById("id_monto_estimado");
    if (!api || !campo) return;

    const opciones = { permitirCero: false };
    const errorBox = document.getElementById("monto-inline-error");
    if (errorBox) {
      opciones.inlineErrorId = "monto-inline-error";
    }
    api.vincularCampoImporte(campo, opciones);
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", iniciar);
  } else {
    iniciar();
  }
})();
