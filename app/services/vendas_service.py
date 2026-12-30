import random
from decimal import Decimal

from sqlalchemy.orm import Session

from app.models.cliente import Cliente
from app.models.nota_fiscal import NotaFiscal
from app.models.produto import Produto
from app.models.venda import StatusVenda, Venda, VendaItem
from app.services import gerador_itens_service, produtos_service
from app.services.fiscal.sefaz_direto.numeracao import registrar_falha_apos_reserva


def proximo_numero_orcamento(db: Session) -> int:
    ultimo = db.query(Venda).order_by(Venda.numero_orcamento.desc()).first()
    return (ultimo.numero_orcamento + 1) if ultimo else 1


def criar_venda(db: Session, cliente_id: int) -> Venda:
    cliente = db.get(Cliente, cliente_id)
    if cliente is None:
        raise ValueError("Cliente não encontrado")
    venda = Venda(
        numero_orcamento=proximo_numero_orcamento(db),
        cliente_id=cliente_id,
        status=StatusVenda.ORCAMENTO,
        valor_total=Decimal("0"),
    )
    db.add(venda)
    db.commit()
    db.refresh(venda)
    return venda


def adicionar_item(
    db: Session,
    venda_id: int,
    produto_id: int,
    quantidade: Decimal,
    preco_unitario: Decimal | None = None,
) -> VendaItem:
    venda = db.get(Venda, venda_id)
    if venda is None:
        raise ValueError("Venda não encontrada")
    _exigir_sem_nota(db, venda_id)
    produto = db.get(Produto, produto_id)
    if produto is None:
        raise ValueError("Produto não encontrado")
    item = VendaItem(
        venda_id=venda_id,
        produto_id=produto_id,
        quantidade=quantidade,
        preco_unitario=preco_unitario if preco_unitario is not None else produto.preco_venda,
    )
    db.add(item)
    db.commit()
    recalcular_total(db, venda_id)
    db.refresh(item)
    return item


def _candidatos_do_gerador(db: Session, configs: list[dict] | None) -> list[gerador_itens_service.Candidato]:
    """Sem `configs`, usa o padrão salvo em cada produto. Com `configs` (vindas
    da tela do orçamento), usa o que foi ajustado só para esta nota; produto
    com preço mínimo e máximo em branco fica de fora."""
    if configs is None:
        origem = [
            (p.id, p.gerador_chance, p.gerador_preco_min, p.gerador_preco_max)
            for p in produtos_service.listar_candidatos_gerador(db)
        ]
    else:
        ativos = {p.id: p for p in produtos_service.listar_produtos_ativos(db)}
        origem = []
        for config in configs:
            produto = ativos.get(config["produto_id"])
            if produto is None:
                continue
            try:
                produtos_service.validar_faixa_gerador(config["chance"], config["preco_min"], config["preco_max"])
            except ValueError as exc:
                raise ValueError(f"{produto.nome}: {exc}") from exc
            if config["preco_min"] is not None:
                origem.append((produto.id, config["chance"], config["preco_min"], config["preco_max"]))
    return [
        gerador_itens_service.Candidato(
            produto_id=produto_id,
            chance=chance,
            preco_min=int((minimo * 100).to_integral_value()),
            preco_max=int((maximo * 100).to_integral_value()),
        )
        for produto_id, chance, minimo, maximo in origem
    ]


def gerar_itens_por_valor(
    db: Session,
    venda_id: int,
    valor_total: Decimal,
    rng: random.Random | None = None,
    configs: list[dict] | None = None,
) -> Venda:
    """Troca TODOS os itens do orçamento por uma combinação de produtos do
    gerador cuja soma dá exatamente `valor_total` (ver
    `gerador_itens_service`). Se não conseguir montar, levanta `ValueError` e
    os itens atuais ficam intactos.

    `configs` (opcional): chance e faixa de preço de cada produto só para
    esta nota, no lugar do padrão salvo -- cada item tem `produto_id`,
    `chance`, `preco_min`, `preco_max`."""
    venda = db.get(Venda, venda_id)
    if venda is None:
        raise ValueError("Venda não encontrada")
    if venda.status != StatusVenda.ORCAMENTO:
        raise ValueError("Só dá pra montar os produtos enquanto o orçamento ainda está em edição")
    if valor_total <= 0:
        raise ValueError("Informe um valor maior que zero")

    return gravar_itens_gerados(db, venda, sortear_itens(db, valor_total, rng, configs))


def sortear_itens(
    db: Session, valor_total: Decimal, rng: random.Random | None = None, configs: list[dict] | None = None
) -> list[gerador_itens_service.ItemGerado]:
    candidatos = _candidatos_do_gerador(db, configs)
    return gerador_itens_service.montar_itens(int((valor_total * 100).to_integral_value()), candidatos, rng)


