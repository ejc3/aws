#!/bin/bash
# packing_vm.sh NAME SNAPSHOT HELD COMMAND...: one VM for one command (dolphin-labs #14508). packing_host.py starts it as a
# systemd unit, as the `packing` user. Its standard input is the command's: never in an argument (readable in /proc), never
# in a file. Its standard output is all the command prints. What this script itself has to say goes to standard error, where
# nothing of the guest's can come: `ready`, then `exit N` with the command's own code, or `lost` and why.
# The VM goes when the command ends, and at once when this script is stopped.
set -euo pipefail
NAME=$1 SNAPSHOT=$2 HELD=$3   # HELD: what `fcvm snapshot hold` printed, the memory all VMs of it share
shift 3
FCVM=${FCVM_BIN:-/usr/local/bin/fcvm}
READY_SECONDS=${PACKING_READY_SECONDS:-60}
exec 3<&0 4>&2 </dev/null 2>/dev/null

LOG=$(mktemp) VM=''
say() { echo "packing: $*" >&4; }
end() {
  [ -z "$VM" ] || { kill "$VM" || true; wait "$VM" || true; }
  rm -f "$LOG"
}
trap end EXIT
trap 'exit 143' TERM INT
answers() { timeout -k 1 5 "$FCVM" exec -q --name "$NAME" -- true 3<&- 4>&-; }

# No port of the host is offered to the guest, and the guest offers none: what its network may reach is the host's
# firewall's to say (packing_boot.sh), by this user. Only the start of its log is kept: a guest can write in it.
"$FCVM" snapshot run --snapshot "$SNAPSHOT" --memory-base "$HELD" --name "$NAME" --rootless-stack tun --host-loopback-ports '' \
  3<&- 4>&- > >(head -c 65536 >"$LOG"; exec cat >/dev/null) 2>&1 &
VM=$!

deadline=$((SECONDS + READY_SECONDS))
until answers; do
  if [ "$SECONDS" -ge "$deadline" ] || ! kill -0 "$VM"; then
    say "lost the VM never answered: $(tail -c 500 "$LOG" | tr '\n' ' ')"
    exit 70
  fi
  sleep 0.05
done
say ready

code=0
"$FCVM" exec -q -i --name "$NAME" -- "$@" <&3 2>&1 3<&- 4>&- &
JOB=$!
exec 3<&-
wait "$JOB" || code=$?
# 125 is fcvm's word for a command it could not follow to its end, and may be the command's own: ask the VM.
if [ "$code" = 125 ] && ! answers; then
  say 'lost the VM is gone'
  exit 71
fi
say "exit $code"
