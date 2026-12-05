"""Persistent source evidence and derived run/error indexes, independent of Observer."""
from contextlib import closing
import datetime as dt
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
from threading import RLock
import time

from boto3.dynamodb.types import TypeDeserializer
from .diagnostic_sources import clean_reason, log_url

STATE = 'cloud-glider-sandbox-state'
GENERATIONS = 'cloud-glider-sandbox-generations'
ACCOUNT = '482268323955'
REGION = 'us-west-2'


def stamp(value):
    if isinstance(value, bool) or value is None:
        return None
    try:
        if isinstance(value, str) and (':' in value or 'T' in value):
            value = dt.datetime.fromisoformat(value.replace('Z', '+00:00'))
        if isinstance(value, dt.datetime):
            if value.tzinfo is None:
                return None
            value = value.timestamp()
        value = float(value)
        return int(value * 1000) if 0 < value < 10**11 else None
    except (TypeError, ValueError, OverflowError):
        return None


def number(value):
    return value if isinstance(value, str) and re.fullmatch(r'[1-9][0-9]{0,17}', value) else None


def dump(value):
    return json.dumps(value, sort_keys=True, default=str)


def decoded(item):
    decoder = TypeDeserializer()
    return json.loads(json.dumps({k: decoder.deserialize(v) for k,v in item.items()}, default=float))


