(function () {
    "use strict";

    const LABELS = {
        light: "Apariencia: Claro",
        dark: "Apariencia: Oscuro",
        system: "Apariencia: Sistema",
    };

    const root = document.documentElement;
    const options = document.querySelectorAll("[data-theme-choice]");
    const panels = document.querySelectorAll("[data-theme-panel]");

    function normalizePreference(value) {
        return value === "light" || value === "dark" ? value : "system";
    }

    function markSelection(preference) {
        const active = normalizePreference(preference);
        const label = LABELS[active];
        options.forEach(option => {
            option.setAttribute("aria-pressed", String(option.dataset.themeChoice === active));
        });
        panels.forEach(panel => {
            const summary = panel.querySelector("summary");
            if (summary) {
                summary.setAttribute("aria-label", label);
                summary.setAttribute("title", label);
            }
        });
    }

    markSelection(root.dataset.theme || "system");
    options.forEach(option => {
        option.addEventListener("click", () => {
            const preference = normalizePreference(option.dataset.themeChoice);
            if (preference === "system") {
                delete root.dataset.theme;
            } else {
                root.dataset.theme = preference;
            }
            try { localStorage.setItem("theme", preference); } catch { /* almacenamiento no disponible */ }
            markSelection(preference);
            panels.forEach(panel => {
                if (panel.contains(option)) {
                    panel.open = false;
                    panel.querySelector("summary")?.focus();
                }
            });
        });
    });

    panels.forEach(panel => {
        panel.hidden = false;
        panel.addEventListener("keydown", event => {
            if (event.key === "Escape" && panel.open) {
                event.preventDefault();
                panel.open = false;
                panel.querySelector("summary")?.focus();
            }
        });
        document.addEventListener("click", event => {
            if (panel.open && !panel.contains(event.target)) {
                panel.open = false;
            }
        });
    });
})();
