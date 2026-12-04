(function () {
    "use strict";

    const root = document.documentElement;
    const options = document.querySelectorAll("[data-theme-choice]");
    const panel = document.querySelector("[data-theme-panel]");

    function markSelection(preference) {
        options.forEach(option => {
            option.setAttribute("aria-pressed", String(option.dataset.themeChoice === preference));
        });
    }

    markSelection(root.dataset.theme || "system");
    options.forEach(option => {
        option.addEventListener("click", () => {
            const preference = option.dataset.themeChoice;
            if (preference === "system") {
                delete root.dataset.theme;
            } else {
                root.dataset.theme = preference;
            }
            try { localStorage.setItem("theme", preference); } catch { /* almacenamiento no disponible */ }
            markSelection(preference);
            if (panel?.contains(option)) {
                panel.open = false;
                panel.querySelector("summary").focus();
            }
        });
    });

    if (panel) {
        panel.hidden = false;
        panel.addEventListener("keydown", event => {
            if (event.key === "Escape" && panel.open) {
                event.preventDefault();
                panel.open = false;
                panel.querySelector("summary").focus();
            }
        });
        document.addEventListener("click", event => {
            if (panel.open && !panel.contains(event.target)) {
                panel.open = false;
            }
        });
    }
})();
