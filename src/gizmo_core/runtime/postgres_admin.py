"""Local PostgreSQL administration. Credentials are read only from environment.

Backups contain one workspace's relational state and referenced image originals;
they never sweep other workspaces, repository files, logs or credentials. Originals are
written to a backup as files, whether the workspace keeps them as files or in its database.
"""
import argparse
import base64
from datetime import date, datetime
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess

import postgres_originals
from postgres_store import PostgresStore, _json

TABLES = ('workspaces','revisions','scopes','records','record_versions','files','sources','receipts','events',
          'subscribers','deliveries','projections','batches','jobs','attempts','dependencies','claim_versions','contract_versions','evaluations')


def _encode(value):
    if isinstance(value,(bytes,memoryview)):
        return {'$bytes':base64.b64encode(value).decode('ascii')}
    if isinstance(value,(date,datetime)):
        return {'$datetime':value.isoformat()}
    raise TypeError('Unsupported database export value.')


def _decode(value):
    if isinstance(value,dict) and set(value)=={'$bytes'}:
        return base64.b64decode(value['$bytes'],validate=True)
    if isinstance(value,dict) and set(value)=={'$datetime'}:
        return datetime.fromisoformat(value['$datetime'])
    return value


def _sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def backup(store,destination):
    if store.role!='operator':
        raise PermissionError('Backup requires the operator profile.')
    destination=Path(destination).resolve()
    if destination.exists():
        raise ValueError('Backup destination must be new.')
    destination.mkdir(parents=True,mode=0o700)
    from image_capture import Originals
    vault=Originals(store)
    # Image publication holds this lock through its DB commit. Taking it before
    # a consistent DB snapshot guarantees every referenced image is available.
    with vault.write_lock(), store._connect(isolation='repeatable read') as conn:
        tables={}
        for table in TABLES:
            cursor=conn.execute('SELECT * FROM gizmo_pg_'+table+' WHERE workspace=%s',(store.workspace,))
            tables[table]={'columns':[column.name for column in cursor.description], 'types':[column.type_code for column in cursor.description], 'rows':cursor.fetchall()}
        where=postgres_originals.location(store,conn)
        revision=conn.execute('SELECT seq FROM gizmo_pg_workspaces WHERE workspace=%s',(store.workspace,)).fetchone()[0]
        images=[]
        for payload, in conn.execute("SELECT payload FROM gizmo_pg_records WHERE workspace=%s AND scope='core' AND collection='inputs'",(store.workspace,)):
            if payload.get('capture_kind')=='original_media':
                images.append(payload)
        originals=destination/'originals'
        originals.mkdir(mode=0o700)
        image_manifest={}
        for row in images:
            source_id=row['source_id']
            original=row.get('original_image') or row['original_file']
            raw=(vault.verified(postgres_originals.read(store,conn,source_id),original) if where=='database'
                 else vault.read_file(source_id,original))
            target=originals/source_id
            target.write_bytes(raw)
            target.chmod(0o600)
            image_manifest[source_id]=_sha(target)
        data=destination/'database.json'
        data.write_text(json.dumps(tables,default=_encode,ensure_ascii=False,separators=(',',':'))+'\n')
        data.chmod(0o600)
    manifest={'format':1,'workspace':store.workspace,'event_position':revision,
              'database_sha256':_sha(data),'originals':image_manifest,'originals_location':where,'table_counts':{t:len(v['rows']) for t,v in tables.items()}}
    (destination/'manifest.json').write_text(json.dumps(manifest,indent=2)+'\n')
    (destination/'manifest.json').chmod(0o600)
    return manifest


