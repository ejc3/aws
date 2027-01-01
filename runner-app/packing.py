"""What a packing host is carrying, and whether it may take one more job (dolphin-labs #14508).

Pure rules, no provider and no clock of their own, because both sides use this one file: the launcher (app_runner.py), before
it sends a job to a host, and the host itself (packing_host.py), before it starts the VM.

A host has one partition in the packing table, under the key its provider gives it (packing_driver.py):
  item `state`       what the host says of itself, every few seconds (Host.publish in packing_host.py)
  item `vm#<name>`   one job's VM, written once by the launcher with status `given`, then by the host:
                     given -> running -> ended | clipped | lost,  or  given -> refused
"""
import math

STATE = 'state'
VM = 'vm#'
OPEN = ('given', 'running')      # a VM in one of these holds its reservation
STATE_FRESH_SECONDS = 20         # an older word from a host is no word: it may be gone

# What one job's VM is when its label says nothing else: the machine the label gets today.
SIZES = {'s': (8, 16384), 'sq': (8, 16384), 'sp': (8, 16384), 'm': (16, 32768),
         'l': (32, 65536), 'lq': (32, 65536), 'lp': (32, 65536)}
# The snapshot each label is cloned from: the priority labels are the same machine under another name.
SNAPSHOT_OF = {'s': 's', 'sq': 's', 'sp': 's', 'm': 'm', 'l': 'l', 'lq': 'l', 'lp': 'l'}

# cores_factor, memory_factor: how many times over the host's cores and memory may be promised. Cores once, until measured
# otherwise: eight VMs of 32 cores on 96 took up to five times the processor time, and tests failed on their own limits.
# guard_mb: with less memory free than this no job is taken. clip_mb: with less than this a running one is stopped.
SETTINGS = {'cores_factor': 1.0, 'memory_factor': 1.5, 'guard_mb': 24576, 'clip_mb': 8192, 'max_vms': 24}


def vm_name(host_id, at, nonce):
    """The VM's name, its runner's and its credential's. Sorts by the time it was given, so that recent items are one range."""
    return f'{host_id}-v{int(at):010d}-{nonce[:8]}'


def host_view(state, vms, now):
    """The host as the rule sees it. `state` is its `state` item, `vms` its VM items, `now` epoch seconds."""
    held = [vm for vm in vms if vm.get('status') in OPEN]
    return {
        'usable': bool(state) and not state.get('draining') and now - float(state.get('at') or 0) <= STATE_FRESH_SECONDS,
        'arch': (state or {}).get('arch') or '',
        'snapshots': sorted((state or {}).get('snapshots') or []),
        'cores': float((state or {}).get('cores') or 0),
        'memory_mb': float((state or {}).get('memory_mb') or 0),
        'available_mb': float((state or {}).get('available_mb') or 0),
        'vms': len(held),
        # What was promised, whole: a VM given a moment ago uses nothing yet.
        'reserved_cores': sum(float(vm.get('cores') or 0) for vm in held),
        'reserved_mb': sum(float(vm.get('memory_mb') or 0) for vm in held),
    }


def may_take(host, job, settings=None):
    """May this host take this job now? (yes, reservation, why).

    `host` is host_view()'s. `job` is what is known of the job: its `size`, its `arch` (`arm64` or `x86_64`), and how it goes
    again, if it does (`run_again`): `larger` when an earlier run was stopped because a guess was wrong, `alone` when that
    was not enough or a full host may have failed it. The reservation is {'cores', 'memory_mb'}, what the job then holds.

    This is the whole policy, and the one place to make it cleverer. Today: a fixed factor over the cores and the memory,
    and the memory guard. `larger` reserves the memory without the factor; `alone` takes an empty host, and all of it."""
    rules = {**SETTINGS, **(settings or {})}
    size = job.get('size')
    if size not in SIZES:
        return False, None, f'no VM for size {size!r}'
    cores, memory_mb = SIZES[size]
    if job.get('run_again') == 'larger':
        memory_mb *= rules['memory_factor']
    elif job.get('run_again') == 'alone':
        cores, memory_mb = host['cores'] * rules['cores_factor'], host['memory_mb'] * rules['memory_factor']
    want = {'cores': math.ceil(cores), 'memory_mb': math.ceil(memory_mb)}
    if not host['usable']:
        return False, None, 'the host is leaving or has not been heard from'
    if job.get('arch') != host['arch']:
        return False, None, f"the job is for {job.get('arch')}, this host is {host['arch']}"
    if SNAPSHOT_OF[size] not in host['snapshots']:
        return False, None, f'no snapshot for size {size}'
    if host['vms'] >= rules['max_vms']:
        return False, None, f"all {rules['max_vms']} places taken"
    if host['available_mb'] < rules['guard_mb']:
        return False, None, f"{host['available_mb']:.0f} MB free, under the guard of {rules['guard_mb']}"
    if host['reserved_cores'] + want['cores'] > host['cores'] * rules['cores_factor']:
        return False, None, 'its cores are promised'
    if host['reserved_mb'] + want['memory_mb'] > math.ceil(host['memory_mb'] * rules['memory_factor']):
        return False, None, 'its memory is promised'
    return True, want, 'yes'


def slowed(samples, cores):
    """Was the host so full while this VM ran that a failure may be only its slowness? For half a minute in all, nine cores
    in ten busy. `samples` are packing_host.py's, one a second; the fourth column is the host's busy cores."""
    return sum(1 for sample in samples if sample[3] >= 0.9 * cores) >= 30


def to_clip(available_mb, running, settings=None):
    """The VM to stop when the host's free memory is under `clip_mb`, else None.

    The one over its own share of real memory that has run the shortest: the least work is lost. `running` is
    [{'name', 'started', 'used_mb', 'memory_mb'}]. When none is over its share, the one started last."""
    rules = {**SETTINGS, **(settings or {})}
    if available_mb >= rules['clip_mb'] or not running:
        return None
    over = [vm for vm in running if vm['used_mb'] > vm['memory_mb'] / rules['memory_factor']]
    return max(over or running, key=lambda vm: (vm['started'], vm['name']))['name']
