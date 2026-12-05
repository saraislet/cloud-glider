"""Structured Glider records. Redis is a rebuildable mirror of the audit partition."""
import json
import math
import re
import time
from .projector import FILTER, GROUP, TABLE as AUDIT_TABLE, project, wire

ROOT = "glider:sandbox:history:v1:"
RECENT_PAGE_SIZE = 25
PHASES = {"STARTED", "REJECTED", "SUBMITTED", "STOPPED", "QUIESCING", "DELETING", "VERIFYING",
          "COMPLETE", "FAILED", "TERMINATION_REQUESTED", "TERMINATED", "RESIDUAL_VOLUME", "RETRY_SCHEDULED", "RETRY_STARTED"}
CLEANUP = {"QUIESCING", "DELETING", "VERIFYING"}
TIMED_PHASES = CLEANUP | {"STARTED"}
FIELDS = {"SK", "run", "phase", "at_ms", "stream", "invocation", "aws_request", "operation",
          "attempt", "instance", "volume", "code", "reason", "pending", "total", "sequence", "retry_at", "source"}


def valid_run(run):
    return isinstance(run, str) and re.fullmatch(r"[1-9][0-9]{0,17}", run) is not None


def unpack(item):
    event = {}
    for key in FIELDS.intersection(item):
        attr = item[key]
        event[key] = int(attr["N"]) if "N" in attr else attr["S"]
    if not valid_run(event["run"]) or event["phase"] not in PHASES:
        raise ValueError("Unsupported audit record")
    if not event["SK"].startswith(event["run"].zfill(18) + "#") or event["at_ms"] <= 0:
        raise ValueError("Invalid audit record identity")
    return event


def recent_runs(ddb, before=""):
    """Read accepted starts newest first. The cursor is an exclusive run number."""
    if before and not valid_run(before):
        raise ValueError("Invalid run cursor")
    condition = "PK = :pk"
    values = {":pk": {"S": "RUN_STARTS"}}
    if before:
        condition += " AND SK < :before"
        values[":before"] = {"S": before.zfill(18) + "#"}
    pages = ddb.get_paginator("query").paginate(
        TableName=AUDIT_TABLE, ConsistentRead=True, ScanIndexForward=False,
        KeyConditionExpression=condition, ExpressionAttributeValues=values,
        PaginationConfig={"PageSize": RECENT_PAGE_SIZE + 1, "MaxItems": RECENT_PAGE_SIZE + 1},
    )
    starts = [unpack(item) for page in pages for item in page.get("Items", [])]
    runs = [{"run": event["run"], "started_at": event["at_ms"]}
            for event in starts[:RECENT_PAGE_SIZE]]
    return {"runs": runs, "before": runs[-1]["run"] if len(starts) > RECENT_PAGE_SIZE else None}


def merge_recent_runs(red, accepted, before=""):
    if before and not valid_run(before):
        raise ValueError("Invalid run cursor")
    maximum = "(" + before.zfill(18) if before else "+"
    cached = red.zrevrangebylex(ROOT + "runs", maximum, "-", start=0, num=RECENT_PAGE_SIZE + 1)
    by_number = {}
    for member in cached:
        run = str(int(member))
        stamp = red.zscore(ROOT + "starts", member)
        by_number[run] = {"run": run, "started_at": int(stamp) if stamp else None}
    by_number.update({row["run"]: row for row in accepted["runs"]})
    rows = sorted(by_number.values(), key=lambda row: int(row["run"]), reverse=True)
    page = rows[:RECENT_PAGE_SIZE]
    for row in page:
        completed = red.zscore(ROOT + "completed", row["run"].zfill(18))
        if completed is not None:
            row["completed_at"] = int(completed)
    more = len(rows) > RECENT_PAGE_SIZE or accepted["before"]
    return {"runs": page, "before": page[-1]["run"] if more and page else None}


