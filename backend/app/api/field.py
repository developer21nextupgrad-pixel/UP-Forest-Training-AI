"""Field Officer AI assistant endpoints."""



from __future__ import annotations


import asyncio
import logging
import uuid

from datetime import datetime, timezone

from uuid import UUID

import os

from pathlib import Path



from fastapi import APIRouter, Depends, HTTPException, status, UploadFile, File,Form
from fastapi.responses import FileResponse

from sqlalchemy import or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession



from app.api.dependencies import require_field_officer

from app.core.config import Settings, SettingsDep, get_settings
from app.core.evidence_storage import (
    EvidenceStorageError,
    prepare_evidence_storage,
    resolve_evidence_storage_path,
)

from app.db.session import get_db_session

from app.models.domain import Evidence

from app.models.domain import *

from app.models import (

    DailyDiary,

    FieldPatrolReport,

    IncidentReport,

    User,

    OffenceSeizureReport

)

from app.schemas.field_forms import (

    PatrolReportExtractRequest,

    PatrolReportExtractResponse,

    PatrolReportSaveRequest,

    PatrolReportSaveResponse,

    PatrolReportDraftItem,

    PatrolReportDraftListResponse,

    PatrolReportSubmitResponse,

    DailyDiaryFields,

    DailyDiaryItem,

    DailyDiaryListResponse,

    DailyDiarySaveRequest,

    DailyDiarySaveResponse,

    DailyDiarySubmitResponse,

    IncidentReportItem,

    IncidentReportSubmitResponse,

    IncidentReportListResponse,

    IncidentReportExtractRequest,

    IncidentReportExtractResponse,

    IncidentReportSaveRequest,

    IncidentReportSaveResponse,

    OffenceSeizureReportExtractRequest,

    OffenceSeizureReportExtractResponse,

    OffenceSeizureReportCreate,

    OffenceSeizureReportUpdate,

    OffenceSeizureReportResponse,
    OffenceSeizureReportSaveResponse,

    OffenceSeizureReportListItem,

    OffenceSeizureReportSubmitResponse,

)

from app.schemas.response import RagChatRequest, RagChatResponse

from app.services.content_intelligence import detect_language

from app.services.field_forms import FieldFormExtractionService

from app.services.rag_context import build_context

from app.services.rag_llm import MistralLLMProvider

from app.services.rag_prompts import FIELD_OFFICER_SYSTEM_PROMPT

from app.services.rag_service import RAGService, _extract_json

from app.services.rag_schemas import TutorGeneration

from app.services.species_identification import (

    SpeciesIdentificationService,

)

from app.services.field_forms import (

    extract_offence_seizure_report,

)





logger = logging.getLogger(__name__)

router = APIRouter(prefix="/field", tags=["field"])


def _resolve_evidence_path(storage_key: str, settings: Settings) -> Path:
    try:
        return resolve_evidence_storage_path(storage_key, settings)
    except EvidenceStorageError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Evidence file is not available.",
        ) from exc


async def _cleanup_deleted_evidence_file(
    *,
    evidence_id: UUID,
    storage_key: str,
    storage_path: Path,
    settings: Settings,
    session: AsyncSession,
) -> tuple[bool, bool]:
    try:
        active_storage_keys = await session.scalars(select(Evidence.storage_key))
        for active_storage_key in active_storage_keys:
            if active_storage_key == storage_key:
                logger.warning(
                    "Retaining evidence file referenced by an active record: "
                    "evidence_id=%s storage_key=%s",
                    evidence_id,
                    storage_key,
                )
                return False, True
            try:
                active_path = resolve_evidence_storage_path(
                    active_storage_key,
                    settings,
                )
            except EvidenceStorageError:
                logger.exception(
                    "Cannot safely verify active evidence path; retaining file: "
                    "evidence_id=%s storage_key=%s active_storage_key=%s",
                    evidence_id,
                    storage_key,
                    active_storage_key,
                )
                return False, True
            if active_path == storage_path:
                logger.warning(
                    "Retaining evidence file referenced by another active record: "
                    "evidence_id=%s storage_key=%s active_storage_key=%s",
                    evidence_id,
                    storage_key,
                    active_storage_key,
                )
                return False, True
    except Exception:
        logger.exception(
            "Unable to verify evidence file references; cleanup deferred: "
            "evidence_id=%s storage_key=%s",
            evidence_id,
            storage_key,
        )
        return True, False

    for attempt in range(1, 4):
        try:
            storage_path.unlink()
            return False, False
        except FileNotFoundError:
            return False, False
        except OSError:
            logger.exception(
                "Failed to delete evidence file: evidence_id=%s storage_key=%s "
                "attempt=%s",
                evidence_id,
                storage_key,
                attempt,
            )
            if attempt < 3:
                await asyncio.sleep(0.05 * attempt)
    return True, False


async def _reject_deleted_report_operation(
    *,
    session: AsyncSession,
    officer_id: UUID,
    report_type: str,
    report_id: UUID | None = None,
    client_operation_id: str | None = None,
) -> None:
    identifiers = []
    if report_id is not None:
        identifiers.append(FieldReportDeletionTombstone.report_id == report_id)
    if client_operation_id:
        identifiers.append(
            FieldReportDeletionTombstone.client_operation_id == client_operation_id
        )
    if not identifiers:
        return
    result = await session.execute(
        select(FieldReportDeletionTombstone.id).where(
            FieldReportDeletionTombstone.officer_id == officer_id,
            FieldReportDeletionTombstone.report_type == report_type,
            or_(*identifiers),
        ).limit(1)
    )
    if result.scalar_one_or_none() is not None:
        raise HTTPException(
            status_code=status.HTTP_410_GONE,
            detail="This report was deleted and cannot be restored by a stale operation.",
        )





def _language_name(language_code: str) -> str:

    """Return a clear language name for the LLM prompt."""



    normalized = (language_code or "").lower().strip()



    if normalized.startswith("hi"):

        return "Hindi"



    return "English"





def _not_found_message(language_code: str) -> str:

    """Return a language-matched message when retrieval has no answer."""



    if _language_name(language_code) == "Hindi":

        return (

            "मुझे उपलब्ध Field Officer knowledge base में "

            "इस प्रश्न की पर्याप्त जानकारी नहीं मिली।"

        )



    return (

        "I couldn't find this information in the available "

        "Field Officer knowledge base."

    )





def _insufficient_context_message(language_code: str) -> str:

    """Return a language-matched message when context is insufficient."""



    if _language_name(language_code) == "Hindi":

        return (

            "उपलब्ध Field Officer knowledge base में इस प्रश्न का "

            "उत्तर देने के लिए पर्याप्त जानकारी नहीं है।"

        )



    return (

        "I couldn't find enough information in the available "

        "Field Officer knowledge base."

    )





def _generation_failed_message(language_code: str) -> str:

    """Return a language-matched generation failure message."""



    if _language_name(language_code) == "Hindi":

        return (

            "उपलब्ध Field Officer documents से grounded उत्तर "

            "तैयार नहीं किया जा सका।"

        )



    return (

        "I couldn't generate a grounded answer from the "

        "available Field Officer documents."

    )





@router.post(

    "/forms/patrol/extract",

    response_model=PatrolReportExtractResponse,

)

async def extract_patrol_report(

    payload: PatrolReportExtractRequest,

    _: User = Depends(require_field_officer),

) -> PatrolReportExtractResponse:

    """

    Extract structured patrol-report fields from an officer's

    natural-language description.



    This endpoint does not save anything to the database.

    It only performs AI extraction and validation.

    """



    try:

        service = FieldFormExtractionService()



        fields, confidence = await service.extract_patrol_report(

            payload.text

        )



        field_data = fields.model_dump(mode="json")



        field_names = [

            "patrol_date",

            "beat",

            "range_name",

            "division",

            "start_time",

            "end_time",

            "location",

            "purpose",

            "observations",

            "wildlife_sighting",

            "illegal_activity",

            "action_taken",

            "incident_details",

            "additional_remarks",

        ]



        missing_fields = [

            field_name

            for field_name in field_names

            if field_data.get(field_name) in (None, "", [])

        ]



        return PatrolReportExtractResponse(

            success=True,

            form_type="PATROL_REPORT",

            fields=fields,

            missing_fields=missing_fields,

            source_text=payload.text,

            confidence=confidence,

            message="Patrol report fields extracted successfully.",

        )



    except ValueError as exc:

        logger.warning(

            "Patrol report extraction validation failed: %s",

            exc,

        )



        raise HTTPException(

            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,

            detail=str(exc),

        ) from exc



    except Exception:

        logger.exception(

            "Unexpected patrol report extraction error."

        )



        raise HTTPException(

            status_code=status.HTTP_502_BAD_GATEWAY,

            detail="Unable to extract patrol report fields.",

        )



@router.post(

    "/forms/incident/extract",

    response_model=IncidentReportExtractResponse,

)

async def extract_incident_report(

    payload: IncidentReportExtractRequest,

    _: User = Depends(require_field_officer),

) -> IncidentReportExtractResponse:

    """

    Extract structured incident-report fields from an officer's

    natural-language description.



    This endpoint does not save anything to the database.

    It only performs AI extraction and validation.

    """



    try:

        service = FieldFormExtractionService()



        fields, confidence = await service.extract_incident_report(

            payload.text

        )



        field_data = fields.model_dump(mode="json")



        field_names = [

            "incident_date",

            "incident_time",

            "division",

            "range_name",

            "beat",

            "location",

            "incident_type",

            "reported_by",

            "persons_involved",

            "wildlife_involved",

            "incident_description",

            "immediate_action_taken",

            "authorities_informed",

            "injury_or_damage",

            "evidence_details",

            "additional_remarks",

        ]



        missing_fields = [

            field_name

            for field_name in field_names

            if field_data.get(field_name) in (None, "", [])

        ]



        return IncidentReportExtractResponse(

            success=True,

            form_type="INCIDENT_REPORT",

            fields=fields,

            missing_fields=missing_fields,

            source_text=payload.text,

            confidence=confidence,

        )



    except ValueError as exc:

        raise HTTPException(

            status_code=422,

            detail=str(exc),

        ) from exc



    except Exception:

        logger.exception(

            "Incident report extraction failed."

        )

        raise HTTPException(

            status_code=500,

            detail="Unable to extract incident report.",

        )        

@router.post("/forms/daily-diary/extract")
async def extract_daily_diary(
    payload: PatrolReportExtractRequest,
    _: User = Depends(require_field_officer),
):
    """Extract Daily Diary fields without saving to the database."""

    try:
        service = FieldFormExtractionService()
        fields = await service.extract_daily_diary(payload.text)
        return {
            "success": True,
            "fields": fields,
        }
    except ValueError as exc:
        raise HTTPException(
            status_code=422,
            detail=str(exc),
        ) from exc
    except Exception:
        logger.exception("Daily Diary extraction failed.")
        raise HTTPException(
            status_code=502,
            detail="Unable to extract Daily Diary fields.",
        )

