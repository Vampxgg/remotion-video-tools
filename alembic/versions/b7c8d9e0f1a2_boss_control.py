"""Add independent BOSS control-plane tables to the existing PostgreSQL DB."""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql as pg

revision = "b7c8d9e0f1a2"
down_revision = "a1b2c3d4e5f6"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table("boss_control_nodes", sa.Column("id", sa.String(64), primary_key=True),
                    sa.Column("fingerprint", sa.String(64), nullable=False, unique=True),
                    sa.Column("port", sa.Integer, nullable=False, unique=True), sa.Column("document", pg.JSONB, nullable=False))
    op.create_table("boss_control_revisions", sa.Column("id", sa.String(64), primary_key=True),
                    sa.Column("parent_id", sa.String(64)), sa.Column("snapshot", pg.JSONB, nullable=False),
                    sa.Column("created_at", sa.DateTime(timezone=True), nullable=False))
    op.create_table("boss_control_imports", sa.Column("id", sa.String(64), primary_key=True),
                    sa.Column("revision_id", sa.String(64), nullable=False, index=True),
                    sa.Column("filename", sa.String(255), nullable=False), sa.Column("digest", sa.String(64), nullable=False),
                    sa.Column("mode", sa.String(16), nullable=False), sa.Column("preview", pg.JSONB, nullable=False),
                    sa.Column("created_at", sa.DateTime(timezone=True), nullable=False))
    op.create_table("boss_control_operations", sa.Column("id", sa.String(64), primary_key=True),
                    sa.Column("kind", sa.String(32), nullable=False), sa.Column("status", sa.String(32), nullable=False, index=True),
                    sa.Column("phase", sa.String(64), nullable=False), sa.Column("payload", pg.JSONB, nullable=False),
                    sa.Column("result", pg.JSONB, nullable=False), sa.Column("cancel_requested", sa.Boolean, nullable=False),
                    sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
                    sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False))
    op.create_table("boss_control_check_results", sa.Column("id", sa.String(64), primary_key=True),
                    sa.Column("operation_id", sa.String(64), nullable=False, index=True),
                    sa.Column("node_id", sa.String(64), nullable=False, index=True), sa.Column("fingerprint", sa.String(64), nullable=False),
                    sa.Column("egress_ip", pg.INET), sa.Column("result", pg.JSONB, nullable=False),
                    sa.Column("created_at", sa.DateTime(timezone=True), nullable=False))
    op.create_table("boss_control_events", sa.Column("id", sa.String(64), primary_key=True),
                    sa.Column("operation_id", sa.String(64)), sa.Column("message", sa.Text, nullable=False),
                    sa.Column("created_at", sa.DateTime(timezone=True), nullable=False))
    op.create_table("boss_control_state", sa.Column("id", sa.Integer, primary_key=True),
                    sa.Column("active_revision", sa.String(64), nullable=False), sa.Column("settings", pg.JSONB, nullable=False),
                    sa.Column("operation_id", sa.String(64)))


def downgrade():
    for table in ("state", "events", "check_results", "operations", "imports", "revisions", "nodes"):
        op.drop_table("boss_control_" + table)
