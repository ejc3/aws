import copy
import datetime
import io
import json
import os
import sys
import traceback
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from delivery import DeliveryFailed, RefuseRedirect, alarm_text, deliver, handler, publish_email, telegram

ACCOUNT = "111122223333"
REGION = "us-west-1"
PREFIX = f"arn:aws:cloudwatch:{REGION}:{ACCOUNT}:alarm:"
INGRESS = f"arn:aws:sns:{REGION}:{ACCOUNT}:family-alerts"
HEALTH = f"arn:aws:sns:{REGION}:{ACCOUNT}:family-alerts-delivery-health"
EMAIL = f"arn:aws:sns:{REGION}:{ACCOUNT}:family-alerts-email"
ALARM = "family-prod-ses-bounce-rate"
PRIVATE = "synthetic-private-sentinel"
NOW = datetime.datetime(2026, 1, 2, 3, 10, tzinfo=datetime.timezone.utc)


def alarm_event(*, name=ALARM, topic=INGRESS, **fields):
    body = {
        "AlarmName": name,
        "AlarmArn": PREFIX + name,
        "NewStateValue": "ALARM",
        "StateChangeTime": "2026-01-02T04:05:06.123+0100",
        "AlarmDescription": PRIVATE,
        "NewStateReason": PRIVATE,
        "Trigger": {"Dimensions": [{"name": "Household", "value": PRIVATE}]},
    } | fields
    return {"Records": [{"EventSource": "aws:sns", "Sns": {
        "Subject": PRIVATE, "TopicArn": topic, "Message": json.dumps(body),
    }}]}


class TelegramResponse(io.BytesIO):
    status = 200


