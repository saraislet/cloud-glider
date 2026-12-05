"""Offline coverage for run mirroring, time attribution and service-specific AWS evidence."""
from collections import defaultdict
from datetime import datetime, timezone
import json
from pathlib import Path
import sys
import unittest
from unittest.mock import Mock

sys.path.insert(0, str(Path(__file__).parent / "plugin"))
from local_consoleme import ddb_runs, run_history as rh
from local_consoleme.diagnostic_sources import evidence, resource_type, role_match


def observation(phase, ms, run="1", **fields):
    return dict(run=run, SK=f"{run.zfill(18)}#{ms}", phase=phase, at_ms=ms, **fields)


def wire(event):
    return {k: ({"N": str(v)} if isinstance(v, int) else {"S": v}) for k, v in event.items()}


class RecentRunsTests(unittest.TestCase):
    def test_queries_accepted_starts_and_pages_by_exclusive_run_number(self):
        ddb = Mock()
        paginate = ddb.get_paginator.return_value.paginate
        items = [wire(observation("STARTED", n * 1000, str(n))) for n in range(53, 27, -1)]
        paginate.return_value = [{"Items": items[:10]}, {"Items": items[10:]}]
        first = rh.recent_runs(ddb)
        self.assertEqual(first["runs"][0], {"run": "53", "started_at": 53000})
        self.assertEqual(first["before"], "29")
        self.assertEqual(len(first["runs"]), 25)
        self.assertFalse(paginate.call_args.kwargs["ScanIndexForward"])

        paginate.return_value = [{"Items": items[-1:]}]
        older = rh.recent_runs(ddb, first["before"])
        self.assertEqual(older, {"runs": [{"run": "28", "started_at": 28000}], "before": None})
        self.assertEqual(paginate.call_args.kwargs["ExpressionAttributeValues"],
                         {":pk": {"S": "RUN_STARTS"}, ":before": {"S": "000000000000000029#"}})
        with self.assertRaises(ValueError):
            rh.recent_runs(ddb, "invalid")


class Mirror:
    def __init__(self):
        self.strings, self.hashes, self.sorted_sets = {}, defaultdict(dict), defaultdict(dict)

    def pipeline(self, transaction=True):
        # All fixture calls complete atomically at execute.
        target = self
        class Batch:
            def __init__(self):
                self.calls = []
            def __getattr__(self, method):
                return lambda *args, **kw: self.calls.append((method, args, kw))
            def execute(self):
                for name, args, kw in self.calls:
                    getattr(target, name)(*args, **kw)
            def __enter__(self):
                return self
            def __exit__(self, *exc):
                pass
        return Batch()

    def hsetnx(self, k, f, v):
        self.hashes[k].setdefault(f, v)
    def hget(self, k, f):
        return self.hashes[k].get(f)
    def hvals(self, k):
        return self.hashes[k].values()
    def zadd(self, k, mapping, nx=False, lt=False, gt=False):
        for member, score in mapping.items():
            old = self.sorted_sets[k].get(member)
            if old is None or (not nx and (not lt or score < old) and (not gt or score > old)):
                self.sorted_sets[k][member] = score
    def zrange(self, k, start, end, withscores):
        return sorted(self.sorted_sets[k].items(), key=lambda kv: kv[1])[start:None if end == -1 else end+1]
    def zscore(self, k, field):
        return self.sorted_sets[k].get(field)
    def zrevrange(self, k, start, end):
        return sorted(self.sorted_sets[k], reverse=True)[start:end+1]
    def zrevrangebylex(self, k, upper, lower, start=0, num=None):
        members = sorted((m for m in self.sorted_sets[k] if upper == "+" or m < upper[1:]), reverse=True)
        return members[start:None if num is None else start+num]
    def set(self, k, v):
        self.strings[k] = v
    def get(self, k):
        return self.strings.get(k)
    def delete(self, k):
        self.strings.pop(k, None)


