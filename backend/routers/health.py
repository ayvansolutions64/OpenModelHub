from fastapi import APIRouter, Request

router = APIRouter(tags=["Health"])


@router.get("/health")
async def health(request: Request):
    return {
        "status": "ok",
        "service": "OpenModelHub API",
        "version": request.app.version,
    }