@router.post(

    "/forms/offence-seizure/extract",

    response_model=OffenceSeizureReportExtractResponse,

)

async def extract_offence_seizure(

    payload: OffenceSeizureReportExtractRequest,

    settings: SettingsDep,

    _: User = Depends(require_field_officer),

) -> OffenceSeizureReportExtractResponse:

    """Extract an Offence & Seizure Report from natural language."""



    if not payload.text.strip():

        raise HTTPException(

            status_code=status.HTTP_400_BAD_REQUEST,

            detail="Report text cannot be empty.",

        )



    try:

        fields = await extract_offence_seizure_report(

            payload.text.strip(),

            settings,

        )

    except Exception:

        logger.exception(

            "Offence & Seizure Report extraction failed"

        )

        raise HTTPException(

            status_code=status.HTTP_502_BAD_GATEWAY,

            detail="Unable to extract Offence & Seizure Report.",

        )



    return OffenceSeizureReportExtractResponse(

        success=True,

        fields=fields,

    )



@router.post("/species/identify")

async def identify_species(

    image: UploadFile = File(...),

    _: User = Depends(require_field_officer),

    session: AsyncSession = Depends(get_db_session),

):

    """

    Identify a wildlife or plant species from an uploaded image.

    """



    if not image.content_type:

        raise HTTPException(

            status_code=status.HTTP_400_BAD_REQUEST,

            detail="Image content type is missing.",

        )



    allowed_types = {

        "image/jpeg",

        "image/png",

        "image/webp",

    }



    if image.content_type not in allowed_types:

        raise HTTPException(

            status_code=status.HTTP_400_BAD_REQUEST,

            detail="Only JPEG, PNG, and WebP images are supported.",

        )



    try:

        # ---------------------------------------------------------

        # Read uploaded image

        # ---------------------------------------------------------



        image_bytes = await image.read()



        service = SpeciesIdentificationService()



        result = await service.identify(

            image_bytes=image_bytes,

            filename=image.filename,

        )



        # ---------------------------------------------------------

        # Extract species information

        # ---------------------------------------------------------



        species_name = (

            result.get("scientific_name")

            or result.get("common_name")

            or result.get("local_name")

        )



        rag_results = []



        # ---------------------------------------------------------

        # Species-specific RAG retrieval

        # ---------------------------------------------------------



        if species_name:

            common_name = (

                result.get("common_name") or ""

            ).strip()



            local_name = (

                result.get("local_name") or ""

            ).strip()



            scientific_name = (

                result.get("scientific_name") or ""

            ).strip()



            rag_query = " ".join(

                part

                for part in [

                    common_name,

                    local_name,

                    scientific_name,

                    "wildlife habitat identification protection conservation",

                ]

                if part

            )



            rag_results = await RAGService(

                session,

                get_settings(),

            ).retrieve(

                rag_query,

                {

                    "query_language": "en",

                },

            )



        # ---------------------------------------------------------

        # Species-specific relevance filtering

        # ---------------------------------------------------------



        common_name_lower = (

            result.get("common_name") or ""

        ).strip().lower()



        local_name_lower = (

            result.get("local_name") or ""

        ).strip().lower()



        scientific_name_lower = (

            result.get("scientific_name") or ""

        ).strip().lower()



        species_keywords = set()



        for value in [

            common_name_lower,

            local_name_lower,

            scientific_name_lower,

        ]:

            if value:

                species_keywords.update(

                    token

                    for token in value.replace("-", " ").split()

                    if len(token) >= 3

                )



        # ---------------------------------------------------------

# Species-specific relevance filtering

# ---------------------------------------------------------



        common_name_lower = (

            result.get("common_name") or ""

        ).strip().lower()



        local_name_lower = (

            result.get("local_name") or ""

        ).strip().lower()



        scientific_name_lower = (

            result.get("scientific_name") or ""

        ).strip().lower()



        species_keywords = set()



        for value in [

            common_name_lower,

            local_name_lower,

            scientific_name_lower,

        ]:

            if value:

                species_keywords.update(

                    token

                    for token in value.replace("-", " ").split()

                    if len(token) >= 3

                )



        filtered_rag_results = []



        for item in rag_results:

            text = (item.text or "").lower()

            score = item.relevance_score or 0.0



            species_match = any(

                keyword in text

                for keyword in species_keywords

            )



            # -----------------------------------------------------

            # Strong semantic result

            # -----------------------------------------------------

            #

            # High score can be useful even if exact species name

            # is not present because the vector search may understand

            # related wildlife/legal/conservation content.

            #

            if score >= 0.70:

                filtered_rag_results.append(item)

                continue



            # -----------------------------------------------------

            # Medium relevance

            # -----------------------------------------------------

            #

            # Medium-score results MUST contain an actual species

            # keyword. Generic words like "forest", "animal",

            # "wildlife", etc. are not enough.

            #

            if score >= 0.45 and species_match:

                filtered_rag_results.append(item)

                continue



            # -----------------------------------------------------

            # Low relevance

            # -----------------------------------------------------

            #

            # Anything below 0.45 is discarded.

            #

            continue





        # ---------------------------------------------------------

        # Remove duplicate chunks

        # ---------------------------------------------------------



        unique_results = []

        seen_chunks = set()



        for item in filtered_rag_results:

            if item.chunk_id in seen_chunks:

                continue



            seen_chunks.add(item.chunk_id)

            unique_results.append(item)



        # Keep only the best 5 results

        filtered_rag_results = unique_results[:5]



        # ---------------------------------------------------------

        # Remove duplicate chunks

        # ---------------------------------------------------------



        unique_results = []

        seen_chunks = set()



        for item in filtered_rag_results:

            if item.chunk_id in seen_chunks:

                continue



            seen_chunks.add(item.chunk_id)

            unique_results.append(item)



        # Keep best 5 results

        filtered_rag_results = unique_results[:5]



        # ---------------------------------------------------------

        # Confidence handling

        # ---------------------------------------------------------



        confidence = result.get("confidence")



        if confidence is not None:

            if confidence < 0.50:

                result["identification_status"] = "uncertain"



            elif confidence < 0.80:

                result["identification_status"] = "uncertain"



        # ---------------------------------------------------------

        # Final response

        # ---------------------------------------------------------



        return {

            "success": True,

            "result": result,

            "forest_knowledge": [

                {

                    "chunk_id": item.chunk_id,

                    "document_id": item.document_id,

                    "text": item.text,

                    "score": item.relevance_score,

                    "source_reference": item.source_reference,

                    "book_title": item.book_title,

                    "section_title": item.section_title,

                    "chapter_title": item.chapter_title,

                    "page_number": item.page_number,

                    "page_end": item.page_end,

                }

                for item in filtered_rag_results

            ],

        }



    except ValueError as exc:

        raise HTTPException(

            status_code=status.HTTP_400_BAD_REQUEST,

            detail=str(exc),

        ) from exc



    except Exception:

        logger.exception(

            "Species identification failed for file %s",

            image.filename,

        )



        raise HTTPException(

            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,

            detail="Unable to identify species from the image.",

        )



    except ValueError as exc:

        raise HTTPException(

            status_code=status.HTTP_400_BAD_REQUEST,

            detail=str(exc),

        ) from exc



    except Exception:

        logger.exception(

            "Species identification failed for file %s",

            image.filename,

        )



        raise HTTPException(

            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,

            detail="Unable to identify species from the image.",

        )





async def _validate_patrol_wildlife_evidence(
    payload: PatrolReportSaveRequest,
    report_id: UUID,
    user: User,
    session: AsyncSession,
) -> None:
    evidence_ids = {
        photo.evidence_id
        for sighting in payload.wildlife_sightings
        for photo in sighting.photos
        if photo.evidence_id is not None
    }
    if not evidence_ids:
        return
    result = await session.execute(
        select(Evidence.id).where(
            Evidence.id.in_(evidence_ids),
            Evidence.report_type == "PATROL",
            Evidence.report_id == report_id,
            Evidence.officer_id == user.id,
        )
    )
    if set(result.scalars().all()) != evidence_ids:
        raise HTTPException(
            status_code=400,
            detail="A wildlife photo is not associated with this Patrol Report.",
        )


@router.post(

    "/forms/patrol",

    response_model=PatrolReportSaveResponse,

)

async def save_patrol_report_draft(

    payload: PatrolReportSaveRequest,

    user: User = Depends(require_field_officer),

    session: AsyncSession = Depends(get_db_session),

) -> PatrolReportSaveResponse:

    """

    Save an editable Field Officer patrol report as a draft.

    """

    def apply_payload(report: FieldPatrolReport) -> None:
        for field_name in (
            "patrol_date", "beat", "range_name", "division", "start_time", "end_time",
            "location", "team_members", "purpose", "observations", "wildlife_sighting",
            "wildlife_sightings",
            "illegal_activity", "action_taken", "incident_details", "additional_remarks",
            "source_text", "ai_confidence",
        ):
            value = getattr(payload, field_name)
            if field_name == "wildlife_sightings":
                value = [sighting.model_dump(mode="json") for sighting in value]
            setattr(report, field_name, value)

    await _reject_deleted_report_operation(
        session=session,
        officer_id=user.id,
        report_type="PATROL",
        client_operation_id=payload.client_operation_id,
    )
    if payload.client_operation_id:
        existing = await session.execute(
            select(FieldPatrolReport).where(
                FieldPatrolReport.officer_id == user.id,
                FieldPatrolReport.client_operation_id == payload.client_operation_id,
            )
        )
        report = existing.scalar_one_or_none()
        if report is not None:
            if report.status == "DRAFT":
                await _validate_patrol_wildlife_evidence(payload, report.id, user, session)
                apply_payload(report)
                await session.commit()
            return PatrolReportSaveResponse(
                success=True,
                report_id=str(report.id),
                form_type="PATROL_REPORT",
                status=report.status,
                message="Patrol report draft saved successfully.",
            )

    report = FieldPatrolReport(

        officer_id=user.id,

        status="DRAFT",
        client_operation_id=payload.client_operation_id,

    )

    apply_payload(report)



    session.add(report)



    try:

        await session.commit()

        await session.refresh(report)



    except IntegrityError:
        await session.rollback()
        if payload.client_operation_id:
            existing = await session.execute(
                select(FieldPatrolReport).where(
                    FieldPatrolReport.officer_id == user.id,
                    FieldPatrolReport.client_operation_id == payload.client_operation_id,
                )
            )
            report = existing.scalar_one_or_none()
            if report is not None:
                return PatrolReportSaveResponse(
                    success=True,
                    report_id=str(report.id),
                    form_type="PATROL_REPORT",
                    status=report.status,
                    message="Patrol report draft saved successfully.",
                )
        logger.exception("Failed idempotent patrol report create for officer %s", user.id)
        raise HTTPException(status_code=500, detail="Unable to save patrol report draft.")
    except Exception:

        await session.rollback()



        logger.exception(

            "Failed to save patrol report draft for officer %s",

            user.id,

        )



        raise HTTPException(

            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,

            detail="Unable to save patrol report draft.",

        )



    return PatrolReportSaveResponse(

        success=True,

        report_id=str(report.id),

        form_type="PATROL_REPORT",

        status=report.status,

        message="Patrol report draft saved successfully.",

    )



