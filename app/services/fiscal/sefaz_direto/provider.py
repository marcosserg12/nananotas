import re

from app.config import settings
from app.database import SessionLocal
from app.models.nota_fiscal import NotaFiscal, StatusNota
from app.models.venda import Venda
from app.services import certificado_service
from app.services.fiscal.base import EmissaoEmAndamento, FiscalProvider, ResultadoFiscal
from app.services.fiscal.sefaz_direto import assinatura, evento_cancelamento, webservice_client, xml_builder
from app.services.fiscal.sefaz_direto.numeracao import registrar_falha_apos_reserva, reservar_proximo_numero

_PREFIXO_REFERENCIA = "nfce-venda-"

MENSAGEM_SEM_CONFIRMACAO = (
    "A Sefaz não respondeu, então ainda não dá para saber se esta nota saiu. Espere um minuto, abra a nota em "
    "Notas Fiscais e aperte \"Conferir na Sefaz\"."
)
MENSAGEM_NAO_CHEGOU = "A nota não chegou na Sefaz. Pode emitir de novo."

# Rejeições 204/539 (duplicidade) trazem a chave da nota que já existe.
_CHAVE_NA_MENSAGEM = re.compile(r"chNFe:?\s*(\d{44})")

# Mapeia o `status` devolvido por `webservice_client.consultar_protocolo` para o
# vocabulário de `ResultadoFiscal.status`. Qualquer status da Sefaz que não
# apareça aqui e não seja tratado antes em `consultar` vira "rejeitada".
_STATUS_CONSULTA_PARA_RESULTADO = {
    "autorizado": "autorizada",
    "cancelado": "cancelada",
}


def _chave_do_xml(xml: str) -> str:
    return re.search(r'Id="NFe(\d{44})"', xml).group(1)


def _venda_id_da_referencia(referencia: str) -> int:
    """Extrai o `venda.id` embutido em `referencia` (formato
    `f"nfce-venda-{venda.id}"`, montado em `emitir` abaixo).

    `FiscalProvider.consultar`/`.cancelar` só recebem `referencia` (uma
    string), não a `Venda` nem o `NotaFiscal` -- essa é a única informação
    disponível para religar a operação à nota fiscal já persistida (que tem
    `chave_acesso`/`protocolo`, exigidos pelo webservice de consulta/evento).
    Ver a discussão de design no brief da task 6.
    """
    if not referencia.startswith(_PREFIXO_REFERENCIA):
        raise ValueError(f"Referência em formato inesperado para SefazDiretoProvider: {referencia!r}")
    sufixo = referencia[len(_PREFIXO_REFERENCIA):]
    try:
        return int(sufixo)
    except ValueError as exc:
        raise ValueError(f"Referência em formato inesperado para SefazDiretoProvider: {referencia!r}") from exc


def _buscar_nota_por_referencia(referencia: str) -> NotaFiscal:
    """Busca o `NotaFiscal` persistido correspondente a `referencia`, abrindo
    sua própria sessão (mesmo padrão usado em `emitir` para a numeração --
    `FiscalProvider.consultar`/`.cancelar` não recebem uma `Session`)."""
    venda_id = _venda_id_da_referencia(referencia)
    db = SessionLocal()
    try:
        nota = db.query(NotaFiscal).filter(NotaFiscal.venda_id == venda_id).first()
    finally:
        db.close()
    if nota is None:
        raise ValueError(f"Nenhuma nota fiscal encontrada para a referência {referencia!r} (venda_id={venda_id}).")
    if not nota.chave_acesso:
        raise ValueError(
            f"Nota fiscal da referência {referencia!r} não possui chave de acesso registrada "
            "(a emissão pode não ter sido autorizada ainda)."
        )
    return nota


