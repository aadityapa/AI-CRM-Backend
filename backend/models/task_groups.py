"""Task groups — team task management like IBM DOORS (21 Dec 2026).

A Team Lead (or Manager, RMG / GM, Admin / CEO) makes a GROUP, adds teammates and
managers with a role, and the group works its tasks through five statuses
(Not Started · In Progress · Blocked · Code Review · Completed). Requirements,
test specifications (a document with versions + test cases with pass / fail runs)
and the links between them give DOORS-style traceability.

* `task_groups`            — the group (name, project, counters for the codes).
* `task_group_members`     — who is in it and their role (Owner · Manager ·
                             Reviewer · Member · Viewer). Only members see a group.
* `task_items`             — a task (TASK-n) or a requirement (REQ-n) of a group.
* `task_comments`          — comments on an item (mentions + attached files).
* `task_test_specs`        — a test specification (TS-n), linked to a requirement
                             and / or a task.
* `task_test_spec_files`   — every uploaded version of the spec document.
* `task_test_cases`        — the spec's test cases (TC-n) with the last result.
* `task_test_runs`         — every pass / fail recorded on a test case.
* `task_activity`          — everything that happened in the group, newest first.

User ids are plain integers with no FK (like the other logs) so history outlives a
deleted login; names are snapshotted.
"""
from __future__ import annotations

import sqlalchemy as sa

from models.base import Base

_NOW = sa.func.now()


class TaskGroup(Base):
    __tablename__ = "task_groups"

    id = sa.Column(sa.Integer, primary_key=True)
    name = sa.Column(sa.String(160), nullable=False)
    description = sa.Column(sa.Text, nullable=True)
    project_id = sa.Column(sa.Integer, sa.ForeignKey("projects.id", ondelete="SET NULL"), nullable=True, index=True)
    color = sa.Column(sa.String(16), nullable=True)
    task_seq = sa.Column(sa.Integer, nullable=False, server_default="0")
    req_seq = sa.Column(sa.Integer, nullable=False, server_default="0")
    spec_seq = sa.Column(sa.Integer, nullable=False, server_default="0")
    archived_at = sa.Column(sa.DateTime(timezone=True), nullable=True)
    created_by = sa.Column(sa.Integer, nullable=True)
    created_by_name = sa.Column(sa.String(160), nullable=True)
    created_at = sa.Column(sa.DateTime(timezone=True), nullable=False, server_default=_NOW)
    updated_at = sa.Column(sa.DateTime(timezone=True), nullable=False, server_default=_NOW)


class TaskGroupMember(Base):
    __tablename__ = "task_group_members"
    __table_args__ = (sa.UniqueConstraint("group_id", "user_id", name="uq_task_group_member"),)

    id = sa.Column(sa.Integer, primary_key=True)
    group_id = sa.Column(sa.Integer, sa.ForeignKey("task_groups.id", ondelete="CASCADE"), nullable=False, index=True)
    user_id = sa.Column(sa.Integer, nullable=False, index=True)
    user_name = sa.Column(sa.String(160), nullable=True)
    role = sa.Column(sa.String(16), nullable=False, server_default="Member")
    added_by = sa.Column(sa.Integer, nullable=True)
    added_by_name = sa.Column(sa.String(160), nullable=True)
    added_at = sa.Column(sa.DateTime(timezone=True), nullable=False, server_default=_NOW)


class TaskItem(Base):
    __tablename__ = "task_items"

    id = sa.Column(sa.Integer, primary_key=True)
    group_id = sa.Column(sa.Integer, sa.ForeignKey("task_groups.id", ondelete="CASCADE"), nullable=False, index=True)
    kind = sa.Column(sa.String(16), nullable=False, server_default="task")      # task | requirement
    number = sa.Column(sa.Integer, nullable=False)
    title = sa.Column(sa.String(240), nullable=False)
    description = sa.Column(sa.Text, nullable=True)
    status = sa.Column(sa.String(20), nullable=False, server_default="Not Started", index=True)
    priority = sa.Column(sa.String(10), nullable=False, server_default="Medium")
    assignee_id = sa.Column(sa.Integer, nullable=True, index=True)
    reviewer_id = sa.Column(sa.Integer, nullable=True)
    due_date = sa.Column(sa.Date, nullable=True)
    estimate_hours = sa.Column(sa.Numeric(7, 2), nullable=True)
    blocked_reason = sa.Column(sa.Text, nullable=True)
    blocked_by_id = sa.Column(sa.Integer, sa.ForeignKey("task_items.id", ondelete="SET NULL"), nullable=True)
    blocked_since = sa.Column(sa.DateTime(timezone=True), nullable=True)
    requirement_id = sa.Column(sa.Integer, sa.ForeignKey("task_items.id", ondelete="SET NULL"), nullable=True, index=True)
    parent_id = sa.Column(sa.Integer, sa.ForeignKey("task_items.id", ondelete="SET NULL"), nullable=True)
    review_note = sa.Column(sa.Text, nullable=True)
    completed_at = sa.Column(sa.DateTime(timezone=True), nullable=True)
    created_by = sa.Column(sa.Integer, nullable=True)
    created_by_name = sa.Column(sa.String(160), nullable=True)
    created_at = sa.Column(sa.DateTime(timezone=True), nullable=False, server_default=_NOW)
    updated_at = sa.Column(sa.DateTime(timezone=True), nullable=False, server_default=_NOW)


