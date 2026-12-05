"""Evidence persistence, AWS paging and historical/current-state separation."""
import datetime as dt
import json
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest
from unittest.mock import Mock, MagicMock

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'consoleme'/'plugin'))
from local_consoleme.evidence_archive import Archive, STATE, GENERATIONS, collect_errors, decoded
from local_consoleme.diagnostic_sources import lambda_errors, BOOTSTRAP_FUNCTION
from local_consoleme.ddb_runs import GenerationStream
from boto3.dynamodb.types import TypeSerializer

ARN='arn:aws:dynamodb:us-west-2:482268323955:table/'+GENERATIONS+'/stream/dated'

def wire(row):
    return {k:TypeSerializer().serialize(v) for k,v in row.items()}

def event(row, seq=1, at=100, deleted=False):
    return dict(eventID=str(seq),dynamodb=dict(Keys=wire({k:row[k] for k in ['PK','SK']}),
                **({'OldImage':wire(row)} if deleted else {'NewImage':wire(row)}),
                SequenceNumber=str(seq),ApproximateCreationDateTime=dt.datetime.fromtimestamp(at,dt.timezone.utc)))

class ArchiveTests(unittest.TestCase):
    def setUp(self):
        self.directory=tempfile.TemporaryDirectory()
        self.path=Path(self.directory.name)/'archive.sqlite3'
        self.a=Archive(self.path)

    def tearDown(self):
        self.a.close();self.directory.cleanup()

    def facts(self):
        return [json.loads(r[0]) for r in self.a.db.execute('select data from facts')]

    def count(self, table):
        return self.a.db.execute('select count(*) from '+table).fetchone()[0]

    def test_receipt_targets_cleaned_run_not_prepared_next_run(self):
        row=dict(PK='BOOTSTRAP',SK='REQUEST',request_id='38',cleanup_target_request_id='37',cleanup_status='COMPLETE',cleanup_completed_at=100)
        self.a.snapshot(STATE,[row],110000)
        self.assertEqual([(e['run'],e['phase']) for e in self.facts()],[('37','COMPLETE')])
        row['request_id']='40';self.a.snapshot(STATE,[row],120000)
        self.assertEqual(self.count('facts'),1)

    def test_termination_and_removal_never_complete_cleanup(self):
        row=dict(PK='GEN#r',SK='RESOURCE#i-one',request_id='37',instance_id='i-one',termination_confirmed=True,termination_observed_at=100)
        self.a.stream_page(ARN,'shard',[event(row,deleted=True)],'1')
        self.assertEqual({e['phase'] for e in self.facts()},{'OBSERVED','TERMINATED'})
        self.assertEqual(self.count('records'),0)
        self.assertNotIn('STARTED',{e['phase'] for e in self.facts()})

    def test_snapshot_watermark_prevents_old_stream_regression(self):
        row=dict(PK='GEN#r',SK='NODE',request_id='38',instance_id='i-current')
        self.a.snapshot(GENERATIONS,[row],200000)
        old={**row,'request_id':'37','instance_id':'i-old'}
        self.a.stream_page(ARN,'shard',[event(old,at=100)],'1')
        current=json.loads(self.a.db.execute('select data from records').fetchone()[0])
        self.assertEqual(current['instance_id'],'i-current')
        self.assertIn('37',{e['run'] for e in self.facts()})

    def test_projected_snapshot_does_not_erase_full_image(self):
        row=dict(PK='GEN#r',SK='STATE',request_id='37',error_code='Failure',instance_id='i-one')
        self.a.stream_page(ARN,'s',[event(row)],'1')
        self.a.snapshot(GENERATIONS,[dict(PK='GEN#r',SK='STATE',request_id='37')],200000,partial=True)
        current=json.loads(self.a.db.execute('select data from records').fetchone()[0])
        self.assertEqual(current['error_code'],'Failure')

    def test_stream_archive_and_checkpoint_are_atomic_and_restart_safe(self):
        row=dict(PK='GEN#r',SK='NODE',request_id='37')
        broken=event(row,2);broken['dynamodb'].pop('ApproximateCreationDateTime')
        with self.assertRaises(ValueError):self.a.stream_page(ARN,'s',[event(row),broken],'2')
        self.assertEqual(self.count('raw_events'),0)
        self.assertIsNone(self.a.checkpoint(ARN,'s'))
        self.a.stream_page(ARN,'s',[event(row)],'1')
        self.a.close();self.a=Archive(self.path)
        self.assertEqual(self.a.checkpoint(ARN,'s'),('1',0))
        self.a.stream_page(ARN,'s',[event(row)],'1')
        self.assertEqual(self.count('raw_events'),1)

    def test_scope_mismatch_fails_before_recording(self):
        with self.assertRaises(ValueError):self.a.stream_page(ARN.replace('482268323955','000000000000'),'s',[],None)
        self.assertEqual(self.count('raw_events'),0)

    def test_dynamo_error_remains_after_clear_and_preacceptance_is_unassigned(self):
        row=dict(PK='CONTROL',SK='GLOBAL',active_command='NONE',operation_status='REJECTED',last_result='Start rejected: invalid configuration')
        self.a.snapshot(STATE,[row],100000)
        self.a.snapshot(STATE,[{**row,'operation_status':'IDLE','last_result':''}],110000)
        rows,_=self.a.errors(1,120000)
        self.assertEqual(len(rows),1)
        self.assertIsNone(rows[0]['run'])
        self.assertEqual(rows[0]['source'],'DynamoDB')

    def test_raw_log_is_kept_but_only_safe_summary_reaches_view(self):
        logs=Mock();logs.filter_log_events.return_value={'events':[dict(timestamp=1000,eventId='e',logStreamName='s',message='[ERROR] RuntimeError: private detail\nTraceback (most recent call last): private stack')]}
        lambda_errors(logs,BOOTSTRAP_FUNCTION,1,2000,archive=self.a)
        rows,_=self.a.errors(1,2000)
        self.assertNotIn('private detail',json.dumps(rows))
        self.assertEqual(rows[0]['reason'],'RuntimeError')
        raw=self.a.db.execute('select data from raw_events').fetchone()[0]
        self.assertIn('private stack',raw)
        self.assertEqual(self.path.stat().st_mode & 0o777,0o600)

    def test_error_pagination_is_stable_at_equal_timestamps(self):
        for n in range(5):
            self.a.snapshot(GENERATIONS,[dict(PK='GEN#r',SK=str(n),request_id='37',error_code='Failure'+str(n))],100000,uid=str(n))
        a,cursor=self.a.errors(1,200000,limit=3)
        b,last=self.a.errors(1,200000,cursor,limit=3)
        self.assertIsNone(last);self.assertEqual(len({r['id'] for r in a+b}),5)
        with self.assertRaises(ValueError):self.a.errors(1,200000,'invalid')

    def test_empty_log_pages_keep_durable_cursor_until_complete(self):
        logs=Mock();logs.filter_log_events.return_value={'events':[],'nextToken':'next'}
        result=collect_errors(self.a,logs,1,2000,budget=1)
        self.assertFalse(result['complete'])
        self.a.close();self.a=Archive(self.path)
        logs.filter_log_events.return_value={'events':[]}
        result=collect_errors(self.a,logs,1,2000,budget=1)
        self.assertTrue(result['complete'])
        self.assertEqual(logs.filter_log_events.call_args.kwargs['nextToken'],'next')
        before=logs.filter_log_events.call_count
        collect_errors(self.a,logs,1,2000)
        self.assertEqual(before,logs.filter_log_events.call_count)

    def test_log_failure_does_not_advance_window_checkpoint(self):
        logs=Mock();logs.filter_log_events.side_effect=RuntimeError('outage')
        with self.assertRaises(RuntimeError):collect_errors(self.a,logs,1,2000)
        self.assertIsNone(self.a.meta('log-window:1:2000'))

    def test_seed_is_idempotent_read_only_and_keeps_current_sources_separate(self):
        source=Path(self.directory.name)/'observer.sqlite3'
        db=sqlite3.connect(source)
        db.executescript('create table raw_events(uid text,data text);create table records(source text,pk text,sk text,data text);create table events(id integer,data text);')
        row=dict(PK='BOOTSTRAP',SK='REQUEST',request_id='38',cleanup_target_request_id='37',cleanup_status='COMPLETE',cleanup_completed_at=100)
        raw=dict(source=STATE,observed_at='2026-01-01T00:00:00+00:00',snapshot=[row])
        db.execute('insert into raw_events values (?,?)',('old',json.dumps(raw)))
        db.execute('insert into records values (?,?,?,?)',(STATE,'BOOTSTRAP','REQUEST',json.dumps(row)))
        db.commit()
        self.a.seed_observer(source);before=self.count('facts')
        self.a.seed_observer(source)
        self.assertEqual(self.count('facts'),before)
        self.assertEqual(db.execute('select count(*) from raw_events').fetchone()[0],1)
        self.assertEqual(self.a.db.execute('select source from records').fetchone()[0],'observer:'+STATE)
        self.a.snapshot(STATE,[dict(PK='BOOTSTRAP',SK='REQUEST',request_id='53')],200000)
        self.assertEqual(self.count('records'),2)
        self.assertEqual([(e['run'],e['phase']) for e in self.facts()],[('37','COMPLETE')])
        db.close()

    def test_archived_facts_mirror_without_invented_start(self):
        self.a.snapshot(GENERATIONS,[dict(PK='GEN#r',SK='STATE',request_id='37')],100000)
        red=MagicMock();write=red.pipeline.return_value.__enter__.return_value
        self.a.mirror(red,'root:')
        self.assertTrue(write.hset.called)
        self.assertNotIn('starts',str(write.mock_calls))

    def test_observed_failure_after_cleanup_does_not_change_controller_phase(self):
        from local_consoleme.run_history import phase_stats
        events=[dict(phase='COMPLETE',at_ms=100,source='bootstrap_cloudwatch'),
                dict(phase='FAILED',at_ms=200,source='evidence_archive')]
        self.assertEqual(phase_stats(events)['phase'],'COMPLETE')

    def test_parent_shard_is_drained_before_child_is_applied(self):
        stream=GenerationStream();stream.arn=ARN;stream.shards=['child','parent'];stream.parents={'child':'parent'};stream.discovered=10**12
        client=Mock();client.get_shard_iterator.return_value={'ShardIterator':'iterator'}
        client.get_records.return_value={'Records':[]}
        red=MagicMock();red.get.return_value=None
        stream.poll(red,Mock(),client,archive=self.a)
        self.assertIsNone(self.a.checkpoint(ARN,'child'))
        self.assertEqual(self.a.checkpoint(ARN,'parent'),(None,1))
        stream.poll(red,Mock(),client,archive=self.a)
        self.assertEqual(self.a.checkpoint(ARN,'child'),(None,1))