@router.post(

    "/forms/incident",

    response_model=IncidentReportSaveResponse,

)

async def save_incident_report_draft(

    payload: IncidentReportSaveRequest,

    user: User = Depends(require_field_officer),

    session: AsyncSession = Depends(get_db_session),

) -> IncidentReportSaveResponse:

    """

    Save an editable Field Officer incident report as a draft.

    """

    def apply_payload(report: IncidentReport) -> None:
        for field_name in (
            "incident_date", "incident_time", "division", "range_name", "beat", "location",
            "incident_type", "reported_by", "persons_involved", "wildlife_involved",
            "incident_description", "immediate_action_taken", "authorities_informed",
            "injury_or_damage", "evidence_details", "additional_remarks", "source_text",
        ):
            setattr(report, field_name, getattr(payload, field_name))

    await _reject_deleted_report_operation(
        session=session,
        officer_id=user.id,
        report_type="INCIDENT",
        client_operation_id=payload.client_operation_id,
    )
    if payload.client_operation_id:
        existing = await session.execute(
            select(IncidentReport).where(
                IncidentReport.officer_id == user.id,
                IncidentReport.client_operation_id == payload.client_operation_id,
            )
        )
        report = existing.scalar_one_or_none()
        if report is not None:
            if report.status == "DRAFT":
                apply_payload(report)
                await session.commit()
            return IncidentReportSaveResponse(
                success=True,
                incident_id=str(report.id),
                form_type="INCIDENT_REPORT",
                status=report.status,
                message="Incident report draft saved successfully.",
            )

    report = IncidentReport(

        officer_id=user.id,

        status="DRAFT",
        client_operation_id=payload.client_operation_id,

    )

    apply_payload(report)



    session.add(report)



    try:

        await session.commit()

        await session.refresh(report)



    except IntegrityError:
        await session.rollback()
        if payload.client_operation_id:
            existing = await session.execute(
                select(IncidentReport).where(
                    IncidentReport.officer_id == user.id,
                    IncidentReport.client_operation_id == payload.client_operation_id,
                )
            )
            report = existing.scalar_one_or_none()
            if report is not None:
                return IncidentReportSaveResponse(
                    success=True,
                    incident_id=str(report.id),
                    form_type="INCIDENT_REPORT",
                    status=report.status,
                    message="Incident report draft saved successfully.",
                )
        logger.exception("Failed idempotent incident report create for officer %s", user.id)
        raise HTTPException(status_code=500, detail="Unable to save incident report draft.")
    except Exception:

        await session.rollback()



        logger.exception(

            "Failed to save incident report draft for officer %s",

            user.id,

        )



        raise HTTPException(

            status_code=500,

            detail="Unable to save incident report draft.",

        )



    return IncidentReportSaveResponse(

        success=True,

        incident_id=str(report.id),

        form_type="INCIDENT_REPORT",

        status=report.status,

        message="Incident report draft saved successfully.",

    )



@router.post(

    "/forms/offence-seizure",

    response_model=OffenceSeizureReportSaveResponse,

)

async def save_offence_seizure_report_draft(

    payload: OffenceSeizureReportCreate,

    user: User = Depends(require_field_officer),

    session: AsyncSession = Depends(get_db_session),

) -> OffenceSeizureReportSaveResponse:

    """

    Save an editable Field Officer Offence & Seizure Report as a draft.

    """



    fields = payload.fields

    def apply_fields(report: OffenceSeizureReport) -> None:
        for field_name in (
            "offence_date", "offence_time", "division", "range_name", "beat", "location",
            "offence_type", "applicable_law", "applicable_section", "persons_involved",
            "seized_material", "seizure_location", "seizure_date", "seizure_time",
            "vehicle_details", "vehicle_registration_number", "evidence_details", "witnesses",
            "action_taken", "authorities_informed", "case_reference_number", "fir_number",
            "incident_reference_id", "description", "additional_remarks", "ai_confidence",
        ):
            setattr(report, field_name, getattr(fields, field_name))

    await _reject_deleted_report_operation(
        session=session,
        officer_id=user.id,
        report_type="OFFENCE_SEIZURE",
        client_operation_id=payload.client_operation_id,
    )
    if payload.client_operation_id:
        existing = await session.execute(
            select(OffenceSeizureReport).where(
                OffenceSeizureReport.officer_id == user.id,
                OffenceSeizureReport.client_operation_id == payload.client_operation_id,
            )
        )
        report = existing.scalar_one_or_none()
        if report is not None:
            if report.status == "DRAFT":
                apply_fields(report)
                await session.commit()
            return OffenceSeizureReportSaveResponse(
                success=True,
                report_id=str(report.id),
                form_type="OFFENCE_SEIZURE",
                status=report.status,
                message="Offence & Seizure Report draft saved successfully.",
            )

    report = OffenceSeizureReport(

        officer_id=user.id,

        status="DRAFT",
        client_operation_id=payload.client_operation_id,

    )

    apply_fields(report)



    session.add(report)



    try:

        await session.commit()

        await session.refresh(report)



    except IntegrityError:
        await session.rollback()
        if payload.client_operation_id:
            existing = await session.execute(
                select(OffenceSeizureReport).where(
                    OffenceSeizureReport.officer_id == user.id,
                    OffenceSeizureReport.client_operation_id == payload.client_operation_id,
                )
            )
            report = existing.scalar_one_or_none()
            if report is not None:
                return OffenceSeizureReportSaveResponse(
                    success=True,
                    report_id=str(report.id),
                    form_type="OFFENCE_SEIZURE",
                    status=report.status,
                    message="Offence & Seizure Report draft saved successfully.",
                )
        logger.exception("Failed idempotent offence report create for officer %s", user.id)
        raise HTTPException(status_code=500, detail="Unable to save Offence & Seizure Report draft.")
    except Exception:

        await session.rollback()



        logger.exception(

            "Failed to save Offence & Seizure Report draft for officer %s",

            user.id,

        )



        raise HTTPException(

            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,

            detail="Unable to save Offence & Seizure Report draft.",

        )



    return {
        "success": True,
        "report_id": str(report.id),
        "form_type": "OFFENCE_SEIZURE",
        "status": report.status,
        "message": "Offence & Seizure Report draft saved successfully.",
    }



@router.get("/forms/offence-seizure")
async def list_offence_seizure_reports(
    user: User = Depends(require_field_officer),
    session: AsyncSession = Depends(get_db_session),
) -> dict[str, object]:
    result = await session.execute(
        select(OffenceSeizureReport)
        .where(OffenceSeizureReport.officer_id == user.id)
        .order_by(OffenceSeizureReport.created_at.desc())
    )
    reports = result.scalars().all()
    return {
        "success": True,
        "reports": [
            {
                "report_id": str(report.id),
                "status": report.status,
                "offence_date": report.offence_date,
                "offence_type": report.offence_type,
                "beat": report.beat,
                "location": report.location,
                "updated_at": report.updated_at.isoformat() if report.updated_at else None,
                "submitted_at": report.submitted_at.isoformat() if report.submitted_at else None,
            }
            for report in reports
        ],
        "total": len(reports),
    }


@router.get(
    "/forms/incident",

    response_model=IncidentReportListResponse,

)

async def list_incident_reports(

    user: User = Depends(require_field_officer),

    session: AsyncSession = Depends(get_db_session),

) -> IncidentReportListResponse:

    """

    Return all incident reports created by the logged-in Field Officer.

    """



    result = await session.execute(

        select(IncidentReport)

        .where(IncidentReport.officer_id == user.id)

        .order_by(IncidentReport.created_at.desc())

    )



    reports = result.scalars().all()



    items = [

        IncidentReportItem(

            incident_id=str(report.id),

            form_type="INCIDENT_REPORT",

            status=report.status,

            review_status=report.review_status,

            review_comment=report.review_comment,

            reviewed_by=(

                str(report.reviewed_by)

                if report.reviewed_by

                else None

            ),

            reviewed_at=(

                report.reviewed_at.isoformat()

                if report.reviewed_at

                else None

            ),

            incident_date=report.incident_date,

            incident_time=report.incident_time,

            division=report.division,

            range_name=report.range_name,

            beat=report.beat,

            location=report.location,

            incident_type=report.incident_type,

            reported_by=report.reported_by,

            persons_involved=report.persons_involved or [],

            wildlife_involved=report.wildlife_involved,

            incident_description=report.incident_description,

            immediate_action_taken=report.immediate_action_taken,

            authorities_informed=report.authorities_informed,

            injury_or_damage=report.injury_or_damage,

            evidence_details=report.evidence_details,

            additional_remarks=report.additional_remarks,

            source_text=report.source_text,

            created_at=(

                report.created_at.isoformat()

                if report.created_at

                else None

            ),

            updated_at=(

                report.updated_at.isoformat()

                if report.updated_at

                else None

            ),

            submitted_at=(

                report.submitted_at.isoformat()

                if report.submitted_at

                else None

            ),

        )

        for report in reports

    ]



    return IncidentReportListResponse(

        success=True,

        incidents=items,

        total=len(items),

    )



@router.put(

    "/forms/incident/{incident_id}",

    response_model=IncidentReportSaveResponse,

)

