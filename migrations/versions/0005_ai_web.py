"""Add AI/web operator fields to offers and audit fields to offer_events."""
from alembic import op
import sqlalchemy as sa

revision = '0005_ai_web'
down_revision = '0004_acquisition'
branch_labels = None
depends_on = None


def upgrade():
    op.add_column('offers', sa.Column('domain_metadata_json', sa.Text(), nullable=True))
    op.add_column('offers', sa.Column('confidence', sa.Float(), nullable=True))
    op.add_column('offers', sa.Column('vision_checked', sa.Boolean(), nullable=True))
    op.add_column('offers', sa.Column('operator_verdict', sa.String(50), nullable=True))
    op.add_column('offers', sa.Column('slack_ts', sa.String(100), nullable=True))
    op.add_column('offers', sa.Column('processing_at', sa.DateTime(), nullable=True))
    op.create_index('ix_offers_processing_at', 'offers', ['processing_at'])
    op.create_index('ix_offers_review_status', 'offers', ['review_status'])
    op.add_column('offer_events', sa.Column('action', sa.String(100), nullable=True))
    op.add_column('offer_events', sa.Column('confidence', sa.Float(), nullable=True))
    op.add_column('offer_events', sa.Column('metadata_json', sa.Text(), nullable=True))


def downgrade():
    op.drop_column('offer_events', 'metadata_json')
    op.drop_column('offer_events', 'confidence')
    op.drop_column('offer_events', 'action')
    op.drop_index('ix_offers_review_status', table_name='offers')
    op.drop_index('ix_offers_processing_at', table_name='offers')
    op.drop_column('offers', 'processing_at')
    op.drop_column('offers', 'slack_ts')
    op.drop_column('offers', 'operator_verdict')
    op.drop_column('offers', 'vision_checked')
    op.drop_column('offers', 'confidence')
    op.drop_column('offers', 'domain_metadata_json')
