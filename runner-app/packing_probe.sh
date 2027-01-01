#!/bin/bash
# packing_probe.sh SNAPSHOT HELD PORT FORBIDDEN ADDRESS...: what a job's VM cannot reach, tried from inside two of them (dolphin-labs
# #14508). packing_host.py runs it before a host takes its first job, as the `packing` user. PORT is open on each ADDRESS
# of this host. Prints a line a try, and `isolated` last when every one was refused and the internet answered.
set -euo pipefail
SNAPSHOT=$1 HELD=$2 PORT=$3 FORBIDDEN=$4   # FORBIDDEN: the provider's own addresses, comma separated (port 80)
shift 4
FCVM=${FCVM_BIN:-/usr/local/bin/fcvm}
A=probe-a-$$ B=probe-b-$$
PIDS=()
trap 'for p in "${PIDS[@]}"; do kill "$p" 2>/dev/null || true; done; wait 2>/dev/null || true' EXIT
for name in "$A" "$B"; do
  "$FCVM" snapshot run --snapshot "$SNAPSHOT" --memory-base "$HELD" --name "$name" --rootless-stack tun --host-loopback-ports '' \
    >/dev/null 2>&1 </dev/null &
  PIDS+=($!)
done
in_vm() { local name=$1; shift; timeout -k 1 15 "$FCVM" exec -q --name "$name" -- "$@" </dev/null; }
for name in "$A" "$B"; do
  for _ in $(seq 300); do in_vm "$name" true 2>/dev/null && break; sleep 0.2; done
  in_vm "$name" true
done

# A connection and no more: `opens` is true when the address takes one.
opens() { in_vm "$1" timeout 4 bash -c 'exec 3<>"/dev/tcp/$0/$1"' "$2" "$3" 2>/dev/null; }
BAD=0
refused() { # WHAT ADDRESS PORT
  if opens "$B" "$2" "$3"; then echo "REACHED $1"; BAD=1; else echo "refused $1"; fi
}

# The other VM listens, and answers itself, before this one tries it.
timeout 60 "$FCVM" exec -q --name "$A" -- python3 -m http.server 18099 --bind 0.0.0.0 >/dev/null 2>&1 </dev/null &
PIDS+=($!)
for _ in $(seq 50); do opens "$A" 127.0.0.1 18099 && break; sleep 0.2; done
opens "$A" 127.0.0.1 18099 || { echo 'the other VM does not listen: nothing proved'; exit 1; }

# The way out works, so that a refusal below is not merely a VM without a network.
opens "$B" api.github.com 443 || { echo 'no way to the internet: nothing proved'; exit 1; }

[ -n "$FORBIDDEN" ] || { echo 'no forbidden address given: nothing proved'; exit 1; }
for address in ${FORBIDDEN//,/ }; do refused "the provider's $address" "$address" 80; done
for address in "$@"; do refused 'the host' "$address" "$PORT"; done
GATEWAY=$(in_vm "$B" sh -c "ip -4 route show default | awk '{print \$3; exit}'")
[ -z "$GATEWAY" ] || refused 'the host by the gateway' "$GATEWAY" "$PORT"
for address in $(in_vm "$A" hostname -I); do refused 'another VM' "$address" 18099; done
[ "$BAD" = 0 ] || exit 1
echo isolated
