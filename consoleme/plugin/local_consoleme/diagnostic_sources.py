"""Read AWS evidence on demand. Only selected diagnostic fields leave this module."""
import json
import re
from datetime import datetime, timezone
from urllib.parse import quote

REGION = "us-west-2"
NAME = r"cloud-glider-sandbox-[A-Za-z0-9_-]+"
CONSOLE = "https://us-west-2.console.aws.amazon.com/"
BOOTSTRAP_FUNCTION = "cloud-glider-sandbox-bootstrap"
BOOTSTRAP_ERROR_FILTER = "%ERROR|Error|error|Exception|exception|Traceback|timed out|[Tt]imeout|FAILED|[Ff]ailure%"
ERROR_CLASS = re.compile(r'\b[A-Za-z][A-Za-z0-9_.]*(?:Error|Exception)\b')
REQUEST_ID = re.compile(r'\b[\da-fA-F]{8}(?:-[\da-fA-F]{4}){3}-[\da-fA-F]{12}\b')


def resource_type(arn, account):
    scope = re.escape(account)
    if re.fullmatch(r"arn:aws:iam::" + scope + r":role/[\w+=,.@/-]+", arn):
        return "role"
    if re.fullmatch(r"arn:aws:lambda:us-west-2:" + scope + ":function:" + NAME, arn):
        return "function"
    if re.fullmatch(r"arn:aws:cloudformation:us-west-2:" + scope + ":stack/" + NAME + r"/[\da-fA-F-]+", arn):
        return "stack"
    raise ValueError("Enter an IAM role ARN, an unqualified Glider function ARN, or a full Glider stack ID.")


def role_match(event, arn):
    caller = event.get("userIdentity") or {}
    issuer = (caller.get("sessionContext") or {}).get("sessionIssuer") or {}
    params = event.get("requestParameters") or {}
    if arn in (issuer.get("arn"), caller.get("arn")):
        return "Caller"
    role_name = params.get("roleName")
    if (event.get("eventSource") == "iam.amazonaws.com" and isinstance(role_name, str)
            and event.get("recipientAccountId") == arn.split(":")[4]
            and role_name.lower() == arn.rsplit("/", 1)[-1].lower()):
        return "Target"
    if arn == params.get("roleArn") or any(r.get("ARN") == arn for r in event.get("resources") or []):
        return "Target"


def evidence(client, source, arn, account, start, end, token=None, region=REGION):
    args = {"nextToken": token} if token else {}
    rows = []
    if source == "cloudtrail":
        args = {"NextToken": token} if token else {}
        args.update(StartTime=datetime.fromtimestamp(start, timezone.utc),
                    EndTime=datetime.fromtimestamp(end, timezone.utc), MaxResults=50)
        page = client.lookup_events(**args)
        for record in page["Events"]:
            evt = json.loads(record["CloudTrailEvent"])
            if not start <= record["EventTime"].timestamp() < end or not evt.get("errorCode"):
                continue
            match = "Run time window"
            if arn:
                kind = resource_type(arn, account)
                if kind == "role":
                    match = role_match(evt, arn)
                else:
                    params = evt.get("requestParameters") or {}
                    name = arn.split(":function:")[-1] if kind == "function" else arn.split("/")[1]
                    value = params.get("functionName") if kind == "function" else params.get("stackName")
                    service = "lambda.amazonaws.com" if kind == "function" else "cloudformation.amazonaws.com"
                    match = "Target" if (any(r.get("ARN") == arn for r in evt.get("resources") or [])
                              or (evt.get("eventSource") == service and (value == arn or (kind == "function" and value == name)))) else None
                if not match:
                    continue
            who = evt.get("userIdentity") or {}
            resources = [r.get("ARN") for r in evt.get("resources") or [] if isinstance(r.get("ARN"), str)]
            target_role = (evt.get("requestParameters") or {}).get("roleArn")
            if isinstance(target_role, str):
                resources.append(target_role)
            detail = clean_reason(evt.get("errorMessage") or "")
            rows.append(dict(at=int(record["EventTime"].timestamp()), action=record["EventName"],
                             reason=evt["errorCode"] + (" · " + detail if detail else ""), relation=match, actor=who.get("arn", ""),
                             target=", ".join(dict.fromkeys(resources))[:500],
                             id=record["EventId"], request=evt.get("requestID", ""),
                             url="https://{}.console.aws.amazon.com/cloudtrail/home?region={}#/events/{}".format(
                                 region, region, quote(record["EventId"], safe=""))))
        return rows, page.get("NextToken")
    if source == "stack":
        if token:
            args = {"NextToken": token}
        page = client.describe_stack_events(StackName=arn, **args)
        for e in page["StackEvents"]:
            at = int(e["Timestamp"].timestamp())
            if e["Timestamp"].timestamp() < start:
                return rows, None
            if e["Timestamp"].timestamp() < end and ("FAILED" in e["ResourceStatus"] or "ROLLBACK" in e["ResourceStatus"]):
                rows.append(dict(at=at, at_ms=int(e["Timestamp"].timestamp()*1000), action=e["LogicalResourceId"] + " · " + e["ResourceStatus"],
                                 reason=clean_reason(e.get("ResourceStatusReason", "")), id=e["EventId"],
                                 url=CONSOLE + "cloudformation/home?region=us-west-2#/stacks/events?stackId=" + quote(arn, safe="")))
        return rows, page.get("NextToken")
    return lambda_errors(client, arn.split(":function:")[1], round(start * 1000), round(end * 1000), token)