async def update_incident_report_draft(

    incident_id: UUID,

    payload: IncidentReportSaveRequest,

    user: User = Depends(require_field_officer),

    session: AsyncSession = Depends(get_db_session),

) -> IncidentReportSaveResponse:

    """

    Update an existing Incident Report draft owned by the logged-in

    Field Officer.

    """



    report = await session.get(IncidentReport, incident_id)



    if not report:
        await _reject_deleted_report_operation(
            session=session,
            officer_id=user.id,
            report_type="INCIDENT",
            report_id=incident_id,
            client_operation_id=payload.client_operation_id,
        )
        if payload.client_operation_id:
            result = await session.execute(
                select(IncidentReport).where(
                    IncidentReport.officer_id == user.id,
                    IncidentReport.client_operation_id == payload.client_operation_id,
                )
            )
            report = result.scalar_one_or_none()

    if not report:
        raise HTTPException(

            status_code=404,

            detail="Incident report not found.",

        )



    if report.officer_id != user.id:

        raise HTTPException(

            status_code=403,

            detail="You are not allowed to update this incident report.",

        )



    if report.status != "DRAFT":

        raise HTTPException(

            status_code=400,

            detail="Only draft incident reports can be updated.",

        )



    report.incident_date = payload.incident_date

    report.incident_time = payload.incident_time

    report.division = payload.division

    report.range_name = payload.range_name

    report.beat = payload.beat

    report.location = payload.location

    report.incident_type = payload.incident_type

    report.reported_by = payload.reported_by

    report.persons_involved = payload.persons_involved

    report.wildlife_involved = payload.wildlife_involved

    report.incident_description = payload.incident_description

    report.immediate_action_taken = payload.immediate_action_taken

    report.authorities_informed = payload.authorities_informed

    report.injury_or_damage = payload.injury_or_damage

    report.evidence_details = payload.evidence_details

    report.additional_remarks = payload.additional_remarks

    report.source_text = payload.source_text



    try:

        await session.commit()

        await session.refresh(report)



    except Exception:

        await session.rollback()



        logger.exception(

            "Failed to update incident report %s for officer %s",

            incident_id,

            user.id,

        )



        raise HTTPException(

            status_code=500,

            detail="Unable to update incident report draft.",

        )



    return IncidentReportSaveResponse(

        success=True,

        incident_id=str(report.id),

        form_type="INCIDENT_REPORT",

        status=report.status,

        message="Incident report draft updated successfully.",

    )



@router.put(

    "/forms/offence-seizure/{report_id}",

    response_model=OffenceSeizureReportSaveResponse

)

async def update_offence_seizure_report_draft(

    report_id: UUID,

    payload: OffenceSeizureReportUpdate,

    user: User = Depends(require_field_officer),

    session: AsyncSession = Depends(get_db_session),

) -> OffenceSeizureReportResponse:

    """

    Update an existing Offence & Seizure Report draft owned by the

    logged-in Field Officer.

    """



    report = await session.get(OffenceSeizureReport, report_id)



    if not report:

        raise HTTPException(

            status_code=404,

            detail="Offence & Seizure Report not found.",

        )



    if report.officer_id != user.id:

        raise HTTPException(

            status_code=403,

            detail="You are not allowed to update this Offence & Seizure Report.",

        )



    if report.status != "DRAFT":

        raise HTTPException(

            status_code=400,

            detail="Only draft Offence & Seizure Reports can be updated.",

        )



    fields = payload.fields



    report.offence_date = fields.offence_date

    report.offence_time = fields.offence_time

    report.division = fields.division

    report.range_name = fields.range_name

    report.beat = fields.beat

    report.location = fields.location

    report.offence_type = fields.offence_type

    report.applicable_law = fields.applicable_law

    report.applicable_section = fields.applicable_section

    report.persons_involved = fields.persons_involved

    report.seized_material = fields.seized_material

    report.seizure_location = fields.seizure_location

    report.seizure_date = fields.seizure_date

    report.seizure_time = fields.seizure_time

    report.vehicle_details = fields.vehicle_details

    report.vehicle_registration_number = fields.vehicle_registration_number

    report.evidence_details = fields.evidence_details

    report.witnesses = fields.witnesses

    report.action_taken = fields.action_taken

    report.authorities_informed = fields.authorities_informed

    report.case_reference_number = fields.case_reference_number

    report.fir_number = fields.fir_number

    report.incident_reference_id = fields.incident_reference_id

    report.description = fields.description

    report.additional_remarks = fields.additional_remarks

    report.ai_confidence = fields.ai_confidence



    try:

        await session.commit()

        await session.refresh(report)



    except Exception:

        await session.rollback()



        logger.exception(

            "Failed to update Offence & Seizure Report %s for officer %s",

            report_id,

            user.id,

        )



        raise HTTPException(

            status_code=500,

            detail="Unable to update Offence & Seizure Report draft.",

        )



    return OffenceSeizureReportSaveResponse(
    success=True,
    report_id=str(report.id),
    form_type="OFFENCE_SEIZURE",
    status=report.status,
    message="Offence & Seizure Report draft updated successfully.",
)    


@router.get(
    "/forms/offence-seizure/{report_id}",
    response_model=OffenceSeizureReportResponse,
)
async def get_offence_seizure_report(
    report_id: UUID,
    user: User = Depends(require_field_officer),
    session: AsyncSession = Depends(get_db_session),
) -> OffenceSeizureReportResponse:
    """Fetch an Offence & Seizure Report owned by the logged-in officer."""

    report = await session.get(OffenceSeizureReport, report_id)

    if not report:
        raise HTTPException(
            status_code=404,
            detail="Offence & Seizure Report not found.",
        )

    if report.officer_id != user.id:
        raise HTTPException(
            status_code=403,
            detail="You are not allowed to access this report.",
        )

    return OffenceSeizureReportResponse.model_validate(report)


@router.post(

    "/forms/incident/{incident_id}/submit",

    response_model=IncidentReportSubmitResponse,

)

async def submit_incident_report(

    incident_id: UUID,

    user: User = Depends(require_field_officer),

    session: AsyncSession = Depends(get_db_session),

) -> IncidentReportSubmitResponse:

    """

    Submit an Incident Report draft created by the logged-in

    Field Officer.

    """



    report = await session.get(IncidentReport, incident_id)



    if not report:

        raise HTTPException(

            status_code=404,

            detail="Incident report not found.",

        )



    if report.officer_id != user.id:

        raise HTTPException(

            status_code=403,

            detail="You are not allowed to submit this incident report.",

        )

    if report.status == "SUBMITTED":
        return IncidentReportSubmitResponse(
            success=True,
            incident_id=str(report.id),
            form_type="INCIDENT_REPORT",
            status=report.status,
            submitted_at=report.submitted_at.isoformat() if report.submitted_at else "",
            message="Incident report submitted successfully.",
        )



    if report.status != "DRAFT":

        raise HTTPException(

            status_code=400,

            detail="Only draft incident reports can be submitted.",

        )



    required_fields = {

        "incident_date": report.incident_date,

        "range_name": report.range_name,

        "beat": report.beat,

        "location": report.location,

        "incident_type": report.incident_type,

        "incident_description": report.incident_description,

        "immediate_action_taken": report.immediate_action_taken,

    }



    missing_fields = [

        field_name

        for field_name, value in required_fields.items()

        if value in (None, "")

    ]



    if missing_fields:

        raise HTTPException(

            status_code=422,

            detail={

                "message": "Please complete all required fields before submitting.",

                "missing_fields": missing_fields,

            },

        )



    report.status = "SUBMITTED"

    report.submitted_at = datetime.now(timezone.utc)



    try:

        await session.commit()

        await session.refresh(report)



    except Exception:

        await session.rollback()



        logger.exception(

            "Failed to submit incident report %s for officer %s",

            incident_id,

            user.id,

        )



        raise HTTPException(

            status_code=500,

            detail="Unable to submit incident report.",

        )



    return IncidentReportSubmitResponse(

        success=True,

        incident_id=str(report.id),

        form_type="INCIDENT_REPORT",

        status=report.status,

        submitted_at=report.submitted_at.isoformat(),

        message="Incident report submitted successfully.",

    )



@router.post(

    "/forms/offence-seizure/{report_id}/submit",

    response_model=OffenceSeizureReportSubmitResponse,

)

async def submit_offence_seizure_report(

    report_id: UUID,

    user: User = Depends(require_field_officer),

    session: AsyncSession = Depends(get_db_session),

) -> OffenceSeizureReportSubmitResponse:

    report = await session.get(OffenceSeizureReport, report_id)



    if not report:

        raise HTTPException(

            status_code=404,

            detail="Offence & Seizure Report not found.",

        )



    if report.officer_id != user.id:

        raise HTTPException(

            status_code=403,

            detail="You are not allowed to submit this Offence & Seizure Report.",

        )

    if report.status == "SUBMITTED":
        return OffenceSeizureReportSubmitResponse(
            success=True,
            message="Offence & Seizure Report submitted successfully.",
            report_id=report.id,
        )



    if report.status != "DRAFT":

        raise HTTPException(

            status_code=400,

            detail="Only draft Offence & Seizure Reports can be submitted.",

        )



    required_fields = {

        "offence_date": report.offence_date,

        "range_name": report.range_name,

        "beat": report.beat,

        "offence_type": report.offence_type,

        "description": report.description,

        "action_taken": report.action_taken,

    }



    missing_fields = [

        field_name

        for field_name, value in required_fields.items()

        if value in (None, "")

    ]



    if missing_fields:

        raise HTTPException(

            status_code=422,

            detail={

                "message": "Please complete all required fields before submitting.",

                "missing_fields": missing_fields,

            },

        )



    report.status = "SUBMITTED"

    report.submitted_at = datetime.now(timezone.utc)



    try:

        await session.commit()

        await session.refresh(report)

    except Exception:

        await session.rollback()

        logger.exception(

            "Failed to submit Offence & Seizure Report %s for officer %s",

            report_id,

            user.id,

        )

        raise HTTPException(

            status_code=500,

            detail="Unable to submit Offence & Seizure Report.",

        )



    return OffenceSeizureReportSubmitResponse(

        success=True,

        message="Offence & Seizure Report submitted successfully.",

        report_id=report.id,

    )    



@router.delete("/forms/incident/{incident_id}")
async def delete_incident_report(
    incident_id: UUID,
    settings: SettingsDep,
    user: User = Depends(require_field_officer),
    session: AsyncSession = Depends(get_db_session),
):
    return await _delete_field_report(
        IncidentReport, "INCIDENT", incident_id, settings, user, session
    )


async def _delete_field_report(
    report_model,
    report_type: str,
    report_id: UUID,
    settings: Settings,
    user: User,
    session: AsyncSession,
) -> dict[str, object]:
    officer_id = user.id
    result = await session.execute(
        select(report_model).where(report_model.id == report_id)
    )
    report = result.scalar_one_or_none()
    if report is None:
        raise HTTPException(status_code=404, detail="Report not found.")
    if report.officer_id != officer_id:
        raise HTTPException(
            status_code=403,
            detail="You are not allowed to delete this report.",
        )
    if report.status not in {"DRAFT", "SUBMITTED"}:
        raise HTTPException(
            status_code=400,
            detail="This report status does not allow deletion.",
        )

    evidence_result = await session.execute(
        select(Evidence).where(
            Evidence.report_type == report_type,
            Evidence.report_id == report_id,
            Evidence.officer_id == officer_id,
        )
    )
    evidence_rows = list(evidence_result.scalars().all())
    evidence_files: list[tuple[UUID, str, Path | None]] = []
    for item in evidence_rows:
        try:
            path = _resolve_evidence_path(item.storage_key, settings)
        except HTTPException:
            logger.exception(
                "Evidence path could not be resolved during report deletion: "
                "evidence_id=%s storage_key=%s",
                item.id,
                item.storage_key,
            )
            path = None
        evidence_files.append((item.id, item.storage_key, path))

    try:
        session.add(
            FieldReportDeletionTombstone(
                officer_id=officer_id,
                report_type=report_type,
                report_id=report_id,
                client_operation_id=getattr(report, "client_operation_id", None),
            )
        )
        await session.delete(report)
        for evidence in evidence_rows:
            await session.delete(evidence)
        await session.commit()
    except Exception as exc:
        await session.rollback()
        logger.exception(
            "Failed to delete %s report %s for officer %s",
            report_type,
            report_id,
            officer_id,
        )
        raise HTTPException(
            status_code=500,
            detail="Unable to delete report.",
        ) from exc

    cleanup_pending = 0
    retained_files = 0
    for evidence_id, storage_key, storage_path in evidence_files:
        if storage_path is None:
            cleanup_pending += 1
            continue
        pending, retained = await _cleanup_deleted_evidence_file(
            evidence_id=evidence_id,
            storage_key=storage_key,
            storage_path=storage_path,
            settings=settings,
            session=session,
        )
        cleanup_pending += int(pending)
        retained_files += int(retained)

    response: dict[str, object] = {
        "success": True,
        "report_id": str(report_id),
        "message": "Report deleted successfully.",
        "physical_file_cleanup_pending": cleanup_pending > 0,
        "files_retained_as_shared": retained_files,
    }
    if report_type == "INCIDENT":
        response["incident_id"] = str(report_id)
        response["message"] = "Incident report deleted successfully."
    return response