def restore(archive,root,dsn,workspace,*,dsn_env='GIZMO_POSTGRES_DSN'):
    archive=Path(archive).resolve()
    root=Path(root).resolve()
    if root.exists():
        raise ValueError('Restore requires a new workspace directory; it never overwrites a workspace.')
    manifest=json.loads((archive/'manifest.json').read_text())
    if manifest.get('format')!=1 or _sha(archive/'database.json')!=manifest['database_sha256']:
        raise ValueError('Backup format or database integrity check failed.')
    for name,digest in manifest['originals'].items():
        if '/' in name or '\\' in name or name.startswith('.') or _sha(archive/'originals'/name)!=digest:
            raise ValueError('Backup artifact integrity check failed.')
    tables=json.loads((archive/'database.json').read_text())
    if set(tables)!=set(TABLES):
        raise ValueError('Backup does not contain the complete versioned schema.')
    # A newly created recovery database has no tables yet. Apply and verify the
    # versioned schema first (idempotent, no workspace rows), then check
    # identity before creating any files or bootstrap rows.
    import psycopg
    with psycopg.connect(dsn) as connection:
        PostgresStore.ensure_schema(connection)
    with psycopg.connect(dsn) as connection:
        connection.execute("SELECT set_config('gizmo.workspace',%s,true)",(workspace,))
        if connection.execute('SELECT 1 FROM gizmo_pg_workspaces WHERE workspace=%s',(workspace,)).fetchone():
            raise ValueError('Restore requires a new workspace identity.')
    # A backup from before this key kept its originals as files.
    where=manifest.get('originals_location','files')
    if where not in postgres_originals.LOCATIONS:
        raise ValueError('Backup names an unknown place for its originals.')
    store=PostgresStore.initialize(root,dsn,workspace,dsn_env=dsn_env)
    # Copy and verify artifacts BEFORE making relational state visible. A failed
    # transaction leaves only an empty initialized identity and harmless files.
    for name in manifest['originals'] if where=='files' else ():
        shutil.copyfile(archive/'originals'/name,store.artifact_root/name)
        (store.artifact_root/name).chmod(0o600)
    from psycopg import sql
    with store._connect() as conn:
        # Close the check-then-initialize race: only a pristine bootstrap
        # identity (no publication, record, file, receipt or event) is replaced.
        if conn.execute('SELECT seq FROM gizmo_pg_workspaces WHERE workspace=%s FOR UPDATE',(workspace,)).fetchone()!=(0,):
            raise ValueError('Restore requires a new workspace identity.')
        for table in ('records','files','sources','receipts','events','subscribers'):
            if conn.execute('SELECT 1 FROM gizmo_pg_'+table+' WHERE workspace=%s LIMIT 1',(workspace,)).fetchone():
                raise ValueError('Restore requires a new workspace identity.')
        conn.execute('DELETE FROM gizmo_pg_scopes WHERE workspace=%s',(workspace,))
        conn.execute('DELETE FROM gizmo_pg_revisions WHERE workspace=%s',(workspace,))
        for table in TABLES:
            columns=tables[table]['columns']
            if not columns or columns[0]!='workspace':
                raise ValueError('Invalid backup table columns.')
            for stored in tables[table]['rows']:
                row=[_decode(value) if tables[table]['types'][index] in (17,1082,1114,1184) else value
                     for index,value in enumerate(stored)]
                row[0]=workspace
                if table=='workspaces':
                    conn.execute('UPDATE gizmo_pg_workspaces SET seq=%s WHERE workspace=%s',(row[columns.index('seq')],workspace))
                    continue
                if table=='subscribers':
                    # Durable progress survives; no restored owner may inherit
                    # an old process's lease accidentally.
                    row[columns.index('owner')]=None
                    row[columns.index('lease_until')]=None
                for index,value in enumerate(row):
                    # An empty column (a removed record's history) stays SQL NULL, not JSON null.
                    if value is not None and tables[table]['types'][index] in (114,3802):
                        row[index]=_json(value)
                query=sql.SQL('INSERT INTO {} ({}) VALUES ({})').format(sql.Identifier('gizmo_pg_'+table),
                        sql.SQL(',').join(map(sql.Identifier,columns)),sql.SQL(',').join(sql.Placeholder() for _ in columns))
                conn.execute(query,row)
        if where=='database':
            conn.execute("INSERT INTO gizmo_pg_original_location(workspace,location) VALUES (%s,'database')",(workspace,))
            for key,original in postgres_originals.current(store,conn).items():  # One at a time in memory.
                postgres_originals.publish(store,conn,{key:((archive/'originals'/key).read_bytes(),original)})
    return {'workspace':workspace,'event_position':store.guard_token(),'verified_originals':len(manifest['originals']),
            'subscriber_leases':'released; durable positions preserved','revision_identity':'preserved'}


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--root',type=Path)
    commands=parser.add_subparsers(dest='command',required=True)
    init=commands.add_parser('init');init.add_argument('workspace');init.add_argument('--dsn-env',default='GIZMO_POSTGRES_DSN')
    commands.add_parser('health')
    save=commands.add_parser('backup');save.add_argument('destination',type=Path)
    recover=commands.add_parser('restore');recover.add_argument('archive',type=Path);recover.add_argument('workspace');recover.add_argument('--dsn-env',default='GIZMO_POSTGRES_DSN')
    commands.add_parser('reindex-search',help='Apply the current schema and rebuild the derived input search index.')
    move=commands.add_parser('move-originals',help='Copy and check every original, then keep them in the database or in files.')
    move.add_argument('--to',required=True,choices=postgres_originals.LOCATIONS)
    clean=commands.add_parser('clean-originals',help='Erase stored originals no current record names.')
    clean.add_argument('--unused-copies',action='store_true',help='Also erase the copies a move left behind. Cannot be undone.')
    args=parser.parse_args()
    if not args.root:
        parser.error('--root is required')
    if args.command=='init':
        dsn=os.environ.get(args.dsn_env)
        if not dsn:parser.error('DSN environment variable is unset')
        result=PostgresStore.initialize(args.root,dsn,args.workspace,dsn_env=args.dsn_env).health()
    elif args.command=='restore':
        dsn=os.environ.get(args.dsn_env)
        if not dsn:parser.error('DSN environment variable is unset')
        result=restore(args.archive,args.root,dsn,args.workspace,dsn_env=args.dsn_env)
    elif args.command=='move-originals':
        result=postgres_originals.move(PostgresStore(args.root),args.to)
    elif args.command=='clean-originals':
        result=postgres_originals.clean(PostgresStore(args.root),args.unused_copies)
    elif args.command=='reindex-search':
        store=PostgresStore(args.root)
        with store._connect() as conn:
            PostgresStore.ensure_schema(conn)
        result=store.reindex_inputs()
    else:
        store=PostgresStore(args.root)
        result=store.health() if args.command=='health' else backup(store,args.destination)
    print(json.dumps(result,indent=2))


if __name__=='__main__':
    main()
