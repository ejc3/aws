#!/bin/bash
# The two trials of family-practice-trial.tf. Run it on the jumpbox, in the applied checkout, while the switch is on:
#
#   scripts/family-practice-trial.sh
#
# It starts one task, reads its one line, opens a program in it without a shell, sees that a shell can't be opened, and stops the task, whatever
# happened. It says yes or no to each and shows no name, address or id. It may be run again. It needs AWS's session-manager-plugin.
set -euo pipefail
{ set +x; } 2>/dev/null
[[ $# == 0 ]] || { echo "usage: family-practice-trial.sh" >&2; exit 2; }
unset ID SECRET TOKEN TASK
NAME=family-practice-trial
stop() { echo "$1" >&2; exit 1; }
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
TASK=""
leave() {
  local how=$?
  [[ -z "$TASK" ]] || there ecs stop-task --cluster $NAME --task "$TASK" --reason "the trial has ended" >/dev/null 2>&1 ||
    echo "the task could not be stopped; it ends by itself within half an hour" >&2
  exit "$how"
}
trap leave EXIT
trap 'exit 130' INT TERM HUP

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

[[ "$AGENT" == RUNNING ]] || stop "2. the terminal's agent didn't come up"
inside() { there ecs execute-command --cluster $NAME --task "$TASK" --container trial --interactive --command "$1" </dev/null 2>&1 || true; }
SAID=$(inside "/nodejs/bin/node --version")
[[ "$SAID" =~ v24\.[0-9]+\.[0-9]+ ]] || { echo "2. a program opens in a container without a shell: NO"; stop "so whether a shell opens can't be told"; }
echo "2. a program opens in a container without a shell: YES"
# A shell there would work out the sum. An error that repeats the command doesn't.
SAID=$(inside "/bin/sh -c 'echo there-is-a-shell-\$((40 + 2))'")
echo "3. and no shell does: $([[ "$SAID" == *there-is-a-shell-42* ]] && echo NO || echo YES)"