@router.delete("/forms/patrol/{report_id}")
async def delete_patrol_report(
    report_id: UUID,
    settings: SettingsDep,
    user: User = Depends(require_field_officer),
    session: AsyncSession = Depends(get_db_session),
):
    return await _delete_field_report(
        FieldPatrolReport, "PATROL", report_id, settings, user, session
    )


@router.delete("/forms/daily-diary/{diary_id}")
async def delete_daily_diary(
    diary_id: UUID,
    settings: SettingsDep,
    user: User = Depends(require_field_officer),
    session: AsyncSession = Depends(get_db_session),
):
    return await _delete_field_report(
        DailyDiary, "DAILY_DIARY", diary_id, settings, user, session
    )


@router.delete("/forms/offence-seizure/{report_id}")
async def delete_offence_seizure_report(
    report_id: UUID,
    settings: SettingsDep,
    user: User = Depends(require_field_officer),
    session: AsyncSession = Depends(get_db_session),
):
    return await _delete_field_report(
        OffenceSeizureReport, "OFFENCE_SEIZURE", report_id, settings, user, session
    )



@router.get(

    "/forms/patrol",

    response_model=PatrolReportDraftListResponse,

)

async def list_patrol_report_drafts(

    user: User = Depends(require_field_officer),

    session: AsyncSession = Depends(get_db_session),

) -> PatrolReportDraftListResponse:

    """

    Return all patrol reports belonging to the logged-in Field Officer.



    Includes:

    - DRAFT

    - SUBMITTED



    Reports are ordered by latest update first.

    """



    result = await session.execute(

        select(FieldPatrolReport)

        .where(

            FieldPatrolReport.officer_id == user.id,

        )

        .order_by(FieldPatrolReport.updated_at.desc())

    )



    reports = result.scalars().all()



    items = [

        PatrolReportDraftItem(

            report_id=str(report.id),

            form_type="PATROL_REPORT",

            status=report.status,



            review_status=report.review_status,

            review_comment=report.review_comment,

            reviewed_by=(

                str(report.reviewed_by)

                if report.reviewed_by

                else None

            ),

            reviewed_at=(

                report.reviewed_at.isoformat()

                if report.reviewed_at

                else None

            ),



            patrol_date=report.patrol_date,

            beat=report.beat,

            range_name=report.range_name,

            division=report.division,



            start_time=report.start_time,

            end_time=report.end_time,



            location=report.location,

            team_members=report.team_members or [],



            purpose=report.purpose,

            observations=report.observations,
            wildlife_sighting=report.wildlife_sighting,
            wildlife_sightings=report.wildlife_sightings or [],
            illegal_activity=report.illegal_activity,

            action_taken=report.action_taken,

            incident_details=report.incident_details,

            additional_remarks=report.additional_remarks,



            source_text=report.source_text,

            ai_confidence=report.ai_confidence,



            created_at=(

                report.created_at.isoformat()

                if report.created_at

                else None

            ),



            updated_at=(

                report.updated_at.isoformat()

                if report.updated_at

                else None

            ),

        )

        for report in reports

    ]



    return PatrolReportDraftListResponse(

        success=True,

        reports=items,

        total=len(items),

    )



@router.put(

    "/forms/patrol/{report_id}",

    response_model=PatrolReportSaveResponse,

)

async def update_patrol_report_draft(

    report_id: UUID,

    payload: PatrolReportSaveRequest,

    user: User = Depends(require_field_officer),

    session: AsyncSession = Depends(get_db_session),

) -> PatrolReportSaveResponse:

    """Update an existing patrol report draft owned by the logged-in officer."""



    result = await session.execute(

        select(FieldPatrolReport).where(

            FieldPatrolReport.id == report_id,

            FieldPatrolReport.officer_id == user.id,



        )

    )



    report = result.scalar_one_or_none()



    if report is None:

        raise HTTPException(

            status_code=status.HTTP_404_NOT_FOUND,

            detail="Patrol report draft not found.",

        )

    await _validate_patrol_wildlife_evidence(payload, report.id, user, session)

    report.patrol_date = payload.patrol_date

    report.beat = payload.beat

    report.range_name = payload.range_name

    report.division = payload.division



    report.start_time = payload.start_time

    report.end_time = payload.end_time



    report.location = payload.location

    report.team_members = payload.team_members



    report.purpose = payload.purpose

    report.observations = payload.observations
    report.wildlife_sighting = payload.wildlife_sighting
    report.wildlife_sightings = [
        sighting.model_dump(mode="json") for sighting in payload.wildlife_sightings
    ]
    report.illegal_activity = payload.illegal_activity

    report.action_taken = payload.action_taken

    report.incident_details = payload.incident_details

    report.additional_remarks = payload.additional_remarks



    report.source_text = payload.source_text

    report.ai_confidence = payload.ai_confidence



    try:

        await session.commit()

        await session.refresh(report)



    except Exception:

        await session.rollback()



        logger.exception(

            "Failed to update patrol report draft %s for officer %s",

            report_id,

            user.id,

        )



        raise HTTPException(

            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,

            detail="Unable to update patrol report draft.",

        )



    return PatrolReportSaveResponse(

        success=True,

        report_id=str(report.id),

        form_type="PATROL_REPORT",

        status=report.status,

        message="Patrol report draft updated successfully.",

    )




# ============================================================
# FIELD OFFICER - EVIDENCE UPLOAD
# ============================================================

