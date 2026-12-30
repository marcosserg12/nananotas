from fastapi import APIRouter, Depends, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from sqlalchemy.orm import Session

from app.auth import get_current_user
from app.constants import BANDEIRAS_CARTAO, FORMAS_PAGAMENTO_COM_BANDEIRA, FORMAS_PAGAMENTO_LABELS
from app.database import get_db
from app.dependencies import get_fiscal_provider
from app.models.usuario import Usuario
from app.services import certificado_service, maquininha_service, produtos_service, vendas_service
from app.services.fiscal.base import FiscalProvider
from app.templating import templates

router = APIRouter(prefix="/vendas/maquininha")

# As mais usadas primeiro; as outras entram como "Outros" (código 99).
_BANDEIRAS_NA_TELA = ("02", "01", "06", "03", "07", "09", "99")


def _tela_de_lancamento(
    request: Request,
    db: Session,
    erro: str | None = None,
    lancamentos: list[dict] | None = None,
    marcados: set[int] | None = None,
    modo: str | None = None,
):
    refeicao = produtos_service.produto_refeicao(db)
    return templates.TemplateResponse(
        "maquininha/lancar.html",
        {
            "request": request,
            "formas": FORMAS_PAGAMENTO_LABELS,
            "formas_com_bandeira": sorted(FORMAS_PAGAMENTO_COM_BANDEIRA),
            "bandeiras": {codigo: BANDEIRAS_CARTAO[codigo] for codigo in _BANDEIRAS_NA_TELA},
            "produtos": produtos_service.listar_candidatos_gerador(db),
            "marcados": marcados,
            "refeicao": refeicao,
            "modo": (modo or "refeicao") if refeicao else "produtos",
            "lancamentos": lancamentos or [],
            "esperando": len(maquininha_service.listar_para_conferir(db)),
            "erro": erro,
        },
        status_code=400 if erro else 200,
    )


@router.get("", response_class=HTMLResponse)
def lancar_form(request: Request, db: Session = Depends(get_db), usuario: Usuario = Depends(get_current_user)):
    return _tela_de_lancamento(request, db)


@router.post("")
async def lancar(request: Request, db: Session = Depends(get_db), usuario: Usuario = Depends(get_current_user)):
    dados = await request.form()
    formas, bandeiras, valores = (
        [str(valor) for valor in dados.getlist(campo)] for campo in ("forma", "bandeira", "valor")
    )
    marcados = {int(valor) for valor in dados.getlist("produto") if str(valor).isdigit()}
    modo = "refeicao" if dados.get("modo") == "refeicao" else "produtos"
    try:
        lancamentos = maquininha_service.interpretar_lancamentos(formas, bandeiras, valores)
        maquininha_service.criar_vendas(db, lancamentos, marcados, so_refeicao=modo == "refeicao")
    except ValueError as exc:
        digitados = [{"forma": f, "bandeira": b, "valor": v} for f, b, v in zip(formas, bandeiras, valores)]
        return _tela_de_lancamento(request, db, str(exc), digitados, marcados, modo)
    return RedirectResponse(url="/vendas/maquininha/conferir", status_code=303)


@router.get("/conferir", response_class=HTMLResponse)
def conferir(request: Request, db: Session = Depends(get_db), usuario: Usuario = Depends(get_current_user)):
    vendas = maquininha_service.listar_para_conferir(db)
    return templates.TemplateResponse(
        "maquininha/conferir.html",
        {
            "request": request,
            "vendas": vendas,
            "total": sum((venda.valor_pago or 0 for venda in vendas), 0),
            "tudo_confere": all(maquininha_service.confere_com_comprovante(venda) for venda in vendas),
            "confere": maquininha_service.confere_com_comprovante,
            "descrever_pagamento": maquininha_service.descrever_pagamento,
            "formatar_quantidade": vendas_service.formatar_quantidade,
            "certificado": certificado_service.info_certificado_atual(),
            "erro": request.query_params.get("erro"),
        },
    )


@router.post("/{venda_id}/trocar")
def trocar(venda_id: int, db: Session = Depends(get_db), usuario: Usuario = Depends(get_current_user)):
    try:
        maquininha_service.trocar_produtos(db, venda_id)
    except ValueError:
        return RedirectResponse(url="/vendas/maquininha/conferir?erro=trocar", status_code=303)
    return RedirectResponse(url=f"/vendas/maquininha/conferir#venda-{venda_id}", status_code=303)


@router.post("/{venda_id}/excluir")
def excluir(venda_id: int, db: Session = Depends(get_db), usuario: Usuario = Depends(get_current_user)):
    try:
        vendas_service.cancelar_venda(db, venda_id)
    except ValueError:
        return RedirectResponse(url="/vendas/maquininha/conferir?erro=excluir", status_code=303)
    return RedirectResponse(url="/vendas/maquininha/conferir", status_code=303)


@router.post("/{venda_id}/emitir")
def emitir(
    venda_id: int,
    db: Session = Depends(get_db),
    usuario: Usuario = Depends(get_current_user),
    provider: FiscalProvider = Depends(get_fiscal_provider),
):
    try:
        return maquininha_service.emitir(db, venda_id, provider)
    except ValueError as exc:
        return JSONResponse({"erro": str(exc)}, status_code=400)
