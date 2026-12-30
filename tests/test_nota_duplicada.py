"""Uma venda nunca pode virar duas notas na Sefaz, nem quando a resposta se
perde no caminho."""

from decimal import Decimal
from unittest.mock import patch

import pytest
from sqlalchemy.orm import sessionmaker

from app.config import settings
from app.dependencies import get_fiscal_provider
from app.main import app
from app.models.nota_fiscal import NotaFiscal, StatusNota
from app.models.venda import StatusVenda
from app.services import clientes_service, notas_service, produtos_service, vendas_service
from app.services.fiscal.base import EmissaoEmAndamento
from app.services.fiscal.sefaz_direto import numeracao
from app.services.fiscal.sefaz_direto.provider import SefazDiretoProvider

PROVIDER = "app.services.fiscal.sefaz_direto.provider"
SEM_RESPOSTA = {"status": "erro", "mensagem": "tempo esgotado"}
NAO_CONSTA = {"status": "nao_encontrado", "mensagem": "NF-e não consta na base"}


class SefazFalsa:
    """Guarda o que foi enviado; as respostas são trocadas em cada teste."""

    def __init__(self):
        self.enviadas = []
        self.resposta = SEM_RESPOSTA
        self.consulta = NAO_CONSTA
        self.ao_enviar = lambda: None

    def autorizar(self, xml, ambiente):
        self.enviadas.append((xml.split('Id="NFe')[1][:44], int(xml.split("<nNF>")[1].split("<")[0])))
        self.ao_enviar()
        return self.resposta

    def consultar(self, chave, ambiente):
        self.consultada = chave
        return self.consulta


@pytest.fixture()
def sefaz(db_session, monkeypatch):
    for campo, valor in {
        "emitente_cnpj": "26.423.780/0001-76", "emitente_razao_social": "NANA LANCHES", "emitente_ie": "0000000000",
        "emitente_endereco_logradouro": "Rua A", "emitente_endereco_bairro": "Asa Norte",
        "emitente_endereco_municipio": "Brasília", "emitente_endereco_uf": "DF", "emitente_endereco_cep": "70719040",
        "sefaz_ambiente": "homologacao", "sefaz_serie": 2, "sefaz_csc_id": "1", "sefaz_csc_token": "ABCDEF",
    }.items():
        monkeypatch.setattr(settings, campo, valor)
    falsa = SefazFalsa()
    with (
        patch(f"{PROVIDER}.SessionLocal", side_effect=sessionmaker(bind=db_session.get_bind())),
        patch(f"{PROVIDER}.assinatura.assinar_xml", side_effect=lambda xml, *_: xml),
        patch(f"{PROVIDER}.webservice_client.autorizar", side_effect=falsa.autorizar),
        patch(f"{PROVIDER}.webservice_client.consultar_protocolo", side_effect=falsa.consultar),
    ):
        yield falsa


@pytest.fixture()
def venda(db_session):
    cliente = clientes_service.garantir_consumidor_final(db_session)
    produto = produtos_service.criar_produto(
        db_session, codigo_interno="1", nome="Refeição", categoria_nome="Diversos", ncm="21069090", unidade="UN",
        preco_venda=Decimal("30.00"),
    )
    venda = vendas_service.criar_venda(db_session, cliente.id)
    vendas_service.adicionar_item(db_session, venda.id, produto.id, Decimal("1"))
    venda.status = StatusVenda.PAGO
    db_session.commit()
    return venda


def test_sem_resposta_guarda_a_chave_e_nao_deixa_emitir_de_novo(db_session, sefaz, venda):
    nota = notas_service.emitir_nota(db_session, venda.id, SefazDiretoProvider())

    assert nota.status == StatusNota.PROCESSANDO
    assert nota.chave_acesso == sefaz.enviadas[0][0] == sefaz.consultada
    assert nota.numero == "1"
    with pytest.raises(ValueError, match="Conferir na Sefaz"):
        notas_service.emitir_nota(db_session, venda.id, SefazDiretoProvider())
    with pytest.raises(ValueError):
        vendas_service.cancelar_venda(db_session, venda.id)
    assert len(sefaz.enviadas) == 1
    assert numeracao.numeros_reservados_nao_emitidos(db_session, serie=2) == []


def test_resposta_perdida_mas_nota_autorizada_e_descoberta_na_hora(db_session, sefaz, venda):
    sefaz.consulta = {"status": "autorizado", "protocolo": "153"}

    nota = notas_service.emitir_nota(db_session, venda.id, SefazDiretoProvider())

    assert (nota.status, nota.protocolo) == (StatusNota.AUTORIZADA, "153")
    assert nota.url_danfe


def test_conferir_depois_descobre_que_a_nota_saiu(db_session, sefaz, venda):
    notas_service.emitir_nota(db_session, venda.id, SefazDiretoProvider())
    sefaz.consulta = {"status": "autorizado", "protocolo": "153"}

    nota = notas_service.consultar_nota(db_session, venda.id, SefazDiretoProvider())

    assert (nota.status, nota.protocolo, nota.mensagem_erro) == (StatusNota.AUTORIZADA, "153", None)
    assert nota.chave_acesso == sefaz.enviadas[0][0]
    assert nota.url_danfe


