"""Add optional review leases without changing historical rows."""
from alembic import op
import sqlalchemy as sa

revision = '0003_review_queue'
down_revision = '0002_history'
branch_labels = None
depends_on = None


def upgrade():
    op.add_column('offers', sa.Column('lease_owner', sa.String(255), nullable=True))
    op.add_column('offers', sa.Column('lease_token', sa.String(36), nullable=True))
    op.add_column('offers', sa.Column('lease_expires_at', sa.DateTime(), nullable=True))
    op.create_index('ix_offers_review_queue', 'offers', ['review_status', 'lease_expires_at'])


def downgrade():
    op.drop_index('ix_offers_review_queue', table_name='offers')
    for name in ('lease_expires_at', 'lease_token', 'lease_owner'):
        op.drop_column('offers', name)
