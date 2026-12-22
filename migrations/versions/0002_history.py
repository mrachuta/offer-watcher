"""Add nullable, explicitly displayable history fields."""
from alembic import op
import sqlalchemy as sa

revision = "0002_history"
down_revision = "0001_initial"
branch_labels = None
depends_on = None

def upgrade():
    for name, kind in [("title", sa.Text()), ("listing_url", sa.Text()), ("description", sa.Text()), ("original_price", sa.Numeric(14, 2)), ("original_currency", sa.String(10)), ("price_pln", sa.Numeric(14, 2)), ("stage", sa.String(100)), ("reason", sa.Text())]:
        op.add_column("offers", sa.Column(name, kind, nullable=True))
    for name, kind in [("stage", sa.String(100)), ("reason", sa.Text()), ("model", sa.String(255))]:
        op.add_column("offer_events", sa.Column(name, kind, nullable=True))

def downgrade():
    for name in ("model", "reason", "stage"):
        op.drop_column("offer_events", name)
    for name in ("reason", "stage", "price_pln", "original_currency", "original_price", "description", "listing_url", "title"):
        op.drop_column("offers", name)
