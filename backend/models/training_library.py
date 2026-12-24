"""Training library — OneDrive courses, modules, tests, and who learns what (3 Dec 2026).

User ask: "give our training folder on OneDrive to the employee; after every module an
assessment, then he sees the next module; RMG and the Report Manager give the employee
his whole training plan". Decisions: AI drafts the test, RMG approves it; the employee
opens the files inside Orbit only (no OneDrive login); pass OR fail opens the next
module for now (`require_pass` exists for later); RMG / GM / the Report Manager assign.

* `training_courses`      — one per course folder in the OneDrive training folder
                            (source "onedrive"), or a course RMG uploads by hand
                            (source "upload").
* `training_modules`      — one per numbered sub-folder ("01 - Basics" → position 1).
                            `files` caches the folder's files; `key_points` is what RMG
                            types for a video-only module (the AI drafts from it).
* `training_assessments`  — the test of a module: draft (AI or typed) → approved.
* `training_assignments`  — a course (or some of its modules) given to one employee.
* `training_progress`     — one row per assigned module: locked · open · done.
* `training_attempts`     — every test the employee took, with the questions as asked.

User ids carry no FK; names are snapshotted.
"""
from __future__ import annotations

import sqlalchemy as sa

from models.base import Base


class TrainingCourse(Base):
    __tablename__ = "training_courses"

    id = sa.Column(sa.Integer, primary_key=True)
    title = sa.Column(sa.String(200), nullable=False)
    description = sa.Column(sa.Text, nullable=True)
    #: onedrive · upload
    source = sa.Column(sa.String(16), nullable=False, server_default="upload")
    drive_id = sa.Column(sa.String(200), nullable=True)
    item_id = sa.Column(sa.String(200), nullable=True, index=True)
    folder_path = sa.Column(sa.String(500), nullable=True)
    #: False once the folder disappeared from OneDrive (nothing is deleted)
    active = sa.Column(sa.Boolean, nullable=False, server_default=sa.true())
    last_synced_at = sa.Column(sa.DateTime(timezone=True), nullable=True)
    #: True = Admin / RMG set the module order by hand (0181): a sync keeps it
    custom_order = sa.Column(sa.Boolean, nullable=False, server_default=sa.false())
    order_set_by_name = sa.Column(sa.String(160), nullable=True)
    order_set_at = sa.Column(sa.DateTime(timezone=True), nullable=True)
    created_by_name = sa.Column(sa.String(160), nullable=True)
    created_at = sa.Column(sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now())
    updated_at = sa.Column(sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now())


class TrainingModule(Base):
    __tablename__ = "training_modules"

    id = sa.Column(sa.Integer, primary_key=True)
    course_id = sa.Column(sa.Integer, sa.ForeignKey("training_courses.id", ondelete="CASCADE"),
                          nullable=False, index=True)
    position = sa.Column(sa.Integer, nullable=False, server_default="1")
    title = sa.Column(sa.String(200), nullable=False)
    folder_name = sa.Column(sa.String(255), nullable=True)
    item_id = sa.Column(sa.String(200), nullable=True, index=True)
    description = sa.Column(sa.Text, nullable=True)
    key_points = sa.Column(sa.Text, nullable=True)
    #: [{"key", "name", "size", "mime", "kind", "source": onedrive|local, "item_id"|"url", "modified"}]
    files = sa.Column(sa.JSON, nullable=True)
    minutes = sa.Column(sa.Integer, nullable=True)
    active = sa.Column(sa.Boolean, nullable=False, server_default=sa.true())
    created_at = sa.Column(sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now())
    updated_at = sa.Column(sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now())


class TrainingAssessment(Base):
    """A test. `file_key` NULL = the module's final test (taken after every file);
    a file key = the test of that one file / video (4 Dec 2026). One test per
    (module, file) — partial unique indexes in migration 0172."""
    __tablename__ = "training_assessments"

    id = sa.Column(sa.Integer, primary_key=True)
    module_id = sa.Column(sa.Integer, sa.ForeignKey("training_modules.id", ondelete="CASCADE"),
                          nullable=False, index=True)
    file_key = sa.Column(sa.String(16), nullable=True)
    #: what RMG types about this file / video — the AI drafts the test from it
    key_points = sa.Column(sa.Text, nullable=True)
    #: draft · approved
    status = sa.Column(sa.String(16), nullable=False, server_default="draft")
    #: [{"id", "q", "options": [..], "correct": int, "why"}]
    questions = sa.Column(sa.JSON, nullable=False)
    pass_mark = sa.Column(sa.Integer, nullable=False, server_default="60")
    #: ai · manual
    drafted_by = sa.Column(sa.String(16), nullable=False, server_default="manual")
    model = sa.Column(sa.String(80), nullable=True)
    drafted_at = sa.Column(sa.DateTime(timezone=True), nullable=True)
    approved_by = sa.Column(sa.Integer, nullable=True)
    approved_by_name = sa.Column(sa.String(160), nullable=True)
    approved_at = sa.Column(sa.DateTime(timezone=True), nullable=True)
    updated_at = sa.Column(sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now())


