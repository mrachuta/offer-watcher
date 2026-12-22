"""Add acquisition deferral, bounded photo references, and run summaries."""
from alembic import op
import sqlalchemy as sa

revision = '0004_acquisition'
down_revision = '0003_review_queue'
branch_labels = None
depends_on = None


def upgrade():
    op.add_column('offers', sa.Column('image_urls', sa.Text(), nullable=True))
    op.add_column('offers', sa.Column('defer_until', sa.DateTime(), nullable=True))
    op.add_column('scrape_runs', sa.Column('summary', sa.Text(), nullable=True))
    op.create_index('ix_offers_defer_until', 'offers', ['defer_until'])


def downgrade():
    op.drop_index('ix_offers_defer_until', table_name='offers')
    op.drop_column('scrape_runs', 'summary')
    op.drop_column('offers', 'defer_until')
    op.drop_column('offers', 'image_urls')
