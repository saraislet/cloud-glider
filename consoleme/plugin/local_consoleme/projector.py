"""Project numbered bootstrap log observations into the sandbox audit table."""
import json
import re
import sys

TABLE = "cloud-glider-sandbox-audit"
GROUP = "/aws/lambda/cloud-glider-sandbox-bootstrap"
FILTER = '{ ($.action = "BOOTSTRAP_SUBMITTED") || ($.action = "CLEANUP_COMPLETE") }'
PHASES = {"BOOTSTRAP_SUBMITTED": "SUBMITTED", "CLEANUP_COMPLETE": "COMPLETE"}


def project(entry, stream):
    record = json.loads(entry["message"])
    run = record.get("request_id")
    phase = PHASES.get(record.get("action"))
    if not phase or not isinstance(run, str) or not re.fullmatch(r"[1-9][0-9]{0,17}", run):
        return None
    timestamp = entry["timestamp"]
    if type(timestamp) is not int or timestamp <= 0:
        raise ValueError("Invalid CloudWatch event timestamp")
    if phase == "COMPLETE" and record.get("next_request_id") != str(int(run) + 1):
        raise ValueError("Cleanup observation has an inconsistent successor")
    event_id = entry["id"]
    if not re.fullmatch(r"[0-9]{1,128}", event_id):
        raise ValueError("Invalid CloudWatch event ID")
    return {"PK": "RUN_HISTORY", "SK": run.zfill(18) + "#" + event_id, "run": run,
            "phase": phase, "at_ms": timestamp, "stream": stream, "source": "bootstrap_cloudwatch"}


def wire(item):
    return {key: {"N": str(value)} if type(value) is int else {"S": value}
            for key, value in item.items()}


def backfill(events):
    items = {}
    for event in events:
        item = project({**event, "id": event["eventId"]}, event["logStreamName"])
        if item:
            items[item["SK"]] = item
    return sorted(items.values(), key=lambda item: (int(item["run"]), item["at_ms"]))


if __name__ == "__main__":
    print(json.dumps([wire(item) for item in backfill(json.load(sys.stdin)["events"])]))
