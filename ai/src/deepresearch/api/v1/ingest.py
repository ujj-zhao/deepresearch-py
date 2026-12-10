from fastapi import APIRouter

from deepresearch.service import knowledge as kb
from deepresearch.service.schemas import IngestRequest, IngestResponse

router = APIRouter(prefix="/ingest", tags=["knowledge"])


@router.post("", response_model=IngestResponse)
async def ingest(body: IngestRequest) -> IngestResponse:
    n = await kb.ingest_text(body.text, body.source)
    return IngestResponse(chunks=n, source=body.source)
