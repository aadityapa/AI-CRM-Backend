"""Remove the PI number from every tax invoice (27 Nov 2026).

User rule: once Finance generates the original invoice from a Proforma, the Proforma
and its PI number leave the tool. `services/proforma.convert_to_tax_invoice` now
clears `proforma_number` at conversion; this clears it on the tax invoices converted
before. Returned / live Proformas (kind = 'Proforma') keep theirs.
Downgrade is a no-op (the numbers are gone).
"""
from alembic import op

revision = "0164"
down_revision = "0163"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("UPDATE invoices SET proforma_number = NULL "
               "WHERE kind = 'Tax' AND proforma_number IS NOT NULL")


def downgrade():
    pass