def lambda_errors(client, function, start_ms, end_ms, token=None, filter_pattern=None, archive=None):
    args = {"nextToken": token} if token else {}
    if filter_pattern:
        args["filterPattern"] = filter_pattern
    group = "/aws/lambda/" + function
    page = client.filter_log_events(logGroupName=group, startTime=start_ms, endTime=end_ms - 1,
                                    limit=100, **args)
    rows = []
    for e in page["events"]:
        if not start_ms <= e["timestamp"] < end_ms:
            continue
        msg = e["message"]
        try:
            record = json.loads(msg)
        except ValueError:
            record = None
        record = record if isinstance(record, dict) else {}
        lifecycle_failure = record.get("record_type") == "GLIDER_RUN_V1" and record.get("phase") == "FAILED"
        if not lifecycle_failure and not re.search(
            r'\bERROR\b|[\w.]*(?:Error|Exception)\b|Traceback \(most recent|'
            r'error(?:Type|Message)"\s*:|timed out|Status:\s*(?:timeout|error)|"status"\s*:\s*"timeout"', msg, re.I
        ):
            continue
        request = REQUEST_ID.search(msg)
        error = ERROR_CLASS.search(msg)
        timeout = re.search(r'timed out|Status:\s*timeout|"status"\s*:\s*"timeout"', msg, re.I)
        reason = "Timeout" if timeout else error[0] if error else "Error in function log"
        if function == BOOTSTRAP_FUNCTION and reason == "RuntimeError" and re.search(
            r'^\[ERROR\]\s+RuntimeError: Unsupported inherited live generation limit\s*$', msg, re.M
        ):
            reason = "RuntimeError: Unsupported inherited live generation limit"
        if lifecycle_failure:
            code = record.get("code")
            reason = code if isinstance(code, str) and re.fullmatch(r'[a-zA-Z][a-zA-Z0-9_.]{0,79}', code) else "Lifecycle failure"
        run = record.get("run")
        run = run if lifecycle_failure and isinstance(run, str) and re.fullmatch(r'[1-9][0-9]{0,17}', run) else None
        rows.append(dict(at=e["timestamp"]//1000, at_ms=e["timestamp"], action="Lambda execution", reason=reason, id=e["eventId"],
                         request=request[0] if request else "", run=run, url=log_url(group, e["logStreamName"])))
    if archive is not None:
        archive.log_page(group, page, rows)
    return rows, page.get("nextToken")


def log_url(group, stream):
    def encode(s):
        return quote(quote(s, safe=""), safe="").replace("%", "$")
    return CONSOLE + "cloudwatch/home?region=us-west-2#logsV2:log-groups/log-group/" + encode(group) + "/log-events/" + encode(stream)


def clean_reason(reason):
    # Stack reasons can contain service-generated text and quoted user input.
    reason = re.sub(r'"[^"]*"|\x27[^\x27]*\x27', '[omitted]', reason)
    reason = re.sub(r'(?i)(?:AKIA|ASIA)[A-Z0-9]{16}|(?:https?://|[\w-]{20,}\.)\S+|[A-Za-z0-9+/=_-]{48,}', '[omitted]', reason)
    return " ".join(reason.split())[:320]
