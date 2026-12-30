"""Instância única dos templates Jinja, com os filtros usados nas telas."""

from decimal import Decimal

from fastapi.templating import Jinja2Templates


def formatar_reais(valor: Decimal | float | int | None) -> str:
    """1234.5 -> "1.234,50" (sem o "R$", que fica no template)."""
    return f"{valor or 0:,.2f}".translate(str.maketrans(",.", ".,"))


templates = Jinja2Templates(directory="app/templates")
templates.env.filters["reais"] = formatar_reais