class TaskComment(Base):
    __tablename__ = "task_comments"

    id = sa.Column(sa.Integer, primary_key=True)
    item_id = sa.Column(sa.Integer, sa.ForeignKey("task_items.id", ondelete="CASCADE"), nullable=False, index=True)
    user_id = sa.Column(sa.Integer, nullable=True)
    user_name = sa.Column(sa.String(160), nullable=True)
    body = sa.Column(sa.Text, nullable=False)
    mentions = sa.Column(sa.JSON, nullable=True)
    files = sa.Column(sa.JSON, nullable=True)
    created_at = sa.Column(sa.DateTime(timezone=True), nullable=False, server_default=_NOW)


class TaskTestSpec(Base):
    __tablename__ = "task_test_specs"

    id = sa.Column(sa.Integer, primary_key=True)
    group_id = sa.Column(sa.Integer, sa.ForeignKey("task_groups.id", ondelete="CASCADE"), nullable=False, index=True)
    number = sa.Column(sa.Integer, nullable=False)
    title = sa.Column(sa.String(240), nullable=False)
    description = sa.Column(sa.Text, nullable=True)
    requirement_id = sa.Column(sa.Integer, sa.ForeignKey("task_items.id", ondelete="SET NULL"), nullable=True, index=True)
    task_id = sa.Column(sa.Integer, sa.ForeignKey("task_items.id", ondelete="SET NULL"), nullable=True, index=True)
    version = sa.Column(sa.Integer, nullable=False, server_default="0")
    created_by = sa.Column(sa.Integer, nullable=True)
    created_by_name = sa.Column(sa.String(160), nullable=True)
    created_at = sa.Column(sa.DateTime(timezone=True), nullable=False, server_default=_NOW)
    updated_at = sa.Column(sa.DateTime(timezone=True), nullable=False, server_default=_NOW)


class TaskTestSpecFile(Base):
    __tablename__ = "task_test_spec_files"

    id = sa.Column(sa.Integer, primary_key=True)
    spec_id = sa.Column(sa.Integer, sa.ForeignKey("task_test_specs.id", ondelete="CASCADE"), nullable=False, index=True)
    version = sa.Column(sa.Integer, nullable=False)
    name = sa.Column(sa.String(240), nullable=False)
    url = sa.Column(sa.String(500), nullable=False)
    size = sa.Column(sa.Integer, nullable=True)
    note = sa.Column(sa.Text, nullable=True)
    uploaded_by = sa.Column(sa.Integer, nullable=True)
    uploaded_by_name = sa.Column(sa.String(160), nullable=True)
    uploaded_at = sa.Column(sa.DateTime(timezone=True), nullable=False, server_default=_NOW)


class TaskTestCase(Base):
    __tablename__ = "task_test_cases"

    id = sa.Column(sa.Integer, primary_key=True)
    spec_id = sa.Column(sa.Integer, sa.ForeignKey("task_test_specs.id", ondelete="CASCADE"), nullable=False, index=True)
    number = sa.Column(sa.Integer, nullable=False)
    title = sa.Column(sa.String(240), nullable=False)
    steps = sa.Column(sa.Text, nullable=True)
    expected = sa.Column(sa.Text, nullable=True)
    last_result = sa.Column(sa.String(12), nullable=False, server_default="Not run")
    last_note = sa.Column(sa.Text, nullable=True)
    last_run_at = sa.Column(sa.DateTime(timezone=True), nullable=True)
    last_run_by_name = sa.Column(sa.String(160), nullable=True)


class TaskTestRun(Base):
    __tablename__ = "task_test_runs"

    id = sa.Column(sa.Integer, primary_key=True)
    case_id = sa.Column(sa.Integer, sa.ForeignKey("task_test_cases.id", ondelete="CASCADE"), nullable=False, index=True)
    result = sa.Column(sa.String(12), nullable=False)
    note = sa.Column(sa.Text, nullable=True)
    run_by = sa.Column(sa.Integer, nullable=True)
    run_by_name = sa.Column(sa.String(160), nullable=True)
    run_at = sa.Column(sa.DateTime(timezone=True), nullable=False, server_default=_NOW)


class TaskActivity(Base):
    __tablename__ = "task_activity"

    id = sa.Column(sa.Integer, primary_key=True)
    group_id = sa.Column(sa.Integer, sa.ForeignKey("task_groups.id", ondelete="CASCADE"), nullable=False, index=True)
    item_id = sa.Column(sa.Integer, sa.ForeignKey("task_items.id", ondelete="CASCADE"), nullable=True, index=True)
    spec_id = sa.Column(sa.Integer, sa.ForeignKey("task_test_specs.id", ondelete="CASCADE"), nullable=True)
    user_id = sa.Column(sa.Integer, nullable=True)
    user_name = sa.Column(sa.String(160), nullable=True)
    action = sa.Column(sa.String(40), nullable=False)
    detail = sa.Column(sa.Text, nullable=True)
    created_at = sa.Column(sa.DateTime(timezone=True), nullable=False, server_default=_NOW)
