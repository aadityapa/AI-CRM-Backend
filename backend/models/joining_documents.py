"""Joining documents — the papers HR collects from a new joiner (26 Nov 2026).

User ask: a "Joining Documents" tab on the employee page, seen by HR only,
listing Last Company Appointment / Appraisal Letter, salary slips, experience
letter, degrees and marksheets, Aadhaar, PAN, photograph … in groups; Admin can
add to the list and the new document shows on every employee.

* `joining_document_types`      — the checklist Admin keeps (group · name ·
                                  hint · required · order · active).
* `employee_joining_documents`  — one row per (employee, document): the files
                                  uploaded (JSON list), and HR's verdict
                                  (verified / not applicable) with a note.

Files are stored under `crm_uploads/joining_documents/<employee id>/` and are
NEVER served by `/api/crm-files` (refused there) — only through the HR-gated
route `GET /api/joining-document-files/{id}/{name}`.
"""
from __future__ import annotations

import sqlalchemy as sa

from models.base import Base


class JoiningDocumentType(Base):
    __tablename__ = "joining_document_types"

    id = sa.Column(sa.Integer, primary_key=True)
    group_name = sa.Column(sa.String(80), nullable=False)
    name = sa.Column(sa.String(160), nullable=False)
    description = sa.Column(sa.String(400), nullable=True)
    required = sa.Column(sa.Boolean, nullable=False, server_default=sa.true())
    sort_order = sa.Column(sa.Integer, nullable=False, server_default="0")
    is_active = sa.Column(sa.Boolean, nullable=False, server_default=sa.true())
    created_by_name = sa.Column(sa.String(160), nullable=True)
    created_at = sa.Column(sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now())
    updated_at = sa.Column(sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now())

    __table_args__ = (sa.UniqueConstraint("group_name", "name", name="uq_joining_document_type"),)


class EmployeeJoiningDocument(Base):
    __tablename__ = "employee_joining_documents"

    id = sa.Column(sa.Integer, primary_key=True)
    employee_id = sa.Column(sa.Integer, sa.ForeignKey("employees.id", ondelete="CASCADE"),
                            nullable=False, index=True)
    document_type_id = sa.Column(sa.Integer, sa.ForeignKey("joining_document_types.id", ondelete="CASCADE"),
                                 nullable=False)
    #: [{name: "<uuid>.pdf", original, size, uploaded_by_name, uploaded_at}]
    files = sa.Column(sa.JSON, nullable=True)
    #: None (follows the files: received / missing) | "verified" | "not_applicable"
    status = sa.Column(sa.String(24), nullable=True)
    note = sa.Column(sa.String(500), nullable=True)
    checked_by_name = sa.Column(sa.String(160), nullable=True)
    checked_at = sa.Column(sa.DateTime(timezone=True), nullable=True)
    updated_at = sa.Column(sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now())

    __table_args__ = (sa.UniqueConstraint("employee_id", "document_type_id",
                                          name="uq_employee_joining_document"),)
