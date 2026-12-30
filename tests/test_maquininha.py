from decimal import Decimal

import pytest

from app.dependencies import get_fiscal_provider
from app.main import app
from app.models.nota_fiscal import NotaFiscal, StatusNota
from app.models.venda import StatusVenda, Venda
from app.services import maquininha_service, produtos_service, vendas_service
from app.services.fiscal.base import FiscalProvider, ResultadoFiscal


class ProviderFalso(FiscalProvider):
    def __init__(self):
        self.emitidas = []
        self.falhar = False

    def emitir(self, venda):
        self.emitidas.append((venda.id, venda.valor_total, venda.bandeira))
        referencia = f"nfce-venda-{venda.id}"
        if self.falhar:
            return ResultadoFiscal(referencia=referencia, status="rejeitada", mensagem_erro="Sefaz fora do ar")
        return ResultadoFiscal(
            referencia=referencia, status="autorizada", numero=str(venda.id), serie="2",
            chave_acesso=str(venda.id).zfill(44), url_danfe=f"/vendas/{venda.id}/nota/danfe",
        )

    def consultar(self, referencia):
        raise NotImplementedError

    def cancelar(self, referencia, motivo):
        raise NotImplementedError


@pytest.fixture()
def provider(client):
    falso = ProviderFalso()
    app.dependency_overrides[get_fiscal_provider] = lambda: falso
    return falso


@pytest.fixture()
def cardapio(db_session):
    def criar(codigo, nome, minimo, maximo):
        return produtos_service.criar_produto(
            db_session, codigo_interno=codigo, nome=nome, categoria_nome="Diversos", ncm="21069090", unidade="UN",
            preco_venda=Decimal("1.00"), gerador_chance=80,
            gerador_preco_min=Decimal(minimo), gerador_preco_max=Decimal(maximo),
        )

    return criar("1", "Refeição", "15.00", "45.00"), criar("2", "Bebida", "5.00", "9.00")


def _dados(cardapio, valores, produtos=None):
    return {
        "forma": [v[0] for v in valores],
        "bandeira": [v[1] for v in valores],
        "valor": [v[2] for v in valores],
        "produto": [str(p.id) for p in (cardapio if produtos is None else produtos)],
    }


def test_cada_comprovante_vira_uma_venda_com_o_valor_exato(authed_client, db_session, cardapio):
    resposta = authed_client.post(
        "/vendas/maquininha",
        data=_dados(cardapio, [("cartao_credito", "02", "30,00"), ("cartao_debito", "01", "20.00"), ("pix", "", "57,35")]),
        follow_redirects=False,
    )

    assert resposta.status_code == 303
    assert resposta.headers["location"] == "/vendas/maquininha/conferir"
    vendas = maquininha_service.listar_para_conferir(db_session)
    assert [(v.forma_pagamento, v.bandeira, v.valor_total) for v in vendas] == [
        ("cartao_credito", "02", Decimal("30.00")),
        ("cartao_debito", "01", Decimal("20.00")),
        ("pix", None, Decimal("57.35")),
    ]
    assert db_session.query(NotaFiscal).count() == 0


def test_usa_so_os_produtos_marcados(authed_client, db_session, cardapio):
    authed_client.post(
        "/vendas/maquininha", data=_dados(cardapio, [("pix", "", "40,00")] * 5, produtos=[cardapio[0]])
    )

    usados = {i.produto_id for v in maquininha_service.listar_para_conferir(db_session) for i in v.itens}
    assert usados == {cardapio[0].id}


@pytest.mark.parametrize(
    "valores",
    [
        [],
        [("cartao_credito", "", "30,00")],
        [("cartao_credito", "77", "30,00")],
        [("cheque", "", "30,00")],
        [("pix", "", "abc")],
        [("pix", "", "-5")],
        [("pix", "", "30,00"), ("pix", "", "1,00")],  # o segundo não fecha: nada é criado
    ],
)
def test_lancamento_invalido_nao_cria_nada(authed_client, db_session, cardapio, valores):
    resposta = authed_client.post("/vendas/maquininha", data=_dados(cardapio, valores))

    assert resposta.status_code == 400
    assert 'role="alert"' in resposta.text
    assert db_session.query(Venda).count() == 0


def test_sem_produto_marcado_avisa(authed_client, db_session, cardapio):
    resposta = authed_client.post("/vendas/maquininha", data=_dados(cardapio, [("pix", "", "30,00")], produtos=[]))

    assert resposta.status_code == 400
    assert "Marque pelo menos um produto" in resposta.text


def _lancar(cliente, db, cardapio, *valores):
    cliente.post("/vendas/maquininha", data=_dados(cardapio, list(valores)))
    return maquininha_service.listar_para_conferir(db)


