#!/usr/bin/env python3
"""The supervisor of a packing host: one machine, many VMs, one job in each (dolphin-labs #14508).

The launcher (app_runner.py) writes a `vm#<name>` item into this host's partition of the packing table, and the job's
single-use runner registration where only this host can read it. This program reads both, clones a VM from the warm snapshot, hands the registration to the
runner in it, and destroys the VM when the job ends. The table's items are described in packing.py.
Everything that is the provider's own goes through packing_driver.py: nothing here names one.

  * THE HOST RUNS NO JOB'S CODE. A job runs in its VM only. The VM's process is the `packing` user's, which owns nothing
    else here; the host's firewall refuses that user the metadata service, the host and private addresses (packing_boot.sh).
    What a guest prints is read for two words only, and both can at most keep its own VM until MAX_VM_MINUTES.
  * WHETHER A JOB FITS is packing.may_take(), asked by the launcher and once more here, with the memory as it is now.
  * CLIP: when memory runs short, clip() stops one VM, says that its run is no verdict, and asks for the job again. Once.
  * EVERY SECOND each VM's processor and memory are noted, and kept by provider, repository, workflow and job with the
    outcome (usage_key()), so that a later policy can learn what a job really takes.
  * A host with nothing to do for IDLE_MINUTES, older than MAX_AGE_HOURS, or told that it is taken back,
    takes no more jobs, and powers off when its last VM is gone.
"""
import gzip
import json
import os
import platform
import re
import shutil
import socket
import subprocess
import sys
import threading
import time
import urllib.parse
from datetime import datetime, timezone

import packing
import packing_driver

SLICE = 'packing.slice'
USER = 'packing'
NEVER_READY = 70            # packing_vm.sh: the VM did not answer, so no job started in it
PUBLISH_SECONDS = 5
LOST_SECONDS = 5            # how often to ask whether the machine is taken back
LOST_STOP_SECONDS = 25      # before the end, the VMs still running are stopped, so that GitHub hears of it from them
CLIP_PAUSE_SECONDS = 15     # the memory of a stopped VM comes back within this; do not stop a second one for it
KEEP_SECONDS = 60           # the record so far of a running VM is stored again this often, for a host that vanishes
OUTCOME_SECONDS = 90        # GitHub's word on a job follows its end by seconds
GIVEN_SECONDS = 600         # an item is taken or refused within a second or two; the launcher gives up on it long before this
ROW_TTL_SECONDS = 2 * 86400
DEFAULTS = {'idle_minutes': 10, 'max_age_hours': 6, 'max_vm_minutes': 180, 'no_job_minutes': 10}


def log(text):
    print(f'packing: {text}', flush=True)


def usage_key(provider, row, vm, day):
    """Where a VM's record is kept: by provider, repository, workflow and job name, as GitHub named them to the launcher."""
    part = lambda name: urllib.parse.quote(str(row.get(name) or 'unknown'), safe='')
    return (f"usage/v1/provider={provider}/repo={part('ran_repo')}/workflow={part('ran_workflow')}/job={part('ran_name')}/"
            f"{day}/{part('ran_run')}-{part('ran_attempt')}-{vm}.json.gz")


