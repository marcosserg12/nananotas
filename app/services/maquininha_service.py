"""Lançamento em lote das vendas da maquininha: a pessoa digita os valores dos
comprovantes, o sistema sugere os produtos de cada venda e ela confere antes de
emitir as notas.

Cada comprovante vira uma venda própria (uma nota por venda). Até a
conferência, ela é um orçamento comum com a forma de pagamento já preenchida --
é isso que a identifica aqui (`listar_para_conferir`), então fechar o navegador
no meio não perde nada. `valor_pago` guarda o valor do comprovante, pra nunca
emitir uma nota com total diferente dele."""

from dataclasses import dataclass
from decimal import Decimal

from sqlalchemy.orm import Session

from app.constants import BANDEIRAS_CARTAO, FORMAS_PAGAMENTO_COM_BANDEIRA, FORMAS_PAGAMENTO_LABELS
from app.dinheiro import parse_reais
from app.models.nota_fiscal import StatusNota
from app.models.venda import StatusVenda, Venda
from app.services import clientes_service, notas_service, parcelas_service, produtos_service, vendas_service
from app.services.fiscal.base import FiscalProvider
from app.services.gerador_itens_service import ItemGerado
from app.templating import formatar_reais

MAXIMO_POR_VEZ = 200


@dataclass(frozen=True)
class Lancamento:
    forma_pagamento: str
    bandeira: str | None
    valor: Decimal

    @property
    def descricao(self) -> str:
        return f"R$ {formatar_reais(self.valor)} ({descrever_pagamento(self.forma_pagamento, self.bandeira)})"


def descrever_pagamento(forma_pagamento: str, bandeira: str | None) -> str:
    forma = FORMAS_PAGAMENTO_LABELS.get(forma_pagamento, forma_pagamento)
    return f"{BANDEIRAS_CARTAO.get(bandeira, bandeira)}, {forma}" if bandeira else forma


def interpretar_lancamentos(formas: list[str], bandeiras: list[str], valores: list[str]) -> list[Lancamento]:
    if not valores:
        raise ValueError("Adicione pelo menos um valor")
    if len(valores) > MAXIMO_POR_VEZ:
        raise ValueError(f"Lance no máximo {MAXIMO_POR_VEZ} valores por vez")
    if not len(formas) == len(bandeiras) == len(valores):
        raise ValueError("Lançamento incompleto. Confira os valores e tente de novo.")

    lancamentos = []
    for forma, bandeira, texto in zip(formas, bandeiras, valores):
        valor = parse_reais(texto)
        if valor <= 0:
            raise ValueError("Todos os valores precisam ser maiores que zero")
        if forma not in FORMAS_PAGAMENTO_LABELS:
            raise ValueError("Escolha como o cliente pagou")
        usa_bandeira = forma in FORMAS_PAGAMENTO_COM_BANDEIRA
        if usa_bandeira and bandeira not in BANDEIRAS_CARTAO:
            raise ValueError("Escolha a bandeira do cartão")
        lancamentos.append(Lancamento(forma, bandeira if usa_bandeira else None, valor))
    return lancamentos


def criar_vendas(
    db: Session, lancamentos: list[Lancamento], produto_ids: set[int], so_refeicao: bool = False
) -> list[Venda]:
    """Cria uma venda pra cada lançamento: com `so_refeicao`, uma "Refeição" no
    valor cheio; senão, só com os produtos marcados. Monta os itens de TODOS
    antes de gravar: se um valor não fechar, nada é criado."""
    if so_refeicao:
        itens_por_lancamento = _itens_de_refeicao(db, lancamentos)
    else:
        itens_por_lancamento = _itens_sugeridos(db, lancamentos, produto_ids)

    cliente = clientes_service.garantir_consumidor_final(db)
    vendas = []
    for lancamento, itens in zip(lancamentos, itens_por_lancamento):
        venda = vendas_service.criar_venda(db, cliente.id)
        venda.forma_pagamento = lancamento.forma_pagamento
        venda.bandeira = lancamento.bandeira
        venda.valor_pago = lancamento.valor
        vendas.append(vendas_service.gravar_itens_gerados(db, venda, itens))
    return vendas


