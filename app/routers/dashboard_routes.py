"""
Institutional dashboard routes (mounted at /api/dashboard).
"""

from __future__ import annotations

import csv
import io
from datetime import datetime
from typing import Annotated, List

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import StreamingResponse

from app.api.deps import get_current_active_user
from app.database import events_collection, users_collection, venues_collection, audit_logs_collection, registrations_collection
from app.middleware.auth import require_roles
from app.models.base import to_object_id
from app.models.enums import EventStatus, Role, Club, Department, NAACCriterion
from app.models.user import UserInDB

router = APIRouter(prefix="/api/dashboard", tags=["Dashboard"])


def _can_access_event_roster(event: dict, user: UserInDB) -> bool:
    """Security check to ensure users only see rosters for events they manage."""
    role = user.role
    
    if role == Role.SUPER_DEAN:
        return True
        
    if role == Role.FACULTY:
        for f in event.get("facultyIncharge", []):
            if (user.erp and user.erp in f) or (user.name and user.name in f):
                return True
        return False
        
    if role == Role.CLUB_LEAD:
        if str(event.get("createdBy")) == user.id or str(event.get("coAuthorId")) == user.id:
            return True
        if user.club and event.get("organizingClub") == user.club.value:
            return True
        for c in event.get("clubLeads", []):
            if (user.erp and user.erp in c) or (user.name and user.name in c):
                return True
        return False

    if role == Role.STUDENT_COORDINATOR:
        for c in event.get("studentCoordinators", []):
            if (user.erp and user.erp in c) or (user.name and user.name in c):
                return True
        return False

    return False


async def _get_roster_data(event: dict) -> list[dict]:
    """Helper to fetch and format student details for an event, including custom form answers."""
    student_ids_raw = event.get("registeredStudents") or []
    student_oids = []
    for sid in student_ids_raw:
        try:
            student_oids.append(to_object_id(str(sid)))
        except ValueError:
            continue

    students: list[dict] = []
    if student_oids:
        # 1. Fetch core user data
        cursor = users_collection().find(
            {"_id": {"$in": student_oids}},
            {"name": 1, "rollNumber": 1, "erp": 1, "department": 1, "year": 1, "email": 1, "phone": 1},
        )
        docs = await cursor.to_list(length=len(student_oids))
        by_id = {str(d["_id"]): d for d in docs}
        
        # 2. Fetch registration custom answers
        event_id = event["_id"]
        reg_cursor = registrations_collection().find({"eventId": event_id, "studentId": {"$in": student_oids}})
        regs = await reg_cursor.to_list(length=len(student_oids))
        reg_by_student = {str(r["studentId"]): r.get("custom_answers", {}) for r in regs}

        # 3. Combine and format
        for sid in student_ids_raw:
            doc = by_id.get(str(sid))
            if doc is not None:
                students.append({
                    "id": str(doc["_id"]),
                    "name": doc.get("name"),
                    "rollNumber": doc.get("rollNumber"),
                    "erp": doc.get("erp"),
                    "department": doc.get("department"),
                    "year": doc.get("year"),
                    "email": doc.get("email"),
                    "phone": doc.get("phone"),
                    "custom_answers": reg_by_student.get(str(sid), {})
                })
    return students


# --------------------------------------------------------------------------- #
# 1. GET /api/dashboard/events/{event_id}/roster
# --------------------------------------------------------------------------- #
@router.get("/events/{event_id}/roster")
async def event_roster(
    event_id: str,
    current_user: Annotated[
        UserInDB,
        Depends(require_roles(
            Role.SUPER_DEAN,
            Role.FACULTY,
            Role.CLUB_LEAD,
            Role.STUDENT_COORDINATOR,
        )),
    ],
) -> dict:
    try:
        event_oid = to_object_id(event_id)
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid event ID format.")

    event = await events_collection().find_one({"_id": event_oid})
    if event is None:
        raise HTTPException(status_code=404, detail="Event not found.")

    if not _can_access_event_roster(event, current_user):
        raise HTTPException(status_code=403, detail="You do not have permission to view this event's roster.")

    students = await _get_roster_data(event)

    return {
        "eventId": event_id,
        "eventTitle": event.get("title"),
        "eventStatus": event.get("status"),
        "venueName": event.get("venueName"),
        "startTime": event.get("startTime"),
        "endTime": event.get("endTime"),
        "capacity": event.get("capacity"),
        "registeredCount": len(students),
        "seatsRemaining": max(event.get("capacity", 0) - len(students), 0) if event.get("capacity") else None,
        "roster": students,
    }


# --------------------------------------------------------------------------- #
# 1B. GET /api/dashboard/events/{event_id}/roster/export (CSV)
# --------------------------------------------------------------------------- #
@router.get("/events/{event_id}/roster/export")
async def export_event_roster(
    event_id: str,
    current_user: Annotated[
        UserInDB,
        Depends(require_roles(
            Role.SUPER_DEAN,
            Role.FACULTY,
            Role.CLUB_LEAD,
            Role.STUDENT_COORDINATOR,
        )),
    ],
) -> StreamingResponse:
    try:
        event_oid = to_object_id(event_id)
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid event ID format.")

    event = await events_collection().find_one({"_id": event_oid})
    if event is None:
        raise HTTPException(status_code=404, detail="Event not found.")

    if not _can_access_event_roster(event, current_user):
        raise HTTPException(status_code=403, detail="You do not have permission to export this event's roster.")

    students = await _get_roster_data(event)

    buf = io.StringIO()
    writer = csv.writer(buf, quoting=csv.QUOTE_MINIMAL, lineterminator="\r\n")
    
    # Extract unique custom question headers across all students
    custom_headers = set()
    for s in students:
        custom_headers.update(s.get("custom_answers", {}).keys())
    custom_headers = sorted(list(custom_headers))

    writer.writerow(["Name", "Roll Number", "ERP", "Department", "Year", "Email", "Phone"] + custom_headers)

    for s in students:
        row = [
            s.get("name") or "—",
            s.get("rollNumber") or "—",
            s.get("erp") or "—",
            s.get("department") or "—",
            s.get("year") or "—",
            s.get("email") or "—",
            s.get("phone") or "—",
        ]
        # Add custom answers in the correct order
        for h in custom_headers:
            row.append(s.get("custom_answers", {}).get(h, "—"))
            
        writer.writerow(row)

    content = buf.getvalue().encode("utf-8-sig")
    safe_title = "".join(c for c in event.get("title", "Event") if c.isalnum() or c in " -_").strip().replace(" ", "_")

    return StreamingResponse(
        iter([content]),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="roster_{safe_title}.csv"', "Cache-Control": "no-store"},
    )


# (Keep the rest of the dashboard routes - stats, vetting, analytics, audit-logs, naac-export, venues, clubs, metadata - exactly as they are in your current file)