def gravar_itens_gerados(db: Session, venda: Venda, itens_gerados: list[gerador_itens_service.ItemGerado]) -> Venda:
    """Troca todos os itens da venda pelos sorteados."""
    for item in list(venda.itens):
        db.delete(item)
    db.flush()
    for gerado in itens_gerados:
        db.add(
            VendaItem(
                venda_id=venda.id,
                produto_id=gerado.produto_id,
                quantidade=Decimal(gerado.quantidade),
                preco_unitario=Decimal(gerado.preco_unitario) / Decimal(100),
            )
        )
    db.commit()
    recalcular_total(db, venda.id)
    db.refresh(venda)
    return venda


def tem_nota_emitida(db: Session, venda_id: int) -> bool:
    nota = db.query(NotaFiscal).filter(NotaFiscal.venda_id == venda_id).first()
    return nota is not None and bool(nota.chave_acesso)


def _exigir_sem_nota(db: Session, venda_id: int) -> None:
    if tem_nota_emitida(db, venda_id):
        raise ValueError("Esta venda já tem nota fiscal -- os produtos não podem mais ser alterados")


def remover_item(db: Session, item_id: int) -> None:
    item = db.get(VendaItem, item_id)
    if item is None:
        raise ValueError("Item não encontrado")
    venda_id = item.venda_id
    _exigir_sem_nota(db, venda_id)
    db.delete(item)
    db.commit()
    recalcular_total(db, venda_id)


def cancelar_venda(db: Session, venda_id: int) -> Venda:
    """Cancela um orçamento/venda que ainda não tem nota fiscal com chave de
    acesso -- se já tiver, a nota precisa ser cancelada na Sefaz primeiro
    (fluxo separado, `notas_service.cancelar_nota`), nunca só apagada daqui.
    Se a venda já estava paga, devolve o estoque que `confirmar_venda`
    baixou -- senão o produto ficaria com estoque a menos por uma venda que
    nunca aconteceu de verdade."""
    venda = db.get(Venda, venda_id)
    if venda is None:
        raise ValueError("Venda não encontrada")
    if venda.status == StatusVenda.CANCELADO:
        raise ValueError("Venda já está cancelada")

    nota = db.query(NotaFiscal).filter(NotaFiscal.venda_id == venda_id).first()
    if nota is not None and nota.chave_acesso:
        raise ValueError(
            "Esta venda já tem uma nota fiscal com chave de acesso -- cancele a nota fiscal primeiro, não a venda"
        )

    if nota is not None and nota.numero:
        # Número preso a uma tentativa que não chegou na Sefaz: sem a venda, ele
        # nunca mais será usado e precisa ser inutilizado.
        registrar_falha_apos_reserva(db, int(nota.serie), int(nota.numero))
        nota.numero = nota.serie = None

    if venda.status == StatusVenda.PAGO:
        for item in venda.itens:
            produto = db.get(Produto, item.produto_id)
            produto.estoque_atual = produto.estoque_atual + item.quantidade

    venda.status = StatusVenda.CANCELADO
    db.commit()
    db.refresh(venda)
    return venda


def listar_orcamentos(db: Session) -> list[Venda]:
    """Vendas que ainda podem ser editadas/excluídas livremente: ainda em
    orçamento, ou já pagas mas sem uma nota fiscal com chave de acesso --
    a mesma condição que `cancelar_venda` usa pra permitir excluir (ver
    docstring lá). Uma venda paga cuja nota já tem chave de acesso "vira"
    nota fiscal de verdade e sai desta lista -- só pode ser desfeita
    cancelando a nota (`notas_service.cancelar_nota`), nunca excluindo a
    venda. Vendas já canceladas também não aparecem aqui: não têm mais
    nada de útil pra fazer com elas."""
    subquery_vendas_com_nota_valida = (
        db.query(NotaFiscal.venda_id).filter(NotaFiscal.chave_acesso.isnot(None)).subquery()
    )
    return (
        db.query(Venda)
        .filter(Venda.status != StatusVenda.CANCELADO)
        .filter(Venda.id.notin_(db.query(subquery_vendas_com_nota_valida)))
        .order_by(Venda.id.desc())
        .all()
    )


def recalcular_total(db: Session, venda_id: int) -> Decimal:
    venda = db.get(Venda, venda_id)
    total = sum((item.quantidade * item.preco_unitario for item in venda.itens), Decimal("0"))
    venda.valor_total = total
    db.commit()
    return total


def formatar_quantidade(quantidade: Decimal) -> str:
    """Mostra a quantidade sem casas decimais quando ela é um número inteiro
    -- o caso de quase todo produto aqui (unidades, não peso), onde "3.00"
    era só ruído visual sem informação a mais. Se algum dia um item tiver
    quantidade fracionária de verdade, continua mostrando as casas decimais."""
    if quantidade == quantidade.to_integral_value():
        return str(int(quantidade))
    return f"{quantidade:.2f}".rstrip("0").rstrip(".")