class InstallerTests(unittest.TestCase):
    def test_install_is_idempotent_and_refuses_unreviewed_local_changes(self):
        import importlib.util
        import yaml
        module_path=Path(__file__).resolve().parents[1]/'consoleme'/'install.py'
        spec=importlib.util.spec_from_file_location('consoleme_install',module_path)
        module=importlib.util.module_from_spec(spec);spec.loader.exec_module(module)
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory);(root/'compose.yaml').write_text('services:\n  web: {}\nvolumes: {}\n')
            module.install(root);module.install(root)
            volumes=yaml.safe_load((root/'compose.yaml').read_text())['services']['web']['volumes']
            self.assertEqual(volumes,['evidence-data:/var/lib/consoleme-evidence'])
            source=root/'plugin/local_consoleme/diagnostics.py'
            source.write_text('unrelated local edit')
            with self.assertRaisesRegex(ValueError,'differs'):
                module.install(root)
            self.assertEqual(source.read_text(),'unrelated local edit')

class CollectionIntegrationTests(unittest.TestCase):
    def test_paged_projected_generation_scan_commits_to_archive(self):
        from local_consoleme.ddb_runs import generation_snapshot
        with tempfile.TemporaryDirectory() as directory:
            archive=Archive(Path(directory)/'archive.sqlite3')
            try:
                ddb=Mock();red=MagicMock()
                ddb.get_paginator.return_value.paginate.return_value=[{'Items':[wire(dict(PK='GEN#r',SK='NODE',request_id='37'))]}, {'Items':[]}]
                generation_snapshot(red,ddb,clock=lambda:100,archive=archive)
                self.assertEqual(archive.db.execute('select count(*) from raw_events').fetchone()[0],1)
                record=json.loads(archive.db.execute('select data from records').fetchone()[0])
                self.assertTrue(record['_archive_partial'])
                self.assertEqual(record['request_id'],'37')
                self.assertEqual(ddb.get_paginator.return_value.paginate.call_args.kwargs['ExpressionAttributeNames'],{'#pk':'PK','#sk':'SK','#run':'request_id'})
                ddb.get_paginator.return_value.paginate.return_value=[{'Items':[]}]
                generation_snapshot(red,ddb,clock=lambda:101,archive=archive)
                self.assertEqual(archive.db.execute('select count(*) from raw_events').fetchone()[0],2)
            finally:archive.close()
