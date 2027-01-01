"""Explicit maintenance-only runtime grants; never create roles or persist passwords."""
import argparse
import re
from sqlalchemy import inspect, text

IMMUTABLE = {'iberbag_container_receipts', 'iberbag_container_pallets', 'iberbag_container_movements','cosmo_packings','cosmo_packing_actions','cosmo_packing_documents','cosmo_receptions','cosmo_pallets','cosmo_operations','cosmo_reviews','physical_locations','physical_location_access','physical_location_events','alcobre_inventory_checks','alcobre_inventory_reviews','alcobre_inventory_operations','alcobre_inventory_documents','alcobre_dispatch_revisions','alcobre_dispatch_operations','alcobre_dispatch_events','alcobre_dispatch_documents','alcobre_owners','alcobre_reviews','alcobre_actions','alcobre_bobines','alcobre_placements','nkt_inventory_checks','nkt_inventory_reviews','nkt_inventory_incidents','nkt_plan_revisions','nkt_operations','nkt_corrections','nkt_stock_events','nkt_documents','nkt_receiving_reviews','nkt_containers','nkt_owners','nkt_reviews','nkt_pallets','valmet_import_drafts','valmet_import_revisions','valmet_import_confirmations','audit', 'dispatch_documents', 'receipt_documents', 'stock_adjustments',
             'lot_resolutions', 'preparation_completions', 'preparation_compensations',
             'customer_pending', 'pending_allocations', 'allocation_collections',
             'physical_location_claims', 'load_numbers', 'valmet_owners', 'valmet_units',
             'valmet_numbers', 'valmet_identifications', 'valmet_items',
             'valmet_plan_revisions','valmet_reservations','valmet_handling',
             'valmet_shipments','valmet_shipment_lines','valmet_occurrences','valmet_relocations','valmet_documents',
             'valmet_rolls','valmet_roll_events','valmet_counts','valmet_control_moves','valmet_inventory_decisions','valmet_control_documents'}
IMMUTABLE |= {'receipt_corrections', 'receipt_correction_documents', 'receipt_occurrence_proofs', 'receipt_putaway_replacements'}
IMMUTABLE |= {'iberbag_dispatch_seeds', 'iberbag_dispatch_numbers', 'iberbag_pending_decisions', 'iberbag_loading_events', 'iberbag_pick_collections', 'iberbag_pick_proofs'}
IBERBAG_PHASE_2B_BOOKS = {'iberbag_allocation_events', 'iberbag_discount_proofs'}
IBERBAG_PHASE_2C_BOOKS = {'iberbag_dispatch_revisions', 'iberbag_dispatch_moves'}
IMMUTABLE |= IBERBAG_PHASE_2B_BOOKS | IBERBAG_PHASE_2C_BOOKS
RELEASED_COMPENSATION = 'ddn_iberbag_released_compensation(integer,text,text,text,text,boolean,integer,integer)'
REVISION_FUNCTIONS = ('ddn_iberbag_revision_groups(integer)', 'ddn_iberbag_revision_open(integer)',
                      'ddn_iberbag_revision_lot(text)')
PHYSICAL_PROOF_FUNCTIONS = ('ddn_iberbag_rack_vacancies(integer)', 'ddn_iberbag_dispatch_stock_clear(integer,boolean)')
READ_ONLY = {'cosmo_packing_states','cosmo_packing_lines','cosmo_packing_picks','cosmo_packing_ledger','cosmo_packing_moves','physical_staging_areas','physical_staging_positions','physical_staging_events','cosmo_states','physical_location_state','alcobre_owners','nkt_owners','valmet_owners','valmet_positions','valmet_rolls','valmet_roll_states'}
READ_ONLY.add('receipt_occurrence_resolutions')


def role_flags(connection, role):
    row = connection.execute(text('SELECT oid,rolsuper,rolcreatedb,rolcreaterole,rolreplication,rolbypassrls FROM pg_roles WHERE rolname=:r'), {'r':role}).first()
    if row is None or any(row[1:]): raise ValueError('Conta inexistente ou com privilégios administrativos.')
    if connection.scalar(text('SELECT count(*) FROM pg_auth_members WHERE member=:oid'), {'oid':row[0]}):
        raise ValueError('Conta de execução não pode herdar outros roles.')
    return row[0]


