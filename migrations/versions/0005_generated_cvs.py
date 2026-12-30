"""CVs created by the app

Revision ID: 0005
Revises: 0004
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = '0005'
down_revision: str | None = '0004'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column('cv_files', sa.Column('generated', sa.Boolean(), nullable=False, server_default=sa.false()))
    op.create_table(
        'generated_cvs',
        sa.Column('id', sa.Integer(), primary_key=True),
        sa.Column('application_id', sa.Integer(), sa.ForeignKey('applications.id', ondelete='CASCADE'), nullable=False),
        sa.Column('status', sa.String(16), nullable=False),
        sa.Column('error', sa.Text()),
        sa.Column('cv_file_id', sa.Integer(), sa.ForeignKey('cv_files.id')),
        sa.Column('docx_file_id', sa.Integer(), sa.ForeignKey('cv_files.id')),
        sa.Column('report', sa.JSON(), nullable=False),
        sa.Column('drive_url', sa.String(500)),
        sa.Column('drive_error', sa.Text()),
        sa.Column('created_at', sa.DateTime(), nullable=False),
    )
    op.create_index('ix_generated_cvs_application_id', 'generated_cvs', ['application_id'])


def downgrade() -> None:
    op.drop_table('generated_cvs')
    op.drop_column('cv_files', 'generated')
