from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID
from dotenv import dotenv_values

from app.config import settings
from app.services import certificado_service

CERTIFICADO_TESTE = Path("tests/fixtures/certificado_teste.pfx")
SENHA_TESTE = "senha-teste"


@pytest.fixture()
def caminho_certificado_isolado(tmp_path, monkeypatch):
    """Aponta `settings.sefaz_certificado_path` pra um arquivo temporário,
    nunca pro certificado de verdade do projeto -- sem isso, os testes
    sobrescreveriam o certificado real da Nana Lanches."""
    caminho = tmp_path / "certificado_producao.pfx"
    monkeypatch.setattr(settings, "sefaz_certificado_path", str(caminho))
    monkeypatch.setattr(settings, "sefaz_certificado_senha", "senha-antiga")
    return caminho


def test_info_certificado_atual_quando_nao_existe(caminho_certificado_isolado):
    info = certificado_service.info_certificado_atual()

    assert info["existe"] is False


def test_info_certificado_atual_quando_existe(caminho_certificado_isolado):
    caminho_certificado_isolado.write_bytes(CERTIFICADO_TESTE.read_bytes())

    info = certificado_service.info_certificado_atual()

    assert info["existe"] is True
    assert info["tamanho_kb"] > 0
    assert info["modificado_em"]


def test_info_certificado_atual_mostra_detalhes_com_senha_correta(caminho_certificado_isolado, monkeypatch):
    caminho_certificado_isolado.write_bytes(CERTIFICADO_TESTE.read_bytes())
    monkeypatch.setattr(settings, "sefaz_certificado_senha", SENHA_TESTE)

    info = certificado_service.info_certificado_atual()

    assert info["erro_leitura"] is None
    assert info["proprietario"] == "Certificado de Teste"
    assert info["emissor"] == "Certificado de Teste"
    assert info["valido_ate"]
    assert info["expirado"] is False


def test_info_certificado_atual_com_senha_salva_errada_nao_quebra(caminho_certificado_isolado):
    caminho_certificado_isolado.write_bytes(CERTIFICADO_TESTE.read_bytes())

    info = certificado_service.info_certificado_atual()

    assert info["existe"] is True
    assert info["erro_leitura"]
    assert info["proprietario"] is None


def test_caminho_certificado_para_download_quando_existe(caminho_certificado_isolado):
    caminho_certificado_isolado.write_bytes(CERTIFICADO_TESTE.read_bytes())

    caminho = certificado_service.caminho_certificado_para_download()

    assert caminho == caminho_certificado_isolado


def test_caminho_certificado_para_download_quando_nao_existe_levanta_erro(caminho_certificado_isolado):
    with pytest.raises(FileNotFoundError):
        certificado_service.caminho_certificado_para_download()


def test_substituir_certificado_com_senha_correta_troca_o_arquivo(caminho_certificado_isolado, tmp_path):
    env_falso = tmp_path / ".env"
    env_falso.write_text("SEFAZ_CERTIFICADO_SENHA=senha-antiga\nOUTRA_CHAVE=valor\n", encoding="utf-8")

    certificado_service.substituir_certificado(
        CERTIFICADO_TESTE.read_bytes(), SENHA_TESTE, caminho_env=env_falso
    )

    assert caminho_certificado_isolado.read_bytes() == CERTIFICADO_TESTE.read_bytes()
    assert settings.sefaz_certificado_senha == SENHA_TESTE
    assert "SEFAZ_CERTIFICADO_SENHA=senha-teste" in env_falso.read_text(encoding="utf-8")
    assert "OUTRA_CHAVE=valor" in env_falso.read_text(encoding="utf-8")


def test_substituir_certificado_guarda_backup_do_anterior(caminho_certificado_isolado, tmp_path):
    conteudo_antigo = b"conteudo-do-certificado-anterior"
    caminho_certificado_isolado.write_bytes(conteudo_antigo)
    env_falso = tmp_path / ".env"
    env_falso.write_text("SEFAZ_CERTIFICADO_SENHA=senha-antiga\n", encoding="utf-8")

    certificado_service.substituir_certificado(
        CERTIFICADO_TESTE.read_bytes(), SENHA_TESTE, caminho_env=env_falso
    )

    caminho_backup = caminho_certificado_isolado.with_name(caminho_certificado_isolado.name + ".bak")
    assert caminho_backup.read_bytes() == conteudo_antigo


def test_substituir_certificado_com_senha_errada_nao_mexe_no_arquivo_atual(caminho_certificado_isolado, tmp_path):
    conteudo_antigo = b"conteudo-do-certificado-anterior"
    caminho_certificado_isolado.write_bytes(conteudo_antigo)
    env_falso = tmp_path / ".env"
    env_falso.write_text("SEFAZ_CERTIFICADO_SENHA=senha-antiga\n", encoding="utf-8")

    with pytest.raises(ValueError, match="senha informada"):
        certificado_service.substituir_certificado(
            CERTIFICADO_TESTE.read_bytes(), "senha-errada", caminho_env=env_falso
        )

    assert caminho_certificado_isolado.read_bytes() == conteudo_antigo
    assert settings.sefaz_certificado_senha == "senha-antiga"
    assert "SEFAZ_CERTIFICADO_SENHA=senha-antiga" in env_falso.read_text(encoding="utf-8")


def test_substituir_certificado_sem_arquivo_levanta_erro(caminho_certificado_isolado):
    with pytest.raises(ValueError, match="Nenhum arquivo"):
        certificado_service.substituir_certificado(b"", SENHA_TESTE)


