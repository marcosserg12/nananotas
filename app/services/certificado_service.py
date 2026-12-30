"""Permite trocar o certificado digital (A1, .pfx) usado pra assinar as
NFC-e sem precisar de acesso ao servidor -- o certificado da Nana Lanches
vence e precisa ser renovado periodicamente (certificados ICP-Brasil A1 são
válidos por um período limitado), e antes disso só dava pra trocar
entrando no servidor na mão."""

import re
import shutil
from datetime import datetime, timezone
from pathlib import Path

from erpbrasil.assinatura.certificado import Certificado

from app.config import settings

# Com quantos dias de antecedência as telas começam a avisar da renovação.
DIAS_AVISO_VENCIMENTO = 30


def info_certificado_atual() -> dict:
    caminho = Path(settings.sefaz_certificado_path) if settings.sefaz_certificado_path else None
    existe = caminho is not None and caminho.is_file()
    if not existe:
        return {"existe": False, "caminho": str(caminho) if caminho else None, "tamanho_kb": None, "modificado_em": None}
    estatisticas = caminho.stat()
    info = {
        "existe": True,
        "caminho": str(caminho),
        "tamanho_kb": round(estatisticas.st_size / 1024, 1),
        "modificado_em": datetime.fromtimestamp(estatisticas.st_mtime).strftime("%d/%m/%Y %H:%M"),
        "proprietario": None,
        "cnpj_cpf": None,
        "emissor": None,
        "valido_ate": None,
        "expirado": None,
        "dias_restantes": None,
        "situacao": None,
        "erro_leitura": None,
    }
    try:
        certificado = Certificado(str(caminho), settings.sefaz_certificado_senha, raise_expirado=False)
        info["proprietario"] = certificado.proprietario
        info["cnpj_cpf"] = certificado.cnpj_cpf
        info["emissor"] = certificado.emissor
        info["valido_ate"] = _data_local(certificado.fim_validade)
        info["expirado"] = certificado.expirado
        info["dias_restantes"] = max((certificado.fim_validade - datetime.now(timezone.utc)).days, 0)
        if certificado.expirado:
            info["situacao"] = "vencido"
        elif info["dias_restantes"] <= DIAS_AVISO_VENCIMENTO:
            info["situacao"] = "vencendo"
        else:
            info["situacao"] = "ok"
    except Exception:
        info["erro_leitura"] = "Não foi possível ler os detalhes do certificado com a senha salva."
    return info


def caminho_certificado_para_download() -> Path:
    """Retorna o path do certificado atual pra rota de download -- expõe só
    o arquivo `.pfx`, nunca a senha (sem ela o arquivo sozinho não abre em
    lugar nenhum)."""
    caminho = Path(settings.sefaz_certificado_path) if settings.sefaz_certificado_path else None
    if caminho is None or not caminho.is_file():
        raise FileNotFoundError("Nenhum certificado configurado")
    return caminho


def substituir_certificado(conteudo: bytes, senha: str, caminho_env: Path | None = None) -> None:
    """Valida o certificado novo (arquivo + senha, abrindo de verdade com
    `erpbrasil.assinatura`) ANTES de substituir o atual -- um upload errado
    nunca deve deixar o sistema sem conseguir emitir nota nenhuma. Guarda
    uma cópia do certificado anterior (sufixo `.bak`) pra poder reverter na
    mão se precisar.

    `caminho_env` é injetável só pra teste (aponta pra um `.env` de mentira
    em vez do real) -- por padrão é o `.env` de verdade do projeto."""
    if not conteudo:
        raise ValueError("Nenhum arquivo enviado")
    if not settings.sefaz_certificado_path:
        raise ValueError("SEFAZ_CERTIFICADO_PATH não está configurado no .env")

    caminho_destino = Path(settings.sefaz_certificado_path)
    caminho_temp = caminho_destino.with_name(caminho_destino.name + ".novo")
    caminho_env = caminho_env or Path(".env")
    try:
        caminho_temp.write_bytes(conteudo)
        _validar_certificado_novo(caminho_temp, senha)
        env_anterior = caminho_env.read_bytes() if caminho_env.is_file() else None
        if caminho_destino.is_file():
            shutil.copy2(caminho_destino, caminho_destino.with_name(caminho_destino.name + ".bak"))
        # A senha vai pro `.env` antes da troca do arquivo: se um dos dois
        # falhar, o certificado e a senha antigos continuam valendo juntos.
        _atualizar_senha_no_env(senha, caminho_env)
        try:
            caminho_temp.replace(caminho_destino)
        except OSError:
            if env_anterior is not None:
                caminho_env.write_bytes(env_anterior)
            raise
    except OSError as exc:
        raise ValueError(
            "O servidor não conseguiu gravar o certificado novo (falta de permissão ou de espaço). "
            "O certificado anterior foi mantido."
        ) from exc
    finally:
        caminho_temp.unlink(missing_ok=True)

    settings.sefaz_certificado_senha = senha


