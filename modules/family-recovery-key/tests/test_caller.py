"""Who is calling (caller.py), against made-up STS answers. Offline:
python3 -S -B modules/family-recovery-key/tests/test_caller.py"""
import unittest

from made_up import NOW, PROGRAMS, headers
import caller

FUNCTION = "arn:aws:lambda:us-west-1:111122223333:function:example-recovery-handout"
CLUSTER = "arn:aws:ecs:us-west-1:111122223333:cluster/example-restores"
TASK_ID = "a" * 32
WHO = f"arn:aws:sts::111122223333:assumed-role/example-task/{TASK_ID}"


def answer(arn=WHO, status=200):
    body = ('<GetCallerIdentityResponse xmlns="https://sts.amazonaws.com/doc/2011-06-15/"><GetCallerIdentityResult>'
            f"<Arn>{arn}</Arn></GetCallerIdentityResult></GetCallerIdentityResponse>").encode()
    return lambda url, sent: (status, body)


class CallerTests(unittest.TestCase):
    def ask(self, request=None, sts=None, purpose="trial", now=NOW, programs=PROGRAMS, cluster=CLUSTER):
        return caller.task(request or headers(purpose, "ABCDEFGW", "0f"), purpose, FUNCTION, now, cluster, programs, sts or answer())

    def refused(self, words, **how):
        with self.assertRaisesRegex(caller.Refused, words):
            self.ask(**how)

    def test_the_real_caller_check_names_the_task(self):
        sent = []
        sts = lambda url, got: sent.append((url, got)) or answer()(url, got)
        self.assertEqual(self.ask(sts=sts), f"arn:aws:ecs:us-west-1:111122223333:task/example-restores/{TASK_ID}")
        (url, got), = sent
        self.assertEqual(url, "https://sts.us-west-1.amazonaws.com/")
        self.assertEqual(set(got) - caller.TAKEN, set())

    def test_what_has_to_be_signed_is_signed_and_there_once(self):
        good = headers("trial", "ABCDEFGW", "0f")
        for name in ("host", "x-amz-date", *caller.OURS):
            short = {**good, "authorization": good["authorization"].replace(f";{name}", "", 1).replace(f"={name};", "=", 1)}
            self.refused("has to be signed|does not read", request=short)
        twice = {**good, "authorization": good["authorization"].replace(";host;", ";host;x-family-restore-purpose;")}
        self.refused("has to be signed", request=twice)
        for bad in ({**good, "X-Family-Restore-Purpose": "trial"}, {**good, "host": "elsewhere.example"},
                    {**good, "x-family-restore-purpose": "trial\r\nhost: elsewhere.example"}, {**good, "authorization": "x"},
                    {**good, "content-type": 1}, "no headers"):
            self.refused("does not read|not taken", request=bad)

    def test_signed_for_this_function_and_purpose(self):
        good = headers("trial", "ABCDEFGW", "0f")
        self.refused("another function or purpose", request={**good, "x-family-restore-function": "another"})
        self.refused("another function or purpose", request={**good, "x-family-restore-purpose": "restore"})

    def test_at_most_a_minute_old_by_the_signed_date(self):
        self.assertTrue(self.ask(now=NOW + 60))
        self.refused("too old", now=NOW + 61)
        self.refused("still to come", now=NOW - 6)
        self.refused("no date", request={**headers("trial", "ABCDEFGW", "0f"), "x-amz-date": "today"})

    def test_only_what_sts_says_and_only_a_restore_tasks_role(self):
        for status in (302, 403, 500):
            self.refused("does not take", sts=answer(status=status))
        self.refused("does not read", sts=lambda *_: (200, b"not xml <"))
        self.refused("does not read", sts=lambda *_: (200, b"<other/>"))
        self.refused("does not read", sts=answer("arn:aws:iam::111122223333:user/example"))
        self.refused("no restore program", sts=answer(WHO.replace("example-task", "another-role")))
        self.refused("no restore program", sts=answer(WHO.replace("111122223333", "444455556666")))
        self.refused("no restore program", purpose="rehearsal")
        self.refused("no task of the restores' cluster", sts=answer(WHO.replace(TASK_ID, "approval-0123")))
        self.refused("no task of the restores' cluster", cluster=CLUSTER.replace("us-west-1", "us-west-2"))

    def test_the_real_send_follows_no_redirect(self):
        self.assertIsNone(caller.NoRedirect().redirect_request(None, None, 302, "", {}, "https://elsewhere.example/"))


if __name__ == "__main__":
    unittest.main()