def _itens_de_refeicao(db: Session, lancamentos: list[Lancamento]) -> list[list[ItemGerado]]:
    refeicao = produtos_service.produto_refeicao(db)
    if refeicao is None:
        raise ValueError('Não existe um produto ativo chamado "Refeição". Cadastre em Produtos ou escolha os produtos.')
    return [
        [ItemGerado(produto_id=refeicao.id, quantidade=1, preco_unitario=int(lancamento.valor * 100))]
        for lancamento in lancamentos
    ]


def _itens_sugeridos(db: Session, lancamentos: list[Lancamento], produto_ids: set[int]) -> list[list[ItemGerado]]:
    configs = _configs_dos_produtos(db, produto_ids)
    itens_por_lancamento = []
    for lancamento in lancamentos:
        try:
            itens_por_lancamento.append(vendas_service.sortear_itens(db, lancamento.valor, configs=configs))
        except ValueError as exc:
            raise ValueError(f"{lancamento.descricao}: {exc}") from exc
    return itens_por_lancamento


def _configs_dos_produtos(db: Session, produto_ids: set[int]) -> list[dict]:
    configs = [
        {
            "produto_id": produto.id,
            "chance": produto.gerador_chance,
            "preco_min": produto.gerador_preco_min,
            "preco_max": produto.gerador_preco_max,
        }
        for produto in produtos_service.listar_candidatos_gerador(db)
        if produto.id in produto_ids
    ]
    if not configs:
        raise ValueError("Marque pelo menos um produto que você vendeu")
    return configs


def listar_para_conferir(db: Session) -> list[Venda]:
    return (
        db.query(Venda)
        .filter(Venda.status == StatusVenda.ORCAMENTO, Venda.forma_pagamento.isnot(None))
        .order_by(Venda.id)
        .all()
    )


def trocar_produtos(db: Session, venda_id: int) -> Venda:
    """Sugere outra combinação, usando só os produtos que já estavam no lote
    (ou todos, se a venda é uma "Refeição" no valor cheio)."""
    venda = _obter_do_lote(db, venda_id)
    ids = {item.produto_id for outra in listar_para_conferir(db) for item in outra.itens}
    refeicao = produtos_service.produto_refeicao(db)
    if refeicao is not None and [item.produto_id for item in venda.itens] == [refeicao.id]:
        ids.discard(refeicao.id)
    try:
        configs = _configs_dos_produtos(db, ids)
        return vendas_service.gerar_itens_por_valor(db, venda.id, venda.valor_pago, configs=configs)
    except ValueError:
        return vendas_service.gerar_itens_por_valor(db, venda.id, venda.valor_pago)


def confere_com_comprovante(venda: Venda) -> bool:
    return bool(venda.itens) and venda.valor_total == venda.valor_pago


def emitir(db: Session, venda_id: int, provider: FiscalProvider) -> dict:
    """Confirma o pagamento e emite a nota de UMA venda conferida. A tela chama
    uma por vez, na ordem, e para no primeiro problema."""
    venda = _obter_do_lote(db, venda_id)
    if not confere_com_comprovante(venda):
        raise ValueError("A soma dos produtos está diferente do valor do comprovante")

    parcelas_service.gerar_parcelas(db, venda.id, venda.forma_pagamento, 1, bandeira=venda.bandeira)
    parcelas_service.confirmar_venda(db, venda.id, venda.valor_pago)
    nota = notas_service.emitir_nota(db, venda.id, provider)
    if nota.status != StatusNota.AUTORIZADA:
        raise ValueError(nota.mensagem_erro or "A Sefaz não autorizou a nota")
    return {"numero": nota.numero, "url_cupom": nota.url_danfe}


def _obter_do_lote(db: Session, venda_id: int) -> Venda:
    venda = db.get(Venda, venda_id)
    if venda is None or venda.status != StatusVenda.ORCAMENTO or not venda.forma_pagamento or not venda.valor_pago:
        raise ValueError("Esta venda não está mais esperando conferência")
    return venda