class DDBDiscoveryTests(unittest.TestCase):
    def test_cleanup_target_survives_reset_and_ready_number_is_excluded(self):
        red, client = Mirror(), Mock()
        ready = {"request_id": "35", "status": "READY", "cleanup_target_request_id": "34",
                 "cleanup_status": "COMPLETE", "cleanup_completed_at": 100}
        client.get_item.side_effect = [{}, {"Item": wire(ready)}, {}]
        ddb_runs.state_snapshot(red, client, lambda: 120)
        recent = rh.merge_recent_runs(red, {"runs": [], "before": None})
        self.assertEqual(recent["runs"], [{"run": "34", "started_at": None}])
        events = rh.history(red, "34")
        self.assertEqual([(e["phase"], e["at_ms"]) for e in events], [("COMPLETE", 100000)])
        self.assertFalse(rh.history(red, "35"))
        self.assertFalse(red.sorted_sets[rh.ROOT + "starts"])

    def test_snapshots_and_stream_replay_converge_without_raw_inventory(self):
        red, ddb, streams = Mirror(), Mock(), Mock()
        ddb.get_paginator.return_value.paginate.return_value = [
            {"Items": []}, {"Items": [wire({"PK":"GEN#r", "request_id":"21"})]}]
        ddb_runs.generation_snapshot(red, ddb, lambda: 200)
        raw = {"dynamodb":{"Keys":wire({"PK":"GEN#r"}), "SequenceNumber":"9",
                           "OldImage":wire({"request_id":"21", "instance_id":"private"}),
                           "NewImage":wire({"request_id":"34", "unrequested":"secret"}),
                           "ApproximateCreationDateTime":datetime.fromtimestamp(120, timezone.utc)}}
        ddb.describe_table.return_value = {"Table":{"LatestStreamArn":"stream-v1",
                                         "StreamSpecification":{"StreamEnabled":True}}}
        streams.describe_stream.side_effect = [
            {"StreamDescription":{"StreamViewType":"NEW_AND_OLD_IMAGES", "Shards":[],
                                  "LastEvaluatedShardId":"prev"}},
            {"StreamDescription":{"StreamViewType":"NEW_AND_OLD_IMAGES","Shards":[{"ShardId":"s"}]}}] * 2
        streams.get_shard_iterator.return_value = {"ShardIterator":"a"}
        streams.get_records.return_value = {"Records":[raw], "NextShardIterator":"b"}
        ddb_runs.GenerationStream().poll(red, ddb, streams)
        ddb_runs.GenerationStream().poll(red, ddb, streams)
        self.assertEqual(streams.get_shard_iterator.call_args.kwargs["SequenceNumber"], "9")
        self.assertEqual(red.get(ddb_runs.CHECKPOINT + "stream-v1/s"), "9")
        self.assertEqual([e["at_ms"] for e in rh.history(red, "21")], [120000])
        self.assertEqual([row["run"] for row in rh.merge_recent_runs(red, {"runs":[],"before":None})["runs"]],
                         ["34", "21"])
        self.assertNotIn("private", str(red.__dict__))
        self.assertNotIn("secret", str(red.__dict__))
        self.assertFalse(red.sorted_sets[rh.ROOT + "starts"])

    def test_trimmed_checkpoint_rewinds_and_preserves_mirrored_runs(self):
        class Trimmed(Exception):
            response = {"Error":{"Code":"TrimmedDataAccessException"}}
        red, ddb, streams = Mirror(), Mock(), Mock()
        ddb_runs.remember(red, "21", "generation", 1000)
        red.set(ddb_runs.CHECKPOINT + "a/s", "expired")
        ddb.describe_table.return_value = {"Table":{"LatestStreamArn":"a","StreamSpecification":{"StreamEnabled":True}}}
        streams.describe_stream.return_value = {"StreamDescription":{"StreamViewType":"NEW_AND_OLD_IMAGES",
                                                "Shards":[{"ShardId":"s"}]}}
        streams.get_shard_iterator.side_effect = [Trimmed(), {"ShardIterator":"token"}]
        streams.get_records.return_value = {"Records":[]}
        reader = ddb_runs.GenerationStream()
        with self.assertRaises(Trimmed):
            reader.poll(red, ddb, streams)
        self.assertGreater(red.get(rh.ROOT + "stream_gap"), 0)
        self.assertIsNone(red.get(ddb_runs.CHECKPOINT + "a/s"))
        reader.poll(red, ddb, streams)
        self.assertEqual(streams.get_shard_iterator.call_args.kwargs["ShardIteratorType"], "TRIM_HORIZON")
        self.assertEqual(red.get(ddb_runs.CHECKPOINT + "a/s"), "done")
        self.assertEqual(len(rh.history(red, "21")), 1)

    def test_observed_runs_merge_with_live_starts_across_page_boundary(self):
        red = Mirror()
        for n in range(1, 36):
            ddb_runs.remember(red, str(n), "generation", 10000)
        accepted = {"runs":[{"run":"34", "started_at":9000}], "before":None}
        page = rh.merge_recent_runs(red, accepted)
        self.assertEqual(page["before"], "11")
        self.assertEqual(page["runs"][:2], [{"run":"35", "started_at":None}, accepted["runs"][0]])
        self.assertEqual(rh.merge_recent_runs(red, {"runs":[],"before":None}, page["before"])["runs"][0]["run"], "10")