@router.post("/evidence/upload")
async def upload_evidence(
    settings: SettingsDep,
    report_type: str = Form(...),
    report_id: UUID = Form(...),
    file: UploadFile = File(...),
    description: str | None = Form(None),
    client_operation_id: str | None = Form(None, max_length=100),
    wildlife_sighting_id: str | None = Form(None, max_length=100),
    wildlife_photo_id: str | None = Form(None, max_length=100),
    user: User = Depends(require_field_officer),
    session: AsyncSession = Depends(get_db_session),
):
    """
    Upload evidence/photo for a Field Officer report.

    Supported report types:
    - PATROL
    - INCIDENT
    - OFFENCE_SEIZURE

    Supported files:
    - JPG/JPEG
    - PNG
    - WEBP
    - PDF

    Maximum file size: 10 MB.
    """

    allowed_report_types = {
        "PATROL",
        "INCIDENT",
        "OFFENCE_SEIZURE",
    }

    report_type = report_type.strip().upper()

    if report_type not in allowed_report_types:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=(
                "Invalid report type. Allowed values: "
                "PATROL, INCIDENT, OFFENCE_SEIZURE."
            ),
        )

    original_filename = (file.filename or "").strip()

    if not original_filename:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="File name is required.",
        )

    extension = Path(original_filename).suffix.lower()

    allowed_files = {
        ".jpg": "image/jpeg",
        ".jpeg": "image/jpeg",
        ".png": "image/png",
        ".webp": "image/webp",
        ".pdf": "application/pdf",
    }

    if extension not in allowed_files:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=(
                "Unsupported file type. Allowed files: "
                "JPG, JPEG, PNG, WEBP, PDF."
            ),
        )

    expected_mime_type = allowed_files[extension]

    if file.content_type != expected_mime_type:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="File MIME type does not match the file extension.",
        )

    max_file_size = 10 * 1024 * 1024  # 10 MB

    file_content = await file.read()

    if not file_content:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Uploaded file is empty.",
        )

    if len(file_content) > max_file_size:
        raise HTTPException(
            status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
            detail="File size must not exceed 10 MB.",
        )
    if isinstance(wildlife_sighting_id, str) or isinstance(wildlife_photo_id, str):
        try:
            image_width, image_height, image_format = SpeciesIdentificationService._validate_image(file_content)
        except ValueError as exc:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Wildlife photo is not a valid JPEG, PNG, or WebP image.",
            ) from exc
        expected_format = {"jpg": "jpeg", "jpeg": "jpeg", "png": "png", "webp": "webp"}.get(extension.lstrip("."))
        if image_format != expected_format or image_width < 100 or image_height < 100 or image_width > 10000 or image_height > 10000:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Wildlife photos must be a valid JPEG, PNG, or WebP image between 100 and 10000 pixels per side.",
            )

    # ---------------------------------------------------------
    # Verify that the report exists and belongs to this officer.
    # ---------------------------------------------------------

    report = None

    if report_type == "PATROL":
        result = await session.execute(
            select(FieldPatrolReport).where(
                FieldPatrolReport.id == report_id,
                FieldPatrolReport.officer_id == user.id,
            )
        )
        report = result.scalar_one_or_none()

    elif report_type == "INCIDENT":
        result = await session.execute(
            select(IncidentReport).where(
                IncidentReport.id == report_id,
                IncidentReport.officer_id == user.id,
            )
        )
        report = result.scalar_one_or_none()

    elif report_type == "OFFENCE_SEIZURE":
        result = await session.execute(
            select(OffenceSeizureReport).where(
                OffenceSeizureReport.id == report_id,
                OffenceSeizureReport.officer_id == user.id,
            )
        )
        report = result.scalar_one_or_none()

    if report is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Report not found or you do not have access to it.",
        )

    patrol_sightings: list[dict] | None = None
    expected_wildlife_operation_id: str | None = None
    has_wildlife_association = (
        isinstance(wildlife_sighting_id, str) or isinstance(wildlife_photo_id, str)
    )
    if has_wildlife_association:
        if report_type != "PATROL" or not wildlife_sighting_id or not wildlife_photo_id:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="A Patrol Report sighting and photo ID are both required.",
            )
        patrol_sightings = [
            dict(sighting)
            for sighting in (report.wildlife_sightings or [])
            if isinstance(sighting, dict)
        ]
        sighting = next(
            (item for item in patrol_sightings if item.get("sighting_id") == wildlife_sighting_id),
            None,
        )
        if sighting is None or not isinstance(sighting.get("photos"), list):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="The wildlife sighting is not part of this Patrol Report.",
            )
        photo = next(
            (item for item in sighting["photos"]
             if isinstance(item, dict) and item.get("photo_id") == wildlife_photo_id),
            None,
        )
        if photo is None:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="The wildlife photo is not part of this sighting.",
            )
        expected_wildlife_operation_id = (
            f"wildlife:{wildlife_sighting_id}:{wildlife_photo_id}"
        )
    def evidence_response(item: Evidence) -> dict:
        return {
            "success": True,
            "message": "Evidence uploaded successfully.",
            "evidence": {
                "id": str(item.id),
                "report_type": item.report_type,
                "report_id": str(item.report_id),
                "file_name": item.file_name,
                "file_type": item.file_type,
                "file_size": item.file_size,
                "mime_type": item.mime_type,
                "description": item.description,
                "uploaded_at": item.uploaded_at.isoformat() if item.uploaded_at else None,
            },
        }

    async def resolve_existing_evidence(item: Evidence, target_report) -> dict:
        if item.report_type != report_type or item.report_id != report_id:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Evidence operation ID was already used for a different report.",
            )
        if patrol_sightings is not None:
            if client_operation_id != expected_wildlife_operation_id:
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail=(
                        "Evidence operation ID was already used for a different "
                        "wildlife photo."
                    ),
                )
            target_sightings = [
                dict(sighting)
                for sighting in (target_report.wildlife_sightings or [])
                if isinstance(sighting, dict)
            ]
            target_sighting = next(
                (sighting for sighting in target_sightings
                 if sighting.get("sighting_id") == wildlife_sighting_id),
                None,
            )
            target_photos = (target_sighting or {}).get("photos")
            target_photo = next(
                (
                    candidate for candidate in target_photos or []
                    if isinstance(candidate, dict)
                    and candidate.get("photo_id") == wildlife_photo_id
                ),
                None,
            ) if isinstance(target_photos, list) else None
            if target_photo is None:
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail="Wildlife photo does not belong to this report.",
                )
            linked_evidence_id = target_photo.get("evidence_id")
            if linked_evidence_id and linked_evidence_id != str(item.id):
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail="Wildlife photo is already linked to different evidence.",
                )
            if not linked_evidence_id:
                target_sighting["photos"] = [
                    {**candidate, "evidence_id": str(item.id)}
                    if isinstance(candidate, dict)
                    and candidate.get("photo_id") == wildlife_photo_id
                    else candidate
                    for candidate in target_photos
                ]
                target_report.wildlife_sightings = target_sightings
                await session.commit()
        return evidence_response(item)

    if client_operation_id:
        existing_result = await session.execute(
            select(Evidence).where(
                Evidence.officer_id == user.id,
                Evidence.client_operation_id == client_operation_id,
            )
        )
        existing = existing_result.scalar_one_or_none()
        if existing is not None:
            return await resolve_existing_evidence(existing, report)
    if (
        patrol_sightings is not None
        and client_operation_id != expected_wildlife_operation_id
    ):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=(
                "Wildlife photo uploads require the stable operation ID for the "
                "target photo."
            ),
        )

    # ---------------------------------------------------------
    # Store the file using a random filename.
    # Never use the original filename as the storage filename.
    # ---------------------------------------------------------

    try:
        storage_dir = prepare_evidence_storage(settings)
    except EvidenceStorageError as exc:
        logger.exception("Configured evidence storage is unavailable.")
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Evidence storage is unavailable. Please retry later.",
        ) from exc

    storage_filename = f"{UUID(int=uuid.uuid4().int).hex}{extension}"
    storage_path = storage_dir / storage_filename
    storage_key = (Path("evidence") / storage_filename).as_posix()

    try:
        storage_path.write_bytes(file_content)

        evidence = Evidence(
            report_type=report_type,
            report_id=report_id,
            officer_id=user.id,
            client_operation_id=client_operation_id,
            file_name=original_filename,
            storage_key=storage_key,
            file_type=extension.lstrip("."),
            file_size=len(file_content),
            mime_type=expected_mime_type,
            description=description.strip() if description else None,
        )
        session.add(evidence)
        await session.flush()

        if patrol_sightings is not None:
            for sighting in patrol_sightings:
                if sighting.get("sighting_id") == wildlife_sighting_id:
                    sighting["photos"] = [
                        {
                            **photo,
                            "evidence_id": str(evidence.id),
                        } if isinstance(photo, dict) and photo.get("photo_id") == wildlife_photo_id
                        else photo
                        for photo in sighting["photos"]
                    ]
            report.wildlife_sightings = patrol_sightings

        await session.commit()
        await session.refresh(evidence)

    except IntegrityError:
        await session.rollback()
        existing_result = await session.execute(
            select(Evidence).where(
                Evidence.officer_id == user.id,
                Evidence.client_operation_id == client_operation_id,
            )
        ) if client_operation_id else None
        existing = existing_result.scalar_one_or_none() if existing_result is not None else None
        if existing is not None:
            if storage_path.exists():
                storage_path.unlink()
            if report_type == "PATROL":
                refreshed_report_result = await session.execute(
                    select(FieldPatrolReport).where(
                        FieldPatrolReport.id == report_id,
                        FieldPatrolReport.officer_id == user.id,
                    )
                )
                refreshed_report = refreshed_report_result.scalar_one_or_none()
                if refreshed_report is None:
                    raise HTTPException(
                        status_code=status.HTTP_404_NOT_FOUND,
                        detail="Report not found or you do not have access to it.",
                    )
            else:
                refreshed_report = report
            return await resolve_existing_evidence(existing, refreshed_report)
        if storage_path.exists():
            storage_path.unlink()
        logger.exception("Failed idempotent evidence upload for report %s", report_id)
        raise HTTPException(status_code=500, detail="Unable to upload evidence.")
    except Exception:
        await session.rollback()

        if storage_path.exists():
            try:
                storage_path.unlink()
            except OSError:
                logger.exception(
                    "Failed to remove evidence file after database error."
                )

        logger.exception(
            "Failed to save evidence for report %s",
            report_id,
        )

        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Unable to upload evidence.",
        )

    return {
        "success": True,
        "message": "Evidence uploaded successfully.",
        "evidence": {
            "id": str(evidence.id),
            "report_type": evidence.report_type,
            "report_id": str(evidence.report_id),
            "file_name": evidence.file_name,
            "file_type": evidence.file_type,
            "file_size": evidence.file_size,
            "mime_type": evidence.mime_type,
            "description": evidence.description,
            "uploaded_at": (
                evidence.uploaded_at.isoformat()
                if evidence.uploaded_at
                else None
            ),
        },
    }


@router.post("/forms/patrol/{report_id}/wildlife-identify")
async def identify_patrol_wildlife_photo(
    settings: SettingsDep,
    report_id: UUID,
    evidence_id: UUID = Form(...),
    wildlife_sighting_id: str = Form(..., max_length=100),
    wildlife_photo_id: str = Form(..., max_length=100),
    user: User = Depends(require_field_officer),
    session: AsyncSession = Depends(get_db_session),
):
    report_result = await session.execute(
        select(FieldPatrolReport).where(
            FieldPatrolReport.id == report_id,
            FieldPatrolReport.officer_id == user.id,
        )
    )
    report = report_result.scalar_one_or_none()
    if report is None:
        raise HTTPException(status_code=404, detail="Patrol report not found or you do not have access to it.")

    evidence_result = await session.execute(
        select(Evidence).where(
            Evidence.id == evidence_id,
            Evidence.report_type == "PATROL",
            Evidence.report_id == report_id,
            Evidence.officer_id == user.id,
        )
    )
    evidence = evidence_result.scalar_one_or_none()
    if evidence is None:
        raise HTTPException(status_code=404, detail="Wildlife photo evidence not found or you do not have access to it.")

    sightings = [
        dict(sighting)
        for sighting in (report.wildlife_sightings or [])
        if isinstance(sighting, dict)
    ]
    target_photo = None
    for sighting in sightings:
        if sighting.get("sighting_id") != wildlife_sighting_id:
            continue
        for photo in sighting.get("photos", []):
            if isinstance(photo, dict) and photo.get("photo_id") == wildlife_photo_id:
                target_photo = photo
                break
    if target_photo is None or target_photo.get("evidence_id") != str(evidence.id):
        raise HTTPException(status_code=400, detail="The wildlife photo is not associated with this Patrol Report sighting.")

    storage_path = _resolve_evidence_path(evidence.storage_key, settings)
    if not storage_path.is_file():
        raise HTTPException(status_code=404, detail="Wildlife photo file is not available.")

    try:
        identification = await SpeciesIdentificationService().identify(
            image_bytes=storage_path.read_bytes(),
            filename=evidence.file_name,
        )
    except Exception as exc:
        logger.exception("Wildlife photo identification failed for evidence %s", evidence.id)
        raise HTTPException(
            status_code=503,
            detail="The photo is saved, but wildlife identification is temporarily unavailable. Retry synchronization to try again.",
        ) from exc

    confidence = identification.get("confidence")
    try:
        confidence_value = float(confidence) if confidence is not None else None
    except (TypeError, ValueError):
        confidence_value = None
    if confidence_value is not None and not 0.0 <= confidence_value <= 1.0:
        raise HTTPException(
            status_code=503,
            detail="Wildlife identification returned an invalid confidence score. Retry identification.",
        )
    raw_status = str(
        identification.get("identification_status") or identification.get("status", "")
    ).lower()
    if "not_ident" in raw_status or "not identifiable" in raw_status:
        result_status = "NOT_IDENTIFIABLE"
    elif confidence_value is None or confidence_value < 0.65 or "uncertain" in raw_status:
        result_status = "UNCERTAIN"
    else:
        result_status = "IDENTIFIED"
    raw_candidates = (
        identification.get("alternative_species")
        or identification.get("candidates")
        or []
    )
    candidates = []
    if isinstance(raw_candidates, list):
        for candidate in raw_candidates[:10]:
            if not isinstance(candidate, dict):
                continue
            candidate_confidence = candidate.get("confidence")
            try:
                candidate_confidence = (
                    float(candidate_confidence)
                    if candidate_confidence is not None
                    else None
                )
            except (TypeError, ValueError):
                candidate_confidence = None
            if candidate_confidence is not None and not 0.0 <= candidate_confidence <= 1.0:
                candidate_confidence = None
            candidates.append({
                "common_name": candidate.get("common_name"),
                "scientific_name": candidate.get("scientific_name"),
                "confidence": candidate_confidence,
            })

    stored_identification = {
        "status": result_status,
        "common_name": identification.get("common_name") or identification.get("local_name"),
        "scientific_name": identification.get("scientific_name"),
        "confidence": confidence_value,
        "candidates": candidates,
    }

    for sighting in sightings:
        if sighting.get("sighting_id") == wildlife_sighting_id:
            sighting["photos"] = [
                {**photo, "identification": stored_identification}
                if isinstance(photo, dict) and photo.get("photo_id") == wildlife_photo_id
                else photo
                for photo in sighting.get("photos", [])
            ]
    report.wildlife_sightings = sightings
    try:
        await session.commit()
    except Exception:
        await session.rollback()
        logger.exception("Failed to save wildlife identification for evidence %s", evidence.id)
        raise HTTPException(status_code=500, detail="Unable to save wildlife identification.")

    return {"success": True, "identification": stored_identification}

