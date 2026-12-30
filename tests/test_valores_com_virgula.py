"""O vendedor digita "12,50", não "12.50": vírgula precisa funcionar em todo
campo de dinheiro, e um valor errado volta pra tela com aviso (nunca JSON cru)."""

from decimal import Decimal

import pytest

from app.models.venda import StatusVenda
from app.services import clientes_service, produtos_service, vendas_service
from app.templating import formatar_reais


@pytest.fixture()
def venda(db_session):
    cliente = clientes_service.garantir_consumidor_final(db_session)
    produto = produtos_service.criar_produto(
        db_session, codigo_interno="1", nome="Lanche", categoria_nome="Diversos",
        ncm="21069090", unidade="UN", preco_venda=Decimal("12.50"),
    )
    venda = vendas_service.criar_venda(db_session, cliente.id)
    vendas_service.adicionar_item(db_session, venda.id, produto.id, Decimal("1"))
    return venda


def test_pagamento_aceita_virgula(authed_client, db_session, venda):
    resposta = authed_client.post(
        f"/vendas/{venda.id}/pagamento",
        data={"forma_pagamento": "dinheiro", "numero_parcelas": "1", "valor_pago": "20,00"},
        follow_redirects=False,
    )

    assert resposta.status_code == 303
    db_session.refresh(venda)
    assert venda.valor_pago == Decimal("20.00")
    assert venda.troco == Decimal("7.50")


def test_pagamento_invalido_volta_pra_tela_com_o_que_foi_digitado(authed_client, db_session, venda):
    resposta = authed_client.post(
        f"/vendas/{venda.id}/pagamento",
        data={"forma_pagamento": "cartao_debito", "numero_parcelas": "1", "valor_pago": "abc", "bandeira": "06"},
    )

    assert resposta.status_code == 400
    assert 'role="alert"' in resposta.text
    assert 'value="abc"' in resposta.text
    assert '<option value="cartao_debito" selected>' in resposta.text
    db_session.refresh(venda)
    assert venda.status == StatusVenda.ORCAMENTO


def test_item_aceita_preco_e_quantidade_com_virgula(authed_client, db_session, venda):
    resposta = authed_client.post(
        f"/vendas/{venda.id}/itens",
        data={"produto_id": venda.itens[0].produto_id, "quantidade": "1,5", "preco_unitario": "10,20"},
    )

    assert resposta.status_code == 200
    db_session.refresh(venda)
    assert venda.valor_total == Decimal("27.80")


@pytest.mark.parametrize("quantidade", ["0", "-1", "NaN"])
def test_item_recusa_quantidade_sem_sentido(authed_client, venda, quantidade):
    resposta = authed_client.post(
        f"/vendas/{venda.id}/itens", data={"produto_id": venda.itens[0].produto_id, "quantidade": quantidade}
    )

    assert resposta.status_code == 400


def test_produto_aceita_preco_com_virgula(authed_client, db_session, venda):
    produto = venda.itens[0].produto
    dados = {"codigo_interno": "1", "nome": "Lanche", "categoria_nome": "Diversos", "ncm": "21069090", "unidade": "UN"}

    resposta = authed_client.post(
        f"/produtos/{produto.id}/editar", data={**dados, "preco_venda": "18,90", "preco_custo": "7,5"}, follow_redirects=False
    )

    assert resposta.status_code == 303
    db_session.refresh(produto)
    assert (produto.preco_venda, produto.preco_custo) == (Decimal("18.90"), Decimal("7.50"))


def test_produto_com_preco_invalido_volta_pro_formulario(authed_client):
    resposta = authed_client.post(
        "/produtos/novo",
        data={"codigo_interno": "9", "nome": "Suco", "categoria_nome": "Bebidas", "ncm": "20091900", "preco_venda": "xx"},
    )

    assert resposta.status_code == 400
    assert 'role="alert"' in resposta.text
    assert 'value="Suco"' in resposta.text


def test_formatar_reais():
    assert formatar_reais(Decimal("1234567.5")) == "1.234.567,50"
    assert formatar_reais(None) == "0,00"
