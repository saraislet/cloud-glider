"""Authenticated routes for the personal ConsoleMe installation."""
import asyncio
import os
import time
from pathlib import Path
from threading import Lock

import boto3
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError
from tornado.ioloop import IOLoop
from tornado.web import HTTPError

from consoleme.config import config
from consoleme.handlers.base import BaseAPIV2Handler
from consoleme.lib.redis import RedisHandler
from consoleme.default_plugins.plugins.internal_routes.internal_routes import InternalRoutes
from . import ddb_runs
from .evidence_archive import Archive, collect_errors
from .access import authorized
from .diagnostic_sources import BOOTSTRAP_ERROR_FILTER, BOOTSTRAP_FUNCTION, REGION, clean_reason, evidence, lambda_errors, resource_type
from .run_history import AUDIT_TABLE, ROOT, backfill_log_page, history, merge_recent_runs, recent_runs, run_window, stall_status, sync, valid_run

SDK_CONFIG = Config(connect_timeout=3, read_timeout=8, retries={"max_attempts": 2})
_session_lock = Lock()
_sessions = {}
_generation_stream = ddb_runs.GenerationStream()
_archive = None
_archive_lock = Lock()


def archive():
    global _archive
    with _archive_lock:
        if _archive is None:
            _archive = Archive(os.environ.get('CONSOLEME_EVIDENCE_DATABASE', '/var/lib/consoleme-evidence/archive.sqlite3'))
        return _archive


def client(service, region=REGION, *, writer=False):
    account = config.get("aws.account_number")
    purpose = "history-writer" if writer else "diagnostics"
    with _session_lock:
        session, expires = _sessions.get(purpose, (None, 0))
        if time.time() + 120 >= expires:
            # Only the STS call may use the manager credentials.
            sts = boto3.client("sts", region_name=REGION, config=SDK_CONFIG)
            role = f"arn:aws:iam::{account}:role/cloud-glider-sandbox-consoleme-{purpose}"
            creds = sts.assume_role(RoleArn=role, RoleSessionName=f"consoleme-{purpose}",
                                    DurationSeconds=3600)["Credentials"]
            session = boto3.Session(aws_access_key_id=creds["AccessKeyId"],
                                     aws_secret_access_key=creds["SecretAccessKey"],
                                     aws_session_token=creds["SessionToken"])
            _sessions[purpose] = session, creds["Expiration"].timestamp()
        return session.client(service, region_name=region, config=SDK_CONFIG)


def problem(exc):
    if isinstance(exc, ClientError):
        return exc.response.get("Error", {}).get("Code", "AWS service error")
    return type(exc).__name__


def refresh_history(full_on_start=False):
    red = RedisHandler().redis_sync()
    store = archive()
    store.mirror(red, ROOT)
    # Each source has its own last success and error. A missing audit grant must
    # leave operational DDB discovery usable, and a disabled stream allows snapshots.
    try:
        ddb = client("dynamodb")
    except (BotoCoreError, ClientError) as exc:
        with red.pipeline() as write:
            for source in ("state_error", "generation_error", "stream_error", "error", "legacy_error"):
                write.set(ROOT + source, problem(exc))
            write.execute()
        return
    now = int(time.time())
    def collect(error_key, operation):
        try:
            operation()
            red.delete(ROOT + error_key)
        except (BotoCoreError, ClientError, ValueError, KeyError) as exc:
            red.set(ROOT + error_key, problem(exc))
            if error_key == "legacy_error" and problem(exc) == "InvalidParameterException":
                red.delete(ROOT + "projection_cursor")
    collect("state_error", lambda: ddb_runs.state_snapshot(red, ddb, archive=store))
    last_scan = int(red.get(ROOT + "generation_checked") or 0)
    if full_on_start or now - last_scan >= 3600:
        collect("generation_error", lambda: ddb_runs.generation_snapshot(red, ddb, archive=store))
    collect("stream_error", lambda: _generation_stream.poll(red, ddb, client("dynamodbstreams"), archive=store))
    last_audit = int(red.get(ROOT + "backfilled") or 0)
    collect("error", lambda: sync(red, ddb, AUDIT_TABLE,
                                  full_on_start or now - last_audit >= 3600))
    def append_history(item):
        try:
            client("dynamodb", writer=True).put_item(
                TableName=AUDIT_TABLE, Item=item, ConditionExpression="attribute_not_exists(PK)")
        except ClientError as exc:
            if problem(exc) != "ConditionalCheckFailedException":
                raise
    collect("legacy_error", lambda: backfill_log_page(red, client("logs"), now, append_history))
    # Fixed windows and durable cursors survive restarts and empty AWS pages.
    window = store.meta('active_log_window')
    if not window:
        end = int(time.time() * 1000)
        start = max(0, store.meta('logs_completed_until', end - 3_600_000) - 60_000)
        window = [start, min(end, start + 3_600_000)]
        store.set_meta('active_log_window', window)
    def logs():
        result = collect_errors(store, client('logs'), *window)
        store.set_meta('logs_status', result)
        if result.get('complete'):
            store.set_meta('logs_completed_until', window[1])
            store.set_meta('active_log_window', None)
    collect('archive_logs_error', logs)
    store.set_meta('logs_error', red.get(ROOT + 'archive_logs_error'))
    store.mirror(red, ROOT)


