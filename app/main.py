import sys
from pathlib import Path

from fastapi import FastAPI
from fastapi.responses import FileResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from starlette.middleware.sessions import SessionMiddleware
from starlette.requests import Request

from app.auth import NotAuthenticatedError
from app.config import settings
from app.routers import (
    ajuda_router,
    auth_router,
    clientes_router,
    configuracoes_router,
    dashboard_router,
    maquininha_router,
    notas_router,
    produtos_router,
    vendas_router,
)

_PASTA_ESTATICOS = Path(__file__).parent / "static"

app = FastAPI(title="Nana Lanches")
app.add_middleware(SessionMiddleware, secret_key=settings.secret_key)


def verificar_secret_key_configurada(secret_key: str, sob_pytest: bool) -> None:
    """Recusa iniciar com a SECRET_KEY padrão fora do ambiente de testes.

    Sem isso, uma implantação sem `.env` (ou sem `SECRET_KEY` definido nele)
    assinaria os cookies de sessão com um valor publicamente conhecido,
    permitindo forjar sessões autenticadas. A checagem é pulada sob pytest
    porque o ambiente de testes não possui (nem precisa de) um `.env`.
    """
    if secret_key == "change-me" and not sob_pytest:
        raise RuntimeError(
            "SECRET_KEY não configurado — defina uma chave aleatória em .env "
            "antes de rodar em produção."
        )


verificar_secret_key_configurada(settings.secret_key, "pytest" in sys.modules)

app.mount("/static", StaticFiles(directory=_PASTA_ESTATICOS), name="static")
app.include_router(auth_router.router)
app.include_router(dashboard_router.router)
app.include_router(produtos_router.router)
app.include_router(clientes_router.router)
# Antes de vendas_router: lá, "/vendas/{venda_id}" capturaria "/vendas/maquininha".
app.include_router(maquininha_router.router)
app.include_router(notas_router.router)
app.include_router(vendas_router.router)
app.include_router(configuracoes_router.router)
app.include_router(ajuda_router.router)


@app.exception_handler(NotAuthenticatedError)
async def not_authenticated_handler(request: Request, exc: NotAuthenticatedError):
    return RedirectResponse(url="/login", status_code=303)


@app.get("/favicon.ico", include_in_schema=False)
def favicon():
    return FileResponse(_PASTA_ESTATICOS / "favicon.ico")


@app.get("/health")
def health():
    return {"status": "ok"}
