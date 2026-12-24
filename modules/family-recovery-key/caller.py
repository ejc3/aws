"""Which task is calling the handing-out function (dolphin-labs docs/family/RESTORE-RUNNER.md, "The recovery key", "Who is
calling"). It returns the task's full ARN, or raises Refused.

It refuses everything until that has been decided by a trial (ejc3/aws#1588): no setting changes this, and the tests give the
function a stand-in of their own.
"""


class Refused(Exception):
    pass


def task(request, purpose, function_arn, now):
    raise Refused("not decided yet")
