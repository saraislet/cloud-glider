"""CloudWatch bootstrap error classification at the recent-errors boundary."""
import json
from pathlib import Path
import sys
import unittest
from unittest.mock import Mock

sys.path.insert(0, str(Path(__file__).parent / "plugin"))
from local_consoleme.diagnostic_sources import BOOTSTRAP_ERROR_FILTER, BOOTSTRAP_FUNCTION, lambda_errors


class RecentErrorsTest(unittest.TestCase):
    def test_preacceptance_error_survives_without_run_assignment_or_raw_stack(self):
        logs = Mock()
        logs.filter_log_events.return_value = {
            "events": [
                {"timestamp": 1000, "eventId": "error", "logStreamName": "version/stream",
                 "message": "[ERROR] RuntimeError: Unsupported inherited live generation limit\n"
                            "Traceback (most recent call last):\n  private stack"},
                {"timestamp": 1040, "eventId": "start", "logStreamName": "version/stream",
                 "message": "START RequestId: 915f2462-5927-4276-b38e-ef4bfb5f4eb7"},
                {"timestamp": 1050, "eventId": "excluded", "logStreamName": "version/stream",
                 "message": "[ERROR] RuntimeError: Outside requested window"},
            ],
            "nextToken": "more",
        }
        rows, cursor = lambda_errors(logs, BOOTSTRAP_FUNCTION, 1000, 1050, "previous", BOOTSTRAP_ERROR_FILTER)
        self.assertEqual(cursor, "more")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["reason"], "RuntimeError: Unsupported inherited live generation limit")
        self.assertIsNone(rows[0]["run"])
        self.assertNotIn("private stack", str(rows))
        self.assertIn("console.aws.amazon.com/cloudwatch/", rows[0]["url"])
        logs.filter_log_events.assert_called_once_with(
            logGroupName="/aws/lambda/cloud-glider-sandbox-bootstrap", startTime=1000, endTime=1049,
            limit=100, nextToken="previous", filterPattern=BOOTSTRAP_ERROR_FILTER,
        )

    def test_only_structured_lifecycle_error_can_assign_a_run(self):
        logs = Mock()
        messages = [
            {"record_type": "GLIDER_RUN_V1", "phase": "FAILED", "run": "53", "code": "AccessDenied"},
            {"level": "ERROR", "run": "52", "message": "Sensitive text"},
            {"type": "platform.report", "record": {"status": "timeout"}},
        ]
        logs.filter_log_events.return_value = {
            "events": [{"timestamp": 1000 + i, "eventId": str(i), "logStreamName": "s", "message": json.dumps(m)}
                       for i, m in enumerate(messages)],
        }
        rows, _ = lambda_errors(logs, BOOTSTRAP_FUNCTION, 1000, 1200)
        self.assertEqual([(row["reason"], row["run"]) for row in rows],
                         [("AccessDenied", "53"), ("Error in function log", None), ("Timeout", None)])
        self.assertNotIn("Sensitive text", str(rows))
