"""Task groups — team task management like IBM DOORS (21 Dec 2026).

Creates the nine tables of `models/task_groups.py`: groups, members (role per
person), items (tasks TASK-n and requirements REQ-n), comments, test specifications
(TS-n) with file versions, test cases (TC-n), test runs and the activity log. Only
the people added to a group see it. Nothing existing changes.

Revision ID: 0182
Revises: 0181
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0182"
down_revision = "0181"
branch_labels = None
depends_on = None

_TABLES = ('task_groups', 'task_group_members', 'task_items', 'task_comments', 'task_test_specs', 'task_test_spec_files', 'task_test_cases', 'task_test_runs', 'task_activity')


def upgrade() -> None:
    have = set(sa.inspect(op.get_bind()).get_table_names())
    if 'task_groups' not in have:
        op.create_table(
            'task_groups',
            sa.Column('id', sa.Integer(), primary_key=True),
            sa.Column('name', sa.String(160), nullable=False),
            sa.Column('description', sa.Text(), nullable=True),
            sa.Column('project_id', sa.Integer(), sa.ForeignKey('projects.id', ondelete='SET NULL'), nullable=True, index=True),
            sa.Column('color', sa.String(16), nullable=True),
            sa.Column('task_seq', sa.Integer(), nullable=False, server_default='0'),
            sa.Column('req_seq', sa.Integer(), nullable=False, server_default='0'),
            sa.Column('spec_seq', sa.Integer(), nullable=False, server_default='0'),
            sa.Column('archived_at', sa.DateTime(timezone=True), nullable=True),
            sa.Column('created_by', sa.Integer(), nullable=True),
            sa.Column('created_by_name', sa.String(160), nullable=True),
            sa.Column('created_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        )
    if 'task_group_members' not in have:
        op.create_table(
            'task_group_members',
            sa.Column('id', sa.Integer(), primary_key=True),
            sa.Column('group_id', sa.Integer(), sa.ForeignKey('task_groups.id', ondelete='CASCADE'), nullable=False, index=True),
            sa.Column('user_id', sa.Integer(), nullable=False, index=True),
            sa.Column('user_name', sa.String(160), nullable=True),
            sa.Column('role', sa.String(16), nullable=False, server_default='Member'),
            sa.Column('added_by', sa.Integer(), nullable=True),
            sa.Column('added_by_name', sa.String(160), nullable=True),
            sa.Column('added_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.UniqueConstraint('group_id', 'user_id', name='uq_task_group_member'),
        )
    if 'task_items' not in have:
        op.create_table(
            'task_items',
            sa.Column('id', sa.Integer(), primary_key=True),
            sa.Column('group_id', sa.Integer(), sa.ForeignKey('task_groups.id', ondelete='CASCADE'), nullable=False, index=True),
            sa.Column('kind', sa.String(16), nullable=False, server_default='task'),
            sa.Column('number', sa.Integer(), nullable=False),
            sa.Column('title', sa.String(240), nullable=False),
            sa.Column('description', sa.Text(), nullable=True),
            sa.Column('status', sa.String(20), nullable=False, server_default='Not Started', index=True),
            sa.Column('priority', sa.String(10), nullable=False, server_default='Medium'),
            sa.Column('assignee_id', sa.Integer(), nullable=True, index=True),
            sa.Column('reviewer_id', sa.Integer(), nullable=True),
            sa.Column('due_date', sa.Date(), nullable=True),
            sa.Column('estimate_hours', sa.Numeric(7, 2), nullable=True),
            sa.Column('blocked_reason', sa.Text(), nullable=True),
            sa.Column('blocked_by_id', sa.Integer(), sa.ForeignKey('task_items.id', ondelete='SET NULL'), nullable=True),
            sa.Column('blocked_since', sa.DateTime(timezone=True), nullable=True),
            sa.Column('requirement_id', sa.Integer(), sa.ForeignKey('task_items.id', ondelete='SET NULL'), nullable=True, index=True),
            sa.Column('parent_id', sa.Integer(), sa.ForeignKey('task_items.id', ondelete='SET NULL'), nullable=True),
            sa.Column('review_note', sa.Text(), nullable=True),
            sa.Column('completed_at', sa.DateTime(timezone=True), nullable=True),
            sa.Column('created_by', sa.Integer(), nullable=True),
            sa.Column('created_by_name', sa.String(160), nullable=True),
            sa.Column('created_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        )
    if 'task_comments' not in have:
        op.create_table(
            'task_comments',
            sa.Column('id', sa.Integer(), primary_key=True),
            sa.Column('item_id', sa.Integer(), sa.ForeignKey('task_items.id', ondelete='CASCADE'), nullable=False, index=True),
            sa.Column('user_id', sa.Integer(), nullable=True),
            sa.Column('user_name', sa.String(160), nullable=True),
            sa.Column('body', sa.Text(), nullable=False),
            sa.Column('mentions', sa.JSON(), nullable=True),
            sa.Column('files', sa.JSON(), nullable=True),
            sa.Column('created_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        )
    if 'task_test_specs' not in have:
        op.create_table(
            'task_test_specs',
            sa.Column('id', sa.Integer(), primary_key=True),
            sa.Column('group_id', sa.Integer(), sa.ForeignKey('task_groups.id', ondelete='CASCADE'), nullable=False, index=True),
            sa.Column('number', sa.Integer(), nullable=False),
            sa.Column('title', sa.String(240), nullable=False),
            sa.Column('description', sa.Text(), nullable=True),
            sa.Column('requirement_id', sa.Integer(), sa.ForeignKey('task_items.id', ondelete='SET NULL'), nullable=True, index=True),
            sa.Column('task_id', sa.Integer(), sa.ForeignKey('task_items.id', ondelete='SET NULL'), nullable=True, index=True),
            sa.Column('version', sa.Integer(), nullable=False, server_default='0'),
            sa.Column('created_by', sa.Integer(), nullable=True),
            sa.Column('created_by_name', sa.String(160), nullable=True),
            sa.Column('created_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        )
    if 'task_test_spec_files' not in have:
        op.create_table(
            'task_test_spec_files',
            sa.Column('id', sa.Integer(), primary_key=True),
            sa.Column('spec_id', sa.Integer(), sa.ForeignKey('task_test_specs.id', ondelete='CASCADE'), nullable=False, index=True),
            sa.Column('version', sa.Integer(), nullable=False),
            sa.Column('name', sa.String(240), nullable=False),
            sa.Column('url', sa.String(500), nullable=False),
            sa.Column('size', sa.Integer(), nullable=True),
            sa.Column('note', sa.Text(), nullable=True),
            sa.Column('uploaded_by', sa.Integer(), nullable=True),
            sa.Column('uploaded_by_name', sa.String(160), nullable=True),
            sa.Column('uploaded_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        )
    if 'task_test_cases' not in have:
        op.create_table(
            'task_test_cases',
            sa.Column('id', sa.Integer(), primary_key=True),
            sa.Column('spec_id', sa.Integer(), sa.ForeignKey('task_test_specs.id', ondelete='CASCADE'), nullable=False, index=True),
            sa.Column('number', sa.Integer(), nullable=False),
            sa.Column('title', sa.String(240), nullable=False),
            sa.Column('steps', sa.Text(), nullable=True),
            sa.Column('expected', sa.Text(), nullable=True),
            sa.Column('last_result', sa.String(12), nullable=False, server_default='Not run'),
            sa.Column('last_note', sa.Text(), nullable=True),
            sa.Column('last_run_at', sa.DateTime(timezone=True), nullable=True),
            sa.Column('last_run_by_name', sa.String(160), nullable=True),
        )
    if 'task_test_runs' not in have:
        op.create_table(
            'task_test_runs',
            sa.Column('id', sa.Integer(), primary_key=True),
            sa.Column('case_id', sa.Integer(), sa.ForeignKey('task_test_cases.id', ondelete='CASCADE'), nullable=False, index=True),
            sa.Column('result', sa.String(12), nullable=False),
            sa.Column('note', sa.Text(), nullable=True),
            sa.Column('run_by', sa.Integer(), nullable=True),
            sa.Column('run_by_name', sa.String(160), nullable=True),
            sa.Column('run_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        )
    if 'task_activity' not in have:
        op.create_table(
            'task_activity',
            sa.Column('id', sa.Integer(), primary_key=True),
            sa.Column('group_id', sa.Integer(), sa.ForeignKey('task_groups.id', ondelete='CASCADE'), nullable=False, index=True),
            sa.Column('item_id', sa.Integer(), sa.ForeignKey('task_items.id', ondelete='CASCADE'), nullable=True, index=True),
            sa.Column('spec_id', sa.Integer(), sa.ForeignKey('task_test_specs.id', ondelete='CASCADE'), nullable=True),
            sa.Column('user_id', sa.Integer(), nullable=True),
            sa.Column('user_name', sa.String(160), nullable=True),
            sa.Column('action', sa.String(40), nullable=False),
            sa.Column('detail', sa.Text(), nullable=True),
            sa.Column('created_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        )


def downgrade() -> None:
    have = set(sa.inspect(op.get_bind()).get_table_names())
    for name in reversed(_TABLES):
        if name in have:
            op.drop_table(name)
