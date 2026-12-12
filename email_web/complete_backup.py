"""Encrypted, consistent snapshots of every application table and offline restore checks.

Does not import the web app, start workers, run migrations or bootstrap accounts.
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import zlib
from datetime import date, datetime, timezone

from cryptography.fernet import Fernet
from sqlalchemy import Date, DateTime, create_engine, event, inspect, select, text
from models import db, normalize_database_url


def cipher():
    key = os.environ.get('ENCRYPTION_KEY', '').strip()
    if not key:
        raise ValueError('BACKUP_KEY_MISSING')
    return Fernet(base64.urlsafe_b64encode(hashlib.sha256(('complete-backup-v1:' + key).encode()).digest()))


def canonical(data):
    return json.dumps(data, ensure_ascii=False, sort_keys=True, separators=(',', ':')).encode()


def schema_manifest():
    return {t.name: [c.name for c in t.columns] for t in db.metadata.sorted_tables}


def snapshot_database(raw_url):
    engine = create_engine(normalize_database_url(raw_url), pool_pre_ping=False,
                           connect_args={'connect_timeout': 15, 'options': '-c statement_timeout=60000'})
    try:
        with engine.connect().execution_options(isolation_level='REPEATABLE READ') as conn, conn.begin():
            conn.execute(text('SET TRANSACTION READ ONLY'))
            inspector = inspect(conn)
            tables = db.metadata.sorted_tables
            if set(inspector.get_table_names(schema='public')) != {t.name for t in tables}:
                raise ValueError('BACKUP_TABLE_COVERAGE_CHANGED')
            for table in tables:
                if {c['name'] for c in inspector.get_columns(table.name, schema='public')} != set(schema_manifest()[table.name]):
                    raise ValueError('BACKUP_COLUMN_COVERAGE_CHANGED')
            data = {t.name: [dict(r) for r in conn.execute(select(t)).mappings()] for t in tables}
            sequences = {}
            for table in tables:
                if 'id' in table.c and table.c.id.primary_key:
                    sequence = conn.execute(text("SELECT pg_get_serial_sequence(:name,'id')"), {'name':table.name}).scalar()
                    if sequence:
                        sequences[table.name] = conn.execute(text('SELECT last_value FROM '+sequence)).scalar()
        payload = {'format': 'email-web-complete-v1', 'generated_at': datetime.now(timezone.utc).isoformat(),
                   'source_revision': os.environ.get('GITHUB_SHA','unknown'),
                   'schema': schema_manifest(), 'tables': data, 'sequences': sequences}
        # Convert native dates once. No plaintext snapshot is written to disk.
        return json.loads(json.dumps(payload, default=lambda v:v.isoformat() if isinstance(v, (date,datetime)) else _unsupported()))
    finally:
        engine.dispose()


def _unsupported():
    raise ValueError('BACKUP_UNSUPPORTED_VALUE')


def encrypt_snapshot(payload):
    return cipher().encrypt(zlib.compress(canonical(payload), 9))


def decrypt_snapshot(encrypted):
    payload = json.loads(zlib.decompress(cipher().decrypt(encrypted)))
    # Accept only explicitly known predecessor manifests, never arbitrary gaps.
    security_tables = {'account_activations', 'secretary_requests'}
    security_columns = {'binding_id': None, 'memo_id': None, 'source_version': None,
                        'expires_at': None, 'email_attempts': 0}
    newest_manifest = schema_manifest()
    team_scope_tables = {"workspace_data_migrations", "meeting_credential_grants", "team_memberships"}
    pre_team_scope = not team_scope_tables.intersection(payload.get("schema", {}))
    true_original_manifest = ({name: columns for name, columns in newest_manifest.items() if name not in team_scope_tables}
                              if pre_team_scope else newest_manifest)
    ux_audit_user_defaults = {'onboarding_completed_at': None, 'admin_note': None}
    ux_audit_log_defaults = {'module': None, 'target_object': None}
    payload_schema = payload.get('schema', {})
    pre_ux_audit = (
        'users' in payload_schema
        and not set(ux_audit_user_defaults).intersection(payload_schema.get('users', []))
        and 'audit_logs' in payload_schema
        and not set(ux_audit_log_defaults).intersection(payload_schema.get('audit_logs', []))
    )
    if pre_ux_audit:
        original_manifest = {
            **true_original_manifest,
            'users': [c for c in true_original_manifest['users'] if c not in ux_audit_user_defaults],
            'audit_logs': [c for c in true_original_manifest['audit_logs'] if c not in ux_audit_log_defaults],
        }
    else:
        original_manifest = true_original_manifest
    full_manifest = original_manifest
    rbac_history_tables = ('formula_history', 'team_join_requests')
    pre_rbac_history = not set(rbac_history_tables).intersection(payload.get('schema', {}))
    if pre_rbac_history:
        full_manifest = {name: columns for name, columns in full_manifest.items() if name not in rbac_history_tables}
    pre_rbac_manifest = full_manifest
    onboarding_tables = (
        'team_admin_applications',
        'team_onboarding_states',
        'meeting_credentials',
        'team_invite_codes',
    )
    onboarding_user_defaults = {'account_status': 'active', 'registration_source': 'legacy'}
    onboarding_email_defaults = {
        'owner_scope': 'team',
        'owner_user_id': None,
        'pop_host': 'pop.qq.com',
        'pop_port': 995,
        'health_status': 'untested',
        'last_error_code': None,
        'last_tested_at': None,
    }
    onboarding_booking_defaults = {'credential_id': None}
    pre_onboarding = (
        not set(onboarding_tables).intersection(payload.get('schema', {}))
        and not set(onboarding_user_defaults).intersection(payload.get('schema', {}).get('users', []))
    )
    if pre_onboarding:
        full_manifest = {name: columns for name, columns in full_manifest.items() if name not in onboarding_tables}
        full_manifest['users'] = [name for name in full_manifest['users'] if name not in onboarding_user_defaults]
        full_manifest['email_configs'] = [name for name in full_manifest['email_configs'] if name not in onboarding_email_defaults]
        full_manifest['meeting_bookings'] = [name for name in full_manifest['meeting_bookings'] if name not in onboarding_booking_defaults]
    pre_onboarding_manifest = full_manifest
    extraction_table = 'extraction_rate_windows'
    extraction_defaults = {
        'extraction_disabled_until': None,
        'extraction_rate_limit_enabled': False,
        'chatgpt_single_email': False,
        'chatgpt_login_email_id': None,
        'chatgpt_login_email_until': None,
    }
    current_manifest = full_manifest
    pre_extraction = (extraction_table not in payload.get('schema', {})
                      and not set(extraction_defaults).intersection(payload.get('schema', {}).get('users', [])))
    if pre_extraction:
        full_manifest = {name: columns for name, columns in full_manifest.items() if name != extraction_table}
        full_manifest['users'] = [name for name in full_manifest['users'] if name not in extraction_defaults]
    invite_table = 'team_admin_invites'
    team_table = 'teams'
    team_user_column = 'team_id'
    final_manifest = full_manifest
    missing_invites = invite_table not in payload.get('schema', {})
    missing_teams = team_table not in payload.get('schema', {})
    invite_columns = payload.get('schema', {}).get(invite_table, [])
    missing_invite_name = not missing_invites and 'team_name' not in invite_columns
    missing_session_revision = 'session_revision' not in payload.get('schema', {}).get('users', [])
    if missing_invites or missing_teams or missing_invite_name or missing_session_revision:
        omitted = {name for name, missing in ((invite_table, missing_invites), (team_table, missing_teams)) if missing}
        final_manifest = {name: columns for name, columns in full_manifest.items() if name not in omitted}
        if missing_teams:
            final_manifest['users'] = [column for column in full_manifest['users'] if column != team_user_column]
        if missing_session_revision:
            final_manifest['users'] = [column for column in final_manifest['users'] if column != 'session_revision']
        if missing_invite_name:
            final_manifest[invite_table] = [column for column in full_manifest[invite_table] if column != 'team_name']
    completion_defaults = {'completion_source': None, 'auto_completed_at': None}
    completion_columns = payload.get('schema', {}).get('secretary_memos') or []
    current = final_manifest
    if not any(column in completion_columns for column in completion_defaults):
        current = {**current, 'secretary_memos': [c for c in current['secretary_memos'] if c not in completion_defaults]}
    quota_current=current
    old_user_columns=[column for column in current['users'] if column!='formula_daily_limit']
    if payload.get('schema',{}).get('users')==old_user_columns:
        current={**current,'users':old_user_columns}
    schedule_current=current
    schedule_defaults={
        'secretary_memos':{'repeat_json':None,'repeat_next_at':None,'repeat_parent_id':None,'repeat_occurrence_at':None},
        'secretary_preferences':{'quiet_enabled':False,'quiet_start':'22:00','quiet_end':'07:00','work_hours_only':False,
            'work_start':'09:00','work_end':'18:00','work_days':'0,1,2,3,4','notification_interval_minutes':0,'notification_not_before':None}}
    reduced={name:list(columns) for name,columns in current.items()}
    for table,defaults in schedule_defaults.items():
        old=[column for column in current[table] if column not in defaults]
        predecessor_fields=[set()]
        if table=='secretary_memos':
            tasks={'priority','deadline_at','archived_from','reminder_version','reminder_suppressed','revision'}
            replay={'web_request_id','web_payload_hash'}
            predecessor_fields += [tasks,replay,tasks|replay]
        else:predecessor_fields += [{'enabled','qq_enabled','email_enabled','meeting_reminders_enabled','meeting_reminder_minutes'}]
        if payload.get('schema',{}).get(table) in [[c for c in old if c not in fields] for fields in predecessor_fields]:
            reduced[table]=old
    current=reduced
    task_defaults = {'priority':'normal', 'deadline_at':None, 'archived_from':None,
        'reminder_version':None, 'reminder_suppressed':False, 'revision':1}
    latest_current = current
    pre_task_columns = [c for c in current['secretary_memos'] if c not in task_defaults]
    known_pre_task = [pre_task_columns, [c for c in pre_task_columns if c not in {'web_request_id','web_payload_hash'}]]
    if payload.get('schema',{}).get('secretary_memos') in known_pre_task:
        current = {**current, 'secretary_memos':pre_task_columns}
    # Old full manifests lack exactly these two nullable browser replay fields.
    # Normalize other known historical upgrades against that predecessor first.
    memo_replay_fields={'web_request_id':None,'web_payload_hash':None}
    full_current=current
    old_memo_columns=[c for c in current['secretary_memos'] if c not in memo_replay_fields]
    if payload.get('schema',{}).get('secretary_memos')==old_memo_columns:
        current={**current,'secretary_memos':old_memo_columns}
    preference_defaults = {'enabled': True, 'qq_enabled': True, 'email_enabled': True,
        'meeting_reminders_enabled': True, 'meeting_reminder_minutes': 10}
    additive_tables = {'runtime_controls'}
    if 'runtime_controls' not in payload.get('schema', {}):
        # Enumerate exact known predecessors, then add only the new empty table.
        base = {n:list(c) for n,c in current.items() if n not in additive_tables}
        old_center = {n:list(c) for n,c in base.items()}
        old_center['secretary_preferences'] = [c for c in old_center['secretary_preferences'] if c not in preference_defaults]
        old_security = {n:list(c) for n,c in base.items() if n not in security_tables}
        old_security['secretary_deliveries'] = [c for c in old_security['secretary_deliveries'] if c not in security_columns]
        old_security_center = {n:list(c) for n,c in old_security.items()}
        old_security_center['secretary_preferences'] = old_center['secretary_preferences']
        qq_tables = security_tables | {'qq_user_bindings','meeting_contacts','meeting_contact_links',
            'qq_assistant_sessions','qq_action_requests','qq_notification_deliveries',
            'secretary_memos','secretary_preferences','secretary_deliveries'}
        legacy_without_qq = {n:c for n,c in base.items() if n not in qq_tables}
        accepted = [base,old_center,old_security,old_security_center,legacy_without_qq]
        manifest = payload.get('schema', {})
        if manifest in accepted and set(payload.get('tables',{})) == set(manifest):
            payload['schema'] = {**manifest,'runtime_controls':current['runtime_controls']}
            payload['tables']['runtime_controls'] = []
    # Normalize only this exact known predecessor (including the older security
    # manifests below); arbitrary missing columns must still fail closed.
    manifest = payload.get('schema', {})
    old_preferences = [c for c in current['secretary_preferences'] if c not in preference_defaults]
    if manifest.get('secretary_preferences') == old_preferences:
        candidate = dict(manifest); candidate['secretary_preferences'] = current['secretary_preferences']
        accepted = [current]
        secured = {n: list(c) for n,c in current.items() if n not in security_tables}
        secured['secretary_deliveries'] = [c for c in secured['secretary_deliveries'] if c not in security_columns]
        accepted.append(secured)
        if candidate in accepted:
            for row in payload['tables']['secretary_preferences']:
                if set(row) != set(old_preferences): raise ValueError('BACKUP_ROW_COLUMNS_INVALID')
                row.update(preference_defaults)
            payload['schema'] = candidate
    previous = {name: list(columns) for name, columns in current.items() if name not in security_tables}
    previous['secretary_deliveries'] = [c for c in previous['secretary_deliveries'] if c not in security_columns]
    if payload.get('schema') == previous and set(payload.get('tables', {})) == set(previous):
        for row in payload['tables']['secretary_deliveries']:
            row.update(security_columns)
        for name in security_tables: payload['tables'][name] = []
        payload['schema'] = current
    additions = security_tables | {'qq_user_bindings','meeting_contacts','meeting_contact_links',
        'qq_assistant_sessions','qq_action_requests','qq_notification_deliveries',
        'secretary_memos','secretary_preferences','secretary_deliveries'}
    legacy = {name: columns for name, columns in current.items() if name not in additions}
    if payload.get('schema') == legacy and set(payload.get('tables', {})) == set(legacy):
        for name in additions: payload['tables'][name] = []
        payload['schema'] = current
    if current!=full_current and payload.get('schema')==current and set(payload.get('tables',{}))==set(current):
        for row in payload['tables']['secretary_memos']:
            if set(row)!=set(old_memo_columns):raise ValueError('BACKUP_ROW_COLUMNS_INVALID')
            row.update(memo_replay_fields)
        payload['schema']=full_current
    if full_current != latest_current and payload.get('schema') == full_current and set(payload.get('tables',{})) == set(full_current):
        for row in payload['tables']['secretary_memos']:
            if set(row) != set(pre_task_columns):raise ValueError('BACKUP_ROW_COLUMNS_INVALID')
            row.update(task_defaults)
        payload['schema'] = latest_current
    if latest_current != schedule_current and payload.get('schema') == latest_current and set(payload.get('tables',{})) == set(latest_current):
        for table,defaults in schedule_defaults.items():
            if latest_current[table]==schedule_current[table]:continue
            for row in payload['tables'][table]:
                if set(row)!=set(latest_current[table]):raise ValueError('BACKUP_ROW_COLUMNS_INVALID')
                row.update(defaults)
        payload['schema']=schedule_current
    if schedule_current != quota_current and payload.get('schema')==schedule_current and set(payload.get('tables',{}))==set(schedule_current):
        for row in payload['tables']['users']:
            if set(row)!=set(old_user_columns):raise ValueError('BACKUP_ROW_COLUMNS_INVALID')
            row['formula_daily_limit']=None
        payload['schema']=quota_current
    if quota_current != final_manifest and payload.get('schema') == quota_current:
        for row in payload.get('tables', {}).get('secretary_memos', []):
            if set(row) != set(quota_current['secretary_memos']):
                raise ValueError('BACKUP_ROW_COLUMNS_INVALID')
            row.update(completion_defaults)
        payload['schema'] = final_manifest
    if final_manifest != full_manifest and payload.get('schema') == final_manifest and set(payload.get('tables', {})) == set(final_manifest):
        payload['schema'] = full_manifest
        if missing_teams:
            for row in payload['tables']['users']:
                row[team_user_column] = None
            payload['tables'][team_table] = []
        if missing_session_revision:
            for row in payload['tables']['users']:
                row['session_revision'] = None
        if missing_invites:
            payload['tables'][invite_table] = []
        if missing_invite_name:
            for row in payload['tables'][invite_table]:
                row['team_name'] = None
    if pre_extraction and payload.get('schema') == full_manifest and set(payload.get('tables', {})) == set(full_manifest):
        for row in payload['tables']['users']:
            if set(row) != set(full_manifest['users']):
                raise ValueError('BACKUP_ROW_COLUMNS_INVALID')
            row.update(extraction_defaults)
        payload['tables'][extraction_table] = []
        payload['schema'] = current_manifest
    if pre_onboarding and payload.get('schema') == pre_onboarding_manifest and set(payload.get('tables', {})) == set(pre_onboarding_manifest):
        for tname, defaults in (
            ('users', onboarding_user_defaults),
            ('email_configs', onboarding_email_defaults),
            ('meeting_bookings', onboarding_booking_defaults),
        ):
            for row in payload['tables'][tname]:
                if set(row) != set(pre_onboarding_manifest[tname]):
                    raise ValueError('BACKUP_ROW_COLUMNS_INVALID')
                row.update(defaults)
        for tname in onboarding_tables:
            payload['tables'][tname] = []
        payload['schema'] = pre_rbac_manifest
    if pre_rbac_history and payload.get('schema') == pre_rbac_manifest and set(payload.get('tables', {})) == set(pre_rbac_manifest):
        for tname in rbac_history_tables:
            payload['tables'][tname] = []
        payload['schema'] = original_manifest
    if pre_ux_audit and payload.get('schema') == original_manifest and set(payload.get('tables', {})) == set(original_manifest):
        for row in payload['tables']['users']:
            if set(row) != set(original_manifest['users']):
                raise ValueError('BACKUP_ROW_COLUMNS_INVALID')
            row.update(ux_audit_user_defaults)
        for row in payload['tables']['audit_logs']:
            if set(row) != set(original_manifest['audit_logs']):
                raise ValueError('BACKUP_ROW_COLUMNS_INVALID')
            row.update(ux_audit_log_defaults)
        payload['schema'] = true_original_manifest
    if pre_team_scope and payload.get("schema") == true_original_manifest and set(payload.get("tables", {})) == set(true_original_manifest):
        payload["schema"] = newest_manifest
        for name in team_scope_tables:
            payload["tables"][name] = []
    if payload.get('format') != 'email-web-complete-v1' or payload.get('schema') != schema_manifest():
        raise ValueError('BACKUP_SCHEMA_MISMATCH')
    if set(payload.get('tables', {})) != set(schema_manifest()):
        raise ValueError('BACKUP_TABLES_MISSING')
    for table in db.metadata.sorted_tables:
        for row in payload['tables'][table.name]:
            typed(row, table)
    return payload


def typed(row, table):
    if set(row) != {c.name for c in table.columns}:
        raise ValueError('BACKUP_ROW_COLUMNS_INVALID')
    if table.name == 'users':
        limit = row['formula_daily_limit']
        if limit is not None and (type(limit) is not int or not 0 <= limit <= 200):
            raise ValueError('BACKUP_FORMULA_LIMIT_INVALID')
    result = dict(row)
    for col in table.columns:
        value = result[col.name]
        if value is not None:
            if isinstance(col.type, DateTime):
                result[col.name] = datetime.fromisoformat(value).replace(tzinfo=None)
            elif isinstance(col.type, Date):
                result[col.name] = date.fromisoformat(value)
    return result


def restore_empty_database(payload, engine):
    """Restore into a pre-created EMPTY schema, never merge into production.

    PG sequence changes are inside the restore gate. Workers stay stopped until
    the operator has reconciled pending remote operations and notification state.
    """
    if payload.get('schema') != schema_manifest() or set(payload['tables']) != set(schema_manifest()):
        raise ValueError('BACKUP_SCHEMA_MISMATCH')
    with engine.begin() as conn:
        actual_tables = set(inspect(conn).get_table_names(schema='public' if engine.dialect.name=='postgresql' else None))
        if actual_tables != set(schema_manifest()):
            raise ValueError('RESTORE_SCHEMA_COVERAGE_CHANGED')
        for table in db.metadata.sorted_tables:
            if {c['name'] for c in inspect(conn).get_columns(table.name)} != set(schema_manifest()[table.name]):
                raise ValueError('RESTORE_SCHEMA_COVERAGE_CHANGED')
            if conn.execute(select(table).limit(1)).first() is not None:
                raise ValueError('RESTORE_REQUIRES_EMPTY_DATABASE')
        team_members = []
        booking_credentials = []
        for table in db.metadata.sorted_tables:
            rows = [typed(row, table) for row in payload['tables'][table.name]]
            if table.name == 'users':
                team_members = [(row['id'], row['team_id']) for row in rows if row['team_id'] is not None]
                rows = [{**row, 'team_id': None} for row in rows]
            if table.name == "meeting_bookings":
                booking_credentials = [(row["id"], row["credential_id"]) for row in rows if row["credential_id"] is not None]
                rows = [{**row, "credential_id": None} for row in rows]
            parent_column={'users':'parent_admin_id','secretary_memos':'repeat_parent_id'}.get(table.name)
            if parent_column:
                parents = [(r['id'], r[parent_column]) for r in rows if r[parent_column] is not None]
                rows = [{**r, parent_column: None} for r in rows]
            if rows:
                conn.execute(table.insert(), rows)
            if parent_column:
                for user_id, parent_id in parents:
                    conn.execute(table.update().where(table.c.id == user_id).values(**{parent_column:parent_id}))
        users = db.metadata.tables['users']
        for user_id, team_id in team_members:
            conn.execute(users.update().where(users.c.id == user_id).values(team_id=team_id))
        bookings = db.metadata.tables["meeting_bookings"]
        for booking_id, credential_id in booking_credentials:
            conn.execute(bookings.update().where(bookings.c.id == booking_id).values(credential_id=credential_id))
        for table in db.metadata.sorted_tables:
            actual = [dict(r) for r in conn.execute(select(table)).mappings()]
            expected = [typed(row, table) for row in payload['tables'][table.name]]
            stringify = lambda r: json.dumps(r, sort_keys=True, default=str)
            if sorted(map(stringify, actual)) != sorted(map(stringify, expected)):
                raise ValueError('RESTORE_CONTENT_MISMATCH')
            if engine.dialect.name == 'postgresql' and 'id' in table.c and table.c.id.primary_key:
                sequence = conn.execute(text("SELECT pg_get_serial_sequence(:name,'id')"), {'name':table.name}).scalar()
                if sequence:
                    high = conn.execute(text('SELECT last_value FROM '+sequence)).scalar()
                    maximum = max(max((r['id'] for r in actual), default=0),int(payload.get('sequences',{}).get(table.name,0)))
                    if maximum:
                        conn.execute(text('SELECT setval(CAST(:s AS regclass),:v,true)'), {'s':sequence,'v':max(high,maximum)})
    return {t:len(rows) for t,rows in payload['tables'].items()}


def verify_restore(encrypted):
    payload = decrypt_snapshot(encrypted)
    engine = create_engine('sqlite:///:memory:')
    @event.listens_for(engine, 'connect')
    def foreign_keys(conn, _):
        conn.execute('PRAGMA foreign_keys=ON')
    try:
        db.metadata.create_all(engine)
        return restore_empty_database(payload, engine)
    finally:
        engine.dispose()
