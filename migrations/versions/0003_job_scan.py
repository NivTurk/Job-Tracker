"""job scan

Revision ID: 0003
Revises: 0002
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = '0003'
down_revision: str | None = '0002'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        'job_leads',
        sa.Column('id', sa.Integer(), primary_key=True),
        sa.Column('dedupe_key', sa.String(500), nullable=False),
        sa.Column('source', sa.String(64), nullable=False),
        sa.Column('company', sa.String(200), nullable=False),
        sa.Column('title', sa.String(300), nullable=False),
        sa.Column('location', sa.String(200), nullable=False),
        sa.Column('url', sa.String(2000), nullable=False),
        sa.Column('jd_text', sa.Text(), nullable=False),
        sa.Column('score', sa.Integer(), nullable=False),
        sa.Column('reason', sa.Text(), nullable=False),
        sa.Column('judged_by', sa.String(16), nullable=False),
        sa.Column('status', sa.String(16), nullable=False),
        sa.Column('application_id', sa.Integer(), sa.ForeignKey('applications.id', ondelete='SET NULL')),
        sa.Column('found_at', sa.DateTime(), nullable=False),
        sa.Column('notified_at', sa.DateTime()),
    )
    op.create_index('ix_job_leads_dedupe_key', 'job_leads', ['dedupe_key'], unique=True)
    op.create_index('ix_job_leads_score', 'job_leads', ['score'])
    op.create_index('ix_job_leads_status', 'job_leads', ['status'])
    op.create_table(
        'scan_runs',
        sa.Column('id', sa.Integer(), primary_key=True),
        sa.Column('started_at', sa.DateTime(), nullable=False),
        sa.Column('finished_at', sa.DateTime()),
        sa.Column('trigger', sa.String(16), nullable=False),
        sa.Column('fetched', sa.Integer(), nullable=False),
        sa.Column('judged', sa.Integer(), nullable=False),
        sa.Column('relevant', sa.Integer(), nullable=False),
        sa.Column('notified', sa.Integer(), nullable=False),
        sa.Column('waiting', sa.Integer(), nullable=False),
        sa.Column('problems', sa.Text(), nullable=False),
    )
    op.create_index('ix_scan_runs_started_at', 'scan_runs', ['started_at'])


def downgrade() -> None:
    op.drop_table('scan_runs')
    op.drop_table('job_leads')
