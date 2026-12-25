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
# And once the organization's rules are on, in each of the three roles of the owner's sign-in:
#
#   refused <stage or production>
#
# For `accept` the checksum is all that he compares, since no code comes from the phone: so it's shown whole, in blocks of eight, as on the page.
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
    restore) what="a REAL restore of Family" ;;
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

# What AWS answered to one try, in a word of ours. Only a refusal of access counts as one. $1: the exit status. $2: what AWS said on the error channel.
_family_answer() {
  if [ "$1" -eq 0 ]; then echo "WENT THROUGH"; return; fi
  case "$2" in
    *"(AccessDenied"*) ;;
    # a dry run that would have worked says so as an error
    *"(DryRunOperation"* | *"(InvalidCiphertext"*) echo "WENT THROUGH"; return ;;
    *) echo "NOT TRIED"; return ;;
  esac
  case "$2" in
    *"service control policy"* | *"resource control policy"*) echo "refused by the organization's rule" ;;
    *) echo "refused by the role's or the thing's own policy, so it shows only that" ;;
  esac
}

# Two things that each of the owner's three roles must be refused. Neither changes anything if it isn't. What could change something is tried by the role this repository applies with, and not here (README, step 11a).
refused() {
  local env="$1" name account arn role made said status answer stop=no
  case "$#$env" in
    1stage) name=family-stage ;;
    1production) name=family-prod ;;
    *) echo "STOP: one word belongs on that line, stage or production. Nothing was tried."; return 1 ;;
  esac
  if ! arn="$(aws sts get-caller-identity --query Arn --output text 2> /dev/null)" || ! [[ "$arn" =~ ^arn:aws:sts::([0-9]{12}):assumed-role/([A-Za-z0-9_-]+)/ ]]; then
    echo "STOP: AWS doesn't say which role this window has. Nothing was tried."
    return 1
  fi
  account="${BASH_REMATCH[1]}" role="${BASH_REMATCH[2]}"
  case "$role" in
    "$name-recovery-operator" | "$name-recovery-key-end" | "$name-restore-person") ;;
    *) echo "STOP: this window has the role $role, which is none of the three for $env. Nothing was tried."; return 1 ;;
  esac
  printf '\nThis window has the role %s.\nTwo things are tried now that it must not be able to do. Up to two messages about refused tries may come to your phone for each role: they are from this.\n\n' "$role"

  # The answer would hold working credentials if this went through. So it goes nowhere: not on the screen, not into a variable, not into a file.
  said="$(aws sts assume-role --role-arn "arn:aws:iam::$account:role/$name-key-copies-restore" --role-session-name refused --region us-west-1 2>&1 > /dev/null)"
  status=$?
  answer="$(_family_answer "$status" "$said")"
  echo "  take the role that opens the copies:  $answer"
  case "$answer" in refused*) ;; *) stop=yes ;; esac

  # As long as something sealed to this key would be, and made up: AWS asks for the right before it looks at it. A dry run opens nothing in any case.
  made="$(head -c 512 /dev/urandom | base64 | tr -d '\n')"
  said="$(aws kms decrypt --dry-run --key-id "alias/$name-recovery" --encryption-algorithm RSAES_OAEP_SHA_256 --ciphertext-blob "$made" --region us-west-1 2>&1 > /dev/null)"
  status=$?
  answer="$(_family_answer "$status" "$said")"
  echo "  open something with the key:          $answer"
  case "$answer" in refused*) ;; *) stop=yes ;; esac

  if [ "$stop" = yes ]; then
    printf '\nSTOP. Please do nothing more, and send us this whole window.\n'
    return 1
  fi
  printf '\nALL REFUSED for this role. '
  echo "Each of the three has to say that, each in its own window: $name-recovery-operator, $name-recovery-key-end and $name-restore-person."
}