class SefazDiretoProvider(FiscalProvider):
    # Identificador persistido em `NotaFiscal.provedor` (ver
    # `notas_service.emitir_nota`) -- exposto como constante de classe para
    # que `notas_service` não precise adivinhar/hardcodar o nome do provedor
    # ativo a partir do nome da classe.
    NOME_PROVEDOR = "sefaz_direto"

    def __init__(
        self,
        certificado_path: str | None = None,
        certificado_senha: str | None = None,
        ambiente: str | None = None,
        serie: int | None = None,
    ):
        self._certificado_path = certificado_path
        self._certificado_senha = certificado_senha
        self.ambiente = ambiente or settings.sefaz_ambiente
        self.serie = serie or settings.sefaz_serie

    # Lidos de `settings` a cada uso: o provider vive enquanto o servidor
    # estiver ligado, e o certificado pode ser trocado pelo site nesse meio
    # tempo (ver `certificado_service.substituir_certificado`).
    @property
    def certificado_path(self) -> str:
        return self._certificado_path or settings.sefaz_certificado_path

    @property
    def certificado_senha(self) -> str:
        return self._certificado_senha or settings.sefaz_certificado_senha

    def emitir(self, venda: Venda) -> ResultadoFiscal:
        """Emite a nota sem nunca arriscar uma segunda nota pra mesma venda:

        1. a chave é gravada ANTES do envio (`_registrar_envio`), então uma
           queda no meio do caminho ou um duplo clique encontram a venda travada;
        2. se a resposta da Sefaz não vem, consulta pela chave; continuando sem
           saber, a nota fica "processando" até alguém conferir (`consultar`);
        3. se a consulta diz que a nota não existe, a nova tentativa usa o MESMO
           número: se a primeira aparecer atrasada, a Sefaz recusa a segunda por
           duplicidade."""
        referencia = f"nfce-venda-{venda.id}"
        # `numero` só é atribuído depois que a reserva (abaixo) tiver sucesso --
        # continua None se a própria reserva falhar, para que
        # `_registrar_falha_apos_reserva_se_necessario` (Important #3) saiba
        # distinguir "número nunca chegou a ser reservado" (nada a registrar)
        # de "número reservado, mas emissão falhou depois" (precisa registrar).
        numero: int | None = None
        reaproveitado = False
        try:
            # Antes de reservar o número: com o certificado vencido, cada
            # tentativa gastaria um número que depois precisa ser inutilizado.
            certificado_service.verificar_vencimento(self.certificado_path, self.certificado_senha)
            db = SessionLocal()
            try:
                numero = self._numero_de_tentativa_anterior(db, venda.id)
                reaproveitado = numero is not None
                if numero is None:
                    numero = reservar_proximo_numero(db, serie=self.serie)
            finally:
                db.close()

            xml_sem_assinar = xml_builder.montar_nfce_xml(venda, numero=numero, serie=self.serie)
            chave = _chave_do_xml(xml_sem_assinar)
            xml_assinado = assinatura.assinar_xml(xml_sem_assinar, self.certificado_path, self.certificado_senha)
            self._registrar_envio(venda.id, chave, numero)
            try:
                resultado_ws = webservice_client.autorizar(xml_assinado, ambiente=self.ambiente)
            except KeyError:
                raise  # SEFAZ_AMBIENTE inválido: nem chegou a enviar
            except Exception as exc:  # noqa: BLE001 -- pode ter sido depois do envio
                resultado_ws = {"status": "erro", "mensagem": str(exc)}
        except EmissaoEmAndamento:
            if not reaproveitado:
                self._registrar_falha_apos_reserva_se_necessario(numero)
            raise
        except Exception as exc:
            return self._recusada(referencia, str(exc), numero, reaproveitado)

        if resultado_ws["status"] == "autorizado":
            return self._autorizada(venda.id, numero, resultado_ws.get("chave_acesso") or chave, resultado_ws.get("protocolo"))

        mensagem = resultado_ws.get("mensagem") or "Falha desconhecida na emissão"
        duplicada = _CHAVE_NA_MENSAGEM.search(mensagem) if reaproveitado else None
        if duplicada:
            # A primeira tentativa tinha saído: a nota desta venda é aquela.
            chave = duplicada.group(1)
        elif resultado_ws["status"] != "erro":
            return self._recusada(referencia, mensagem, numero, reaproveitado)

        try:
            consulta = webservice_client.consultar_protocolo(chave, ambiente=self.ambiente)
        except Exception:  # noqa: BLE001 -- continua sem saber, tratado abaixo
            consulta = {"status": "erro"}
        if consulta["status"] == "autorizado":
            return self._autorizada(venda.id, numero, chave, consulta.get("protocolo"))
        # "Não encontrada" logo depois do envio não é definitivo: a Sefaz pode
        # ainda estar processando.
        return ResultadoFiscal(
            referencia=referencia,
            status="processando",
            numero=str(numero),
            serie=str(self.serie),
            chave_acesso=chave,
            mensagem_erro=MENSAGEM_SEM_CONFIRMACAO,
        )

    def _autorizada(self, venda_id: int, numero: int, chave: str, protocolo: str | None) -> ResultadoFiscal:
        return ResultadoFiscal(
            referencia=f"{_PREFIXO_REFERENCIA}{venda_id}",
            status="autorizada",
            numero=str(numero),
            serie=str(self.serie),
            chave_acesso=chave,
            protocolo=protocolo,
            # Rota do DANFE local (Task 7) -- este provedor gera o cupom
            # localmente (QR Code próprio), ao contrário do Focus NFe, que
            # populava este campo com um link externo. Sem isso,
            # nota.html nunca mostra o link "Imprimir cupom" (Important #4).
            url_danfe=f"/vendas/{venda_id}/nota/danfe",
        )

    def _recusada(self, referencia: str, mensagem: str, numero: int | None, reaproveitado: bool) -> ResultadoFiscal:
        """A nota não foi emitida. O número fica "queimado" e é registrado pra
        inutilização futura (Important #3), a não ser que venha de uma tentativa
        sem resposta: esse continua preso à venda até ela ter nota."""
        if not reaproveitado:
            self._registrar_falha_apos_reserva_se_necessario(numero)
        return ResultadoFiscal(
            referencia=referencia,
            status="rejeitada",
            numero=str(numero) if reaproveitado else None,
            serie=str(self.serie) if reaproveitado else None,
            mensagem_erro=mensagem,
            pode_emitir_de_novo=True,
        )

    def _numero_de_tentativa_anterior(self, db, venda_id: int) -> int | None:
        nota = db.query(NotaFiscal).filter(NotaFiscal.venda_id == venda_id).first()
        if nota is None or nota.chave_acesso or not nota.numero or nota.serie != str(self.serie):
            return None
        return int(nota.numero)

    def _registrar_envio(self, venda_id: int, chave: str, numero: int) -> None:
        """Grava a chave na nota, só se ela ainda não tiver uma. A condição vai
        no próprio UPDATE: de dois envios simultâneos, só um passa."""
        db = SessionLocal()
        try:
            nota = db.query(NotaFiscal).filter(NotaFiscal.venda_id == venda_id)
            gravou = nota.filter(NotaFiscal.chave_acesso.is_(None)).update(
                {
                    NotaFiscal.chave_acesso: chave,
                    NotaFiscal.numero: str(numero),
                    NotaFiscal.serie: str(self.serie),
                    NotaFiscal.provedor: self.NOME_PROVEDOR,
                    NotaFiscal.referencia: f"{_PREFIXO_REFERENCIA}{venda_id}",
                    NotaFiscal.status: StatusNota.PROCESSANDO,
                    NotaFiscal.mensagem_erro: MENSAGEM_SEM_CONFIRMACAO,
                },
                synchronize_session=False,
            )
            db.commit()
            # Sem linha nenhuma não há o que travar (`emitir_nota` sempre cria).
            if not gravou and nota.first() is not None:
                raise EmissaoEmAndamento("A nota desta venda já está sendo emitida. Espere um pouco e atualize a tela.")
        finally:
            db.close()

    def _registrar_falha_apos_reserva_se_necessario(self, numero: int | None) -> None:
        """Marca `numero` (se um número já havia sido reservado) como
        pendente de inutilização -- ver `numeracao.registrar_falha_apos_reserva`
        e `numeracao.numeros_reservados_nao_emitidos`. Sem isso, todo número
        "queimado" por uma emissão que falhou depois da reserva (erro de
        assinatura, rede, ou rejeição da Sefaz) desaparecia silenciosamente,
        deixando o mecanismo de rastreamento de inutilização (Task 8) inerte
        em produção (Important #3 da revisão final do branch).

        Abre sua própria `Session` (mesmo padrão já usado para
        `reservar_proximo_numero`/`_buscar_nota_por_referencia` acima --
        `FiscalProvider.emitir` não recebe uma `Session` de fora). Qualquer
        falha ao REGISTRAR essa pendência (ex.: erro de banco) é engolida
        aqui de propósito -- é um registro de acompanhamento best-effort, e
        não deve mascarar/sobrescrever o resultado real (autorizada/rejeitada)
        da emissão que `emitir` está retornando.
        """
        if numero is None:
            return
        db = SessionLocal()
        try:
            registrar_falha_apos_reserva(db, serie=self.serie, numero=numero)
        except Exception:
            pass
        finally:
            db.close()

    def consultar(self, referencia: str) -> ResultadoFiscal:
        nota = None
        try:
            nota = _buscar_nota_por_referencia(referencia)
            resultado_ws = webservice_client.consultar_protocolo(nota.chave_acesso, ambiente=self.ambiente)
        except Exception as exc:
            # Não conseguir consultar não muda a situação da nota.
            status_atual = nota.status.value if nota is not None else "rejeitada"
            return ResultadoFiscal(referencia=referencia, status=status_atual, mensagem_erro=str(exc))

        if resultado_ws["status"] == "erro":
            return ResultadoFiscal(
                referencia=referencia,
                status=nota.status.value,
                mensagem_erro=f"Não foi possível conferir agora. {resultado_ws.get('mensagem') or ''}".strip(),
            )
        if resultado_ws["status"] == "nao_encontrado" and nota.status == StatusNota.PROCESSANDO and not nota.protocolo:
            return ResultadoFiscal(
                referencia=referencia,
                status="rejeitada",
                numero=nota.numero,
                serie=nota.serie,
                mensagem_erro=MENSAGEM_NAO_CHEGOU,
                pode_emitir_de_novo=True,
            )

        status = _STATUS_CONSULTA_PARA_RESULTADO.get(resultado_ws["status"])
        if status is None:
            return ResultadoFiscal(
                referencia=referencia,
                status="rejeitada",
                numero=nota.numero,
                serie=nota.serie,
                mensagem_erro=resultado_ws.get("mensagem")
                or f"Falha ao consultar a nota na Sefaz (status={resultado_ws['status']!r})",
            )
        return ResultadoFiscal(
            referencia=referencia,
            status=status,
            numero=nota.numero,
            serie=nota.serie,
            chave_acesso=resultado_ws.get("chave_acesso") or nota.chave_acesso,
            protocolo=resultado_ws.get("protocolo") or nota.protocolo,
            url_danfe=nota.url_danfe or f"/vendas/{nota.venda_id}/nota/danfe",
        )

    def cancelar(self, referencia: str, motivo: str) -> ResultadoFiscal:
        """Cancela a NFC-e na Sefaz (evento 110111): monta o evento, assina com
        o certificado A1 e envia. Só devolve `ResultadoFiscal` quando a Sefaz
        ACEITOU o cancelamento; qualquer outra coisa (justificativa curta demais,
        prazo vencido, erro de rede, rejeição) levanta `ValueError` com o motivo
        -- de propósito, pra o chamador NÃO gravar nada: a nota continua
        "autorizada" no sistema, porque na Sefaz ela continua valendo."""
        nota = _buscar_nota_por_referencia(referencia)
        try:
            evento = evento_cancelamento.montar_evento(
                chave_acesso=nota.chave_acesso,
                protocolo=nota.protocolo,
                justificativa=motivo,
                ambiente=self.ambiente,
            )
            evento_assinado = assinatura.assinar_xml(
                evento, self.certificado_path, self.certificado_senha, nome_elemento="infEvento"
            )
            envio = evento_cancelamento.montar_envio(evento_assinado, webservice_client._gerar_id_lote())
            resultado_ws = webservice_client.cancelar(
                nota.chave_acesso, nota.protocolo, motivo, envio, ambiente=self.ambiente
            )
        except ValueError:
            raise
        except Exception as exc:  # noqa: BLE001 -- nunca deixar erro cru vazar pra tela
            raise ValueError(f"Falha ao cancelar a nota: {exc}") from exc

        if resultado_ws["status"] != "cancelado":
            raise ValueError(
                "A Sefaz não aceitou o cancelamento: "
                f"{resultado_ws.get('mensagem') or 'sem motivo informado'}. A nota continua válida."
            )
        return ResultadoFiscal(
            referencia=referencia,
            status="cancelada",
            numero=nota.numero,
            serie=nota.serie,
            chave_acesso=nota.chave_acesso,
            protocolo=nota.protocolo,
            url_danfe=nota.url_danfe,
            protocolo_cancelamento=resultado_ws.get("protocolo"),
        )