class AlarmTests(unittest.TestCase):
    def setUp(self):
        clock = self.enterContext(patch("delivery.datetime.datetime", wraps=datetime.datetime))
        clock.now.return_value = NOW

    def test_normalization_uses_only_fixed_category_state_and_utc_time(self):
        alert = alarm_text(alarm_event(), [INGRESS], PREFIX)
        self.assertEqual(alert, "Family production · Email bounce rate · ALARM · 2026-01-02T03:05:06+00:00")
        self.assertNotIn(PRIVATE, alert)
        self.assertNotIn(ACCOUNT, alert)

    def test_new_alarm_names_use_a_fixed_label(self):
        self.assertTrue(alarm_text(alarm_event(), [INGRESS], PREFIX, "backup").startswith("Family backup · "))
        alert = alarm_text(alarm_event(name="family-prod-owner-local-detail"), [INGRESS], PREFIX)
        self.assertIn("Service alarm", alert)
        self.assertNotIn("owner-local-detail", alert)

    def test_staging_identity_mail_alarms_use_distinct_fixed_labels(self):
        bounced = alarm_text(alarm_event(name="family-staging-identity-mail-bounced"), [INGRESS], PREFIX, "staging")
        complained = alarm_text(alarm_event(name="family-staging-identity-mail-complained"), [INGRESS], PREFIX, "staging")
        self.assertEqual(bounced, "Family staging · Identity service sign-in codes are bouncing · ALARM · 2026-01-02T03:05:06+00:00")
        self.assertEqual(complained, "Family staging · An identity service mail was marked as unwanted · ALARM · 2026-01-02T03:05:06+00:00")
        for alert in (bounced, complained):
            self.assertNotIn("Service alarm", alert)
            self.assertNotIn(PRIVATE, alert)
            self.assertNotIn(ACCOUNT, alert)

    def test_each_alarm_of_the_app_says_what_is_wrong_in_both_environments(self):
        # dolphin-labs apps/family/infra/modules/app/alarms.tf names them, and this repository can't read that one: a new alarm there is
        # added here too, and to the list in its own test.
        names = {"task-stopped", "deployment-failed", "cpu", "storage", "connections", "slot-lag", "wal-disk", "memory", "memory-sync",
                 "sync-connections",
                 "code-not-sent", "push-refused", "directory-wrong", "keys-missing", "household-closed", "several-closed"}
        said = {}
        for env in ("staging", "prod"):
            for name in names:
                alert = alarm_text(alarm_event(name=f"family-{env}-{name}"), [INGRESS], PREFIX)
                self.assertNotIn("Service alarm", alert, name)
                said.setdefault(name, set()).add(alert)
        self.assertEqual({len(alerts) for alerts in said.values()}, {1})  # the same words in both
        self.assertEqual(len({alert for alerts in said.values() for alert in alerts}), len(names))  # and other ones for each alarm

    def test_rejects_foreign_topics_names_regions_states_and_invalid_times(self):
        wrong = [
            alarm_event(topic=HEALTH),
            alarm_event(AlarmArn=PREFIX.replace(REGION, "us-east-1") + ALARM),
            alarm_event(AlarmArn=PREFIX.replace(ACCOUNT, "444455556666") + ALARM),
            alarm_event(name="other-workload"),
            alarm_event(NewStateValue=PRIVATE),
            alarm_event(NewStateValue={}),
            alarm_event(StateChangeTime="2026-01-02T04:05:06"),
            alarm_event(StateChangeTime="invalid " + PRIVATE),
        ]
        for event in wrong:
            with self.subTest(event=event):
                self.assertIsNone(alarm_text(event, [INGRESS], PREFIX))

    def test_malformed_event_never_contacts_a_destination(self):
        log = Mock()
        send = Mock()
        event = copy.deepcopy(alarm_event())
        event["Records"][0]["Sns"]["Message"] = PRIVATE
        deliver(event, channel="email", topics=[INGRESS], alarm_prefix=PREFIX, send=send, log=log)
        send.assert_not_called()
        self.assertEqual(json.loads(log.call_args.args[0]), {"channel": "email", "delivery": "discarded"})

    def test_old_sns_retry_does_not_page_after_the_delivery_window(self):
        event = alarm_event(StateChangeTime="2026-01-02T02:09:59+00:00")
        send = Mock()
        deliver(event, channel="telegram", topics=[INGRESS], alarm_prefix=PREFIX, send=send, log=Mock())
        send.assert_not_called()

    def test_backstop_remains_independent_during_a_telegram_failure_and_retry(self):
        event = alarm_event()
        log = Mock()
        telegram_send = Mock(side_effect=RuntimeError(PRIVATE))
        email_send = Mock()
        with self.assertRaises(DeliveryFailed) as failed:
            deliver(event, channel="telegram", topics=[INGRESS], alarm_prefix=PREFIX, send=telegram_send, log=log)
        error = "".join(traceback.format_exception(failed.exception))
        self.assertNotIn(PRIVATE, error)
        self.assertEqual(json.loads(log.call_args.args[0]), {"channel": "telegram", "delivery": "failed"})

        deliver(event, channel="email", topics=[INGRESS, HEALTH], alarm_prefix=PREFIX, send=email_send, log=log)
        email_send.assert_called_once_with(alarm_text(event, [INGRESS], PREFIX))
        telegram_send.side_effect = None
        deliver(event, channel="telegram", topics=[INGRESS], alarm_prefix=PREFIX, send=telegram_send, log=log)
        self.assertEqual(telegram_send.call_count, 2)
        self.assertEqual(telegram_send.call_args_list[0], telegram_send.call_args_list[1])
        self.assertNotIn(PRIVATE, str(log.call_args_list))

    def test_health_alarm_is_email_only_and_has_no_context_detail(self):
        event = alarm_event(name="family-alerts-telegram-errors", topic=HEALTH)
        self.assertIsNone(alarm_text(event, [INGRESS], PREFIX))
        self.assertEqual(
            alarm_text(event, [INGRESS, HEALTH], PREFIX),
            "Family production · Telegram delivery failures · ALARM · 2026-01-02T03:05:06+00:00",
        )

    def test_email_publishes_only_fixed_subject_and_normalized_message(self):
        client = Mock()
        msg = alarm_text(alarm_event(), [INGRESS], PREFIX)
        publish_email(msg, client, EMAIL)
        client.publish.assert_called_once_with(
            TopicArn=EMAIL, Subject="Family operational alert", Message=msg,
        )

    def test_email_handler_runs_with_only_sns_available(self):
        client = Mock()
        sdk = Mock(return_value=client)
        env = {"CHANNEL": "email", "EMAIL_TOPIC_ARN": EMAIL, "INPUT_TOPICS": json.dumps([INGRESS, HEALTH]),
               "ALARM_ARN_PREFIX": PREFIX, "ACCOUNT_NAME": "production"}
        with patch.dict(sys.modules, {"boto3": SimpleNamespace(client=sdk)}), patch.dict(os.environ, env, clear=True):
            with patch("builtins.print") as log:
                handler(alarm_event(), None)
        sdk.assert_called_once_with("sns")
        client.publish.assert_called_once_with(TopicArn=EMAIL, Subject="Family operational alert",
                                               Message=alarm_text(alarm_event(), [INGRESS], PREFIX))
        self.assertNotIn(PRIVATE, str(log.call_args_list))

    def test_telegram_uses_one_endpoint_target_and_no_formatting(self):
        opener = Mock()
        opener.open.return_value = TelegramResponse(b'{"ok":true}')
        msg = alarm_text(alarm_event(), [INGRESS], PREFIX)
        telegram(msg, lambda: {"bot_token": "123:synthetic-token", "chat_id": -1000}, opener)
        request = opener.open.call_args.args[0]
        self.assertEqual(request.full_url, "https://api.telegram.org/bot123:synthetic-token/sendMessage")
        self.assertEqual(request.method, "POST")
        self.assertEqual(json.loads(request.data), {
            "chat_id": "-1000", "text": msg, "link_preview_options": {"is_disabled": True},
        })
        self.assertIsNone(RefuseRedirect().redirect_request(request, None, 307, "", {}, "https://example.invalid"))

    def test_telegram_non_success_and_unusable_target_fail(self):
        opener = Mock()
        opener.open.return_value = TelegramResponse(b'{"ok":false}')
        with self.assertRaisesRegex(ValueError, "did not accept"):
            telegram("normalized", lambda: {"bot_token": "123:synthetic-token", "chat_id": -1000}, opener)
        opener.reset_mock()
        with self.assertRaisesRegex(ValueError, "target unavailable"):
            telegram("normalized", lambda: {"bot_token": "123:bad/url", "chat_id": -1000}, opener)
        opener.open.assert_not_called()


if __name__ == "__main__":
    unittest.main(buffer=True)