@router.get("/evidence/{evidence_id}/file")
async def get_evidence_file(
    evidence_id: UUID,
    settings: SettingsDep,
    user: User = Depends(require_field_officer),
    session: AsyncSession = Depends(get_db_session),
):
    """
    Return an uploaded evidence file.
    """

    result = await session.execute(
        select(Evidence).where(
            Evidence.id == evidence_id,
            Evidence.officer_id == user.id,
        )
    )

    evidence = result.scalar_one_or_none()

    if evidence is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Evidence not found or you do not have access to it.",
        )

    storage_key = evidence.storage_key
    storage_path = _resolve_evidence_path(storage_key, settings)

    if not storage_path.exists() or not storage_path.is_file():
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Evidence file is not available.",
        )

    return FileResponse(
        path=storage_path,
        media_type=evidence.mime_type,
        filename=evidence.file_name,
    )
    
@router.delete("/evidence/{evidence_id}")
async def delete_evidence(
    evidence_id: UUID,
    settings: SettingsDep,
    user: User = Depends(require_field_officer),
    session: AsyncSession = Depends(get_db_session),
):
    evidence = await session.execute(
        select(Evidence).where(
            Evidence.id == evidence_id,
            Evidence.officer_id == user.id,
        )
    )

    evidence = evidence.scalar_one_or_none()

    if evidence is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Evidence not found or you do not have access to it.",
        )

    storage_key = evidence.storage_key
    storage_path = _resolve_evidence_path(storage_key, settings)

    try:
        if evidence.report_type == "PATROL":
            report_result = await session.execute(
                select(FieldPatrolReport).where(
                    FieldPatrolReport.id == evidence.report_id,
                    FieldPatrolReport.officer_id == user.id,
                )
            )
            report = report_result.scalar_one_or_none()
            if report is not None:
                report.wildlife_sightings = [
                    {
                        **sighting,
                        "photos": [
                            photo
                            for photo in sighting.get("photos", [])
                            if not isinstance(photo, dict) or photo.get("evidence_id") != str(evidence.id)
                        ],
                    }
                    for sighting in (report.wildlife_sightings or [])
                    if isinstance(sighting, dict)
                ]
        await session.delete(evidence)
        await session.commit()
    except Exception:
        await session.rollback()
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Unable to delete evidence.",
        )

    cleanup_pending, file_retained = await _cleanup_deleted_evidence_file(
        evidence_id=evidence_id,
        storage_key=storage_key,
        storage_path=storage_path,
        settings=settings,
        session=session,
    )

    return {
        "success": True,
        "evidence_id": str(evidence_id),
        "message": (
            "Evidence record deleted; physical file cleanup is pending."
            if cleanup_pending
            else "Evidence record deleted; the shared file was retained."
            if file_retained
            else "Evidence deleted successfully."
        ),
        "physical_file_cleanup_pending": cleanup_pending,
    }      
    
@router.get("/evidence/{report_type}/{report_id}")
async def get_evidence(
    report_type: str,
    report_id: UUID,
    user: User = Depends(require_field_officer),
    session: AsyncSession = Depends(get_db_session),
):
    """
    Get all evidence files attached to a Field Officer report.
    """

    allowed_report_types = {
        "PATROL",
        "INCIDENT",
        "OFFENCE_SEIZURE",
    }

    report_type = report_type.strip().upper()

    if report_type not in allowed_report_types:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=(
                "Invalid report type. Allowed values: "
                "PATROL, INCIDENT, OFFENCE_SEIZURE."
            ),
        )

    result = await session.execute(
        select(Evidence)
        .where(
            Evidence.report_type == report_type,
            Evidence.report_id == report_id,
            Evidence.officer_id == user.id,
        )
        .order_by(Evidence.uploaded_at.desc())
    )

    evidence_items = result.scalars().all()

    return {
        "success": True,
        "report_type": report_type,
        "report_id": str(report_id),
        "count": len(evidence_items),
        "evidence": [
            {
                "id": str(item.id),
                "file_name": item.file_name,
                "file_type": item.file_type,
                "file_size": item.file_size,
                "mime_type": item.mime_type,
                "description": item.description,
                "uploaded_at": (
                    item.uploaded_at.isoformat()
                    if item.uploaded_at
                    else None
                ),
            }
            for item in evidence_items
        ],
    }


@router.post("/chat", response_model=RagChatResponse)

async def field_chat(

    payload: RagChatRequest,

    settings: SettingsDep,

    session: AsyncSession = Depends(get_db_session),

    user: User = Depends(require_field_officer),

) -> _RagChatResponse_:

    """Answer with shared non-legal training content and field documents."""



    language_code = detect_language(payload.question)

    language_name = _language_name(language_code)



    try:

        results = await RAGService(session, settings).retrieve(

            payload.question,

            {

                "requester_role": user.role.value,
                "domains": ["FIELD", "TRAINING"],
                "field_officer_knowledge_only": True,
                "query_language": language_code,

            },

        )

    except Exception:

        logger.exception("Field Officer retrieval failed")



        raise HTTPException(

            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,

            detail="Unable to retrieve field information.",

        )



    if not results:

        return RagChatResponse(

            answer=_not_found_message(language_code),

            found=False,

            sources=[],

        )



    context, source_map = build_context(

        results[: settings.rag_context_top_k],

        settings.rag_max_context_chars,

    )



    if not context:

        return RagChatResponse(

            answer=_insufficient_context_message(language_code),

            found=False,

            sources=[],

        )



    source_lines = "\n".join(

        f"[{source_id}] document={item.filename} "

        f"pdf_page={item.page_number or 'unknown'} "

        f"chunk_id={item.chunk_id}"

        for source_id, item in source_map.items()

    )



    prompt = (

        "Answer the Field Officer's question using ONLY the supplied "

        "Field Officer document context.\n\n"



        f"REQUIRED RESPONSE LANGUAGE: {language_name}\n\n"



        "LANGUAGE RULES:\n"

        f"1. The user's question was detected as {language_name}.\n"

        f"2. Write the answer entirely in {language_name}.\n"

        "3. Do not translate the answer into another language.\n"

        "4. Do not switch to English when the requested language is Hindi.\n"

        "5. Technical terms, document names, official names, laws, "

        "section names and proper nouns may remain in their original "

        "form when necessary.\n"

        "6. The JSON field \`answer\` must contain the answer in the "

        "required response language.\n"

        "7. The JSON field \`key_points\` must also use the required "

        "response language.\n\n"



        "GROUNDING RULES:\n"

        "8. Use ONLY the supplied Field Officer document context.\n"

        "9. Do not use outside knowledge.\n"

        "10. If the context does not answer the question, do not invent "

        "an answer. Set grounded to false and citations to an empty array.\n"

        "11. citations must contain ONLY source IDs from the supplied "

        "SOURCE INDEX.\n\n"



        "OUTPUT RULES:\n"

        "12. Return ONLY the JSON shape required by the system prompt.\n"

        "13. Do not add markdown fences.\n"

        "14. Do not add explanations outside the JSON object.\n\n"



        f"DOCUMENT CONTEXT:\n{context}\n\n"

        f"SOURCE INDEX:\n{source_lines}\n\n"

        f"QUESTION:\n{payload.question}"

    )



    try:

        raw = await MistralLLMProvider(settings).generate(

            system=FIELD_OFFICER_SYSTEM_PROMPT,

            user=prompt,

        )

    except Exception:

        logger.exception("Field Officer LLM generation failed")



        raise HTTPException(

            status_code=status.HTTP_502_BAD_GATEWAY,

            detail="Unable to generate a grounded field response.",

        )



    try:

        generation = TutorGeneration.model_validate(

            _extract_json(raw)

        )



    except Exception:

        logger.warning(

            "Field Officer LLM returned invalid JSON. Attempting repair."

        )



        repair_prompt = (

            "Repair the previous Field Officer response and return ONLY "

            "valid JSON matching this exact schema:\n\n"

            '{"answer":"string",'

            '"language":"hi|en",'

            '"key_points":["string"],'

            '"citations":["source-1"],'

            '"grounded":true}\n\n'



            f"REQUIRED RESPONSE LANGUAGE: {language_name}\n\n"



            "LANGUAGE RULES:\n"

            f"1. The answer MUST be written entirely in {language_name}.\n"

            "2. Do not switch languages.\n"

            "3. key_points must also be written in the same language.\n"

            "4. Preserve technical terms and official names when "

            "appropriate.\n\n"



            "GROUNDING RULES:\n"

            "5. Use ONLY information supported by the original "

            "Field Officer document context.\n"

            "6. Do not introduce outside knowledge.\n"

            "7. citations must contain ONLY supplied source IDs.\n"

            "8. grounded must be true only when the answer is "

            "supported by the supplied context.\n"

            "9. If the previous response is unsupported, return an "

            "appropriately grounded response with grounded=false and "

            "citations=[] rather than inventing information.\n"

            "10. Do not add markdown fences or explanations.\n\n"



            f"Original user question:\n{payload.question}\n\n"

            f"Detected language:\n{language_name}\n\n"

            f"Available source IDs:\n{', '.join(source_map.keys())}\n\n"

            f"Previous response:\n{raw}"

        )



        try:

            repaired_raw = await MistralLLMProvider(settings).generate(

                system=FIELD_OFFICER_SYSTEM_PROMPT,

                user=repair_prompt,

            )



            generation = TutorGeneration.model_validate(

                _extract_json(repaired_raw)

            )



        except Exception:

            logger.exception(

                "Field Officer LLM JSON validation/repair failed"

            )



            return RagChatResponse(

                answer=_generation_failed_message(language_code),

                found=False,

                sources=[],

            )



    valid_ids = set(source_map)



    source_ids = [

        source_id

        for source_id in generation.citations

        if source_id in valid_ids

    ]



    if (
        not generation.grounded
        or not source_ids
        or not generation.answer.strip()
    ):
        logger.info(
            "Field Officer answer rejected: grounded=%s valid_citations=%d "
            "available_sources=%d answer_present=%s",
            generation.grounded,
            len(source_ids),
            len(valid_ids),
            bool(generation.answer.strip()),
        )

        return RagChatResponse(
            answer=_insufficient_context_message(language_code),

            found=False,

            sources=[],

        )



    return RagChatResponse(

        answer=generation.answer.strip(),

        found=True,

        sources=[

            {

                "filename": source_map[source_id].filename,

                "page": source_map[source_id].page_number or 0,

                "score": source_map[source_id].fusion_score,

                "snippet": source_map[source_id].text[:300],

            }

            for source_id in source_ids[: settings.rag_max_citations]

        ],

    )