class Archive:
    def __init__(self, path):
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.lock = RLock()
        self.db = sqlite3.connect(str(path), check_same_thread=False, timeout=20)
        os.chmod(path, 0o600)
        self.db.executescript('''PRAGMA journal_mode=WAL;
        CREATE TABLE IF NOT EXISTS raw_events(uid TEXT PRIMARY KEY, source TEXT, at_ms INTEGER, data TEXT);
        CREATE TABLE IF NOT EXISTS records(source TEXT, pk TEXT, sk TEXT, at_ms INTEGER, data TEXT, PRIMARY KEY(source,pk,sk));
        CREATE TABLE IF NOT EXISTS checkpoints(stream TEXT, shard TEXT, sequence TEXT, done INTEGER, PRIMARY KEY(stream,shard));
        CREATE TABLE IF NOT EXISTS facts(id TEXT PRIMARY KEY, run TEXT, phase TEXT, at_ms INTEGER, data TEXT);
        CREATE TABLE IF NOT EXISTS errors(id TEXT PRIMARY KEY, at_ms INTEGER, data TEXT);
        CREATE INDEX IF NOT EXISTS errors_time ON errors(at_ms,id);
        CREATE INDEX IF NOT EXISTS facts_run ON facts(run,at_ms);
        CREATE TABLE IF NOT EXISTS metadata(key TEXT PRIMARY KEY, data TEXT);
        ''')

    def close(self):
        self.db.close()

    def meta(self, key, default=None):
        with self.lock:
            row = self.db.execute('SELECT data FROM metadata WHERE key=?', (key,)).fetchone()
            return json.loads(row[0]) if row else default

    def set_meta(self, key, value):
        with self.lock, self.db:
            self.db.execute('INSERT OR REPLACE INTO metadata VALUES (?,?)', (key,dump(value)))

    def _raw(self, uid, source, at, raw):
        return self.db.execute('INSERT OR IGNORE INTO raw_events VALUES (?,?,?,?)', (uid,source,at,dump(raw))).rowcount

    def _fact(self, run, phase, at, identity, uid):
        if not number(run) or not at:
            return
        key = hashlib.sha256(dump([run,phase,identity]).encode()).hexdigest()
        event = dict(run=run, phase=phase, at_ms=at, SK='archive:'+key,
                     source='evidence_archive', evidence_id=uid)
        if phase=='TERMINATED': event['instance']=identity
        self.db.execute('INSERT INTO facts VALUES (?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET at_ms=excluded.at_ms,data=excluded.data WHERE excluded.at_ms < facts.at_ms',
                        (key,run,phase,at,dump(event)))

    def _row(self, row, at, uid):
        pk, sk = row.get('PK',''), row.get('SK','')
        run = number(row.get('request_id'))
        if pk=='BOOTSTRAP' and sk=='REQUEST':
            target = number(row.get('cleanup_target_request_id'))
            if (row.get('cleanup_status')=='COMPLETE' and target and run
                    and int(run)==int(target)+1 and stamp(row.get('cleanup_completed_at'))):
                self._fact(target,'COMPLETE',stamp(row['cleanup_completed_at']),'cleanup',uid)
            if row.get('cleanup_status') in ('QUIESCING','DELETING','VERIFYING','NEEDS_ATTENTION'):
                run=target
            elif row.get('status') not in ('CREATING','SUBMITTED','ERROR'):
                run=None  # A prepared next request has not run yet.
        elif pk=='CONTROL':
            run=number(row.get('active_request_id')) if row.get('active_command') in ('START','CLEANUP') else None
        elif pk=='CURRENT':
            run=run if row.get('status')=='CURRENT' else None
        elif not pk.startswith('GEN#'):
            run=None
        if run:
            self._fact(run,'OBSERVED',at,'observation',uid)
        instance=row.get('instance_id')
        if (run and pk.startswith('GEN#') and instance and sk=='RESOURCE#'+instance
                and row.get('termination_confirmed') is True):
            self._fact(run,'TERMINATED',stamp(row.get('termination_observed_at')),instance,uid)
        error=row.get('cleanup_error') or row.get('start_error') or row.get('error_code') or row.get('error') or row.get('failure_reason')
        if pk=='CONTROL' and row.get('operation_status') in ('FAILED','REJECTED'):
            error=error or row.get('last_result')
        if error:
            reason=clean_reason(str(error))
            key='ddb:'+hashlib.sha256(dump([run,pk,sk,instance,row.get('last_result_sequence'),reason]).encode()).hexdigest()
            event=dict(id=key,at_ms=at,at=at//1000,run=run,reason=reason,action='Recorded DynamoDB failure',
                       source='DynamoDB',evidence_id=uid,url='/glider/runs'+('?run='+run if run else ''))
            self.db.execute('INSERT INTO errors VALUES (?,?,?) ON CONFLICT(id) DO UPDATE SET at_ms=excluded.at_ms,data=excluded.data WHERE excluded.at_ms < errors.at_ms',(key,at,dump(event)))
            self._fact(run,'FAILED',at,key,uid)

    def snapshot(self, source, rows, at, *, partial=False, uid=None, materialize=True):
        if source not in (STATE,GENERATIONS):
            return
        uid=uid or 'snapshot:'+source+':'+str(at)
        with self.lock, self.db:
            raw=dict(source=source,observed_at=at/1000,snapshot=rows,partial=partial)
            if not self._raw(uid,source,at,raw): return
            for row in rows:
                self._row(row,at,uid)
                if materialize and row.get('PK') and row.get('SK'):
                    old=self.db.execute('SELECT data FROM records WHERE source=? AND pk=? AND sk=?',(source,row['PK'],row['SK'])).fetchone()
                    # A projected scan is evidence of existence, not a replacement
                    # for a full stream image. Keep its limited scope explicit.
                    if not partial or not old:
                        stored={**row,'_archive_partial':True} if partial else row
                        self.db.execute('INSERT INTO records VALUES (?,?,?,?,?) ON CONFLICT(source,pk,sk) DO UPDATE SET at_ms=excluded.at_ms,data=excluded.data WHERE excluded.at_ms>=records.at_ms',
                                        (source,row['PK'],row['SK'],0 if partial else at,dump(stored)))
            if materialize:
                if source==GENERATIONS and not partial:
                    present={(r['PK'],r['SK']) for r in rows if r.get('PK') and r.get('SK')}
                    for pk,sk,version in self.db.execute('SELECT pk,sk,at_ms FROM records WHERE source=?',(source,)).fetchall():
                        if (pk,sk) not in present and version <= at:
                            self.db.execute('DELETE FROM records WHERE source=? AND pk=? AND sk=?',(source,pk,sk))
                if not partial:
                    self.db.execute('INSERT OR REPLACE INTO metadata VALUES (?,?)',('watermark:'+source,dump(at)))

    def stream_page(self, arn, shard, records, sequence, done=False):
        prefix='arn:aws:dynamodb:'+REGION+':'+ACCOUNT+':table/'+GENERATIONS+'/stream/'
        if not arn.startswith(prefix): raise ValueError('Unexpected generation stream scope')
        with self.lock, self.db:
            for record in records:
                data=record['dynamodb']; at=stamp(data.get('ApproximateCreationDateTime'))
                if at is None: raise ValueError('Missing stream source time')
                uid=arn+':'+record['eventID']
                fresh=self._raw(uid,GENERATIONS,at,record)
                for image in ('OldImage','NewImage'):
                    if fresh and data.get(image): self._row(decoded(data[image]),at,uid)
                keys=decoded(data['Keys']); new=decoded(data['NewImage']) if data.get('NewImage') else None
                old=self.db.execute('SELECT at_ms FROM records WHERE source=? AND pk=? AND sk=?',(GENERATIONS,keys['PK'],keys['SK'])).fetchone()
                watermark=self.meta('watermark:'+GENERATIONS,0)
                if at>=watermark and (not old or at>=old[0]):
                    if new:
                        self.db.execute('INSERT OR REPLACE INTO records VALUES (?,?,?,?,?)',(GENERATIONS,keys['PK'],keys['SK'],at,dump(new)))
                    else:
                        self.db.execute('DELETE FROM records WHERE source=? AND pk=? AND sk=?',(GENERATIONS,keys['PK'],keys['SK']))
            self.db.execute('INSERT OR REPLACE INTO checkpoints VALUES (?,?,?,?)',(arn,shard,sequence,int(done)))

    def checkpoint(self, arn, shard):
        with self.lock:
            return self.db.execute('SELECT sequence,done FROM checkpoints WHERE stream=? AND shard=?',(arn,shard)).fetchone()

    def log_page(self, group, page, rows):
        byid={r['id']:r for r in rows}
        with self.lock, self.db:
            for event in page.get('events',[]):
                uid='logs:'+group+':'+event['eventId']
                self._raw(uid,'cloudwatch',event['timestamp'],event)
                if event['eventId'] in byid:
                    row={**byid[event['eventId']],'id':uid,'source':'CloudWatch','evidence_id':uid}
                    self.db.execute('INSERT OR IGNORE INTO errors VALUES (?,?,?)',(uid,row['at_ms'],dump(row)))

    def errors(self, start, end, cursor=None, limit=100):
        params=[start,end]
        extra=''
        if cursor:
            try:
                value=json.loads(cursor)
                at,identity=value
                if type(at) is not int or not isinstance(identity,str): raise ValueError()
            except (TypeError, ValueError): raise ValueError('Invalid archive cursor')
            extra=' AND (at_ms < ? OR (at_ms = ? AND id < ?))'; params.extend([at,at,identity])
        with self.lock:
            rows=self.db.execute('SELECT at_ms,id,data FROM errors WHERE at_ms>=? AND at_ms<?'+extra+' ORDER BY at_ms DESC,id DESC LIMIT ?',params+[limit+1]).fetchall()
        selected=rows[:limit]
        return [json.loads(r[2]) for r in selected], dump(list(selected[-1][:2])) if len(rows)>limit else None

    def mirror(self, red, root):
        with self.lock:
            facts=[json.loads(r[0]) for r in self.db.execute('SELECT data FROM facts')]
        with red.pipeline() as write:
            for event in facts:
                run=event['run']
                write.zadd(root+'runs',{run.zfill(18):0},nx=True)
                write.hset(root+run,event['SK'],dump(event))
                if event['phase']=='COMPLETE': write.zadd(root+'completed',{run.zfill(18):event['at_ms']},gt=True)
            write.execute()
        return len(facts)

    def seed_observer(self, path):
        """Keep imported source IDs; do not import Observer checkpoints or assert live freshness."""
        counts=0
        with closing(sqlite3.connect(Path(path).resolve().as_uri()+'?mode=ro',uri=True)) as db:
            db.execute('PRAGMA query_only=ON');db.execute('BEGIN')
            for uid,payload in db.execute('SELECT uid,data FROM raw_events ORDER BY uid'):
                raw=json.loads(payload)
                if raw.get('source') in (STATE,GENERATIONS):
                    at=stamp(raw.get('observed_at'))
                    if at: self.snapshot(raw['source'],raw.get('snapshot',[]),at,uid=uid,materialize=False)
                elif uid.startswith('arn:aws:dynamodb:'+REGION+':'+ACCOUNT+':table/'):
                    source=uid.split(':table/',1)[1].split('/stream/',1)[0]
                    if source not in (STATE,GENERATIONS): continue
                    data=raw.get('dynamodb',{});at=stamp(data.get('ApproximateCreationDateTime'))
                    if at:
                        with self.lock,self.db:
                            if self._raw(uid,source,at,raw):
                                for image in ('OldImage','NewImage'):
                                    if data.get(image): self._row(decoded(data[image]),at,uid)
                counts+=1
            with self.lock,self.db:
                for source,pk,sk,payload in db.execute('SELECT source,pk,sk,data FROM records'):
                    if source in (STATE,GENERATIONS):
                        self.db.execute('INSERT OR IGNORE INTO records VALUES (?,?,?,?,?)',('observer:'+source,pk,sk,0,payload))
                for identity,payload in db.execute('SELECT id,data FROM events'):
                    event=json.loads(payload);run=number(event.get('request_id'));instance=event.get('aws_instance_id')
                    at=stamp(event.get('terminated_at') or event.get('timestamp'))
                    if at and run and instance and event.get('instance_id')==run+':'+instance and event.get('region')==REGION:
                        self._raw('observer-event:'+str(identity),'observer',at,event)
                        self._fact(run,'OBSERVED',at,'observation','observer-event:'+str(identity))
                        if event.get('ec2_state')=='terminated' and not event.get('history_recovered'):
                            self._fact(run,'TERMINATED',at,instance,'observer-event:'+str(identity))
            self.set_meta('observer_seed',dict(records_read=counts,at_ms=int(time.time()*1000)))
        return counts


