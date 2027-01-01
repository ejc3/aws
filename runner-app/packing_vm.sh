#!/bin/bash
# packing_vm.sh NAME SNAPSHOT HELD: one VM for one job (dolphin-labs #14508). packing_host.py starts it as a systemd unit, as the
# `packing` user. The single-use runner registration comes on standard input and goes on to the listener the same way:
# never in an argument (readable in /proc) and never in a file.
#
# Exit: the listener's own, or 70 when the VM never answered, so no job can have started in it.
# A stop (systemctl stop, SIGTERM) first interrupts the listener, which tells GitHub at once that the job failed; a VM
# that only vanished would leave its job "in progress" for many minutes.
set -euo pipefail
NAME=$1 SNAPSHOT=$2 HELD=$3   # HELD: what `fcvm snapshot hold` printed, the memory all VMs of it share
FCVM=${FCVM_BIN:-/usr/local/bin/fcvm}
READY_SECONDS=${PACKING_READY_SECONDS:-60}
exec 3<&0 </dev/null

VM='' JOB='' STOPPED=0
end() {
  if [ -n "$VM" ]; then
    kill "$VM" 2>/dev/null || true
    wait "$VM" 2>/dev/null || true
  fi
}
stop() {
  STOPPED=1
  if [ -n "$JOB" ]; then
    timeout -k 1 10 "$FCVM" exec -q --name "$NAME" -- pkill -INT -x Runner.Listener 3<&- || true
    for _ in $(seq 50); do kill -0 "$JOB" 2>/dev/null || break; sleep 0.1; done
    kill "$JOB" 2>/dev/null || true
  fi
}
trap end EXIT
trap stop TERM INT

# No port of the host is offered to the guest, and the guest offers none: what its network may reach is the host's
# firewall's to say (packing_boot.sh), by this user.
"$FCVM" snapshot run --snapshot "$SNAPSHOT" --memory-base "$HELD" --name "$NAME" --rootless-stack tun --host-loopback-ports '' 3<&- &
VM=$!

deadline=$((SECONDS + READY_SECONDS))
until timeout -k 1 5 "$FCVM" exec -q --name "$NAME" -- true 2>/dev/null 3<&-; do
  if [ "$STOPPED" = 1 ] || [ "$SECONDS" -ge "$deadline" ] || ! kill -0 "$VM" 2>/dev/null; then
    echo "packing: $NAME never answered"
    exit 70
  fi
  sleep 0.05
done
[ "$STOPPED" = 0 ] || exit 70
echo 'packing: ready'

"$FCVM" exec -q -i --name "$NAME" -- sudo -u runner -H bash -c \
  'cd ~/actions-runner && umask 077 && ACTIONS_RUNNER_INPUT_JITCONFIG=$(cat) exec ./bin/Runner.Listener run' <&3 &
JOB=$!
exec 3<&-
code=0
wait "$JOB" || code=$?
# A stop cut that wait short: ask again for the listener's own exit.
if [ "$STOPPED" = 1 ]; then code=0; wait "$JOB" || code=$?; fi
exit "$code"
