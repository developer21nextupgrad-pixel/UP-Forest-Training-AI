from pathlib import Path
from uuid import uuid4

import pytest
from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.api.field import (
    delete_daily_diary,
    delete_incident_report,
    delete_offence_seizure_report,
    delete_patrol_report,
    save_patrol_report_draft,
)
from app.core.config import Settings
from app.models import (
    DailyDiary,
    Evidence,
    FieldPatrolReport,
    FieldReportDeletionTombstone,
    IncidentReport,
    OffenceSeizureReport,
    User,
    UserRole,
)
from app.schemas.field_forms import PatrolReportSaveRequest


DELETE_ROUTES = [
    (DailyDiary, delete_daily_diary, "DAILY_DIARY", "diary_id"),
    (FieldPatrolReport, delete_patrol_report, "PATROL", "report_id"),
    (IncidentReport, delete_incident_report, "INCIDENT", "incident_id"),
    (OffenceSeizureReport, delete_offence_seizure_report, "OFFENCE_SEIZURE", "report_id"),
]


async def make_database():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as connection:
        for model in (
            User,
            DailyDiary,
            FieldPatrolReport,
            IncidentReport,
            OffenceSeizureReport,
            Evidence,
            FieldReportDeletionTombstone,
        ):
            await connection.run_sync(model.__table__.create)
    return engine, async_sessionmaker(engine, expire_on_commit=False)


@pytest.mark.asyncio
@pytest.mark.parametrize(("model", "delete_route", "report_type", "id_name"), DELETE_ROUTES)
async def test_deletes_owned_reports_and_related_evidence(
    tmp_path: Path,
    model,
    delete_route,
    report_type: str,
    id_name: str,
):
    engine, sessions = await make_database()
    storage_root = tmp_path / "uploads"
    evidence_path = storage_root / "evidence" / "report-photo.jpg"
    evidence_path.parent.mkdir(parents=True)
    evidence_path.write_bytes(b"evidence")
    settings = Settings(_env_file=None, upload_dir=storage_root)
    async with sessions() as session:
        officer = User(
            id=uuid4(),
            email=f"{report_type.lower()}@example.test",
            full_name="Field Officer",
            role=UserRole.FIELD_OFFICER,
        )
        report = model(
            officer_id=officer.id,
            status="DRAFT",
            client_operation_id=f"delete-{report_type.lower()}",
        )
        session.add_all([officer, report])
        await session.flush()
        evidence = Evidence(
            id=uuid4(),
            report_type=report_type,
            report_id=report.id,
            officer_id=officer.id,
            file_name="report-photo.jpg",
            storage_key="evidence/report-photo.jpg",
            file_type="image",
            file_size=8,
            mime_type="image/jpeg",
        )
        session.add(evidence)
        await session.commit()
        report_id = report.id
        evidence_id = evidence.id

        result = await delete_route(
            **{id_name: report_id},
            settings=settings,
            user=officer,
            session=session,
        )

        assert result["success"] is True
        assert result["physical_file_cleanup_pending"] is False
        assert await session.get(model, report_id) is None
        assert await session.get(Evidence, evidence_id) is None
        assert await session.scalar(
            select(FieldReportDeletionTombstone.id).where(
                FieldReportDeletionTombstone.report_id == report_id,
            )
        ) is not None
        assert not evidence_path.exists()
    await engine.dispose()


@pytest.mark.asyncio
async def test_deleted_patrol_idempotency_key_cannot_recreate_report():
    engine, sessions = await make_database()
    async with sessions() as session:
        officer = User(
            id=uuid4(),
            email="tombstone@example.test",
            full_name="Field Officer",
            role=UserRole.FIELD_OFFICER,
        )
        report = FieldPatrolReport(
            officer_id=officer.id,
            status="DRAFT",
            client_operation_id="patrol-create-operation",
        )
        session.add_all([officer, report])
        await session.commit()

        await delete_patrol_report(
            report.id,
            Settings(_env_file=None),
            officer,
            session,
        )
        with pytest.raises(HTTPException) as deleted:
            await save_patrol_report_draft(
                PatrolReportSaveRequest(
                    purpose="stale queued create",
                    client_operation_id="patrol-create-operation",
                ),
                officer,
                session,
            )
        assert deleted.value.status_code == 410
        assert await session.scalar(select(FieldPatrolReport.id)) is None
    await engine.dispose()


@pytest.mark.asyncio

@pytest.mark.asyncio
async def test_report_delete_rejects_another_officer_and_missing_report():
    engine, sessions = await make_database()
    async with sessions() as session:
        owner = User(
            id=uuid4(),
            email="owner@example.test",
            full_name="Owner",
            role=UserRole.FIELD_OFFICER,
        )
        other = User(
            id=uuid4(),
            email="other@example.test",
            full_name="Other",
            role=UserRole.FIELD_OFFICER,
        )
        report = FieldPatrolReport(
            officer_id=owner.id,
            status="SUBMITTED",
        )
        session.add_all([owner, other, report])
        await session.commit()

        # Another officer must not be able to delete this report.
        with pytest.raises(HTTPException) as forbidden:
            await delete_patrol_report(
                report.id,
                Settings(_env_file=None),
                other,
                session,
            )

        assert forbidden.value.status_code == 403
        assert await session.get(FieldPatrolReport, report.id) is not None

        # The owner is allowed to delete their own SUBMITTED report.
        await delete_patrol_report(
            report.id,
            Settings(_env_file=None),
            owner,
            session,
        )

        assert await session.get(FieldPatrolReport, report.id) is None

        # Deleting a report that does not exist must return 404.
        with pytest.raises(HTTPException) as missing:
            await delete_patrol_report(
                uuid4(),
                Settings(_env_file=None),
                owner,
                session,
            )

        assert missing.value.status_code == 404

    await engine.dispose()



@pytest.mark.asyncio
async def test_database_failure_rolls_back_report_and_evidence_deletion(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    engine, sessions = await make_database()
    settings = Settings(_env_file=None, upload_dir=tmp_path / "uploads")
    async with sessions() as session:
        officer = User(
            id=uuid4(),
            email="rollback@example.test",
            full_name="Field Officer",
            role=UserRole.FIELD_OFFICER,
        )
        report = IncidentReport(officer_id=officer.id, status="DRAFT")
        session.add_all([officer, report])
        await session.flush()
        evidence = Evidence(
            id=uuid4(),
            report_type="INCIDENT",
            report_id=report.id,
            officer_id=officer.id,
            file_name="missing.jpg",
            storage_key="evidence/missing.jpg",
            file_type="image",
            file_size=8,
            mime_type="image/jpeg",
        )
        session.add(evidence)
        await session.commit()
        report_id = report.id
        evidence_id = evidence.id

        async def fail_commit():
            raise RuntimeError("simulated commit failure")

        monkeypatch.setattr(session, "commit", fail_commit)
        with pytest.raises(HTTPException) as failure:
            await delete_incident_report(
                report_id,
                settings,
                officer,
                session,
            )
        assert failure.value.status_code == 500
        await session.rollback()
        assert await session.get(IncidentReport, report_id) is not None
        assert await session.get(Evidence, evidence_id) is not None
        assert await session.scalar(
            select(Evidence.id).where(Evidence.id == evidence_id)
        ) == evidence_id
    await engine.dispose()