class RunHistoryTests(unittest.TestCase):
    def test_interrupted_page_is_recovered_without_duplicate_rows_or_false_freshness(self):
        db, red = Mock(), Mirror()
        event = wire(observation("STARTED", 1000))
        def interrupted():
            yield {"Items": [event]}
            raise RuntimeError("connection interrupted")
        pages = db.get_paginator.return_value.paginate
        pages.return_value = interrupted()
        with self.assertRaises(RuntimeError):
            rh.sync(red, db, "audit", True, lambda: 2)
        self.assertIsNone(red.get(rh.ROOT+"checked"))
        pages.side_effect = [[{"Items": [event]}], [{"Items": [wire(observation("FAILED", 2000))]}]]
        rh.sync(red, db, "audit", True, lambda: 3)
        self.assertEqual([e["phase"] for e in rh.history(red, "1")], ["STARTED", "FAILED"])
        self.assertEqual(red.get(rh.ROOT+"checked"), 3)
        self.assertIsNone(red.get(rh.ROOT+"error"))

    def test_missing_boundaries_and_mirror_watermark(self):
        starts = {"1": 1000, "2": 2000, "4": 4000}
        self.assertEqual(rh.run_window("1", starts, "4", 5000), (1000, 2000))
        self.assertEqual(rh.run_window("2", starts, "4", 5000), (2000, None))
        self.assertEqual(rh.run_window("3", starts, "4", 5000), (None, None))
        self.assertEqual(rh.run_window("4", starts, "4", 5000), (4000, 5000))

    def test_unchanged_retries_and_stale_data(self):
        red = Mirror()
        events = [observation("QUIESCING",1000), observation("DELETING",2000,pending=3),
                  observation("RETRY_SCHEDULED",10000,retry_at=70),
                  observation("RETRY_STARTED",70000), observation("DELETING",71000,pending=3)]
        status = rh.stall_status(red, "1", events, 130, True)
        self.assertTrue(status["possibly_stalled"])
        self.assertEqual(status["progress"], 2000)
        self.assertFalse(rh.stall_status(red, "1", events, 130, False)["possibly_stalled"])
        events.append(observation("DELETING",129000,pending=2))
        self.assertFalse(rh.stall_status(red, "1", events, 130, True)["possibly_stalled"])

    def test_baseline_uses_only_previous_completed_runs_once_and_freezes(self):
        red = Mirror()
        for n in range(1, 53):
            run = str(n)
            red.zadd(rh.ROOT+"runs", {run.zfill(18): 0})
            for event in [observation("QUIESCING", 1000, run),
                          observation("COMPLETE" if n <= 50 else "FAILED", (n+1)*1000, run)]:
                red.hsetnx(rh.ROOT+run, event["SK"], json.dumps(event))
        live = [observation("QUIESCING", 100000, "53")]
        value = rh.stall_status(red, "53", live, 155, True)
        self.assertEqual((value["samples"], value["p95"], value["threshold"]), (50, 48, 53))
        red.sorted_sets.clear()
        self.assertEqual(rh.stall_status(red, "53", live, 155, True)["p95"], 48)

    def test_legacy_completion_is_not_a_run_boundary(self):
        red, logs = Mirror(), Mock()
        logs.filter_log_events.return_value = {"events": [{"message":json.dumps({"action":"CLEANUP_COMPLETE",
            "request_id":"7","next_request_id":"8","private":"sensitive"}), "eventId":"123","timestamp":5000,"logStreamName":"stream"}]}
        append = Mock(side_effect=RuntimeError("writer unavailable"))
        with self.assertRaises(RuntimeError):
            rh.backfill_log_page(red, logs, 100000, append)
        self.assertIsNone(red.get(rh.ROOT + "projection_checked"))
        self.assertFalse(rh.history(red, "7"))
        append.side_effect = None
        rh.backfill_log_page(red, logs, 100000, append)
        events = rh.history(red, "7")
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["phase"], "COMPLETE")
        self.assertNotIn("private", events[0])
        self.assertIsNone(red.zscore(rh.ROOT+"starts","7".zfill(18)))
        self.assertEqual(red.zscore(rh.ROOT+"completed","7".zfill(18)), 5000)
        self.assertEqual(append.call_args.args[0]["PK"], {"S": "RUN_HISTORY"})