def test_substituir_certificado_nao_deixa_arquivo_temporario_apos_falha(caminho_certificado_isolado):
    with pytest.raises(ValueError):
        certificado_service.substituir_certificado(CERTIFICADO_TESTE.read_bytes(), "senha-errada")

    caminho_temp = caminho_certificado_isolado.with_name(caminho_certificado_isolado.name + ".novo")
    assert not caminho_temp.exists()


def _gerar_pfx(senha: str, dias_para_vencer: int, nome: str = "Empresa de Teste") -> bytes:
    chave = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    assunto = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, nome)])
    agora = datetime.now(timezone.utc)
    certificado = (
        x509.CertificateBuilder()
        .subject_name(assunto)
        .issuer_name(assunto)
        .public_key(chave.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(agora - timedelta(days=400))
        .not_valid_after(agora + timedelta(days=dias_para_vencer, hours=1))
        .sign(chave, hashes.SHA256())
    )
    return serialization.pkcs12.serialize_key_and_certificates(
        b"teste", chave, certificado, None, serialization.BestAvailableEncryption(senha.encode())
    )


@pytest.mark.parametrize("senha", ["abc#123", "com espaco #x", "aspas'simples", 'aspas"duplas', "barra\\n", "$cifrao", "'"])
def test_senha_com_caracteres_especiais_sobrevive_ao_reinicio(caminho_certificado_isolado, tmp_path, senha):
    env_falso = tmp_path / ".env"
    env_falso.write_text("OUTRA=1\nSEFAZ_CERTIFICADO_SENHA=antiga\n", encoding="utf-8")

    certificado_service.substituir_certificado(_gerar_pfx(senha, 365), senha, caminho_env=env_falso)

    valores = dotenv_values(env_falso)
    assert valores["SEFAZ_CERTIFICADO_SENHA"] == senha
    assert valores["OUTRA"] == "1"


def test_substituir_recusa_certificado_vencido_explicando_o_motivo(caminho_certificado_isolado, tmp_path):
    caminho_certificado_isolado.write_bytes(b"anterior")

    with pytest.raises(ValueError, match="venceu"):
        certificado_service.substituir_certificado(_gerar_pfx("s", -2), "s", caminho_env=tmp_path / ".env")

    assert caminho_certificado_isolado.read_bytes() == b"anterior"


def test_substituir_recusa_certificado_de_outra_empresa(caminho_certificado_isolado, tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "emitente_cnpj", "11.111.111/0001-11")

    with pytest.raises(ValueError, match="outro CNPJ"):
        certificado_service.substituir_certificado(
            _gerar_pfx("s", 365, "OUTRA LTDA:22222222000122"), "s", caminho_env=tmp_path / ".env"
        )

    assert not caminho_certificado_isolado.exists()


def test_substituir_aceita_certificado_do_mesmo_cnpj(caminho_certificado_isolado, tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "emitente_cnpj", "11.111.111/0001-11")
    novo = _gerar_pfx("s", 365, "EMPRESA LTDA:11111111000111")

    certificado_service.substituir_certificado(novo, "s", caminho_env=tmp_path / ".env")

    assert caminho_certificado_isolado.read_bytes() == novo


def test_falha_ao_gravar_env_nao_troca_nada(caminho_certificado_isolado, tmp_path, monkeypatch):
    caminho_certificado_isolado.write_bytes(b"anterior")

    def sem_permissao(*args, **kwargs):
        raise PermissionError("negado")

    monkeypatch.setattr(certificado_service, "_atualizar_senha_no_env", sem_permissao)
    with pytest.raises(ValueError, match="gravar"):
        certificado_service.substituir_certificado(_gerar_pfx("s", 365), "s", caminho_env=tmp_path / ".env")

    assert caminho_certificado_isolado.read_bytes() == b"anterior"
    assert settings.sefaz_certificado_senha == "senha-antiga"
    assert list(tmp_path.glob("*.novo")) == []


@pytest.mark.parametrize(("dias", "situacao"), [(-3, "vencido"), (10, "vencendo"), (200, "ok")])
def test_info_informa_situacao_da_validade(caminho_certificado_isolado, monkeypatch, dias, situacao):
    monkeypatch.setattr(settings, "sefaz_certificado_senha", "s")
    caminho_certificado_isolado.write_bytes(_gerar_pfx("s", dias))

    info = certificado_service.info_certificado_atual()

    assert info["situacao"] == situacao
    if dias > 0:
        assert info["dias_restantes"] == dias


def test_provider_ja_criado_usa_o_certificado_novo_sem_reiniciar(caminho_certificado_isolado, tmp_path):
    """Regressão: o provider é criado uma vez, quando o servidor liga. Ele
    guardava a senha antiga e toda emissão falhava depois da troca pelo site."""
    from app.services.fiscal.sefaz_direto.provider import SefazDiretoProvider

    provider = SefazDiretoProvider()

    certificado_service.substituir_certificado(_gerar_pfx("senha-nova", 365), "senha-nova", caminho_env=tmp_path / ".env")

    assert provider.certificado_senha == "senha-nova"
    assert provider.certificado_path == str(caminho_certificado_isolado)


def test_emitir_com_certificado_vencido_nao_gasta_numero_de_nota(caminho_certificado_isolado, monkeypatch):
    from types import SimpleNamespace

    from app.services.fiscal.sefaz_direto import provider as modulo

    monkeypatch.setattr(settings, "sefaz_certificado_senha", "s")
    caminho_certificado_isolado.write_bytes(_gerar_pfx("s", -1))
    monkeypatch.setattr(modulo, "reservar_proximo_numero", lambda *a, **k: pytest.fail("reservou número"))

    resultado = modulo.SefazDiretoProvider().emitir(SimpleNamespace(id=1))

    assert resultado.status == "rejeitada"
    assert "venceu" in resultado.mensagem_erro
    assert "Configurações" in resultado.mensagem_erro
