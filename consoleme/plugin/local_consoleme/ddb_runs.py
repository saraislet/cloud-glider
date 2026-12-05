"""Discover numbered runs from the existing Glider state and generation tables."""
import time

from .run_history import ROOT, valid_run

STATE = "cloud-glider-sandbox-state"
GENERATIONS = "cloud-glider-sandbox-generations"
OBSERVED = ROOT + "ddb:"
CHECKPOINT = ROOT + "shard:"


def number(item, field="request_id"):
    value = item.get(field, {}).get("S")
    return value if valid_run(value) else None


def remember(write, run, source, at_ms):
    # One first observation per run and source. Source time may precede a snapshot.
    if run and at_ms > 0:
        write.zadd(ROOT + "runs", {run.zfill(18): 0}, nx=True)
        write.zadd(OBSERVED + run, {source: at_ms}, lt=True)


def state_snapshot(red, ddb, clock=time.time, archive=None):
    """Read the operator state without scanning configuration or generation payloads."""
    now = int(clock() * 1000)
    keys = [("CONTROL", "GLOBAL", ("active_request_id", "active_command")),
            ("BOOTSTRAP", "REQUEST", ("request_id", "bootstrap_requested", "status", "cleanup_status",
                                      "cleanup_target_request_id", "cleanup_completed_at")),
            ("CURRENT", "GLOBAL", ("request_id", "status"))]
    for pk, sk, fields in keys:
        with red.pipeline() as write:
            aliases = {"#f%d" % i: f for i, f in enumerate(fields)}
            args = dict(TableName=STATE, Key={"PK": {"S": pk}, "SK": {"S": sk}}, ConsistentRead=True)
            if archive is None:
                args.update(ProjectionExpression=", ".join(aliases), ExpressionAttributeNames=aliases)
            row = ddb.get_item(**args).get("Item", {})
            if archive is not None:
                from .evidence_archive import decoded
                archive.snapshot(STATE, [decoded(row)] if row else [{'PK':pk,'SK':sk}], now, uid='state:'+pk+':'+str(now))
            if pk == "CONTROL" and row.get("active_command", {}).get("S") in ("START", "CLEANUP"):
                remember(write, number(row, "active_request_id"), "control", now)
            if pk == "CURRENT" and row.get("status") == {"S": "CURRENT"}:
                remember(write, number(row), "current", now)
            if pk == "BOOTSTRAP":
                if (row.get("status", {}).get("S") in ("CREATING", "SUBMITTED")
                        or row.get("bootstrap_requested") == {"BOOL": True}):
                    remember(write, number(row), "bootstrap", now)
                cleanup = row.get("cleanup_status", {}).get("S")
                target = number(row, "cleanup_target_request_id")
                if cleanup == "COMPLETE" and target and target != number(row):
                    stamp = int(row.get("cleanup_completed_at", {}).get("N", 0))
                    if stamp:
                        remember(write, target, "cleanup_complete", stamp * 1000)
                elif cleanup in ("QUIESCING", "DELETING", "VERIFYING", "NEEDS_ATTENTION"):
                    remember(write, target, "cleanup", now)
            write.execute()
    red.set(ROOT + "state_checked", now // 1000)


def generation_snapshot(red, ddb, clock=time.time, archive=None):
    now = int(clock() * 1000)
    pages = ddb.get_paginator("scan").paginate(TableName=GENERATIONS, ConsistentRead=True,
                        Select="SPECIFIC_ATTRIBUTES", ProjectionExpression="#pk, #sk, #run", ExpressionAttributeNames={"#pk": "PK", "#sk": "SK", "#run": "request_id"})
    collected = []
    for page in pages:
        collected.extend(page.get("Items", []))
        runs = {number(item) for item in page.get("Items", []) if item.get("PK", {}).get("S", "").startswith("GEN#")}
        with red.pipeline() as write:
            for run in runs:
                remember(write, run, "generation", now)
            write.execute()
    if archive is not None:
        from .evidence_archive import decoded
        archive.snapshot(GENERATIONS, [decoded(r) for r in collected], now, partial=True)
    red.set(ROOT + "generation_checked", now // 1000)


def stream_observations(records):
    """Reduce each batch before mirroring. REMOVE proves only that a run had a row."""
    runs = {}
    for record in records:
        data = record["dynamodb"]
        if not data["Keys"].get("PK", {}).get("S", "").startswith("GEN#"):
            continue
        at = int(data["ApproximateCreationDateTime"].timestamp() * 1000)
        for field in ("OldImage", "NewImage"):
            run = number(data.get(field, {}))
            if run and (run not in runs or at < runs[run]):
                runs[run] = at
    return runs


class GenerationStream:
    """Resume from Redis sequence numbers. Iterators live only in the web process."""

    def __init__(self):
        self.iterators = {}
        self.shards = []
        self.discovered = 0
        self.arn = ""
        self.parents = {}

    def discover(self, red, ddb, streams):
        table = ddb.describe_table(TableName=GENERATIONS)["Table"]
        arn = table.get("LatestStreamArn")
        if not arn or not table.get("StreamSpecification", {}).get("StreamEnabled"):
            raise ValueError("Generation table stream disabled")
        params, shards = {"StreamArn": arn}, []
        while True:
            desc = streams.describe_stream(**params)["StreamDescription"]
            if desc.get("StreamViewType") not in ("NEW_AND_OLD_IMAGES", "NEW_IMAGE", "OLD_IMAGE"):
                raise ValueError("Generation stream has no item images")
            shards.extend(row["ShardId"] for row in desc.get("Shards", []))
            self.parents.update({row["ShardId"]: row.get("ParentShardId") for row in desc.get("Shards", [])})
            if not desc.get("LastEvaluatedShardId"):
                break
            params["ExclusiveStartShardId"] = desc["LastEvaluatedShardId"]
        last_arn = red.get(ROOT + "generation_arn")
        last_checked = int(red.get(ROOT + "stream_checked") or 0)
        if (last_arn and last_arn != arn) or (last_checked and time.time() - last_checked >= 86400):
            red.set(ROOT + "stream_gap", int(time.time()))
        red.set(ROOT + "generation_arn", arn)
        if arn != self.arn:
            self.iterators.clear()
        self.arn, self.shards = arn, shards
        self.iterators = {k: v for k, v in self.iterators.items() if k in shards}
        self.discovered = time.monotonic()

    def poll(self, red, ddb, streams, archive=None):
        if not self.discovered or time.monotonic() - self.discovered >= 60:
            self.discover(red, ddb, streams)
        for shard in self.shards:
            parent = self.parents.get(shard)
            if parent in self.shards:
                cp = archive.checkpoint(self.arn, parent) if archive is not None else None
                parent_done = bool(cp and cp[1]) if archive is not None else red.get(CHECKPOINT + self.arn + "/" + parent) == 'done'
                if not parent_done:
                    continue
            checkpoint = CHECKPOINT + self.arn + "/" + shard
            saved = red.get(checkpoint)
            if archive is not None:
                durable = archive.checkpoint(self.arn, shard)
                saved = ('done' if durable[1] else durable[0]) if durable else None
            if saved == "done":
                continue
            try:
                iterator = self.iterators.get(shard)
                if not iterator:
                    args = {"ShardIteratorType": "TRIM_HORIZON"}
                    if saved:
                        args = {"ShardIteratorType": "AFTER_SEQUENCE_NUMBER", "SequenceNumber": saved}
                    iterator = streams.get_shard_iterator(StreamArn=self.arn, ShardId=shard, **args)["ShardIterator"]
                page = streams.get_records(ShardIterator=iterator, Limit=1000)
            except Exception as exc:
                code = getattr(exc, "response", {}).get("Error", {}).get("Code")
                self.iterators.pop(shard, None)
                if code == "TrimmedDataAccessException":
                    red.set(ROOT + "stream_gap", int(time.time()))
                    red.delete(checkpoint)
                    if archive is not None:
                        archive.set_meta('stream_gap', int(time.time()))
                        with archive.lock, archive.db:
                            archive.db.execute('DELETE FROM checkpoints WHERE stream=? AND shard=?', (self.arn,shard))
                raise
            records = page.get("Records", [])
            following = page.get("NextShardIterator")
            if archive is not None:
                sequence = records[-1]['dynamodb']['SequenceNumber'] if records else (saved if saved != 'done' else None)
                archive.stream_page(self.arn, shard, records, sequence, done=not following)
            with red.pipeline() as write:
                for run, at in stream_observations(records).items():
                    remember(write, run, "generation", at)
                if not following:
                    write.set(checkpoint, "done")
                elif records:
                    write.set(checkpoint, records[-1]["dynamodb"]["SequenceNumber"])
                write.execute()
            if following:
                self.iterators[shard] = following
            else:
                self.iterators.pop(shard, None)
        red.set(ROOT + "stream_checked", int(time.time()))
