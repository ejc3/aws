"""What a packing host is carrying, and whether it may take one more VM (dolphin-labs #14508).

Pure rules, no provider and no clock of their own, because both sides use this one file: whoever gives the work (the caller),
to choose a host, and the host itself (packing_host.py), before it starts the VM.

A host has one partition in the packing table, under the key its provider gives it (packing_driver.py):
  item `state`       what the host says of itself, every few seconds (Host.state in packing_host.py)
  item `vm#<name>`   one VM and the one command it runs. The caller writes it once, with status `given`:
                       arch, snapshot, command (a list), given_at, labels (["repo=x", "job=y"], where its usage is filed);
                       cores and memory_mb, what it holds on the host, when that is not the snapshot's own size;
                       minutes, when it may run less long than the host allows; later `stop`, when it is not wanted any more.
                     The host answers in it:
                       running (ready_ms) -> ended (exit, the command's own) | clipped | lost | ended without an exit: stopped
                       or refused: nothing of it ran.
                       With why, used (seconds, cpu_seconds, memory_mb, host_full_seconds) and said, the end of its output.
What follows from an end is the caller's: to run it again, with more room, alone, or elsewhere.
"""
import math

STATE = 'state'
VM = 'vm#'
OPEN = ('given', 'running')      # a VM in one of these holds its reservation
STATE_FRESH_SECONDS = 20         # an older word from a host is no word: it may be gone

# cores_factor, memory_factor: how many times over the host's cores and memory may be promised.
# guard_mb: with less memory free than this no VM is taken. clip_mb: with less than this a running one is stopped.
SETTINGS = {'cores_factor': 1.0, 'memory_factor': 1.5, 'guard_mb': 24576, 'clip_mb': 8192, 'max_vms': 80}


def vm_name(host_id, at, nonce):
    """The VM's name. Sorts by the time it was given, so that recent items are one range."""
    return f'{host_id}-v{int(at):010d}-{nonce[:8]}'


def host_view(state, vms, now):
    """The host as the rule sees it. `state` is its `state` item, `vms` its VM items, `now` epoch seconds."""
    held = [vm for vm in vms if vm.get('status') in OPEN]
    return {
        'usable': bool(state) and not state.get('draining') and now - float(state.get('at') or 0) <= STATE_FRESH_SECONDS,
        'arch': (state or {}).get('arch') or '',
        'snapshots': dict((state or {}).get('snapshots') or {}),
        'cores': float((state or {}).get('cores') or 0),
        'memory_mb': float((state or {}).get('memory_mb') or 0),
        'available_mb': float((state or {}).get('available_mb') or 0),
        'vms': len(held),
        # What was promised, whole: a VM given a moment ago uses nothing yet.
        'reserved_cores': sum(float(vm.get('cores') or 0) for vm in held),
        'reserved_mb': sum(float(vm.get('memory_mb') or 0) for vm in held),
    }


def may_take(host, ask, settings=None):
    """May this host take this VM now? (yes, what it then holds, why).

    `host` is host_view()'s, `ask` the VM's item: its `arch` (`arm64` or `x86_64`), its `snapshot`, and the `cores` and
    `memory_mb` to hold for it. A VM has the cores and memory its snapshot was made with; what it holds of the host may be
    less, when it is known to use less, or more, when it ran short before. All of the host: it runs alone.

    This is the whole rule: a fixed factor over the cores and the memory, and the memory guard."""
    rules = {**SETTINGS, **(settings or {})}
    if not host['usable']:
        return False, None, 'the host is leaving or has not been heard from'
    if ask.get('arch') != host['arch']:
        return False, None, f"it is for {ask.get('arch')}, this host is {host['arch']}"
    size = host['snapshots'].get(ask.get('snapshot'))
    if size is None:
        return False, None, f"no snapshot {ask.get('snapshot')!r} here"
    want = {part: math.ceil(float(ask.get(part) or size[part])) for part in ('cores', 'memory_mb')}
    if min(want.values()) < 1:
        return False, None, f'not a size: {want}'
    if host['vms'] >= rules['max_vms']:
        return False, None, f"all {rules['max_vms']} places taken"
    if host['available_mb'] < rules['guard_mb']:
        return False, None, f"{host['available_mb']:.0f} MB free, under the guard of {rules['guard_mb']}"
    if host['reserved_cores'] + want['cores'] > host['cores'] * rules['cores_factor']:
        return False, None, 'its cores are promised'
    if host['reserved_mb'] + want['memory_mb'] > math.ceil(host['memory_mb'] * rules['memory_factor']):
        return False, None, 'its memory is promised'
    return True, want, 'yes'


def full_seconds(samples, cores):
    """For how long was the host so full while this VM ran that a failure may be only its slowness? Nine cores in ten busy.
    `samples` are packing_host.py's, one a second; the fourth column is the host's busy cores."""
    return sum(1 for sample in samples if sample[3] >= 0.9 * cores)


def to_clip(available_mb, running, settings=None):
    """The VM to stop when the host's free memory is under `clip_mb`, else None.

    The one over its own share of real memory that has run the shortest: the least work is lost. `running` is
    [{'name', 'started', 'used_mb', 'memory_mb'}]. When none is over its share, the one started last."""
    rules = {**SETTINGS, **(settings or {})}
    if available_mb >= rules['clip_mb'] or not running:
        return None
    over = [vm for vm in running if vm['used_mb'] > vm['memory_mb'] / rules['memory_factor']]
    return max(over or running, key=lambda vm: (vm['started'], vm['name']))['name']