def run_window(run, starts, latest, checked_ms):
    """Return a provable half-open interval. An unknown successor limits attribution."""
    start = starts.get(run)
    if start is None:
        return None, None
    end = starts.get(str(int(run) + 1))
    if end is None and run == latest:
        end = checked_ms
    return start, end if end is not None and end > start else None


def history(red, run):
    records = [json.loads(v) for v in red.hvals(ROOT + run)]
    projected = {"legacy:" + e["SK"].split("#", 1)[1] for e in records
                 if e.get("source") == "bootstrap_cloudwatch"}
    records = [e for e in records if e["SK"] not in projected]
    if any(e["phase"] == "STARTED" for e in records):
        records = [e for e in records if not e["SK"].startswith("legacy:")]
    for source, stamp in red.zrange(ROOT + "ddb:" + run, 0, -1, withscores=True):
        if source == "cleanup_complete" and any(e["phase"] == "COMPLETE" for e in records):
            continue
        records.append(dict(run=run, SK="ddb:" + source, at_ms=int(stamp),
                            phase="COMPLETE" if source == "cleanup_complete" else "OBSERVED",
                            ddb_source=source))
    return sorted(records, key=lambda e: (e["at_ms"], e["phase"] != "STARTED", e["SK"]))


def sync(red, ddb, table, full, clock=time.time):
    """Retry pages safely. Sweep periodically to discover late deliveries for closed runs."""
    latest = red.zrevrange(ROOT + "runs", 0, 0)
    params = dict(TableName=table, ConsistentRead=True, KeyConditionExpression="PK = :pk",
                  ExpressionAttributeValues={":pk": {"S": "RUN_HISTORY"}}, Limit=250)
    if latest and not full:
        # Include the previous run to catch cleanup records crossing a run boundary.
        tail = red.zrevrange(ROOT + "runs", 0, 1)
        params["KeyConditionExpression"] += " AND SK >= :lo"
        params["ExpressionAttributeValues"][":lo"] = {"S": tail[-1] + "#"}
    stamp = int(clock())
    for partition in ("RUN_STARTS", "RUN_HISTORY"):
        params["ExpressionAttributeValues"][":pk"] = {"S": partition}
        for page in ddb.get_paginator("query").paginate(**params):
            write = red.pipeline(transaction=True)
            for item in page.get("Items", []):
                event = unpack(item)
                if (event["phase"] == "STARTED") != (partition == "RUN_STARTS"):
                    raise ValueError("Unexpected audit partition")
                run = event["run"]
                write.hsetnx(ROOT + run, event["SK"], json.dumps(event))
                write.zadd(ROOT + "runs", {run.zfill(18): 0}, nx=True)
                if event["phase"] == "STARTED":
                    write.zadd(ROOT + "starts", {run.zfill(18): event["at_ms"]})
                if event["phase"] == "COMPLETE":
                    write.zadd(ROOT + "completed", {run.zfill(18): event["at_ms"]}, gt=True)
            write.execute()
    with red.pipeline() as write:
        write.set(ROOT + "checked", stamp)
        if full or not latest:
            write.set(ROOT + "backfilled", stamp)
        write.delete(ROOT + "error")
        write.execute()


def phase_stats(events):
    """One longest observed gap per phase. Retries with identical counts are not progress."""
    phase = None
    entered = progress = due = None
    pending = None
    gaps = {}
    attempt = None
    terminated = set()
    for e in events:
        p, at = e["phase"], e["at_ms"]
        if e.get("source") == "evidence_archive" and p not in {"COMPLETE", "TERMINATED"}:
            continue  # Observed failures do not establish controller phase transitions.
        if p == "TERMINATED" and phase in CLEANUP and e.get("instance") not in terminated:
            terminated.add(e.get("instance"))
            gaps[phase] = max(gaps.get(phase, 0), at - progress)
            progress = at
        elif p == "RETRY_SCHEDULED":
            due = e.get("retry_at")
        elif p == "RETRY_STARTED":
            due = None
        elif p == "STOPPED" and phase in CLEANUP:
            continue  # Stopping propagation leaves an in-flight cleanup running.
        elif p in TIMED_PHASES or p in {"SUBMITTED", "STOPPED", "FAILED", "COMPLETE"}:
            changed = p != phase or (p == "QUIESCING" and e.get("attempt") != attempt)
            advanced = p == "DELETING" and pending is not None and e.get("pending", pending) < pending
            if phase in TIMED_PHASES and (changed or advanced):
                gaps[phase] = max(gaps.get(phase, 0), at - progress)
            if changed:
                entered = at
                due = None
                pending = None
            if changed or advanced:
                progress = at
            if "attempt" in e:
                attempt = e["attempt"]
            if "pending" in e:
                pending = e["pending"]
            phase = p
    return {"phase": phase, "entered": entered, "progress": progress, "pending": pending,
            "retry_at": due, "gaps": gaps, "attempt": attempt}


