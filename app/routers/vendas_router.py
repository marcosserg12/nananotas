import json
from decimal import Decimal, InvalidOperation

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy.orm import Session

from app.auth import get_current_user
from app.constants import BANDEIRAS_CARTAO, FORMAS_PAGAMENTO_COM_BANDEIRA, FORMAS_PAGAMENTO_LABELS
from app.database import get_db
from app.dinheiro import parse_reais
from app.models.cliente import Cliente
from app.models.usuario import Usuario
from app.models.venda import StatusVenda, Venda, VendaItem
from app.services import clientes_service, parcelas_service, produtos_service, vendas_service
from app.templating import formatar_reais, templates

router = APIRouter(prefix="/vendas")


@router.get("/nova", response_class=HTMLResponse)
def nova_form(
    request: Request,
    cliente_id: int | None = None,
    db: Session = Depends(get_db),
    usuario: Usuario = Depends(get_current_user),
):
    cliente_padrao = db.get(Cliente, cliente_id) if cliente_id else None
    if cliente_padrao is None:
        cliente_padrao = clientes_service.garantir_consumidor_final(db)
    return templates.TemplateResponse("vendas/nova.html", {"request": request, "cliente_padrao": cliente_padrao})


@router.post("/nova")
def criar(cliente_id: int = Form(...), db: Session = Depends(get_db), usuario: Usuario = Depends(get_current_user)):
    venda = vendas_service.criar_venda(db, cliente_id)
    return RedirectResponse(url=f"/vendas/{venda.id}", status_code=303)


@router.get("/orcamentos", response_class=HTMLResponse)
def listar_orcamentos(request: Request, db: Session = Depends(get_db), usuario: Usuario = Depends(get_current_user)):
    orcamentos = vendas_service.listar_orcamentos(db)
    return templates.TemplateResponse("vendas/orcamentos_list.html", {"request": request, "orcamentos": orcamentos})


def _tela_do_orcamento(
    request: Request,
    db: Session,
    venda_id: int,
    erro: str | None = None,
    digitado: dict[int, dict] | None = None,
    valor_digitado: str = "",
    status_code: int = 200,
):
    venda = db.get(Venda, venda_id)
    if venda is None:
        raise HTTPException(status_code=404, detail="Venda não encontrada")
    produtos = produtos_service.listar_produtos_ativos(db)
    produtos_json = json.dumps(
        [
            {"id": produto.id, "codigo": produto.codigo_interno, "nome": produto.nome, "preco": str(produto.preco_venda)}
            for produto in produtos
        ]
    ).replace("</", "<\\/")  # nunca fechar a tag <script> se um nome de produto contiver "</..."
    return templates.TemplateResponse(
        "vendas/detalhe.html",
        {
            "request": request,
            "venda": venda,
            "nota_emitida": vendas_service.tem_nota_emitida(db, venda_id),
            "produtos": produtos,
            "produtos_json": produtos_json,
            "gerador_disponivel": len(produtos_service.listar_candidatos_gerador(db)),
            "gerador_sem_faixa": produtos_service.contar_produtos_sem_faixa_do_gerador(db),
            "linhas_gerador": produtos_service.linhas_config_gerador(produtos, digitado),
            "erro": erro,
            # Venda da maquininha: o valor já é o do comprovante.
            "valor_digitado": valor_digitado or (formatar_reais(venda.valor_pago) if venda.valor_pago else ""),
            "formatar_quantidade": vendas_service.formatar_quantidade,
        },
        status_code=status_code,
    )


@router.get("/{venda_id}", response_class=HTMLResponse)
def detalhe(venda_id: int, request: Request, db: Session = Depends(get_db), usuario: Usuario = Depends(get_current_user)):
    return _tela_do_orcamento(request, db, venda_id)


@router.post("/{venda_id}/gerar-itens")
async def gerar_itens(
    venda_id: int,
    request: Request,
    db: Session = Depends(get_db),
    usuario: Usuario = Depends(get_current_user),
):
    if db.get(Venda, venda_id) is None:
        raise HTTPException(status_code=404, detail="Venda não encontrada")

    dados = await request.form()
    valor_digitado = str(dados.get("valor_total", "")).strip()
    produtos = produtos_service.listar_produtos_ativos(db)
    # Faixas ajustadas só para esta nota: só valem se a tela mandou os campos.
    usa_faixas_da_tela = produtos_service.tem_campos_do_gerador(dados, produtos)
    configs, digitado, erro = (
        produtos_service.interpretar_config_gerador(dados, produtos) if usa_faixas_da_tela else (None, None, None)
    )

    try:
        if erro:
            raise ValueError(erro)
        vendas_service.gerar_itens_por_valor(db, venda_id, parse_reais(valor_digitado), configs=configs)
        if configs is not None and str(dados.get("salvar_padrao", "")).strip():
            produtos_service.salvar_config_gerador(db, configs)
    except ValueError as exc:
        return _tela_do_orcamento(
            request, db, venda_id, erro=str(exc), digitado=digitado, valor_digitado=valor_digitado, status_code=400
        )
    return RedirectResponse(url=f"/vendas/{venda_id}", status_code=303)


