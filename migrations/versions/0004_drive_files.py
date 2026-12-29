"""CVs copied from Google Drive

Revision ID: 0004
Revises: 0003
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = '0004'
down_revision: str | None = '0003'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column('cv_files', sa.Column('modified', sa.String(40)))
    op.create_table(
        'drive_files',
        sa.Column('id', sa.String(200), primary_key=True),
        sa.Column('name', sa.String(300), nullable=False),
        sa.Column('folder', sa.String(300), nullable=False),
        sa.Column('modified', sa.String(40), nullable=False),
        sa.Column('md5', sa.String(64), nullable=False),
        sa.Column('cv_file_id', sa.Integer(), sa.ForeignKey('cv_files.id')),
        sa.Column('error', sa.Text()),
    )


def downgrade() -> None:
    op.drop_table('drive_files')
    op.drop_column('cv_files', 'modified')
