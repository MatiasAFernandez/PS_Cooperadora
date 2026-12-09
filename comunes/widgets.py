"""Controles de formulario con mejora progresiva."""

from collections.abc import Callable
from typing import Any

from django import forms


class ComboboxSelect(forms.Select):
    """Selector nativo con metadatos para la búsqueda en el navegador."""

    def __init__(
        self,
        attrs: dict[str, Any] | None = None,
        *,
        placeholder: str = "Buscar…",
        keywords_resolver: Callable[[Any], str] | None = None,
    ) -> None:
        merged = {
            "class": "form-control",
            "data-combobox": "true",
            "data-combobox-placeholder": placeholder,
            **(attrs or {}),
        }
        super().__init__(attrs=merged)
        self.keywords_resolver = keywords_resolver

    def create_option(
        self,
        name: str,
        value: Any,
        label: Any,
        selected: bool,
        index: int,
        subindex: int | None = None,
        attrs: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        opcion = super().create_option(
            name, value, label, selected, index, subindex=subindex, attrs=attrs
        )
        instancia = getattr(value, "instance", None)
        if instancia is not None and self.keywords_resolver is not None:
            keywords = self.keywords_resolver(instancia).strip()
            if keywords:
                opcion["attrs"]["data-keywords"] = keywords
        return opcion
