import re
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse, Response

from app.auth import get_current_user
from app.models.usuario import Usuario
from app.templating import templates

router = APIRouter(prefix="/ajuda")


@router.get("", response_class=HTMLResponse)
def ajuda(request: Request, usuario: Usuario = Depends(get_current_user)):
    return templates.TemplateResponse("ajuda.html", {"request": request, "videos": _VIDEOS})


_PASTA_DOS_VIDEOS = Path(__file__).parent.parent / "static" / "ajuda"

# Nome do arquivo e duração, na ordem em que aparecem na Ajuda.
_VIDEOS = {
    "inicio": "52 segundos",
    "maquininha": "1 minuto e 40",
    "venda": "1 minuto",
    "orcamentos": "44 segundos",
    "imprimir": "40 segundos",
    "cancelar": "1 minuto e 7",
    "erro": "1 minuto e 8",
    "produtos": "1 minuto e 8",
    "clientes": "49 segundos",
    "certificado": "56 segundos",
}


@router.get("/{nome}.mp4")
def video(nome: str, request: Request, usuario: Usuario = Depends(get_current_user)):
    """O `StaticFiles` desta versão não atende pedidos de um pedaço do arquivo
    (cabeçalho Range): sem isso o iPhone não toca o vídeo e não dá pra avançar."""
    if nome not in _VIDEOS:
        raise HTTPException(status_code=404, detail="Vídeo não encontrado")
    conteudo = (_PASTA_DOS_VIDEOS / f"{nome}.mp4").read_bytes()
    cabecalhos = {"Accept-Ranges": "bytes", "Cache-Control": "private, max-age=3600"}
    pedido = re.fullmatch(r"bytes=(\d*)-(\d*)", request.headers.get("range", ""))
    if not pedido or pedido.group(0) == "bytes=-":
        return Response(conteudo, media_type="video/mp4", headers=cabecalhos)

    ultimo = len(conteudo) - 1
    if pedido.group(1):
        inicio, fim = int(pedido.group(1)), min(int(pedido.group(2) or ultimo), ultimo)
    else:  # "bytes=-500": os últimos 500
        inicio, fim = max(0, len(conteudo) - int(pedido.group(2))), ultimo
    if inicio > fim:
        return Response(status_code=416, headers={"Content-Range": f"bytes */{len(conteudo)}"})
    cabecalhos["Content-Range"] = f"bytes {inicio}-{fim}/{len(conteudo)}"
    return Response(conteudo[inicio : fim + 1], status_code=206, media_type="video/mp4", headers=cabecalhos)
