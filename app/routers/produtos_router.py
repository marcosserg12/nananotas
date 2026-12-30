from decimal import Decimal

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy.orm import Session

from app.auth import get_current_user
from app.database import get_db
from app.dinheiro import parse_reais
from app.models.produto import Produto
from app.models.usuario import Usuario
from app.services import produtos_service
from app.templating import templates

router = APIRouter(prefix="/produtos")


@router.get("", response_class=HTMLResponse)
def listar(request: Request, db: Session = Depends(get_db), usuario: Usuario = Depends(get_current_user)):
    grupos = produtos_service.listar_produtos_por_categoria(db)
    return templates.TemplateResponse("produtos/list.html", {"request": request, "grupos": grupos})


@router.get("/gerador", response_class=HTMLResponse)
def gerador_form(request: Request, db: Session = Depends(get_db), usuario: Usuario = Depends(get_current_user)):
    produtos = produtos_service.listar_produtos_ativos(db)
    return templates.TemplateResponse(
        "produtos/gerador.html", {"request": request, "linhas": produtos_service.linhas_config_gerador(produtos), "erro": None}
    )


@router.post("/gerador")
async def gerador_salvar(request: Request, db: Session = Depends(get_db), usuario: Usuario = Depends(get_current_user)):
    dados = await request.form()
    produtos = produtos_service.listar_produtos_ativos(db)
    configs, digitado, erro = produtos_service.interpretar_config_gerador(dados, produtos)

    if erro is None:
        try:
            produtos_service.salvar_config_gerador(db, configs)
        except ValueError as exc:
            erro = str(exc)

    if erro is not None:
        return templates.TemplateResponse(
            "produtos/gerador.html",
            {"request": request, "linhas": produtos_service.linhas_config_gerador(produtos, digitado), "erro": erro},
            status_code=400,
        )
    return RedirectResponse(url="/produtos/gerador?salvo=1", status_code=303)


@router.get("/novo", response_class=HTMLResponse)
def novo_form(request: Request, usuario: Usuario = Depends(get_current_user)):
    return _tela_do_form(request)


def _tela_do_form(request: Request, produto: Produto | None = None, erro: str | None = None, digitado: dict | None = None):
    return templates.TemplateResponse(
        "produtos/form.html",
        {"request": request, "produto": produto, "erro": erro, "digitado": digitado or {}},
        status_code=400 if erro else 200,
    )


def _interpretar_precos(preco_venda: str, preco_custo: str) -> tuple[Decimal, Decimal]:
    precos = []
    for rotulo, texto in (("Preço de venda", preco_venda), ("Preço de custo", preco_custo or "0")):
        try:
            precos.append(parse_reais(texto))
        except ValueError as exc:
            raise ValueError(f"{rotulo}: {exc}") from exc
    return precos[0], precos[1]


@router.post("/novo")
def criar(
    request: Request,
    codigo_interno: str = Form(...),
    nome: str = Form(...),
    categoria_nome: str = Form(...),
    ncm: str = Form(...),
    unidade: str = Form("UN"),
    preco_venda: str = Form(...),
    codigo_fabricante: str = Form(""),
    preco_custo: str = Form("0"),
    estoque_atual: str = Form("0"),
    db: Session = Depends(get_db),
    usuario: Usuario = Depends(get_current_user),
):
    try:
        preco_venda_decimal, preco_custo_decimal = _interpretar_precos(preco_venda, preco_custo)
    except ValueError as exc:
        digitado = {
            "codigo_interno": codigo_interno,
            "nome": nome,
            "categoria_nome": categoria_nome,
            "ncm": ncm,
            "unidade": unidade,
            "codigo_fabricante": codigo_fabricante,
            "preco_venda": preco_venda,
            "preco_custo": preco_custo,
        }
        return _tela_do_form(request, erro=str(exc), digitado=digitado)
    produtos_service.criar_produto(
        db,
        codigo_interno=codigo_interno,
        nome=nome,
        categoria_nome=categoria_nome,
        ncm=ncm,
        unidade=unidade,
        preco_venda=preco_venda_decimal,
        codigo_fabricante=codigo_fabricante or None,
        preco_custo=preco_custo_decimal,
        estoque_atual=Decimal(estoque_atual or "0"),
    )
    return RedirectResponse(url="/produtos", status_code=303)


@router.get("/{produto_id}/editar", response_class=HTMLResponse)
def editar_form(
    produto_id: int,
    request: Request,
    db: Session = Depends(get_db),
    usuario: Usuario = Depends(get_current_user),
):
    produto = db.get(Produto, produto_id)
    if produto is None:
        raise HTTPException(status_code=404, detail="Produto não encontrado")
    return _tela_do_form(request, produto)


@router.post("/{produto_id}/editar")
def editar(
    produto_id: int,
    request: Request,
    codigo_interno: str = Form(...),
    nome: str = Form(...),
    categoria_nome: str = Form(...),
    ncm: str = Form(...),
    unidade: str = Form("UN"),
    preco_venda: str = Form(...),
    codigo_fabricante: str = Form(""),
    preco_custo: str = Form("0"),
    estoque_atual: str = Form("0"),
    db: Session = Depends(get_db),
    usuario: Usuario = Depends(get_current_user),
):
    try:
        preco_venda_decimal, preco_custo_decimal = _interpretar_precos(preco_venda, preco_custo)
    except ValueError as exc:
        digitado = {
            "codigo_interno": codigo_interno,
            "nome": nome,
            "categoria_nome": categoria_nome,
            "ncm": ncm,
            "unidade": unidade,
            "codigo_fabricante": codigo_fabricante,
            "preco_venda": preco_venda,
            "preco_custo": preco_custo,
        }
        return _tela_do_form(request, db.get(Produto, produto_id), erro=str(exc), digitado=digitado)
    categoria = produtos_service.obter_ou_criar_categoria(db, categoria_nome)
    try:
        produtos_service.atualizar_produto(
            db,
            produto_id,
            codigo_interno=codigo_interno,
            nome=nome,
            categoria_id=categoria.id,
            ncm=ncm,
            unidade=unidade,
            preco_venda=preco_venda_decimal,
            codigo_fabricante=codigo_fabricante or None,
            preco_custo=preco_custo_decimal,
            estoque_atual=Decimal(estoque_atual or "0"),
        )
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    return RedirectResponse(url="/produtos", status_code=303)


@router.post("/{produto_id}/alternar-ativo")
def alternar_ativo(produto_id: int, db: Session = Depends(get_db), usuario: Usuario = Depends(get_current_user)):
    produtos_service.alternar_ativo(db, produto_id)
    return RedirectResponse(url="/produtos", status_code=303)


@router.get("/buscar", response_class=HTMLResponse)
def buscar(
    request: Request,
    termo: str = "",
    db: Session = Depends(get_db),
    usuario: Usuario = Depends(get_current_user),
):
    produtos = produtos_service.buscar_produtos(db, termo) if termo else []
    return templates.TemplateResponse(
        "produtos/_resultado_busca.html", {"request": request, "produtos": produtos, "termo": termo}
    )