def test_emitir_paga_a_venda_e_emite_uma_unica_nota(authed_client, db_session, cardapio, provider):
    (venda,) = _lancar(authed_client, db_session, cardapio, ("cartao_credito", "02", "30,00"))

    primeira = authed_client.post(f"/vendas/maquininha/{venda.id}/emitir")
    repetida = authed_client.post(f"/vendas/maquininha/{venda.id}/emitir")

    assert primeira.status_code == 200
    assert primeira.json()["numero"] == str(venda.id)
    assert repetida.status_code == 400
    assert provider.emitidas == [(venda.id, Decimal("30.00"), "02")]
    db_session.refresh(venda)
    assert venda.status == StatusVenda.PAGO
    assert venda.troco == 0
    assert maquininha_service.listar_para_conferir(db_session) == []


def test_nota_recusada_mostra_o_motivo_e_a_venda_vai_pra_lista_de_pendentes(
    authed_client, db_session, cardapio, provider
):
    provider.falhar = True
    (venda,) = _lancar(authed_client, db_session, cardapio, ("pix", "", "30,00"))

    resposta = authed_client.post(f"/vendas/maquininha/{venda.id}/emitir")

    assert resposta.status_code == 400
    assert resposta.json()["erro"] == "Sefaz fora do ar"
    assert venda in vendas_service.listar_orcamentos(db_session)
    assert "1 venda paga ainda sem nota fiscal" in authed_client.get("/").text


def test_nao_emite_quando_os_produtos_nao_batem_com_o_comprovante(authed_client, db_session, cardapio, provider):
    (venda,) = _lancar(authed_client, db_session, cardapio, ("pix", "", "30,00"))
    vendas_service.adicionar_item(db_session, venda.id, cardapio[1].id, Decimal("1"), Decimal("5.00"))

    resposta = authed_client.post(f"/vendas/maquininha/{venda.id}/emitir")

    assert resposta.status_code == 400
    assert provider.emitidas == []
    assert "diferente do comprovante" in authed_client.get("/vendas/maquininha/conferir").text


def test_trocar_produtos_mantem_o_valor(authed_client, db_session, cardapio):
    (venda,) = _lancar(authed_client, db_session, cardapio, ("pix", "", "83,00"))

    authed_client.post(f"/vendas/maquininha/{venda.id}/trocar")

    db_session.refresh(venda)
    assert venda.valor_total == Decimal("83.00")


def test_apagar_tira_da_conferencia(authed_client, db_session, cardapio):
    (venda,) = _lancar(authed_client, db_session, cardapio, ("pix", "", "30,00"))

    authed_client.post(f"/vendas/maquininha/{venda.id}/excluir")

    assert maquininha_service.listar_para_conferir(db_session) == []


def test_orcamento_comum_nao_aparece_na_conferencia(authed_client, db_session, cardapio):
    authed_client.get("/vendas/nova")
    authed_client.post("/vendas/nova", data={"cliente_id": "1"})

    assert db_session.query(Venda).count() == 1
    assert maquininha_service.listar_para_conferir(db_session) == []


def test_venda_com_nota_nao_deixa_mudar_os_produtos(authed_client, db_session, cardapio, provider):
    (venda,) = _lancar(authed_client, db_session, cardapio, ("pix", "", "30,00"))
    authed_client.post(f"/vendas/maquininha/{venda.id}/emitir")
    assert db_session.query(NotaFiscal).one().status == StatusNota.AUTORIZADA

    adicionar = authed_client.post(f"/vendas/{venda.id}/itens", data={"produto_id": cardapio[0].id, "quantidade": "1"})
    remover = authed_client.post(f"/vendas/itens/{venda.itens[0].id}/remover")

    assert (adicionar.status_code, remover.status_code) == (400, 400)
    db_session.refresh(venda)
    assert venda.valor_total == Decimal("30.00")


@pytest.mark.parametrize("url", ["/ajuda", "/vendas/maquininha", "/vendas/maquininha/conferir"])
def test_telas_novas_exigem_login_e_abrem(client, authed_client, cardapio, url):
    assert authed_client.get(url).status_code == 200
    authed_client.post("/logout")
    assert client.get(url, follow_redirects=False).status_code == 303


def test_refeicao_no_valor_cheio_vira_um_item_so(authed_client, db_session, cardapio):
    dados = _dados(cardapio, [("pix", "", "1,00"), ("cartao_credito", "02", "187,35")], produtos=[])
    authed_client.post("/vendas/maquininha", data=dados | {"modo": "refeicao"})

    vendas = maquininha_service.listar_para_conferir(db_session)
    assert [[(i.produto_id, i.quantidade, i.preco_unitario) for i in v.itens] for v in vendas] == [
        [(cardapio[0].id, 1, Decimal("1.00"))],
        [(cardapio[0].id, 1, Decimal("187.35"))],
    ]
    assert all(maquininha_service.confere_com_comprovante(v) for v in vendas)