def stall_status(red, run, events, now, fresh, observation_seconds=5):
    stats = phase_stats(events)
    phase = stats["phase"]
    if phase not in TIMED_PHASES:
        return stats
    # Freeze the comparison group and threshold on first inspection of this phase.
    cache = ROOT + "baseline:" + run
    key = "{}:{}".format(phase, stats["entered"])
    saved = red.hget(cache, key)
    if not saved:
        maxima = []
        prior = red.zrevrangebylex(ROOT + "runs", "(" + run.zfill(18), "-")
        for number in prior:
            previous = history(red, str(int(number)))
            result = phase_stats(previous)
            if (result["phase"] == "COMPLETE" and phase in result["gaps"]
                    and not any(e["phase"] == "FAILED" for e in previous)):
                maxima.append(result["gaps"][phase] / 1000)
                if len(maxima) == 100:
                    break
        p95 = sorted(maxima)[math.ceil(0.95 * len(maxima))-1] if len(maxima) >= 50 else None
        baseline = {"samples": len(maxima), "p95": p95,
                    "threshold": (120 if p95 is None else p95) + observation_seconds}
        red.hsetnx(cache, key, json.dumps(baseline))
        saved = red.hget(cache, key)
    stats.update(json.loads(saved))
    stats["possibly_stalled"] = bool(fresh and now - stats["progress"] / 1000 >= stats["threshold"]
                                     and (not stats["retry_at"] or now >= stats["retry_at"] + observation_seconds))
    return stats


def backfill_log_page(red, logs, now, append):
    """Checkpoint only after the whole CloudWatch page is durably written."""
    state_key = ROOT + "projection_cursor"
    state = json.loads(red.get(state_key) or "{}")
    if not state:
        previous = int(red.get(ROOT + "projection_checked") or 0)
        if now - previous < 3600:
            return
        state = {"start": max(previous - 3600, now - 90*86400), "end": now}
    params = dict(logGroupName=GROUP,
                  startTime=state["start"]*1000, endTime=state["end"]*1000,
                  filterPattern=FILTER,
                  limit=250)
    if state.get("token"):
        params["nextToken"] = state["token"]
    page = logs.filter_log_events(**params)
    with red.pipeline() as write:
        for row in page.get("events", []):
            item = project({**row, "id": row["eventId"]}, row["logStreamName"])
            if item is None:
                continue
            append(wire(item))
            run = item["run"]
            event = {key: value for key, value in item.items() if key != "PK"}
            write.hsetnx(ROOT + run, item["SK"], json.dumps(event))
            write.zadd(ROOT + "runs", {run.zfill(18): 0}, nx=True)
            if item["phase"] == "COMPLETE":
                write.zadd(ROOT + "completed", {run.zfill(18): item["at_ms"]}, gt=True)
        if page.get("nextToken"):
            state["token"] = page["nextToken"]
            write.set(state_key, json.dumps(state))
        else:
            write.set(ROOT + "legacy_checked", state["end"])
            write.set(ROOT + "projection_checked", state["end"])
            write.delete(state_key)
        write.delete(ROOT + "legacy_error")
        write.execute()