@router.post(

    "/forms/patrol/{report_id}/submit",

    response_model=PatrolReportSubmitResponse,

)

async def submit_patrol_report(

    report_id: UUID,

    user: User = Depends(require_field_officer),

    session: AsyncSession = Depends(get_db_session),

) -> PatrolReportSubmitResponse:

    """

    Submit a patrol report.



    Only the Field Officer who owns the draft can submit it.

    A report can only move from DRAFT to SUBMITTED.

    """



    report = await session.get(FieldPatrolReport, report_id)



    if not report:

        raise HTTPException(

            status_code=status.HTTP_404_NOT_FOUND,

            detail="Patrol report not found.",

        )



    if report.officer_id != user.id:

        raise HTTPException(

            status_code=status.HTTP_403_FORBIDDEN,

            detail="You are not authorized to submit this patrol report.",

        )

    if report.status == "SUBMITTED":
        return PatrolReportSubmitResponse(
            success=True,
            report_id=str(report.id),
            form_type="PATROL_REPORT",
            status=report.status,
            submitted_at=report.submitted_at.isoformat() if report.submitted_at else "",
            message="Patrol report submitted successfully.",
        )



    
    if report.status not in {"DRAFT", "SUBMITTED"}:
        raise HTTPException(
            status_code=400,
            detail="This report cannot be deleted in its current status.",
        )




    required_fields = {

        "patrol_date": report.patrol_date,

        "beat": report.beat,

        "start_time": report.start_time,

        "end_time": report.end_time,

        "location": report.location,

        "purpose": report.purpose,

    }



    missing_fields = [

        field_name

        for field_name, value in required_fields.items()

        if value is None or (isinstance(value, str) and not value.strip())

    ]



    if missing_fields:

        raise HTTPException(

            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,

            detail={

                "message": "Please complete all required patrol report fields.",

                "missing_fields": missing_fields,

            },

        )



    if report.start_time and report.end_time:

        if report.end_time <= report.start_time:

            raise HTTPException(

                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,

                detail="End time must be later than start time.",

            )



    submitted_at = datetime.now(timezone.utc)



    report.status = "SUBMITTED"

    report.submitted_at = submitted_at



    try:

        await session.commit()

        await session.refresh(report)



    except Exception:

        await session.rollback()



        logger.exception(

            "Failed to submit patrol report %s for officer %s",

            report_id,

            user.id,

        )



        raise HTTPException(

            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,

            detail="Unable to submit patrol report.",

        )



    return PatrolReportSubmitResponse(

        success=True,

        report_id=str(report.id),

        form_type="PATROL_REPORT",

        status=report.status,

        submitted_at=report.submitted_at.isoformat(),

        message="Patrol report submitted successfully.",

    )



@router.post(

    "/forms/daily-diary",

    response_model=DailyDiarySaveResponse,

)

async def save_daily_diary_draft(

    payload: DailyDiarySaveRequest,

    user: User = Depends(require_field_officer),

    session: AsyncSession = Depends(get_db_session),

) -> DailyDiarySaveResponse:

    def apply_payload(diary: DailyDiary) -> None:
        diary.diary_date = payload.diary_date
        diary.subject = payload.subject
        diary.description = payload.description
        diary.location = payload.location
        diary.activities = payload.activities
        diary.observations = payload.observations
        diary.additional_remarks = payload.additional_remarks
        diary.source_text = payload.source_text

    await _reject_deleted_report_operation(
        session=session,
        officer_id=user.id,
        report_type="DAILY_DIARY",
        client_operation_id=payload.client_operation_id,
    )
    if payload.client_operation_id:
        existing = await session.execute(
            select(DailyDiary).where(
                DailyDiary.officer_id == user.id,
                DailyDiary.client_operation_id == payload.client_operation_id,
            )
        )
        diary = existing.scalar_one_or_none()
        if diary is not None:
            if diary.status == "DRAFT":
                apply_payload(diary)
                await session.commit()
            return DailyDiarySaveResponse(
                success=True,
                diary_id=str(diary.id),
                form_type="DAILY_DIARY",
                status=diary.status,
            )

    diary = DailyDiary(

        officer_id=user.id,

        status="DRAFT",

        client_operation_id=payload.client_operation_id,

        diary_date=payload.diary_date,

        subject=payload.subject,

        description=payload.description,

        location=payload.location,

        activities=payload.activities,

        observations=payload.observations,

        additional_remarks=payload.additional_remarks,

        source_text=payload.source_text,

    )



    session.add(diary)



    try:

        await session.commit()

        await session.refresh(diary)

    except IntegrityError:
        await session.rollback()
        if payload.client_operation_id:
            existing = await session.execute(
                select(DailyDiary).where(
                    DailyDiary.officer_id == user.id,
                    DailyDiary.client_operation_id == payload.client_operation_id,
                )
            )
            diary = existing.scalar_one_or_none()
            if diary is not None:
                if diary.status == "DRAFT":
                    apply_payload(diary)
                    await session.commit()
                return DailyDiarySaveResponse(
                    success=True,
                    diary_id=str(diary.id),
                    form_type="DAILY_DIARY",
                    status=diary.status,
                )
        logger.exception("Failed to save daily diary draft")
        raise HTTPException(
            status_code=500,
            detail="Unable to save daily diary draft.",
        )
    except Exception:
        await session.rollback()
        logger.exception("Failed to save daily diary draft")

        raise HTTPException(

            status_code=500,

            detail="Unable to save daily diary draft.",

        )



    return DailyDiarySaveResponse(

        success=True,

        diary_id=str(diary.id),

        form_type="DAILY_DIARY",

        status="DRAFT",

    )





@router.get(

    "/forms/daily-diary",

    response_model=DailyDiaryListResponse,

)

async def list_daily_diaries(

    user: User = Depends(require_field_officer),

    session: AsyncSession = Depends(get_db_session),

) -> DailyDiaryListResponse:

    result = await session.execute(

        select(DailyDiary)

        .where(DailyDiary.officer_id == user.id)

        .order_by(DailyDiary.updated_at.desc())

    )



    diaries = result.scalars().all()



    items = [

        DailyDiaryItem(

            diary_id=str(diary.id),

            form_type="DAILY_DIARY",

            status=diary.status,

            review_status=diary.review_status,

            review_comment=diary.review_comment,

            reviewed_by=(

                str(diary.reviewed_by)

                if diary.reviewed_by

                else None

            ),

            reviewed_at=(

                diary.reviewed_at.isoformat()

                if diary.reviewed_at

                else None

            ),

            diary_date=diary.diary_date,

            subject=diary.subject,

            description=diary.description,

            location=diary.location,

            activities=diary.activities or [],

            observations=diary.observations,

            additional_remarks=diary.additional_remarks,

            source_text=diary.source_text,

            created_at=(

                diary.created_at.isoformat()

                if diary.created_at

                else None

            ),

            updated_at=(

                diary.updated_at.isoformat()

                if diary.updated_at

                else None

            ),

            submitted_at=(

                diary.submitted_at.isoformat()

                if diary.submitted_at

                else None

            ),

        )

        for diary in diaries

    ]



    return DailyDiaryListResponse(

        success=True,

        diaries=items,

        total=len(items),

    )



@router.put(

    "/forms/daily-diary/{diary_id}",

    response_model=DailyDiarySaveResponse,

)

async def update_daily_diary_draft(

    diary_id: UUID,

    payload: DailyDiarySaveRequest,

    user: User = Depends(require_field_officer),

    session: AsyncSession = Depends(get_db_session),

) -> DailyDiarySaveResponse:

    result = await session.execute(

        select(DailyDiary).where(

            DailyDiary.id == diary_id,

            DailyDiary.officer_id == user.id,

        )

    )



    diary = result.scalar_one_or_none()



    if diary is None:

        raise HTTPException(

            status_code=404,

            detail="Daily diary not found.",

        )

    if diary.status != "DRAFT":

        raise HTTPException(

            status_code=400,

            detail="Only draft daily diaries can be edited.",

        )



    diary.diary_date = payload.diary_date

    diary.subject = payload.subject

    diary.description = payload.description

    diary.location = payload.location

    diary.activities = payload.activities

    diary.observations = payload.observations

    diary.additional_remarks = payload.additional_remarks

    diary.source_text = payload.source_text



    try:

        await session.commit()

        await session.refresh(diary)

    except Exception:

        await session.rollback()

        logger.exception("Failed to update daily diary draft")

        raise HTTPException(

            status_code=500,

            detail="Unable to update daily diary draft.",

        )



    return DailyDiarySaveResponse(

        success=True,

        diary_id=str(diary.id),

        form_type="DAILY_DIARY",

        status="DRAFT",

    )



@router.post(

    "/forms/daily-diary/{diary_id}/submit",

    response_model=DailyDiarySubmitResponse,

)

async def submit_daily_diary(

    diary_id: UUID,

    user: User = Depends(require_field_officer),

    session: AsyncSession = Depends(get_db_session),

) -> DailyDiarySubmitResponse:

    result = await session.execute(

        select(DailyDiary).where(

            DailyDiary.id == diary_id,

            DailyDiary.officer_id == user.id,

        )

    )



    diary = result.scalar_one_or_none()



    if diary is None:

        raise HTTPException(

            status_code=404,

            detail="Daily diary not found.",

        )

    if diary.status == "SUBMITTED" and diary.submitted_at is not None:
        return DailyDiarySubmitResponse(
            success=True,
            diary_id=str(diary.id),
            form_type="DAILY_DIARY",
            status="SUBMITTED",
            submitted_at=diary.submitted_at.isoformat(),
            message="Daily diary was already submitted.",
        )

    if diary.status != "DRAFT":

        raise HTTPException(

            status_code=400,

            detail="Only draft daily diaries can be submitted.",

        )



    diary.status = "SUBMITTED"

    diary.submitted_at = datetime.now(timezone.utc)



    try:

        await session.commit()

        await session.refresh(diary)

    except Exception:

        await session.rollback()

        logger.exception("Failed to submit daily diary")

        raise HTTPException(

            status_code=500,

            detail="Unable to submit daily diary.",

        )



    return DailyDiarySubmitResponse(

        success=True,

        diary_id=str(diary.id),

        form_type="DAILY_DIARY",

        status="SUBMITTED",

        submitted_at=diary.submitted_at.isoformat(),

    )
