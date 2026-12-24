#!/bin/bash
# The two trials of family-practice-trial.tf. Run it on the jumpbox, in the applied checkout, while the switch is on:
#
#   scripts/family-practice-trial.sh
#
# It starts one task, reads its one line, opens a program in it without a shell, sees that a shell can't be opened, and stops the task, whatever
# happened. It says yes or no to each, with AWS's own words below. Every id is left out, in errors as well. It may be run again. It needs AWS's session-manager-plugin.
set -euo pipefail
{ set +x; } 2>/dev/null
[[ $# == 0 ]] || { echo "usage: family-practice-trial.sh" >&2; exit 2; }
unset ID SECRET TOKEN TASK
NAME=family-practice-trial
# All that this shows goes through here, AWS's own errors too, since it is copied to a public place: no id, account, address or key's name.
clean() {
  sed -uE 's/ecs-execute-command-[a-z0-9]+/<session>/g; s/(Encoded authorization failure message:).*/\1 <left out>/; s/(AKIA|ASIA|AROA|AIDA)[A-Z0-9]{12,}/<key>/g; s/\b(subnet|sg|vpc|eni|i|rtb|igw)-[0-9a-f]{8,}/<\1>/g
    s/\b[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}\b/<request>/g; s/\b[0-9a-f]{32}(-[0-9]+)?\b/<id>/g; s/(^|[^0-9])[0-9]{12}([^0-9]|$)/\1<account>\2/g; s/([0-9]{1,3}\.){3}[0-9]{1,3}/<address>/g
    s/\b([0-9a-fA-F]{1,4}:){3,7}[0-9a-fA-F]{0,4}\b/<address>/g; s/\b([0-9a-fA-F]{1,4}:)+:[0-9a-fA-F:]*/<address>/g'
}
exec > >(clean) 2>&1
CLEAN=$!
stop() { echo "$1" >&2; exit 1; }
TASK=""
leave() {
  local how=$?
  [[ -z "$TASK" ]] || there ecs stop-task --cluster $NAME --task "$TASK" --reason "the trial has ended" >/dev/null 2>&1 ||
    echo "the task could not be stopped; it ends by itself within a quarter of an hour" >&2
  exec >&- 2>&- # the filter ends, and has shown everything before this does
  wait "$CLEAN" 2>/dev/null || true
  exit "$how"
}
trap leave EXIT
trap 'exit 130' INT TERM HUP
command -v session-manager-plugin >/dev/null || stop "AWS's session-manager-plugin isn't installed here: nothing was started"

HOW=$(terraform output -json family_practice_trial)
[[ "$(jq -r 'type' <<<"$HOW")" == object ]] || stop "the trial is off: nothing was started"
read -r ID SECRET TOKEN < <(aws sts assume-role --role-arn "arn:aws:iam::$(jq -r .account <<<"$HOW"):role/OrganizationAccountAccessRole" \
  --role-session-name $NAME --query 'Credentials.[AccessKeyId,SecretAccessKey,SessionToken]' --output text) || true
[[ -n "${ID:-}" && -n "${SECRET:-}" && -n "${TOKEN:-}" && "$TOKEN" != None ]] || stop "no session in the Family account"
there() (
  export AWS_ACCESS_KEY_ID="$ID" AWS_SECRET_ACCESS_KEY="$SECRET" AWS_SESSION_TOKEN="$TOKEN"
  unset AWS_PROFILE AWS_DEFAULT_PROFILE # either makes the CLI ignore the session
  exec aws "$@" --region us-west-1
)

TASK=$(there ecs run-task --cluster $NAME --launch-type FARGATE --enable-execute-command --query 'tasks[0].taskArn' --output text \
  --task-definition "$(jq -r .task_definition <<<"$HOW")" \
  --network-configuration "$(jq -c '{awsvpcConfiguration: {subnets: .subnets, securityGroups: [.security_group], assignPublicIp: "ENABLED"}}' <<<"$HOW")")
[[ "$TASK" == arn:aws:ecs:*:task/$NAME/* ]] || { TASK=""; stop "AWS started no task"; }
echo "started"
there ecs wait tasks-running --cluster $NAME --tasks "$TASK" || stop "the task didn't come up"

# Its line, and the terminal's agent, each come a little after the task.
for ((n = 0; n < 40; n++)); do
  LINE=$(there logs get-log-events --log-group-name "/ecs/$NAME" --log-stream-name "trial/trial/${TASK##*/}" --query 'events[0].message' --output text 2>/dev/null) || LINE=""
  AGENT=$(there ecs describe-tasks --cluster $NAME --tasks "$TASK" --query "tasks[0].containers[0].managedAgents[?name=='ExecuteCommandAgent'].lastStatus | [0]" --output text)
  [[ "$LINE" != "{"* || "$AGENT" != RUNNING ]] || break
  sleep 5
done
[[ "$LINE" == "{"* ]] || stop "the task said nothing"
jq -e '.answered' <<<"$LINE" >/dev/null || stop "1. AWS didn't answer the task: $(jq -r .why <<<"$LINE")"
echo "1. a task's session is named after the task: $(jq -r 'if .sessionIsTheTask and .roleIsTheTrials then "YES" else "NO" end' <<<"$LINE")"
echo "   AWS said: $(jq -r .form <<<"$LINE")"

[[ "$AGENT" == RUNNING ]] || stop "2. the terminal's agent didn't come up"
# AWS's plugin ends a session at once if nobody can type into it. So it gets a real terminal, for a minute and a half at most.
TERMINAL='
import os, pty, select, signal, sys, time
child, end = pty.fork()
if child == 0:
    os.execvp(sys.argv[1], sys.argv[1:])
until, said = time.monotonic() + 90, b""
while time.monotonic() < until:
    if select.select([end], [], [], 1)[0]:
        try:
            part = os.read(end, 65536)
        except OSError:
            part = b""
        if not part:
            break
        said += part
else:
    os.kill(child, signal.SIGKILL)
sys.stdout.write(said.decode(errors="replace"))
'
inside() (
  export AWS_ACCESS_KEY_ID="$ID" AWS_SECRET_ACCESS_KEY="$SECRET" AWS_SESSION_TOKEN="$TOKEN"
  unset AWS_PROFILE AWS_DEFAULT_PROFILE
  python3 -I -c "$TERMINAL" aws ecs execute-command --cluster $NAME --task "$TASK" --container trial --interactive --command "$1" --region us-west-1
)
# What came over the terminal, without its control characters.
words() { printf '%s\n' "$SAID" | tr -d '\r' | sed -E $'s/\x1b\\[[0-9;?]*[A-Za-z]//g' | tr -d '\000-\010\013-\037' | sed -E '/^[[:space:]]*$/d; s/^/   AWS said: /'; }
# Only what was seen is an answer. A connection that failed is none.
GONE='[Nn]o such file or directory|executable file not found'
SAID=$(inside "/nodejs/bin/node --version")
if [[ "$SAID" =~ v24\.[0-9]+\.[0-9]+ ]]; then
  echo "2. a program opens in a container without a shell: YES"
  words
elif [[ "$SAID" =~ $GONE ]]; then
  echo "2. a program opens in a container without a shell: NO"
  words
  stop "so whether a shell opens can't be told"
else
  words
  stop "2. no answer: the terminal didn't connect. Run it again"
fi
# A shell there would work out the sum.
SAID=$(inside "/bin/sh -c 'echo there-is-a-shell-\$((40 + 2))'")
if [[ "$SAID" == *there-is-a-shell-42* ]]; then
  echo "3. and no shell does: NO"
  words
elif [[ "$SAID" =~ $GONE ]]; then
  echo "3. and no shell does: YES"
  words
else
  words
  stop "3. no answer: the terminal didn't connect. Run it again"
fi
