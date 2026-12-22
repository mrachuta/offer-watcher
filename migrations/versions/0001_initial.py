"""Initial schema."""
from alembic import op
import sqlalchemy as sa

revision = "0001_initial"
down_revision = None
branch_labels = None
depends_on = None


def upgrade():
    op.create_table("offers", sa.Column("id", sa.Integer(), primary_key=True), sa.Column("watcher_id", sa.String(255), nullable=False), sa.Column("platform", sa.String(100), nullable=False), sa.Column("listing_id", sa.String(255), nullable=False), sa.Column("first_seen_at", sa.DateTime(), nullable=False), sa.Column("last_seen_at", sa.DateTime(), nullable=False), sa.Column("review_status", sa.String(50), nullable=False), sa.Column("delivery_status", sa.String(50), nullable=False), sa.UniqueConstraint("watcher_id", "platform", "listing_id", name="uq_offer_identity"))
    op.create_table("offer_events", sa.Column("id", sa.Integer(), primary_key=True), sa.Column("offer_id", sa.Integer(), sa.ForeignKey("offers.id"), nullable=False), sa.Column("event_type", sa.String(100), nullable=False), sa.Column("occurred_at", sa.DateTime(), nullable=False), sa.Column("details", sa.Text()))
    op.create_table("runtime_state", sa.Column("key", sa.String(255), primary_key=True), sa.Column("value", sa.Text(), nullable=False), sa.Column("updated_at", sa.DateTime(), nullable=False))
    op.create_table("scrape_runs", sa.Column("id", sa.Integer(), primary_key=True), sa.Column("watcher_id", sa.String(255), nullable=False), sa.Column("platform", sa.String(100), nullable=False), sa.Column("started_at", sa.DateTime(), nullable=False), sa.Column("finished_at", sa.DateTime()), sa.Column("status", sa.String(50), nullable=False))


def downgrade():
    op.drop_table("scrape_runs")
    op.drop_table("runtime_state")
    op.drop_table("offer_events")
    op.drop_table("offers")