def validate_runtime(connection, role=None):
    if role is None and connection.get_isolation_level() != 'READ COMMITTED':
        raise ValueError('Conta web exige READ COMMITTED para revalidar após locks; não alterar isolamento automaticamente.')
    role = role or connection.scalar(text('SELECT current_user'))
    oid = role_flags(connection, role)
    if connection.scalar(text('SELECT count(*) FROM pg_database WHERE datname=current_database() AND datdba=:oid'), {'oid':oid}):
        raise ValueError('Conta web não pode ser owner da base.')
    if connection.scalar(text("SELECT has_database_privilege(:r,current_database(),'CREATE')"), {'r':role}):
        raise ValueError('Conta web não pode criar esquemas na base.')
    # Inspect persistent schemas including pg_catalog, not just current_schema.
    # has_*_privilege includes PUBLIC and other effective grants.
    if connection.scalar(text('''SELECT count(*) FROM pg_namespace n
            WHERE n.nspname !~ '^pg_(toast_)?temp_[0-9]+$'
            AND (n.nspowner=:oid OR has_schema_privilege(:r,n.oid,'CREATE'))'''), {'oid':oid,'r':role}):
        raise ValueError('Conta web não pode possuir ou criar objetos em esquemas da base.')
    if connection.scalar(text('''SELECT count(*) FROM (
            SELECT relnamespace AS namespace, relowner AS owner FROM pg_class
            UNION ALL SELECT pronamespace, proowner FROM pg_proc
            UNION ALL SELECT typnamespace, typowner FROM pg_type) o
            JOIN pg_namespace n ON n.oid=o.namespace
            WHERE n.nspname !~ '^pg_(toast_)?temp_[0-9]+$'
            AND o.owner=:oid'''), {'oid':oid}):
        raise ValueError('Conta web não pode ser owner de objetos, mesmo fora do esquema corrente.')
    schema = connection.scalar(text('SELECT current_schema()'))
    quote = connection.dialect.identifier_preparer.quote
    tables = set(inspect(connection).get_table_names())
    versions = set(connection.execute(text('SELECT version_num FROM alembic_version')).scalars())
    required = set()
    functions = ()
    if versions & {'ddn_0034','ddn_0035','ddn_0036','ddn_0037'}:
        required |= IBERBAG_PHASE_2B_BOOKS
    if versions & {'ddn_0035','ddn_0036','ddn_0037'}:
        functions += (RELEASED_COMPENSATION,)
    if versions & {'ddn_0036','ddn_0037'}:
        required |= IBERBAG_PHASE_2C_BOOKS
        functions += REVISION_FUNCTIONS
    if 'ddn_0037' in versions:
        functions += PHYSICAL_PROOF_FUNCTIONS
    if required - tables:
        raise ValueError('A base está sem os livros obrigatórios de reconciliação comercial.')
    for table in sorted(required):
        for privilege in ('SELECT', 'INSERT'):
            if not connection.scalar(text('SELECT has_table_privilege(:r,:t,:p)'),
                                     {'r':role,'t':f'{quote(schema)}.{quote(table)}','p':privilege}):
                raise ValueError('Privilégios runtime incompletos. Reaplicar os grants em manutenção autorizada.')
    for function in functions:
        args={'r':role,'f':f'{quote(schema)}.{function}'}
        permitted = connection.scalar(text("SELECT has_function_privilege(:r,to_regprocedure(:f),'EXECUTE')"),args)
        if not permitted:
            raise ValueError('Privilégios runtime incompletos. Reaplicar os grants em manutenção autorizada.')
        if connection.scalar(text("SELECT has_function_privilege(:r,to_regprocedure(:f),'EXECUTE WITH GRANT OPTION')"),args):
            raise ValueError('Conta web não pode delegar funções de reconciliação.')
    missing_new_book = (IBERBAG_PHASE_2B_BOOKS | IBERBAG_PHASE_2C_BOOKS) - tables
    # Check effective privileges, including PUBLIC and grants external to this
    # tool. SQL triggers and restricted grants protect immutable history together.
    for table in sorted(IMMUTABLE - missing_new_book):
        relation = quote(schema) + '.' + quote(table)
        for privilege in ('UPDATE','DELETE','TRUNCATE'):
            if connection.scalar(text('SELECT has_table_privilege(:r,:t,:p)'),
                                 {'r':role,'t':relation,'p':privilege}):
                raise ValueError('Conta web não pode modificar/apagar histórico ou atribuições físicas.')
    # No grant option, DDL/maintenance privilege or sequence UPDATE is required.
    from .database import Base
    for table in sorted((set(Base.metadata.tables) | {'alembic_version'}) - missing_new_book):
        relation = quote(schema) + '.' + quote(table)
        allowed = ('SELECT',) if table in READ_ONLY|{'alembic_version'} else (('SELECT','INSERT') if table in IMMUTABLE else ('SELECT','INSERT','UPDATE','DELETE'))
        if table in READ_ONLY and any(connection.scalar(text('SELECT has_table_privilege(:r,:t,:p)'),{'r':role,'t':relation,'p':privilege}) for privilege in ('INSERT','UPDATE','DELETE')):
            raise ValueError('Ativação e projeção de saldos Valmet exigem manutenção; runtime apenas pode consultar.')
        for privilege in ('TRIGGER','REFERENCES','TRUNCATE','MAINTAIN', *(p+' WITH GRANT OPTION' for p in allowed)):
            if connection.scalar(text('SELECT has_table_privilege(:r,:t,:p)'), {'r':role,'t':relation,'p':privilege}):
                raise ValueError('Conta web tem privilégios adicionais de DDL, manutenção ou delegação.')
    if connection.scalar(text('''SELECT count(*) FROM pg_class s JOIN pg_namespace n ON n.oid=s.relnamespace
            WHERE n.nspname !~ '^pg_(toast_)?temp_[0-9]+$'
            AND CASE WHEN s.relkind='S' THEN has_sequence_privilege(:r,s.oid,'UPDATE') ELSE false END'''), {'r':role}):
        raise ValueError('Conta web não pode alterar diretamente sequências.')


