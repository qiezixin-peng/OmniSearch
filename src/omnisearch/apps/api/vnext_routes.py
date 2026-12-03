from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Request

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


@router.post("/v1/map-site", response_model=SiteMapReport)
async def map_site(command: SiteMapRequest, mapper: SiteMapperDep) -> SiteMapReport:
    return await mapper.map(command)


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