class EvidenceTests(unittest.TestCase):
    account = "123456789012"
    role = "arn:aws:iam::123456789012:role/workload"

    def test_role_as_caller_vs_target(self):
        self.assertEqual(role_match({"userIdentity":{"sessionContext":{"sessionIssuer":{"arn":self.role}}}},self.role),"Caller")
        self.assertEqual(role_match({"requestParameters":{"roleArn":self.role}},self.role),"Target")
        self.assertIsNone(role_match({"userIdentity":{"arn":self.role+"-2"}}, self.role))
        by_name = {"eventSource":"iam.amazonaws.com", "recipientAccountId":self.account,
                   "requestParameters":{"roleName":"workload"}}
        self.assertEqual(role_match(by_name, self.role), "Target")
        self.assertIsNone(role_match(dict(by_name, recipientAccountId="111111111111"), self.role))

    def test_cloudtrail_boundary_and_pagination(self):
        aws = Mock()
        event = dict(CloudTrailEvent=json.dumps({"errorCode":"AccessDenied","requestParameters":{"roleArn":self.role}}),
                     EventTime=datetime.fromtimestamp(101, timezone.utc), EventId="abc", EventName="AssumeRole")
        aws.lookup_events.return_value = {"Events":[event], "NextToken":"next"}
        rows, cursor = evidence(aws, "cloudtrail", self.role, self.account, 100, 101, "old")
        self.assertEqual(rows, [])
        self.assertEqual(cursor,"next")
        self.assertEqual(aws.lookup_events.call_args.kwargs["NextToken"], "old")
        rows, _ = evidence(aws, "cloudtrail", self.role, self.account, 101, 102)
        self.assertEqual((rows[0]["target"], rows[0]["relation"]), (self.role, "Target"))

    def test_function_timeout_only_preserves_identifiers(self):
        aws = Mock()
        arn = f"arn:aws:lambda:us-west-2:{self.account}:function:cloud-glider-sandbox-bootstrap"
        aws.filter_log_events.return_value={"events":[{"timestamp":100100,"eventId":"evt","logStreamName":"s",
            "message":"runtime Task timed out with private payload abc123"}]}
        rows, _ = evidence(aws, "logs", arn, self.account, 100, 102)
        self.assertEqual(rows[0]["reason"], "Timeout")
        self.assertNotIn("abc123", str(rows))
        with self.assertRaises(ValueError):
            resource_type(arn.replace(self.account,"111111111111"),self.account)

    def test_stack_failure_followed_by_rollback(self):
        arn = f"arn:aws:cloudformation:us-west-2:{self.account}:stack/cloud-glider-sandbox-bootstrap/abcd"
        aws = Mock()
        def event(at, logical, status):
            return dict(Timestamp=datetime.fromtimestamp(at,timezone.utc), LogicalResourceId=logical,
                        ResourceStatus=status, EventId=str(at), ResourceStatusReason="denied")
        aws.describe_stack_events.return_value = {"StackEvents":[event(105,"Stack","ROLLBACK_COMPLETE"),
                                                                 event(102,"Seed","CREATE_FAILED")]}
        rows, _ = evidence(aws, "stack", arn, self.account, 100, 106)
        self.assertEqual([r["action"] for r in rows],["Stack · ROLLBACK_COMPLETE","Seed · CREATE_FAILED"])
        self.assertIn("stackId=", rows[1]["url"])


if __name__ == "__main__":
    unittest.main()