def grant_runtime(connection, role, apply=False):
    if not re.fullmatch(r'[a-z_][a-z0-9_]{0,62}', role): raise ValueError('Nome de role inválido.')
    role_flags(connection, role)
    if role == connection.scalar(text('SELECT current_user')): raise ValueError('Executar com conta de manutenção separada.')
    from .database import Base
    q = connection.dialect.identifier_preparer.quote
    schema = connection.scalar(text('SELECT current_schema()'))
    database = connection.scalar(text('SELECT current_database()'))
    statements = [f'GRANT CONNECT ON DATABASE {q(database)} TO {q(role)}',
                  f'GRANT USAGE ON SCHEMA {q(schema)} TO {q(role)}',
                  f'REVOKE CREATE ON SCHEMA {q(schema)} FROM {q(role)}',
                  f'REVOKE ALL ON ALL TABLES IN SCHEMA {q(schema)} FROM {q(role)}',
                  f'REVOKE ALL ON ALL SEQUENCES IN SCHEMA {q(schema)} FROM {q(role)}']
    missing_new_book = (IBERBAG_PHASE_2B_BOOKS | IBERBAG_PHASE_2C_BOOKS) - set(inspect(connection).get_table_names())
    for name in sorted(set(Base.metadata.tables) - missing_new_book):
        permissions = 'SELECT' if name in READ_ONLY else ('SELECT, INSERT' if name in IMMUTABLE else 'SELECT, INSERT, UPDATE, DELETE')
        statements.append(f'GRANT {permissions} ON {q(schema)}.{q(name)} TO {q(role)}')
    statements += [f'GRANT SELECT ON {q(schema)}.alembic_version TO {q(role)}',
                   f'GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA {q(schema)} TO {q(role)}']
    if connection.scalar(text("SELECT to_regprocedure('ddn_packing_snapshot(integer,integer)')")):
        statements.append(f'GRANT EXECUTE ON FUNCTION {q(schema)}.ddn_packing_snapshot(integer,integer) TO {q(role)}')
    if connection.scalar(text("SELECT to_regprocedure('ddn_receipt_pending_delta(integer,integer)')")):
        statements.append(f'GRANT EXECUTE ON FUNCTION {q(schema)}.ddn_receipt_pending_delta(integer,integer) TO {q(role)}')
    if connection.scalar(text("SELECT to_regprocedure('ddn_receipt_placed_origin(integer,integer,integer)')")):
        statements.append(f'GRANT EXECUTE ON FUNCTION {q(schema)}.ddn_receipt_placed_origin(integer,integer,integer) TO {q(role)}')
    if connection.scalar(text("SELECT to_regprocedure('ddn_receipt_transferred_origin(integer,integer,integer)')")):
        statements.append(f'GRANT EXECUTE ON FUNCTION {q(schema)}.ddn_receipt_transferred_origin(integer,integer,integer) TO {q(role)}')
    if connection.scalar(text("SELECT to_regprocedure('ddn_receipt_count_clock(integer,text,integer)')")):
        statements.append(f'GRANT EXECUTE ON FUNCTION {q(schema)}.ddn_receipt_count_clock(integer,text,integer) TO {q(role)}')
    for function in ('ddn_iberbag_committed(text,text,text,boolean,integer)', 'ddn_iberbag_number_taken(text)',
                     'ddn_iberbag_pending_balance(integer,integer)', 'ddn_iberbag_allocation_positions(integer)',
                     RELEASED_COMPENSATION, *REVISION_FUNCTIONS, *PHYSICAL_PROOF_FUNCTIONS):
        if connection.scalar(text("SELECT to_regprocedure(:function)"), {'function':function}):
            statements.append(f'GRANT EXECUTE ON FUNCTION {q(schema)}.{function} TO {q(role)}')
    if apply:
        for statement in statements: connection.execute(text(statement))
        validate_runtime(connection, role)
    return statements


def main():
    parser=argparse.ArgumentParser();parser.add_argument('--role',required=True);parser.add_argument('--apply',action='store_true')
    args=parser.parse_args()
    from .server import configure
    configure()
    from .database import engine
    with engine.begin() as connection:
        print('\n'.join(grant_runtime(connection,args.role,args.apply)))


if __name__=='__main__': main()
