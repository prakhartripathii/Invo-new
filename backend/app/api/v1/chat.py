"""Chat endpoints — natural-language search + downloads."""
from io import BytesIO

from fastapi import APIRouter, HTTPException
from fastapi.responses import StreamingResponse

from app.api.deps import CurrentUser, DBSession
from app.schemas.chat import ChatQuery, ChatResponse
from app.services.chat_service import build_pdf, build_xlsx, cache, run_query

router = APIRouter(prefix="/chat", tags=["chat"])


@router.post("/query", response_model=ChatResponse)
def chat_query(
    payload: ChatQuery,
    db: DBSession,
    _user: CurrentUser,
) -> ChatResponse:
    """Run a natural-language query against invoices / assets / line items."""
    return run_query(payload.prompt, db)


@router.get("/download/{result_id}.xlsx")
def download_xlsx(
    result_id: str,
    _user: CurrentUser,
):
    cached = cache.get(result_id)
    if not cached:
        raise HTTPException(
            status_code=404,
            detail="Result expired. Please re-run the query.",
        )
    blob = build_xlsx(
        cached["columns"], cached["rows"],
        title=cached.get("summary", "Results")[:31],
    )
    return StreamingResponse(
        BytesIO(blob),
        media_type=(
            "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
        ),
        headers={
            "Content-Disposition": f'attachment; filename="chat_{result_id[:8]}.xlsx"',
        },
    )


@router.get("/download/{result_id}.pdf")
def download_pdf(
    result_id: str,
    _user: CurrentUser,
):
    cached = cache.get(result_id)
    if not cached:
        raise HTTPException(
            status_code=404,
            detail="Result expired. Please re-run the query.",
        )
    blob = build_pdf(
        cached["columns"], cached["rows"],
        title=cached.get("summary", "Search Results"),
        subtitle=f"Prompt: {cached.get('prompt', '')[:200]}",
    )
    return StreamingResponse(
        BytesIO(blob),
        media_type="application/pdf",
        headers={
            "Content-Disposition": f'attachment; filename="chat_{result_id[:8]}.pdf"',
        },
    )