class TrainingAssignment(Base):
    __tablename__ = "training_assignments"

    id = sa.Column(sa.Integer, primary_key=True)
    employee_id = sa.Column(sa.Integer, sa.ForeignKey("employees.id", ondelete="CASCADE"),
                            nullable=False, index=True)
    course_id = sa.Column(sa.Integer, sa.ForeignKey("training_courses.id", ondelete="CASCADE"),
                          nullable=False, index=True)
    title = sa.Column(sa.String(200), nullable=False)
    due_date = sa.Column(sa.Date, nullable=True)
    note = sa.Column(sa.Text, nullable=True)
    #: False (today's rule): any attempt opens the next module. True: only a pass does.
    require_pass = sa.Column(sa.Boolean, nullable=False, server_default=sa.false())
    #: 0183 (24 Dec 2026): TRUE = a module opens only when the one before is finished;
    #: FALSE = every module is open at once (files inside still go one by one).
    in_order = sa.Column(sa.Boolean, nullable=False, server_default=sa.true())
    #: Active · Completed · Cancelled
    status = sa.Column(sa.String(16), nullable=False, server_default="Active", index=True)
    assigned_by = sa.Column(sa.Integer, nullable=True)
    assigned_by_name = sa.Column(sa.String(160), nullable=True)
    #: rmg · manager
    assigned_as = sa.Column(sa.String(16), nullable=False, server_default="rmg")
    created_at = sa.Column(sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now())
    completed_at = sa.Column(sa.DateTime(timezone=True), nullable=True)


class TrainingProgress(Base):
    __tablename__ = "training_progress"

    id = sa.Column(sa.Integer, primary_key=True)
    assignment_id = sa.Column(sa.Integer, sa.ForeignKey("training_assignments.id", ondelete="CASCADE"),
                              nullable=False, index=True)
    module_id = sa.Column(sa.Integer, sa.ForeignKey("training_modules.id", ondelete="CASCADE"),
                          nullable=False, index=True)
    position = sa.Column(sa.Integer, nullable=False, server_default="1")
    due_date = sa.Column(sa.Date, nullable=True)
    #: locked · open · done
    status = sa.Column(sa.String(10), nullable=False, server_default="locked")
    opened_at = sa.Column(sa.DateTime(timezone=True), nullable=True)
    done_at = sa.Column(sa.DateTime(timezone=True), nullable=True)
    attempts = sa.Column(sa.Integer, nullable=False, server_default="0")
    best_score = sa.Column(sa.Numeric(5, 2), nullable=True)
    last_score = sa.Column(sa.Numeric(5, 2), nullable=True)
    passed = sa.Column(sa.Boolean, nullable=True)


class TrainingFileProgress(Base):
    """One row per file of an assigned module (4 Dec 2026): file 1 opens with the
    module, each next file opens when the one before is done (its test submitted, or
    "Mark as done" for a file with no test)."""
    __tablename__ = "training_file_progress"
    __table_args__ = (sa.UniqueConstraint("progress_id", "file_key", name="uq_training_file_progress"),)

    id = sa.Column(sa.Integer, primary_key=True)
    progress_id = sa.Column(sa.Integer, sa.ForeignKey("training_progress.id", ondelete="CASCADE"),
                            nullable=False, index=True)
    file_key = sa.Column(sa.String(16), nullable=False)
    #: locked · open · done
    status = sa.Column(sa.String(10), nullable=False, server_default="locked")
    opened_at = sa.Column(sa.DateTime(timezone=True), nullable=True)
    done_at = sa.Column(sa.DateTime(timezone=True), nullable=True)
    attempts = sa.Column(sa.Integer, nullable=False, server_default="0")
    best_score = sa.Column(sa.Numeric(5, 2), nullable=True)
    last_score = sa.Column(sa.Numeric(5, 2), nullable=True)
    passed = sa.Column(sa.Boolean, nullable=True)


class TrainingAttempt(Base):
    __tablename__ = "training_attempts"

    id = sa.Column(sa.Integer, primary_key=True)
    progress_id = sa.Column(sa.Integer, sa.ForeignKey("training_progress.id", ondelete="CASCADE"),
                            nullable=False, index=True)
    assessment_id = sa.Column(sa.Integer, nullable=True)
    #: NULL = the module's final test; a file key = that file's test
    file_key = sa.Column(sa.String(16), nullable=True)
    #: the questions as asked (with the answers) — a later edit of the test never changes it
    questions = sa.Column(sa.JSON, nullable=False)
    answers = sa.Column(sa.JSON, nullable=True)
    correct = sa.Column(sa.Integer, nullable=True)
    total = sa.Column(sa.Integer, nullable=True)
    score = sa.Column(sa.Numeric(5, 2), nullable=True)
    passed = sa.Column(sa.Boolean, nullable=True)
    started_at = sa.Column(sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now())
    submitted_at = sa.Column(sa.DateTime(timezone=True), nullable=True)
