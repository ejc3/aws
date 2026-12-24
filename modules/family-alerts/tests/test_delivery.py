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
RESTORES = f"arn:aws:sns:{REGION}:{ACCOUNT}:family-stage-restore-uses"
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

    def test_each_alarm_of_the_app_says_what_is_wrong_in_both_environments(self):
        # dolphin-labs apps/family/infra/modules/app/alarms.tf names them, and this repository can't read that one: a new alarm there is
        # added here too, and to the list in its own test.
        names = {"task-stopped", "deployment-failed", "cpu", "storage", "connections", "slot-lag", "wal-disk", "memory", "memory-sync",
                 "sync-connections",
                 "code-not-sent", "push-refused"}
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

    def told(self, message, *, topic=RESTORES, restores=RESTORES, log=None):
        send = Mock()
        event = {"Records": [{"EventSource": "aws:sns", "Sns": {"TopicArn": topic, "Message": message if isinstance(message, str) else json.dumps(message)}}]}
        deliver(event, channel="telegram", topics=[INGRESS], alarm_prefix=PREFIX, account="staging", restores=restores, send=send, log=log or Mock())
        return send.call_args.args[0] if send.called else None

    def test_the_recovery_keys_messages_go_on_as_they_are_and_are_never_logged(self):
        log = Mock()
        message = "Family recovery key (stage): approve this only if every line matches the screen.\nrestore: r_example\nCODE: ABCDEFGH"
        self.assertEqual(self.told(message, log=log), message)
        self.assertEqual(self.told(message.replace("stage", "production")), message.replace("stage", "production"))
        self.assertEqual(log.call_args_list[0].args, ('{"channel": "telegram", "delivery": "sent"}',))
        self.assertNotIn("ABCDEFGH", str(log.call_args_list))

    def test_only_from_the_one_topic_and_only_where_it_is_named(self):
        message = "Family recovery key (stage): an example"
        for how in ({"topic": INGRESS}, {"topic": RESTORES + "-other"}, {"restores": None}, {"restores": ""}, {"topic": HEALTH}):
            self.assertIsNone(self.told(message, **how), how)

    def test_what_has_another_form_is_told_without_what_it_says(self):
        for message in (PRIVATE, "Family recovery key (other): " + PRIVATE, " Family recovery key (stage): " + PRIVATE, f"Family recovery key (stage): {PRIVATE}\x1b", "Family recovery key (stage): " + "x" * 2001,
                        "[]", {"detail": None}, {"detail": {"eventName": "RunTask"}}, {"detail": {"eventName": PRIVATE, "eventTime": "2026-01-02T03:05:06Z"}}, {"detail": {"eventName": ["x"], "eventTime": "x"}}):
            told = self.told(message)
            self.assertIn("Something about a restore", told)
            self.assertNotIn(PRIVATE, told)

    def test_awss_records_of_a_restore_get_fixed_words(self):
        call = {"eventName": "RunTask", "eventTime": "2026-01-02T03:05:06Z", "userIdentity": {"arn": PRIVATE}, "requestParameters": {"taskDefinition": PRIVATE}}
        self.assertEqual(self.told({"detail": call}), "Family staging · Somebody started a restore · 2026-01-02T03:05:06+00:00")
        self.assertIn("AWS refused it, or it failed", self.told({"detail": {**call, "errorCode": "AccessDenied"}}))
        # each kind that modules/family-restore-tasks has a rule for
        for name in ("RunTask", "StartTask", "ExecuteCommand", "RegisterTaskDefinition", "AssumeRole"):
            self.assertIn("Somebody", self.told({"detail": {**call, "eventName": name}}))

    def test_what_the_two_functions_really_send_has_the_form(self):
        sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "family-recovery-key/tests"))
        with patch("delivery.datetime.datetime", datetime.datetime):
            from made_up import Account
            account = Account()
            account.accept()
            account.ask(account.approve())
            account.ask("ABCDEFGW")
        self.assertGreater(len(account.messages), 3)
        for message in account.messages:
            self.assertEqual(self.told(message), message)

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