def test_sem_produto_refeicao_a_opcao_nao_aparece_e_nao_funciona(authed_client, db_session, cardapio):
    produtos_service.alternar_ativo(db_session, cardapio[0].id)

    assert 'value="refeicao"' not in authed_client.get("/vendas/maquininha").text
    resposta = authed_client.post(
        "/vendas/maquininha", data=_dados(cardapio, [("pix", "", "30,00")]) | {"modo": "refeicao"}
    )
    assert resposta.status_code == 400
    assert db_session.query(Venda).count() == 0


@pytest.mark.parametrize("nome", ["Refeição", "REFEICAO", "Refeições diversas"])
def test_reconhece_o_produto_refeicao_pelo_nome(db_session, nome):
    produto = produtos_service.criar_produto(
        db_session, codigo_interno="9", nome=nome, categoria_nome="Diversos", ncm="21069090", unidade="UN",
        preco_venda=Decimal("1.00"),
    )
    assert produtos_service.produto_refeicao(db_session) == produto


def _regra(produto, chance, minimo, maximo):
    return {f"chance_{produto.id}": chance, f"min_{produto.id}": minimo, f"max_{produto.id}": maximo}


def test_regra_da_porcentagem_vem_marcada_e_preenchida(authed_client, cardapio):
    tela = authed_client.get("/vendas/maquininha").text

    assert 'name="modo" value="produtos" checked' in tela
    assert f'name="chance_{cardapio[0].id}" value="80"' in tela
    assert f'name="min_{cardapio[0].id}" value="15,00"' in tela


def test_regra_mudada_na_tela_vale_no_lancamento_e_no_novo_sorteio(authed_client, db_session, cardapio):
    refeicao, bebida = cardapio
    dados = _dados(cardapio, [("pix", "", "60,00")] * 3, produtos=[refeicao])
    authed_client.post("/vendas/maquininha", data=dados | _regra(refeicao, "100", "20,00", "20,00"))

    def itens():
        db_session.expire_all()
        vendas = maquininha_service.listar_para_conferir(db_session)
        return [(i.produto_id, i.preco_unitario) for v in vendas for i in v.itens]

    assert set(itens()) == {(refeicao.id, Decimal("20.00"))}
    for venda in maquininha_service.listar_para_conferir(db_session):
        authed_client.post(f"/vendas/maquininha/{venda.id}/trocar")
    assert set(itens()) == {(refeicao.id, Decimal("20.00"))}
    assert refeicao.gerador_preco_min == Decimal("15.00")  # o padrão não mudou


def test_guardar_como_padrao_so_mexe_nos_produtos_marcados(authed_client, db_session, cardapio):
    refeicao, bebida = cardapio
    dados = _dados(cardapio, [("pix", "", "30,00")], produtos=[refeicao]) | _regra(refeicao, "70", "10,00", "40,00")
    authed_client.post("/vendas/maquininha", data=dados | {"salvar_padrao": "on"})

    db_session.expire_all()
    assert (refeicao.gerador_chance, refeicao.gerador_preco_min) == (70, Decimal("10.00"))
    assert (bebida.gerador_chance, bebida.gerador_preco_min) == (80, Decimal("5.00"))


@pytest.mark.parametrize("campos", [("80", "", ""), ("150", "10,00", "20,00"), ("abc", "10,00", "20,00"), ("80", "30,00", "10,00")])
def test_regra_invalida_avisa_e_nao_perde_o_que_foi_digitado(authed_client, db_session, cardapio, campos):
    dados = _dados(cardapio, [("pix", "", "30,00")], produtos=[cardapio[0]]) | _regra(cardapio[0], *campos)
    resposta = authed_client.post("/vendas/maquininha", data=dados)

    assert resposta.status_code == 400
    assert "Refeição:" in resposta.text
    assert f'name="chance_{cardapio[0].id}" value="{campos[0]}"' in resposta.text
    assert db_session.query(Venda).count() == 0


def test_tela_de_mudar_produtos_ja_vem_com_o_valor_do_comprovante(authed_client, db_session, cardapio):
    (venda,) = _lancar(authed_client, db_session, cardapio, ("pix", "", "30,00"))

    assert 'name="valor_total" value="30,00"' in authed_client.get(f"/vendas/{venda.id}").text


def test_regra_enorme_nao_estoura_o_cookie_nem_derruba_o_login(authed_client, db_session, cardapio):
    produtos = [
        produtos_service.criar_produto(
            db_session, codigo_interno=f"x{n}", nome=f"Produto {n}", categoria_nome="Diversos", ncm="21069090",
            unidade="UN", preco_venda=Decimal("1.00"), gerador_preco_min=Decimal("10.00"), gerador_preco_max=Decimal("30.00"),
        )
        for n in range(120)
    ]
    authed_client.post("/vendas/maquininha", data=_dados(produtos, [("pix", "", "30,00")]))

    assert authed_client.get("/vendas/maquininha/conferir", follow_redirects=False).status_code == 200
