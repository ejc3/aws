# shellcheck shell=bash
# The owner's window for approving one run of a restore of Family (README, "Family recovery key"; modules/family-recovery-key/approver.py).
#
# In the command window of the role family-<env>-recovery-operator, once in each window. The commit and the checksum come from the jumpbox's page. The window compares, and runs nothing if the
# checksum doesn't fit: the commit alone proves nothing, since GitHub serves a fork's commits under this address as well.
#
#   curl -fsSo approve.sh https://raw.githubusercontent.com/ejc3/aws/<commit>/scripts/family-approve.sh && echo "<checksum>  approve.sh" | sha256sum -c - && . ./approve.sh
#
# Then one line for each approval:
#
#   approve <environment> <purpose> <the restore's id> <the new pair's number> <the task's ARN>
#
# or, once for each new version of the restore's program:
#
#   accept <environment> <runner or rehearsal> <the task definition's ARN with its revision> <sha256:...> <why, in quotes>
#
# There the checksum is all that he compares, since no code comes from the phone: so it's shown whole, in blocks of eight, as on the page.
#
# It shows what would be done and does nothing until "yes" is typed. It holds no secret and changes nothing else. What it shows comes from the line that was typed, so it helps against slips.
# Against a wrong line there is the message on the phone, which the approving function writes by itself.

# The approving function of that environment, or nothing.
_family_approver() {
  case "$1" in
    stage | rehearsal) echo family-stage-recovery-approver ;;
    production) echo family-prod-recovery-approver ;;
  esac
}

# Waits for "yes", asks the function, and says how it went. $1: the function. $2: what is asked, as JSON. $3: the word for it when it's done.
_family_ask() {
  local answer said
  printf 'Type yes to go on, anything else to stop: '
  read -r answer < /dev/tty
  if [ "$answer" != yes ]; then echo "Stopped. Nothing was $3."; return 1; fi
  said="$(aws lambda invoke --region us-west-1 --function-name "$1" --cli-binary-format raw-in-base64-out --payload "$2" /dev/fd/3 3>&1 > /dev/null)"
  case "$said" in
    *'"sent"'*true* | *'"done"'*accepted*)
      echo "GOOD. It was $3."
      case "$said" in *'"code"'*) echo "CODE: $(printf '%s' "$said" | sed 's/.*"code": *"\([A-Z0-9]*\)".*/\1/')" ;; esac
      ;;
    *)
      echo "NOT DONE. Please do nothing more, and send us this:"
      printf '%s\n' "$said"
      return 1
      ;;
  esac
}

accept() {
  if [ "$#" -ne 5 ]; then echo "STOP: five things belong on that line. Nothing was accepted."; return 1; fi
  local env="$1" program="$2" definition="$3" digest="$4" why="$5" name what
  name="$(_family_approver "$env")"
  case "$program" in
    runner) what="the program that restores Family's keys, in $env" ;;
    rehearsal) what="the program for the MADE-UP test directory" ;;
    *) echo "STOP: there is no program \"$program\". Nothing was accepted."; return 1 ;;
  esac
  if [ -z "$name" ] || ! [[ "$definition" =~ ^arn:aws:ecs:[a-z0-9-]+:[0-9]{12}:task-definition/[A-Za-z0-9_-]+:[0-9]+$ && "$digest" =~ ^sha256:[0-9a-f]{64}$ && "$why" =~ ^[A-Za-z0-9\ ./#:_-]{1,200}$ ]]; then
    echo "STOP: the environment, the definition, the checksum or the reason doesn't read. Nothing was accepted."
    return 1
  fi
  printf '\nYou accept: %s\n  version   %s\n  why       %s\n  checksum  %s\n            %s\n' "$what" "${definition##*:}" "$why" \
    "$(printf '%s' "${digest:7:32}" | sed 's/.\{8\}/& /g')" "$(printf '%s' "${digest:39:32}" | sed 's/.\{8\}/& /g')"
  echo "Every block has to be the one on the page, not only the last."
  _family_ask "$name" "{\"op\":\"accept\",\"program\":\"$program\",\"definition\":\"$definition\",\"digest\":\"$digest\",\"why\":\"$why\"}" accepted
}

approve() {
  if [ "$#" -ne 5 ]; then echo "STOP: five things belong on that line. Nothing was approved."; return 1; fi
  local env="$1" purpose="$2" restore="$3" pair="$4" task="$5" what name
  name="$(_family_approver "$env")"
  if [ -z "$name" ]; then echo "STOP: there is no environment \"$env\". Nothing was approved."; return 1; fi
  case "$purpose" in
    practice) what="MADE-UP copies, a practice" ;;
    rehearsal) what="the MADE-UP test directory, a rehearsal" ;;
    trial) what="a REAL copy is opened, to see that it can be" ;;
    restore)
      what="a REAL restore of Family"
      # those numbers are for tries alone (modules/family-recovery-key/approver.py, TRIES)
      if [[ "$pair" =~ ^9[0-9]{5}$ && "$pair" != 900000 ]]; then what="a TRY OF THE WAY, which opens no copy"; fi
      ;;
    *) echo "STOP: there is no purpose \"$purpose\". Nothing was approved."; return 1 ;;
  esac
  # Only what the function takes, so that nothing else gets into the request. By the shell's own match, which reads a value whole and not line by line.
  if ! [[ "$restore" =~ ^[A-Za-z0-9_-]{1,40}$ && "$pair" =~ ^[1-9][0-9]{0,5}$ &&
    "$task" =~ ^arn:aws:ecs:[a-z0-9-]+:[0-9]{12}:task/[A-Za-z0-9_-]+/[0-9a-f]{32}$ ]]; then
    echo "STOP: the restore's id, the number or the task doesn't read. Nothing was approved."
    return 1
  fi
  printf '\nYou approve: %s\n  restore      %s\n  pair number  %s\n  its end      %s\n' "$what" "$restore" "$pair" "$(printf '%s' "$task" | tail -c 6)"
  _family_ask "$name" "{\"op\":\"approve\",\"task\":\"$task\",\"purpose\":\"$purpose\",\"restore\":\"$restore\",\"environment\":\"$env\",\"pair\":$pair}" approved &&
    echo "If no code is shown here, it is in the message to your phone."
}