async def refresh(full_on_start=False):
    await IOLoop.current().run_in_executor(None, refresh_history, full_on_start)


class DiagnosticsRoutes(InternalRoutes):
    def get_internal_routes(self, make_jwt_validator, jwt_validator=None):
        # Scheduled only in the web application; no dependency on a browser or open tab.
        # PeriodicCallback in older Tornado does not wait for a coroutine, so guard overlap.
        async def worker():
            first = True
            while True:
                try:
                    await refresh(first)
                    first = False
                except Exception as exc:
                    config.get_logger().warning("Glider history sync failed (%s)", type(exc).__name__)
                await asyncio.sleep(5 if time.monotonic() < getattr(DiagnosticsHandler, "active_until", 0) else 60)
        IOLoop.current().spawn_callback(worker)
        return [(r"/glider/runs/?", DiagnosticsHandler, {"view": "page"}),
                (r"/glider/errors/?", DiagnosticsHandler, {"view": "errors-page"}),
                (r"/glider/(diagnostics|recent_errors)\.js", DiagnosticsHandler, {"view": "script"}),
                (r"/api/v2/glider/(history|recent-runs|recent-errors|evidence|state)", DiagnosticsHandler)] + super().get_internal_routes(make_jwt_validator, jwt_validator)


class DiagnosticsHandler(BaseAPIV2Handler):
    async def get(self, view=None):
        if not getattr(self, "user", None) or self.user != config.get("local_access.email"):
            raise HTTPError(403)
        authorized(self.user)
        self.set_header("Cache-Control", "private, no-store")
        if self.kwargs.get("view") == "script":
            self.set_header("Content-Type", "text/javascript; charset=utf-8")
            self.finish(Path(__file__).with_name(view + ".js").read_bytes())
            return
        if self.kwargs.get("view") in {"page", "errors-page"}:
            self.set_header("Content-Security-Policy",
                            "default-src 'self'; style-src 'self' 'unsafe-inline'; frame-ancestors 'none'; base-uri 'none'")

            self.set_header("Content-Type", "text/html; charset=utf-8")
            name = "recent_errors.html" if self.kwargs["view"] == "errors-page" else "diagnostics.html"
            self.finish(Path(__file__).with_name(name).read_bytes())
            return
        try:
            if view == "history":
                run = self.get_argument("run", "")
                if run and not valid_run(run):
                    raise ValueError("Invalid run number")
                type(self).active_until = time.monotonic() + 20
                result = await IOLoop.current().run_in_executor(None, self.read_history, run)
            elif view == "state":
                result = await IOLoop.current().run_in_executor(None, self.read_state)
            elif view == "recent-runs":
                before = self.get_argument("before", "")
                result = await IOLoop.current().run_in_executor(None, self.read_recent_runs, before)
            elif view == "recent-errors":
                result = await self.read_recent_errors()
            else:
                result = await self.read_evidence()
        except ValueError as exc:
            self.set_status(400)
            result = {"error": str(exc)}
        except (BotoCoreError, ClientError) as exc:
            self.set_status(503)
            result = {"error": problem(exc)}
        self.write(result)

    async def read_recent_errors(self):
        now_ms = int(time.time() * 1000)
        end = int(self.get_argument("to", str(now_ms)))
        start = end - 3_600_000
        if not 0 <= start < end <= now_ms + 2000:
            raise ValueError("Choose a one-hour window ending at or before the current time")
        cursor = self.get_argument("cursor", None)
        if cursor and len(cursor) > 16384:
            raise ValueError("Invalid page token")

        def fetch():
            error = None
            state = {}
            try:
                state = collect_errors(archive(), client('logs'), start, end)
            except (BotoCoreError, ClientError, ValueError) as exc:
                error = problem(exc)
            rows, next_cursor = archive().errors(start, end, cursor)
            return {"rows": rows, "cursor": next_cursor, "from": start, "to": end,
                    "collecting": bool(not error and not state.get('complete')), "source_error": error,
                    "coverage": "Archived observations; gaps possible", "checked_ms": state.get('checked_ms')}

        return await IOLoop.current().run_in_executor(None, fetch)

    def read_recent_runs(self, before):
        if before and not valid_run(before):
            raise ValueError("Invalid run cursor")
        try:
            accepted = recent_runs(client("dynamodb"), before)
            audit_error = None
        except (BotoCoreError, ClientError) as exc:
            accepted = {"runs": [], "before": None}
            audit_error = problem(exc)
        archive().mirror(self.red, ROOT)
        result = merge_recent_runs(self.red, accepted, before)
        result.update(audit_error=audit_error, state_error=self.red.get(ROOT + "state_error"),
                      stream_error=self.red.get(ROOT + "stream_error"),
                      generation_error=self.red.get(ROOT + "generation_error"),
                      stream_gap=self.red.get(ROOT + "stream_gap"),
                      state_checked=self.red.get(ROOT + "state_checked"))
        return result

    def read_state(self):
        ddb = client("dynamodb")
        state = {}
        for pk, sk, fields in (("CONTROL", "GLOBAL", ["active_command", "active_request_id", "last_result",
                                                      "operation_status", "start_requested"]),
                               ("BOOTSTRAP", "REQUEST", ["request_id", "status", "cleanup_status",
                                                       "cleanup_error", "cleanup_retry_at"])):
            names = {"#f" + str(i): f for i, f in enumerate(fields)}
            row = ddb.get_item(TableName="cloud-glider-sandbox-state",
                               Key={"PK": {"S": pk}, "SK": {"S": sk}}, ConsistentRead=True,
                               ProjectionExpression=", ".join(names), ExpressionAttributeNames=names).get("Item", {})
            state[pk] = {f: clean_reason(str(next(iter(v.values())))) for f, v in row.items() if f in fields}
        return {"state": state}

    def read_history(self, run):
        red = self.red
        archive().mirror(red, ROOT)
        recent = [str(int(x)) for x in red.zrevrange(ROOT + "runs", 0, 99)]
        run = run or (recent[0] if recent else "")
        now = time.time()
        checked = int(red.get(ROOT + "checked") or 0)
        error = red.get(ROOT + "error")
        events = history(red, run) if run else []
        fresh = bool(checked and now-checked <= 15 and not error)
        starts = red.zrangebyscore(ROOT + "starts", "-inf", "+inf", withscores=True)
        bounds = {str(int(n)): int(at) for n, at in starts}
        latest = recent[0] if recent else None
        start, upper = run_window(run, bounds, latest, checked * 1000)
        sources = {key: red.get(ROOT + key) for key in ("state_checked", "state_error",
                   "generation_checked", "generation_error", "stream_checked", "stream_error", "stream_gap")}
        return dict(account=config.get("aws.account_number"), discovery=sources, runs=recent, run=run, checked=checked, error=error, fresh=fresh, events=events,
                    backfilled=int(red.get(ROOT + "backfilled") or 0), legacy_error=red.get(ROOT + "legacy_error"),
                    legacy_checked=int(red.get(ROOT + "legacy_checked") or 0), start=start,
                    active=run == latest, end=bounds.get(str(int(run) + 1)) if run else None,
                    evidence_end=upper, as_of_ms=int(now * 1000),
                    status=stall_status(red, run, events, now, fresh) if events else {})

    async def read_evidence(self):
        source = self.get_argument("source")
        region = self.get_argument("region", REGION)
        arn = self.get_argument("resource", "")
        account = config.get("aws.account_number")
        kind = resource_type(arn, account) if arn else None
        if (source, kind) not in {("cloudtrail", None), ("cloudtrail", "role"), ("cloudtrail", "function"),
                                  ("cloudtrail", "stack"), ("stack", "stack"), ("logs", "function")}:
            raise ValueError("Unsupported evidence source")
        if region not in (REGION, "us-east-1") or (region != REGION and source != "cloudtrail"):
            raise ValueError("Unsupported Region")
        start = int(self.get_argument("from")) / 1000
        end = int(self.get_argument("to")) / 1000
        if not 0 <= start < end <= time.time()+2 or end-start > 86400.001:
            raise ValueError("Choose a window of up to 24 hours")
        cutoff = time.time() - 90*86400
        if source == "cloudtrail" and start < cutoff:
            if end <= cutoff:
                return {"rows": [], "coverage": "Outside 90-day CloudTrail event history"}
            start = cutoff
            coverage = "Partial coverage: older CloudTrail history expired"
        else:
            coverage = "Queried"
        token = self.get_argument("cursor", None)
        if token and len(token) > 16384:
            raise ValueError("Invalid page token")
        service = {"stack": "cloudformation", "logs": "logs", "cloudtrail": "cloudtrail"}[source]
        def fetch():
            return evidence(client(service, region), source, arn, account, start, end, token, region)
        rows, cursor = await IOLoop.current().run_in_executor(None, fetch)
        # Both ends of a history query must use AWS occurrence time with an exclusive upper bound.
        bounds = {str(int(n)): int(t) for n, t in self.red.zrange(ROOT + "starts", 0, -1, withscores=True)}
        recent = self.red.zrevrange(ROOT + "runs", 0, 0)
        latest = str(int(recent[0])) if recent else None
        checked_ms = int(self.red.get(ROOT + "checked") or 0) * 1000
        intervals = [(n, *run_window(n, bounds, latest, checked_ms)) for n in bounds]
        for row in rows:
            at = row.get("at_ms", row["at"] * 1000)
            row["run"] = row.get("run") or next((n for n, lo, hi in intervals if hi is not None and lo <= at < hi), None)
        if source == "logs":
            coverage = "Matching function log entries within available retention"
        return {"rows": rows, "cursor": cursor, "coverage": coverage}