def collect_errors(archive, logs, start, end, budget=3):
    from .diagnostic_sources import BOOTSTRAP_FUNCTION, BOOTSTRAP_ERROR_FILTER, lambda_errors
    key='log-window:'+str(start)+':'+str(end)
    state=archive.meta(key,{})
    if state.get('complete'): return state
    for _ in range(budget):
        previous=state.get('cursor')
        _,following=lambda_errors(logs,BOOTSTRAP_FUNCTION,start,end,previous,BOOTSTRAP_ERROR_FILTER,archive=archive)
        state=dict(cursor=following,complete=not following or following==previous,checked_ms=int(time.time()*1000))
        archive.set_meta(key,state)  # only after raw evidence/index transaction commits
        if state['complete']: break
    return state


def main():
    import argparse
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--database',default='/var/lib/consoleme-evidence/archive.sqlite3')
    parser.add_argument('--seed-observer',type=Path)
    args=parser.parse_args()
    archive=Archive(args.database)
    try:
        if args.seed_observer: archive.seed_observer(args.seed_observer)
        with archive.lock:
            result={table:archive.db.execute('SELECT COUNT(*) FROM '+table).fetchone()[0]
                    for table in ('raw_events','records','facts','errors','checkpoints')}
            result['runs']=archive.db.execute('SELECT COUNT(DISTINCT run) FROM facts').fetchone()[0]
            result['integrity']=archive.db.execute('PRAGMA integrity_check').fetchone()[0]
        print(json.dumps(result))
    finally:
        archive.close()


if __name__=='__main__':
    main()
