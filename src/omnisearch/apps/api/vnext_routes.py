from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Request

from omnisearch.services.interact import (
    PageInteractionService,
    PageInteractRequest,
    PageInteractResult,
)
from omnisearch.services.site_map import SiteMapper, SiteMapReport, SiteMapRequest
from omnisearch.services.structured_extract import (
    StructuredExtractionService,
    StructuredExtractRequest,
    StructuredExtractResult,
)

router = APIRouter()


def site_mapper_service(request: Request) -> SiteMapper:
    return request.app.state.site_mapper


SiteMapperDep = Annotated[SiteMapper, Depends(site_mapper_service)]


def structured_extractor_service(request: Request) -> StructuredExtractionService:
    return request.app.state.structured_extractor


StructuredExtractorDep = Annotated[
    StructuredExtractionService, Depends(structured_extractor_service)
]


def interactor_service(request: Request) -> PageInteractionService:
    return request.app.state.interactor


InteractorDep = Annotated[PageInteractionService, Depends(interactor_service)]


@router.post("/v1/map-site", response_model=SiteMapReport)
async def map_site(command: SiteMapRequest, mapper: SiteMapperDep) -> SiteMapReport:
    try:
        return await mapper.map(command)
    except ValueError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error


@router.post("/v1/extract-structured", response_model=StructuredExtractResult)
async def extract_structured(
    command: StructuredExtractRequest,
    extractor: StructuredExtractorDep,
) -> StructuredExtractResult:
    try:
        return await extractor.extract(command)
    except LookupError as error:
        raise HTTPException(status_code=404, detail=str(error)) from error
    except ValueError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error


@router.post("/v1/interact-page", response_model=PageInteractResult)
async def interact_page(
    command: PageInteractRequest,
    interactor: InteractorDep,
) -> PageInteractResult:
    try:
        return await interactor.interact(command)
    except LookupError as error:
        raise HTTPException(status_code=404, detail=str(error)) from error
    except ValueError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error


@router.delete("/v1/interact-page/{session_id}")
async def close_interact_session(
    session_id: str,
    interactor: InteractorDep,
) -> dict[str, object]:
    closed = await interactor.close(session_id)
    if not closed:
        raise HTTPException(status_code=404, detail="interact session not found")
    return {"session_id": session_id, "closed": True}
