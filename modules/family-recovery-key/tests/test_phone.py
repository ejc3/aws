"""What goes to the owner's phone (phone.py), with what the two functions really send. Offline:
python3 -S -B modules/family-recovery-key/tests/test_phone.py"""
from datetime import datetime, timezone
import io
import json
import os
from pathlib import Path
import sys
import types
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from made_up import Account, approver, NOW  # noqa: E402
import phone  # noqa: E402

TOPIC = "arn:aws:sns:us-west-1:111122223333:family-stage-restore-uses"
PRIVATE = "made-up-private-words"
STAMP = "2027-01-05T12:00:00.123Z"  # NOW


class PhoneTests(unittest.TestCase):
    def told(self, message, *, topic=TOPIC, stamp=STAMP, now=NOW, environment="stage", log=None, send=None, shows=True):
        sent = []
        sns = {"TopicArn": topic, "Message": message if isinstance(message, str) else json.dumps(message), **({"Timestamp": stamp} if stamp else {})}
        phone.pass_on({"Records": [{"EventSource": "aws:sns", "Sns": sns}]}, TOPIC, environment, now, send or sent.append, log or (lambda line: None), shows=shows)
        return sent[0] if sent else None

    def messages(self):
        account = Account()
        account.accept()
        account.ask(account.approve())
        account.ask("ABCDEFGW")
        return account.messages

    def test_every_first_line_of_the_two_functions_is_known(self):
        """Another one would reach the phone as "something came that can't be read here", without the code."""
        for purpose in approver.PURPOSES:
            begins = approver.headline(purpose, {"environment": "stage"})
            message = f"{begins}: approve this only if every line matches the screen.\nCODE: ABCD2345"
            self.assertEqual(self.told(message), message, purpose)
            self.assertIn("came too late", self.told(message, now=NOW + 3600))
        self.assertNotIn("ABCD2345", self.told("Family recovery key (stage), something else: x\nCODE: ABCD2345"))

    def test_what_the_two_functions_say_goes_on_as_it_is_and_is_never_logged(self):
        said = self.messages()
        code, = [m for m in said if "CODE: " in m]
        lines = []
        for message in said:
            self.assertEqual(self.told(message, log=lines.append), message)
        self.assertEqual(set(lines), {'{"phone": "sent"}'})
        lines.clear()

        def fails(message):
            raise ValueError(message)

        with self.assertRaises(RuntimeError) as failed:
            self.told(code, log=lines.append, send=fails)
        self.assertEqual((str(failed.exception), failed.exception.__cause__, lines), ("the message did not reach the phone", None, ['{"phone": "failed"}']))

    def test_without_a_device_of_the_owner_s_own_telegram_gets_everything_but_the_code(self):
        for message in self.messages():
            told = self.told(message, shows=False)
            if "CODE: " not in message:
                self.assertEqual(told, message)
                continue
            secret = message.split("CODE: ")[1][:8]
            self.assertNotIn(secret, told)
            self.assertNotIn("CODE", told)
            self.assertEqual(told, message.replace(f"CODE: {secret}", "The code is in the mail that only your own phone opens."))
            self.assertIn("came too late", self.told(message, shows=False, now=NOW + 3600))
        # a message that has it a second time shows nothing of itself
        for more in ("\nthe same again: ABCD2345", "\nCODE: ABCD2345", " ABCD2345"):
            told = self.told("Family recovery key (stage): x ABCD2345\nCODE: ABCD2345" + more, shows=False)
            self.assertNotIn("ABCD2345", told)
            self.assertIn("look at the mail", told)

    def test_only_a_plain_yes_shows_a_code(self):
        """What the function is told, as AWS gives it: anything else, or nothing, shows none."""
        code, = [m for m in self.messages() if "CODE: " in m]
        event = {"Records": [{"EventSource": "aws:sns", "Sns": {"TopicArn": TOPIC, "Message": code, "Timestamp": STAMP}}]}
        for said, shown in (("yes", True), ("no", False), ("Yes", False), ("", False), (None, False)):
            sent, env = [], {"TOPIC": TOPIC, "ENVIRONMENT": "stage", "SECRET": "x", **({} if said is None else {"SHOWS_CODE": said})}
            boto3 = mock.Mock()
            boto3.client.return_value.get_secret_value.return_value = {"SecretString": "{}"}
            with mock.patch.dict(os.environ, env, clear=True), mock.patch.dict(sys.modules, boto3=boto3), mock.patch.object(phone, "telegram", lambda message, *_: sent.append(message)), mock.patch("time.time", lambda: NOW):
                phone.handler(event, None)
            self.assertEqual(sent[0] == code, shown, said)

    def test_a_code_that_comes_after_its_end_is_not_shown(self):
        code, = [m for m in self.messages() if "CODE: " in m]
        self.assertEqual(self.told(code, now=NOW + 899), code)
        for how in ({"now": NOW + 901}, {"now": NOW + 3600}, {"stamp": None}, {"stamp": "x"}):
            told = self.told(code, **how)
            self.assertIn("came too late", told)
            self.assertNotIn(code.split("CODE: ")[1][:8], told)
        # what has no code is news however late it is
        for message in [m for m in self.messages() if "CODE: " not in m]:
            self.assertEqual(self.told(message, now=NOW + 3600), message)

    def test_only_from_the_topic_and_only_about_its_own_environment(self):
        for message in self.messages():
            self.assertIsNone(self.told(message, topic=TOPIC + "-other"))
            self.assertIn("can't be read here", self.told(message, environment="production"))
        for event in (None, {}, {"Records": []}, {"Records": [{}, {}]}, {"Records": [{"EventSource": "aws:s3"}]}, {"Records": [{"EventSource": "aws:sns", "Sns": None}]}):
            self.assertIsNone(phone.text(event, TOPIC, "stage", NOW))

    def test_whatever_has_another_form_is_told_without_what_it_says(self):
        for message in (PRIVATE, " Family recovery key (stage): " + PRIVATE, f"Family recovery key (stage): {PRIVATE}\x1b", "Family recovery key (stage): " + "x" * 2001, "[]", {"detail": None},
                        {"detail": {"eventName": PRIVATE, "eventTime": STAMP}}, {"detail": {"eventName": ["x"], "eventTime": STAMP}}, {"detail": {"eventName": "RunTask"}}):
            told = self.told(message)
            self.assertIn("can't be read here", told)
            self.assertNotIn(PRIVATE, told)

    def test_awss_records_get_fixed_words(self):
        call = {"eventName": "RunTask", "eventTime": "2027-01-05T12:00:00Z", "userIdentity": {"arn": PRIVATE}, "requestParameters": {"taskDefinition": PRIVATE}}
        self.assertEqual(self.told({"detail": call}), "Family's restores (stage): somebody started a restore, 2027-01-05 12:00 UTC")
        self.assertIn("AWS refused it or it failed", self.told({"detail": {**call, "errorCode": "AccessDenied"}}))
        for name in ("RunTask", "StartTask", "ExecuteCommand", "RegisterTaskDefinition", "AssumeRole"):  # each that modules/family-restore-tasks has a rule for
            self.assertIn("somebody", self.told({"detail": {**call, "eventName": name}}))

    def test_it_goes_to_the_one_chat_and_nothing_else_is_taken_for_sent(self):
        asked = []

        class Answer(io.BytesIO):
            status = 200

        def opener(answer):
            return types.SimpleNamespace(open=lambda request, timeout: asked.append(request) or answer)

        bot = {"bot_token": "123:synthetic-token", "chat_id": 1000}
        phone.telegram("made-up", bot, opener(Answer(b'{"ok": true}')))
        self.assertEqual((asked[0].full_url, asked[0].method), ("https://api.telegram.org/bot123:synthetic-token/sendMessage", "POST"))
        self.assertEqual(json.loads(asked[0].data), {"chat_id": "1000", "text": "made-up", "link_preview_options": {"is_disabled": True}})
        with self.assertRaises(ValueError):
            phone.telegram("made-up", bot, opener(Answer(b'{"ok": false}')))
        asked.clear()
        for wrong in ({}, {**bot, "chat_id": -1000}, {**bot, "chat_id": None}, {**bot, "bot_token": "x"}, {**bot, "bot_token": "123:a/b"}):  # a group's number is below zero
            with self.assertRaises(ValueError):
                phone.telegram("made-up", wrong, opener(Answer(b'{"ok": true}')))
        self.assertEqual(asked, [])
        self.assertIsNone(phone.NoRedirect().redirect_request(None, None, 307, "", {}, "https://example.invalid"))

    def test_an_approval_lasts_as_long_here_as_where_it_is_made(self):
        import approver

        self.assertEqual(phone.LASTS, approver.LASTS)
        self.assertEqual(datetime.fromisoformat(STAMP.replace("Z", "+00:00")).replace(microsecond=0), datetime.fromtimestamp(NOW, timezone.utc))


if __name__ == "__main__":
    unittest.main(verbosity=2, buffer=True)