@router.post("/{venda_id}/itens", response_class=HTMLResponse)
def adicionar_item(
    venda_id: int,
    request: Request,
    produto_id: str = Form(""),
    quantidade: str = Form("1"),
    preco_unitario: str = Form(""),
    db: Session = Depends(get_db),
    usuario: Usuario = Depends(get_current_user),
):
    # `produto_id` só é preenchido quando o vendedor clica num resultado da
    # busca (ver produtos/_resultado_busca.html); submeter o formulário sem
    # selecionar nada manda esse campo em branco. Antes disso era declarado
    # como `int` direto no Form, e o FastAPI recusava com um 422 cru (sem
    # mensagem em português) antes mesmo de chegar aqui -- agora tratamos
    # como um erro de validação normal, igual quantidade/preço.
    if not produto_id.strip():
        raise HTTPException(status_code=400, detail="Selecione um produto na busca antes de adicionar")
    try:
        produto_id_int = int(produto_id)
    except ValueError:
        raise HTTPException(status_code=400, detail="Produto inválido")

    try:
        quantidade_decimal = Decimal(quantidade.strip().replace(",", "."))
        if not quantidade_decimal.is_finite() or quantidade_decimal <= 0:
            raise InvalidOperation
    except InvalidOperation:
        raise HTTPException(status_code=400, detail="Quantidade inválida")

    preco_unitario_decimal = None
    if preco_unitario:
        try:
            preco_unitario_decimal = parse_reais(preco_unitario)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=f"Preço inválido: {exc}")

    try:
        vendas_service.adicionar_item(db, venda_id, produto_id_int, quantidade_decimal, preco_unitario_decimal)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    venda = db.get(Venda, venda_id)
    return templates.TemplateResponse(
        "vendas/_itens.html",
        {"request": request, "venda": venda, "formatar_quantidade": vendas_service.formatar_quantidade},
    )


@router.post("/itens/{item_id}/remover", response_class=HTMLResponse)
def remover_item(item_id: int, request: Request, db: Session = Depends(get_db), usuario: Usuario = Depends(get_current_user)):
    item = db.get(VendaItem, item_id)
    if item is None:
        raise HTTPException(status_code=404, detail="Item não encontrado")
    venda_id = item.venda_id
    try:
        vendas_service.remover_item(db, item_id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    venda = db.get(Venda, venda_id)
    return templates.TemplateResponse(
        "vendas/_itens.html",
        {"request": request, "venda": venda, "formatar_quantidade": vendas_service.formatar_quantidade},
    )


@router.get("/{venda_id}/pagamento", response_class=HTMLResponse)
def pagamento_form(venda_id: int, request: Request, db: Session = Depends(get_db), usuario: Usuario = Depends(get_current_user)):
    return _tela_do_pagamento(request, db.get(Venda, venda_id))


def _tela_do_pagamento(
    request: Request, venda: Venda | None, erro: str | None = None, digitado: dict | None = None, status_code: int = 200
):
    if venda is None:
        raise HTTPException(status_code=404, detail="Venda não encontrada")
    return templates.TemplateResponse(
        "vendas/pagamento.html",
        {
            "request": request,
            "venda": venda,
            "bandeiras": BANDEIRAS_CARTAO,
            "formas_pagamento": FORMAS_PAGAMENTO_LABELS,
            "erro": erro,
            "digitado": digitado or {},
        },
        status_code=status_code,
    )


@router.post("/{venda_id}/pagamento")
def confirmar_pagamento(
    venda_id: int,
    request: Request,
    forma_pagamento: str = Form(...),
    numero_parcelas: int = Form(1),
    valor_pago: str = Form(...),
    bandeira: str = Form(""),
    db: Session = Depends(get_db),
    usuario: Usuario = Depends(get_current_user),
):
    venda = db.get(Venda, venda_id)
    if venda is None:
        raise HTTPException(status_code=400, detail="Venda não encontrada")
    if venda.status != StatusVenda.ORCAMENTO:
        raise HTTPException(status_code=400, detail="Venda já foi confirmada ou cancelada")

    try:
        if forma_pagamento in FORMAS_PAGAMENTO_COM_BANDEIRA and not bandeira.strip():
            raise ValueError("Selecione a bandeira do cartão")
        try:
            valor_pago_decimal = parse_reais(valor_pago)
        except ValueError as exc:
            raise ValueError(f"Valor pago inválido: {exc}") from exc
        parcelas_service.gerar_parcelas(db, venda_id, forma_pagamento, numero_parcelas, bandeira=bandeira or None)
        parcelas_service.confirmar_venda(db, venda_id, valor_pago_decimal)
    except ValueError as exc:
        digitado = {
            "forma_pagamento": forma_pagamento,
            "numero_parcelas": numero_parcelas,
            "valor_pago": valor_pago,
            "bandeira": bandeira,
        }
        return _tela_do_pagamento(request, venda, erro=str(exc), digitado=digitado, status_code=400)
    return RedirectResponse(url=f"/vendas/{venda_id}/nota", status_code=303)


@router.post("/{venda_id}/excluir")
def excluir(venda_id: int, db: Session = Depends(get_db), usuario: Usuario = Depends(get_current_user)):
    try:
        vendas_service.cancelar_venda(db, venda_id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return RedirectResponse(url="/vendas/orcamentos", status_code=303)
