from fastapi import APIRouter, Depends, Request
from fastapi.responses import HTMLResponse

from app.auth import get_current_user
from app.models.usuario import Usuario
from app.templating import templates

router = APIRouter(prefix="/ajuda")


@router.get("", response_class=HTMLResponse)
def ajuda(request: Request, usuario: Usuario = Depends(get_current_user)):
    return templates.TemplateResponse("ajuda.html", {"request": request})