def _validar_certificado_novo(caminho: Path, senha: str) -> None:
    try:
        certificado = Certificado(str(caminho), senha, raise_expirado=False)
        certificado.cert_chave()
    except Exception as exc:
        raise ValueError(
            "Não foi possível abrir o certificado com a senha informada -- confira o arquivo e a senha."
        ) from exc

    if certificado.expirado:
        raise ValueError(
            f"Este certificado já venceu em {_data_local(certificado.fim_validade)}. "
            "Envie o arquivo do certificado renovado."
        )

    # A Sefaz exige que quem assina tenha o mesmo CNPJ base (8 dígitos) do
    # emitente -- matriz e filial compartilham essa parte.
    documento = _somente_digitos(certificado.cnpj_cpf)
    emitente = _somente_digitos(settings.emitente_cnpj)
    if documento and emitente and documento[:8] != emitente[:8]:
        raise ValueError(
            f"Este certificado é de outro CNPJ/CPF ({certificado.proprietario}). "
            "Envie o certificado da empresa que emite as notas."
        )


def verificar_vencimento(caminho: str, senha: str) -> None:
    """Levanta `ValueError` só quando o certificado está comprovadamente
    vencido. Arquivo ausente ou senha errada ficam pra etapa de assinatura,
    que já tem mensagens próprias pra esses casos."""
    try:
        certificado = Certificado(caminho, senha, raise_expirado=False)
        expirado = certificado.expirado
    except Exception:
        return
    if expirado:
        raise ValueError(
            f"O certificado digital venceu em {_data_local(certificado.fim_validade)}. "
            "Envie o certificado renovado em Configurações e tente de novo."
        )


def _data_local(momento: datetime) -> str:
    return momento.astimezone().strftime("%d/%m/%Y")


def _somente_digitos(valor: str | None) -> str:
    return "".join(c for c in (valor or "") if c.isdigit())


def _formatar_valor_env(valor: str) -> str:
    """Senhas com `#`, espaço, aspas etc. precisam de aspas no `.env` -- sem
    isso a senha é lida cortada quando o servidor reinicia."""
    if re.fullmatch(r"[A-Za-z0-9_.@%+=:,/-]+", valor):
        return valor
    return "'" + valor.replace("\\", "\\\\").replace("'", "\\'") + "'"


def _atualizar_senha_no_env(nova_senha: str, caminho_env: Path) -> None:
    """Atualiza `SEFAZ_CERTIFICADO_SENHA` no `.env` em disco, pra a senha
    nova sobreviver a um reinício do servidor -- sem isso, a mudança só
    valeria até o próximo `systemctl restart`, quando o `.env` antigo seria
    recarregado por cima. Se o `.env` não existir (ex.: alguns ambientes de
    teste), não faz nada -- não é papel desta função criar o arquivo do
    zero."""
    if not caminho_env.is_file():
        return
    linhas = caminho_env.read_text(encoding="utf-8").splitlines()
    chave = "SEFAZ_CERTIFICADO_SENHA="
    for indice, linha in enumerate(linhas):
        if linha.startswith(chave):
            linhas[indice] = f"{chave}{_formatar_valor_env(nova_senha)}"
            break
    else:
        linhas.append(f"{chave}{_formatar_valor_env(nova_senha)}")
    caminho_env.write_text("\n".join(linhas) + "\n", encoding="utf-8")