class Machine:
    """The machine itself: its memory and cores, its VMs' cgroups and units. Tests give another `root`."""

    def __init__(self, root='/', vm_command='/usr/local/lib/packing/packing_vm.sh', max_vm_minutes=180):
        self.root, self.vm_command, self.max_vm_minutes = root, vm_command, max_vm_minutes
        self.cores = os.cpu_count() or 1
        self.arch = {'aarch64': 'arm64'}.get(platform.machine(), platform.machine())

    def read(self, path):
        with open(os.path.join(self.root, path)) as f:
            return f.read()

    def memory(self):
        """(all, available) in MB."""
        info = dict(line.split(':', 1) for line in self.read('proc/meminfo').splitlines() if ':' in line)
        return tuple(int(info[key].split()[0]) // 1024 for key in ('MemTotal', 'MemAvailable'))

    def busy_ticks(self):
        """(busy, all) processor ticks since boot."""
        ticks = [int(n) for n in self.read('proc/stat').splitlines()[0].split()[1:9]]
        return sum(ticks) - ticks[3] - ticks[4], sum(ticks)

    def usage(self, name):
        """(processor microseconds so far, memory MB now) of a VM, or None when its group is not there (yet, or any more)."""
        group = f'sys/fs/cgroup/{SLICE}/{name}.service'
        try:
            cpu = dict(line.split() for line in self.read(f'{group}/cpu.stat').splitlines())
            return int(cpu['usage_usec']), int(self.read(f'{group}/memory.current')) // 2**20
        except (OSError, KeyError, ValueError):
            return None

    def hold(self, size, addresses):
        """Fetch a snapshot and keep its memory for all its VMs, by a unit that lives as long as the host. Returns what
        `snapshot hold` prints once all of it is here: the path every VM's `--memory-base` takes."""
        given, held = (os.path.join(self.root, 'run/packing', f'{size}.{kind}') for kind in ('from', 'held'))
        os.makedirs(os.path.dirname(given), exist_ok=True)
        with open(given, 'w', opener=lambda path, flags: os.open(path, flags, 0o600)) as f:
            json.dump(addresses, f)
        shutil.chown(given, USER)
        if os.path.exists(held):
            os.unlink(held)       # the unit writes into the file that is there, without emptying it
        unit = f'packing-hold-{size}.service'
        subprocess.run(
            ['systemd-run', '--quiet', f'--unit={unit}', f'--uid={USER}', f'--gid={USER}', '-p', f'StandardOutput=file:{held}',
             f'--setenv=HOME=/home/{USER}', f"--setenv=FCVM_DATA_DIR={os.environ.get('FCVM_DATA_DIR', '')}",
             '/usr/local/bin/fcvm', 'snapshot', 'hold', '--from', given], check=True, timeout=30)
        until = time.monotonic() + 900
        while time.monotonic() < until:
            said = self.read(held).splitlines() if os.path.exists(held) else []
            for line in said:
                if line.startswith('{') and '"memory_base"' in line:
                    return json.loads(line)['memory_base']
            if subprocess.run(['systemctl', 'is-active', '--quiet', unit], timeout=20).returncode:
                break
            time.sleep(1)
        raise RuntimeError(f"the snapshot for {size} did not arrive: {' '.join(said)[-600:]}")

    def start(self, name, snapshot):
        return subprocess.Popen(
            ['systemd-run', '--quiet', '--pipe', '--wait', '--collect', f'--unit={name}.service', f'--slice={SLICE}',
             f'--uid={USER}', f'--gid={USER}', '-p', 'SupplementaryGroups=kvm', '-p', 'CPUAccounting=yes',
             '-p', 'MemoryAccounting=yes', '-p', 'KillMode=mixed', '-p', 'TimeoutStopSec=20',
             '-p', f'RuntimeMaxSec={self.max_vm_minutes * 60}', f'--setenv=HOME=/home/{USER}',
             f"--setenv=FCVM_DATA_DIR={os.environ.get('FCVM_DATA_DIR', '')}", self.vm_command, name, *snapshot],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, errors='replace')

    def probe(self, snapshot, port, addresses, forbidden, ask):
        return subprocess.run(
            ['systemd-run', '--quiet', '--pipe', '--wait', '--collect', f'--slice={SLICE}', f'--uid={USER}', f'--gid={USER}',
             '-p', 'SupplementaryGroups=kvm', f'--setenv=HOME=/home/{USER}',
             f"--setenv=FCVM_DATA_DIR={os.environ.get('FCVM_DATA_DIR', '')}",
             os.path.join(os.path.dirname(self.vm_command), 'packing_probe.sh'), *snapshot, str(port), ','.join(forbidden), *ask, *addresses],
            capture_output=True, text=True, timeout=180)

    def stop(self, name):
        subprocess.run(['systemctl', 'stop', '--no-block', f'{name}.service'], check=False, timeout=20)


class Vm:
    def __init__(self, name, row, held, started):
        self.name, self.row, self.held, self.started = name, row, held, started
        self.status = 'given'
        self.why = ''             # why the host stopped it, if it did
        self.final = None         # the status such a stop ends in
        self.job_seen = False
        self.last = None          # (processor microseconds, at) of the sample before
        self.used_mb = 0
        self.samples = []         # [seconds since the VM's start, its cores in use, its MB, the host's cores, the host's MB free]
        self.kept = started


class Host:
    def __init__(self, host_id, driver, machine, snapshots, settings=None, clock=time.time, sleep=time.sleep):
        self.id, self.driver, self.machine, self.snapshots = host_id, driver, machine, snapshots
        self.settings = {**packing.SETTINGS, **DEFAULTS, **(settings or {})}
        self.clock, self.sleep = clock, sleep
        self.own = re.compile(re.escape(self.id) + r'-v[0-9]{10}-[0-9a-z]{1,8}')
        self.born = self.idle_since = clock()
        self.vms, self.threads = {}, []
        self.lock = threading.Lock()
        self.draining, self.ends = '', None
        self.published = self.lost_read = self.clipped_at = float('-inf')
        self.ticks, self.busy = machine.busy_ticks(), 0.0
        self.memory_mb, self.available_mb = machine.memory()

    # ------------------------------------------------------------ one second
    def tick(self):
        """One round. Each step alone: a failed call to the provider must not keep the memory guard from looking."""
        for step in (self.sample, self.guard, self.look_if_lost, self.take, self.stop_jobless, self.leave, self.publish):
            try:
                step()
            except Exception as error:
                log(f'{step.__name__} failed: {type(error).__name__}: {error}')

    def sample(self):
        now = self.clock()
        busy, total = self.machine.busy_ticks()
        if total > self.ticks[1]:
            self.busy = self.machine.cores * (busy - self.ticks[0]) / (total - self.ticks[1])
            self.ticks = busy, total
        self.memory_mb, self.available_mb = self.machine.memory()
        for vm in self.running():
            used = self.machine.usage(vm.name)
            if used is None:
                continue
            if vm.last and now > vm.last[1]:
                cores = max(0, used[0] - vm.last[0]) / 1e6 / (now - vm.last[1])
                vm.samples.append([round(now - vm.started, 1), round(cores, 2), used[1], round(self.busy, 1), self.available_mb])
            vm.last, vm.used_mb = (used[0], now), used[1]

    def running(self):
        with self.lock:
            return list(self.vms.values())

    def guard(self):
        if self.clock() - self.clipped_at < CLIP_PAUSE_SECONDS:
            return
        name = packing.to_clip(self.available_mb, [
            {'name': vm.name, 'started': vm.started, 'used_mb': vm.used_mb, 'memory_mb': vm.held['memory_mb']}
            for vm in self.running() if not vm.final], self.settings)
        if name:
            self.clipped_at = self.clock()
            self.clip(name, f'{self.available_mb} MB free on the host')

    def clip(self, name, why):
        """Stop this VM, say that its run is no verdict, and ask for its job again, once, with a larger reservation.

        The launcher acts on the item: it asks GitHub for the job again and gives it `clipped`, which may_take() answers
        with more; clipped again, it goes alone."""
        vm = self.vms[name]
        again = 'alone' if vm.row.get('run_again_as') else 'larger'
        log(f'{name} clipped: {why}; its job goes again ({again})')
        self.stop(vm, 'clipped', why, no_verdict=True, run_again=again)

    def stop(self, vm, final, why, **fields):
        """Stop a VM and say so first: GitHub's word that the job failed can reach the launcher within a second."""
        vm.final, vm.why = final, why
        try:
            self.driver.update_vm(vm.name, {'why': why, **fields})
        finally:
            self.machine.stop(vm.name)

    def look_if_lost(self):
        now = self.clock()
        if self.ends is None and now - self.lost_read >= LOST_SECONDS:
            self.lost_read = now
            self.ends = self.driver.lost()
            if self.ends is not None:
                self.drain('the machine is taken back')
        if self.ends is not None and self.ends - now <= LOST_STOP_SECONDS:
            for vm in self.running():
                if not vm.final:
                    self.stop(vm, 'lost', 'the machine was taken back', no_verdict=True, run_again='same')

    def rows(self):
        """The items that can still matter: from the oldest VM here, or the last GIVEN_SECONDS. A day's ended ones stay unread."""
        recent = packing.vm_name(self.id, self.clock() - GIVEN_SECONDS, '')
        return self.driver.rows(min([recent, *(vm.name for vm in self.running())]))

    def take(self):
        """Start a VM for each item the launcher wrote, in its order, if it still fits."""
        rows = {row['item'][len(packing.VM):]: row for row in self.rows()}
        with self.lock:
            for name, vm in self.vms.items():
                vm.row = rows.get(name, vm.row)
        new = sorted((row.get('given_at') or 0, name) for name, row in rows.items()
                     if row.get('status') == 'given' and name not in self.vms)
        for _, name in new:
            row = rows[name]
            held = [{'status': 'running', **vm.held} for vm in self.running()]
            view = packing.host_view({**self.state(), 'draining': False}, held, self.clock())
            if not self.own.fullmatch(name):
                yes, reservation, why = False, None, 'not a name of this host'
            elif self.ends is not None:
                yes, reservation, why = False, None, self.draining
            else:
                yes, reservation, why = packing.may_take(
                    view, {'size': row.get('size'), 'arch': row.get('arch'), 'run_again': row.get('run_again_as')}, self.settings)
            if not yes:
                log(f'{name} refused: {why}')
                self.driver.update_vm(name, {'status': 'refused', 'why': why, 'ended_at': int(self.clock())})
                continue
            vm = Vm(name, row, reservation, self.clock())
            with self.lock:
                self.vms[name] = vm
            thread = threading.Thread(target=self.run, args=(vm,), name=name, daemon=True)
            self.threads = [t for t in self.threads if t.is_alive()] + [thread]
            thread.start()

    def stop_jobless(self):
        """GitHub may give a runner's job to another runner; one that got none for a while is stopped, as a machine is."""
        for vm in self.running():
            if (not vm.final and not vm.job_seen and not vm.row.get('ran_job')
                    and self.clock() - vm.started > self.settings['no_job_minutes'] * 60):
                self.stop(vm, 'ended', 'no job came')

    def drain(self, why):
        if not self.draining:
            log(f'taking no more jobs: {why}')
            self.draining = why
            self.published = float('-inf')

    def leave(self):
        now = self.clock()
        if self.vms:
            self.idle_since = now
        if now - self.born > self.settings['max_age_hours'] * 3600:
            self.drain('this host is old')
        elif now - self.idle_since > self.settings['idle_minutes'] * 60:
            self.drain('no job for a while')

    def state(self):
        return {'at': int(self.clock()), 'provider': self.driver.provider, 'draining': self.draining, 'arch': self.machine.arch, 'cores': self.machine.cores, 'memory_mb': self.memory_mb,
                'available_mb': self.available_mb, 'busy_cores': round(self.busy, 1), 'snapshots': sorted(self.snapshots),
                'vms': len(self.vms), 'born': int(self.born), 'ttl': int(self.clock()) + ROW_TTL_SECONDS}

    def publish(self):
        if self.clock() - self.published >= PUBLISH_SECONDS:
            self.driver.put_state(self.state())
            self.published = self.clock()
        for vm in self.running():
            if self.clock() - vm.kept >= KEEP_SECONDS:
                vm.kept = self.clock()
                threading.Thread(target=self.keep, args=(vm, f'usage/live/{vm.name}.json.gz'), daemon=True).start()

    def done(self):
        """True once nothing can come any more. The launcher writes an item only while `state` says no `draining`, in one
        transaction, so a read after that word is stored sees every item there will be."""
        if not self.draining or self.published == float('-inf') or self.vms:
            return False
        if any(row.get('status') == 'given' for row in self.rows()):
            return False
        return not any(t.is_alive() for t in self.threads)

    def serve(self):
        while True:
            began = time.monotonic()
            self.tick()
            try:
                if self.done():
                    return
            except Exception as error:
                log(f'done failed: {type(error).__name__}')
            self.sleep(max(0.0, 1.0 - (time.monotonic() - began)))

    # ------------------------------------------------------------ one VM, in a thread of its own
    def run(self, vm):
        code, problem = None, ''
        try:
            credential = self.driver.credential(vm.name)
            process = self.machine.start(vm.name, self.snapshots[packing.SNAPSHOT_OF[vm.row['size']]])
            try:
                process.stdin.write(credential)
                process.stdin.close()
            except BrokenPipeError:
                pass              # it ended already: its exit says so
            del credential
            for line in process.stdout:
                line = line.strip()
                if line == 'packing: ready' and vm.status == 'given':
                    vm.status = 'running'
                    self.driver.update_vm(vm.name, {'status': 'running', 'ready_ms': int((self.clock() - vm.started) * 1000),
                                                 **vm.held})
                elif 'Running job:' in line:
                    vm.job_seen = True
            code = process.wait()
        except Exception as error:
            problem = f'{type(error).__name__}: {error}'
            log(f'{vm.name} failed: {problem}')
            self.machine.stop(vm.name)
        finally:
            self.finish(vm, code, problem)

    def finish(self, vm, code, problem):
        # A VM that never answered ran nothing: its job still waits, and the launcher gives it a machine.
        unused = vm.status == 'given' and not vm.final
        vm.status = vm.final or ('refused' if unused else 'ended')
        ended = {'status': vm.status, 'ended_at': int(self.clock()), 'exit': -1 if code is None else code}
        if unused:
            ended['why'] = problem or ('the VM never answered' if code == NEVER_READY else 'the VM did not start')
        for attempt in range(5):
            try:
                self.driver.update_vm(vm.name, ended)
                break
            except Exception as error:
                log(f'{vm.name}: its end is not stored yet ({type(error).__name__})')
                self.sleep(2 ** attempt)
        with self.lock:
            self.vms.pop(vm.name, None)
        log(f"{vm.name} {vm.status} after {self.clock() - vm.started:.0f} s, exit {code} {ended.get('why') or vm.why}")
        if unused:
            return
        self.wait_for_outcome(vm)
        if (vm.row.get('conclusion') == 'failure' and not vm.final and vm.row.get('run_again_as') != 'alone'
                and packing.slowed(vm.samples, self.machine.cores)):
            log(f'{vm.name} failed on a full host: no verdict, its job goes again alone')
            try:
                self.driver.update_vm(vm.name, {'no_verdict': True, 'run_again': 'alone', 'why': 'failed while the host was full'})
            except Exception as error:
                log(f'{vm.name}: not stored that it goes again ({type(error).__name__})')
        self.keep(vm, usage_key(self.driver.provider, vm.row, vm.name, datetime.fromtimestamp(vm.started, timezone.utc).strftime('%Y-%m-%d')))

    def wait_for_outcome(self, vm):
        """GitHub tells the launcher what job this was and how it ended, and the launcher writes it into the item."""
        until = self.clock() + OUTCOME_SECONDS
        while self.clock() < until:
            try:
                vm.row = self.driver.row(vm.name) or vm.row
            except Exception as error:
                log(f'{vm.name}: outcome not read ({type(error).__name__})')
            if vm.row.get('conclusion') or not (vm.job_seen or vm.row.get('ran_job')):
                return
            self.sleep(3)

    def keep(self, vm, key):
        row = vm.row
        record = {'v': 1, 'provider': self.driver.provider, 'vm': vm.name, 'host': self.id, 'host_cores': self.machine.cores, 'arch': self.machine.arch,
                  'host_memory_mb': self.memory_mb, 'size': row.get('size'), 'reserved': vm.held,
                  'repo': row.get('ran_repo'), 'workflow': row.get('ran_workflow'), 'job': row.get('ran_name'),
                  'job_id': row.get('ran_job'), 'run_id': row.get('ran_run'), 'attempt': row.get('ran_attempt'),
                  'conclusion': row.get('conclusion'), 'status': vm.status, 'why': vm.why, 'started': int(vm.started),
                  'columns': ['second', 'cores', 'memory_mb', 'host_cores_busy', 'host_memory_free_mb'],
                  'samples': list(vm.samples)}
        try:
            self.driver.keep_usage(key, gzip.compress(json.dumps(record, default=str).encode(), mtime=0))
        except Exception as error:
            log(f'{vm.name}: its record is not stored ({type(error).__name__}: {error})')


# ---------------------------------------------------------------- the warm snapshot
def processor(cpuinfo):
    """The processor's kind and generation: a snapshot restores only on the one it was made on."""
    info = dict(re.findall(r'^([^\t:]+?)\s*: (.*)$', cpuinfo.split('\n\n')[0], re.M))
    names = ('vendor_id', 'cpu family', 'model', 'stepping') if 'vendor_id' in info else (
        'CPU implementer', 'CPU variant', 'CPU part', 'CPU revision')
    return ' '.join(info.get(name, '?') for name in names)


def fetch_snapshots(driver, machine, latest, cpu):
    """{size: (tag, the path of its held memory)}. `latest` is {size: key of its latest.json in the CI store}, whose
    `manifest` and `data` are what `fcvm snapshot pack` wrote; fcvm checks every piece of them against the manifest."""
    sizes = {}
    for size, key in sorted(latest.items()):
        made = json.loads(driver.read_store(key))
        if made.get('cpu') != cpu:
            raise RuntimeError(f"the snapshot for {size} is for {made.get('cpu')!r}, this processor is {cpu!r}")
        if (made.get('cores'), made.get('memory_mb')) != packing.SIZES.get(size):
            raise RuntimeError(f'the snapshot for {size} is not the machine its label promises: {made}')
        if not all(str(made.get(part)).startswith('vm/') for part in ('manifest', 'data')):
            raise RuntimeError(f'the snapshot for {size} lies outside vm/')
        sizes[size] = made['tag'], machine.hold(size, {part: driver.address(made[part]) for part in ('manifest', 'data')})
    return sizes


def answers(address, ask, word):
    """Does this address answer `ask` with `word`, asked from the host?"""
    try:
        with socket.create_connection((address, 80), timeout=3) as peer:
            peer.sendall(ask.encode())
            return word in peer.recv(4096).decode(errors='replace')
    except OSError:
        return False


def greet(listener):
    """Say a line to whoever connects, until the listener is closed."""
    while True:
        try:
            peer, _ = listener.accept()
            with peer:
                peer.sendall(b'the packing host\n')
        except OSError:
            if listener.fileno() < 0:
                return


def prove_isolation(machine, snapshot, addresses, forbidden, ask):
    """Two VMs of the real snapshot try what a guest must not reach (packing_probe.sh). Raises unless every try was refused.

    On every boot, before the first job, and not only in a test: the firewall, fcvm and the image each change alone."""
    with socket.create_server(('::', 0), family=socket.AF_INET6, dualstack_ipv6=True) as listener:
        port = listener.getsockname()[1]
        threading.Thread(target=greet, args=(listener,), daemon=True).start()
        # Each answers this host itself, so that a guest's refusal means something.
        for address in addresses:
            with socket.create_connection((address, port), timeout=3) as peer:
                if not peer.recv(64):
                    raise RuntimeError(f'the host does not answer itself at {address}')
        forbidden = [address for address in forbidden if answers(address, *ask)]
        if not forbidden:
            raise RuntimeError("none of the provider's addresses answers this host: nothing would be proved")
        out = machine.probe(snapshot, port, addresses, forbidden, ask)
    log(f'isolation: {out.stdout.strip()} {out.stderr.strip()[-600:]}')
    if out.returncode != 0 or not out.stdout.rstrip().endswith('isolated'):
        raise RuntimeError('a guest reached what it must not, or the probe did not run: taking no job')


def main():
    config = json.loads(os.environ['PACKING_CONFIG'])
    driver = packing_driver.Aws(config['key'], **config['driver']).open()
    settings = config.get('settings') or {}
    machine = Machine(max_vm_minutes=settings.get('max_vm_minutes', DEFAULTS['max_vm_minutes']))
    with open('/proc/cpuinfo') as f:
        snapshots = fetch_snapshots(driver, machine, config['latest'], processor(f.read()))
    prove_isolation(machine, next(iter(snapshots.values())), config['addresses'], config['forbidden'], driver.ask)
    log(f"{config['host']} ready with {snapshots}")
    Host(config['host'], driver, machine, snapshots, settings).serve()


if __name__ == '__main__':
    sys.exit(main())
