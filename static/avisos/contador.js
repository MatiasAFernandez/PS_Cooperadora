(function () {
    const link = document.querySelector("[data-avisos-contador-url]");
    if (!link) return;

    const url = link.getAttribute("data-avisos-contador-url");
    const badges = Array.prototype.slice.call(document.querySelectorAll("[data-avisos-contador]"));
    const dots = Array.prototype.slice.call(document.querySelectorAll("[data-avisos-dot]"));
    if (!url || !badges.length || typeof window.fetch !== "function") return;

    function ocultar() {
        badges.forEach(function (badge) {
            badge.hidden = true;
            badge.textContent = "";
            badge.removeAttribute("aria-label");
        });
        dots.forEach(function (dot) {
            dot.hidden = true;
        });
    }

    function aplicarContador(n) {
        if (!Number.isInteger(n) || n <= 0) {
            ocultar();
            return;
        }
        const texto = String(n);
        const etiqueta = n === 1 ? "1 aviso sin leer" : n + " avisos sin leer";
        badges.forEach(function (badge) {
            badge.textContent = texto;
            badge.setAttribute("aria-label", etiqueta);
            badge.hidden = false;
        });
        dots.forEach(function (dot) {
            dot.hidden = false;
        });
    }

    let actualizadoEnPagina = false;
    window.addEventListener("avisos:contador", function (event) {
        actualizadoEnPagina = true;
        aplicarContador(event.detail && event.detail.no_leidos);
    });

    fetch(url, {
        method: "GET",
        credentials: "same-origin",
        cache: "no-store",
        headers: { Accept: "application/json" },
    })
        .then(function (response) {
            if (!response.ok) {
                throw new Error("HTTP " + response.status);
            }
            return response.json();
        })
        .then(function (data) {
            if (!actualizadoEnPagina) aplicarContador(data && data.no_leidos);
        })
        .catch(function () {
            if (!actualizadoEnPagina) aplicarContador(0);
        });
})();
