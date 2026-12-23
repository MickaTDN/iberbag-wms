"""Join the three independently reviewed office schema revisions."""

revision = 'ddn_0027'
down_revision = ('ddn_0026', 'ddn_0026_iberbag_containers', 'ddn_0026_cosmo_opening')
branch_labels = None
depends_on = None


def upgrade():
    pass


def downgrade():
    raise RuntimeError('Restaurar backup reconciliado numa base separada.')
