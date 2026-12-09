(function () {
    const link = document.querySelector("[data-avisos-contador-url]");
    if (!link) return;

    const url = link.getAttribute("data-avisos-contador-url");
    const badge = link.querySelector("[data-avisos-contador]");
    const dot = link.querySelector("[data-avisos-dot]");
    if (!url || !badge || typeof window.fetch !== "function") return;

    function ocultar() {
        badge.hidden = true;
        badge.textContent = "";
        badge.removeAttribute("aria-label");
        badge.className = "app-nav-badge";
        if (dot) dot.hidden = true;
    }

    function aplicarContador(n) {
        if (!Number.isInteger(n) || n <= 0) {
            ocultar();
            return;
        }
        badge.className = "app-nav-badge";
        badge.textContent = String(n);
        badge.setAttribute(
            "aria-label",
            n === 1 ? "1 aviso sin leer" : n + " avisos sin leer"
        );
        badge.hidden = false;
        if (dot) dot.hidden = false;
    }

    let actualizadoEnPagina = false;
    window.addEventListener("avisos:contador", function (event) {
        actualizadoEnPagina = true;
        aplicarContador(event.detail.no_leidos);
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