def test_conferir_sem_internet_nao_libera_nova_emissao(db_session, sefaz, venda):
    notas_service.emitir_nota(db_session, venda.id, SefazDiretoProvider())
    sefaz.consulta = SEM_RESPOSTA

    nota = notas_service.consultar_nota(db_session, venda.id, SefazDiretoProvider())

    assert nota.status == StatusNota.PROCESSANDO
    assert nota.chave_acesso


def _emitir_e_descobrir_que_nao_chegou(db_session, venda):
    notas_service.emitir_nota(db_session, venda.id, SefazDiretoProvider())
    nota = notas_service.consultar_nota(db_session, venda.id, SefazDiretoProvider())
    assert (nota.status, nota.chave_acesso) == (StatusNota.REJEITADA, None)
    return nota


def test_nota_que_nao_chegou_e_reemitida_com_o_mesmo_numero(db_session, sefaz, venda):
    _emitir_e_descobrir_que_nao_chegou(db_session, venda)
    sefaz.resposta = {"status": "autorizado", "protocolo": "154", "chave_acesso": None}

    nota = notas_service.emitir_nota(db_session, venda.id, SefazDiretoProvider())

    assert nota.status == StatusNota.AUTORIZADA
    assert [numero for _, numero in sefaz.enviadas] == [1, 1]


def test_se_a_primeira_aparecer_atrasada_a_venda_fica_com_ela(db_session, sefaz, venda):
    _emitir_e_descobrir_que_nao_chegou(db_session, venda)
    primeira = sefaz.enviadas[0][0]
    sefaz.resposta = {
        "status": "rejeitado",
        "mensagem": f"Rejeicao: Duplicidade de NF-e, com diferenca na Chave de Acesso [chNFe: {primeira}]",
    }
    sefaz.consulta = {"status": "autorizado", "protocolo": "153"}

    nota = notas_service.emitir_nota(db_session, venda.id, SefazDiretoProvider())

    assert (nota.status, nota.chave_acesso, nota.protocolo) == (StatusNota.AUTORIZADA, primeira, "153")


def test_rejeicao_libera_nova_emissao_com_outro_numero(db_session, sefaz, venda):
    sefaz.resposta = {"status": "rejeitado", "mensagem": "Rejeicao: NCM inexistente"}
    nota = notas_service.emitir_nota(db_session, venda.id, SefazDiretoProvider())
    assert (nota.status, nota.chave_acesso, nota.numero) == (StatusNota.REJEITADA, None, None)

    sefaz.resposta = {"status": "autorizado", "protocolo": "154", "chave_acesso": None}
    nota = notas_service.emitir_nota(db_session, venda.id, SefazDiretoProvider())

    assert (nota.status, nota.numero) == (StatusNota.AUTORIZADA, "2")
    assert numeracao.numeros_reservados_nao_emitidos(db_session, serie=2) == [1]


def test_duplo_clique_envia_uma_vez_so(db_session, sefaz, venda):
    """O segundo clique chega enquanto o primeiro ainda espera a Sefaz."""
    bloqueios = []

    def segundo_clique():
        sefaz.ao_enviar = lambda: None
        with pytest.raises(EmissaoEmAndamento):
            SefazDiretoProvider().emitir(venda)
        bloqueios.append(True)

    sefaz.ao_enviar = segundo_clique
    sefaz.resposta = {"status": "autorizado", "protocolo": "154", "chave_acesso": None}

    nota = notas_service.emitir_nota(db_session, venda.id, SefazDiretoProvider())

    assert bloqueios == [True]
    assert len(sefaz.enviadas) == 1
    assert (nota.status, nota.chave_acesso) == (StatusNota.AUTORIZADA, sefaz.enviadas[0][0])


def test_queda_do_sistema_no_meio_do_envio_deixa_a_chave_guardada(db_session, sefaz, venda):
    def cair():
        raise SystemExit

    sefaz.ao_enviar = cair
    with pytest.raises(SystemExit):
        notas_service.emitir_nota(db_session, venda.id, SefazDiretoProvider())

    db_session.rollback()
    db_session.expire_all()
    nota = db_session.query(NotaFiscal).one()
    assert (nota.status, nota.chave_acesso) == (StatusNota.PROCESSANDO, sefaz.enviadas[0][0])


def test_excluir_venda_que_nao_chegou_registra_o_numero_para_inutilizar(db_session, sefaz, venda):
    _emitir_e_descobrir_que_nao_chegou(db_session, venda)

    vendas_service.cancelar_venda(db_session, venda.id)

    assert numeracao.numeros_reservados_nao_emitidos(db_session, serie=2) == [1]


def test_telas_mostram_que_falta_conferir(authed_client, db_session, sefaz, venda):
    app.dependency_overrides[get_fiscal_provider] = SefazDiretoProvider
    authed_client.post(f"/vendas/{venda.id}/nota/emitir")

    tela = authed_client.get(f"/vendas/{venda.id}/nota").text
    assert "Conferir na Sefaz" in tela
    assert "Gerar Cupom Fiscal" not in tela
    assert "Conferir na Sefaz" in authed_client.get("/vendas/notas").text
    assert "1 nota sem resposta da Sefaz" in authed_client.get("/").text
    assert authed_client.get(f"/vendas/{venda.id}/nota/danfe").status_code == 404

    depois = authed_client.post(f"/vendas/{venda.id}/nota/consultar").text
    assert "Pode emitir de novo" in depois
    assert "Gerar Cupom Fiscal" in depois
