#!/usr/bin/env python3
"""The supervisor of a packing host: one machine, many VMs, one command in each (dolphin-labs #14508).

Start this, run this, tell me how it ended: no more. The caller writes a `vm#<name>` item into this host's partition of the
packing table, and the command's input where only this host can read it. This program reads both, clones a VM from a warm
snapshot, runs the command in it with the input on its standard input, says in the item how it ended, and destroys the VM. The
items are described in packing.py. What the command is, and what follows when it fails, the host does not know.
Everything that is the provider's own goes through packing_driver.py: nothing here names one.

  * THE HOST RUNS NONE OF IT ITSELF. The VM's process is the `packing` user's, which owns nothing else here; the host's
    firewall refuses that user the metadata service, the host and private addresses (packing_boot.sh). What a guest prints is
    kept, its end, and never read for a meaning: what this program goes by comes on another pipe (packing_vm.sh).
  * WHETHER IT FITS is packing.may_take(), asked by the caller and once more here, with the memory as it is now.
  * CLIP: when memory runs short one VM is stopped, and the caller told so: that is no verdict on what ran in it.
  * EVERY SECOND each VM's processor and memory are noted, and kept under the caller's labels (usage_key()), so that a
    later policy can learn what a job really takes.
  * A host with nothing to do for IDLE_MINUTES, older than MAX_AGE_HOURS, or told that it is taken back,
    takes no more, and powers off when its last VM is gone.
  * Nothing on this machine matters once a VM is gone: the item and the record are elsewhere.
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
PUBLISH_SECONDS = 5
LOST_SECONDS = 5            # how often to ask whether the machine is taken back
LOST_STOP_SECONDS = 25      # before the end, the VMs still running are stopped, so that the caller hears of it in time
CLIP_PAUSE_SECONDS = 15     # the memory of a stopped VM comes back within this; do not stop a second one for it
KEEP_SECONDS = 60           # the record so far of a running VM is stored again this often, for a host that vanishes
SAID = 4096                 # of the command's output, this much of its end goes into the item
GIVEN_SECONDS = 600         # an item is taken or refused within a second or two; the caller gives up on it long before this
ROW_TTL_SECONDS = 2 * 86400
DEFAULTS = {'idle_minutes': 10, 'max_age_hours': 6, 'max_vm_minutes': 180}


def log(text):
    print(f'packing: {text}', flush=True)


def usage_key(provider, labels, vm, day):
    """Where a VM's record is kept: under its labels, in the caller's order."""
    quote = lambda part: urllib.parse.quote(str(part), safe='')
    path = ''.join(f"{'='.join(map(quote, str(label).split('=', 1)))}/" for label in labels or ['unlabelled'])
    return f'usage/v1/provider={provider}/{path}{day}/{vm}.json.gz'


class Machine:
    """The machine itself: its memory and cores, its VMs' cgroups and units. Tests give another `root`."""

    def __init__(self, root='/', vm_command='/usr/local/lib/packing/packing_vm.sh'):
        self.root, self.vm_command = root, vm_command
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

    def start(self, name, snapshot, command):
        return subprocess.Popen(
            ['systemd-run', '--quiet', '--pipe', '--wait', '--collect', f'--unit={name}.service', f'--slice={SLICE}',
             f'--uid={USER}', f'--gid={USER}', '-p', 'SupplementaryGroups=kvm', '-p', 'CPUAccounting=yes',
             '-p', 'MemoryAccounting=yes', '-p', 'KillMode=mixed', '-p', 'TimeoutStopSec=10', '--expand-environment=no',
             f'--setenv=HOME=/home/{USER}', f"--setenv=FCVM_DATA_DIR={os.environ.get('FCVM_DATA_DIR', '')}",
             self.vm_command, name, snapshot['tag'], snapshot['held'], *command],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)

    def probe(self, snapshot, port, addresses, forbidden, ask):
        return subprocess.run(
            ['systemd-run', '--quiet', '--pipe', '--wait', '--collect', f'--slice={SLICE}', f'--uid={USER}', f'--gid={USER}',
             '-p', 'SupplementaryGroups=kvm', f'--setenv=HOME=/home/{USER}',
             f"--setenv=FCVM_DATA_DIR={os.environ.get('FCVM_DATA_DIR', '')}",
             os.path.join(os.path.dirname(self.vm_command), 'packing_probe.sh'), snapshot['tag'], snapshot['held'], str(port), ','.join(forbidden), *ask, *addresses],
            capture_output=True, text=True, timeout=180)

    def stop(self, name):
        subprocess.run(['systemctl', 'stop', '--no-block', f'{name}.service'], check=False, timeout=20)


class Vm:
    def __init__(self, name, row, held, started):
        self.name, self.row, self.held, self.started = name, row, held, started
        self.status = 'given'
        self.why = ''             # why the host stopped it, if it did
        self.final = None         # the status such a stop ends in
        self.exit = None          # the command's own, once it has one
        self.said = b''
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
        for step in (self.sample, self.guard, self.look_if_lost, self.take, self.stop_unwanted, self.leave, self.publish):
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
            self.stop(self.vms[name], 'clipped', f'{self.available_mb} MB free on the host')

    def stop(self, vm, final, why):
        log(f'{vm.name} is stopped ({final}): {why}')
        vm.final, vm.why = final, why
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
                    self.stop(vm, 'lost', 'the machine was taken back')

    def rows(self):
        """The items that can still matter: from the oldest VM here, or the last GIVEN_SECONDS. A day's ended ones stay unread."""
        recent = packing.vm_name(self.id, self.clock() - GIVEN_SECONDS, '')
        return self.driver.rows(min([recent, *(vm.name for vm in self.running())]))

    def take(self):
        """Start a VM for each item the caller wrote, in its order, if it still fits."""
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
            elif not (isinstance(row.get('command'), list) and row['command'] and all(isinstance(w, str) for w in row['command'])):
                yes, reservation, why = False, None, 'no command'
            elif self.ends is not None:
                yes, reservation, why = False, None, self.draining
            else:
                yes, reservation, why = packing.may_take(view, row, self.settings)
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

    def stop_unwanted(self):
        """What the caller does not want any more, and what has run for longer than it may."""
        for vm in self.running():
            most = min(float(vm.row.get('minutes') or 'inf'), self.settings['max_vm_minutes'])
            if vm.final:
                continue
            if vm.row.get('stop'):
                self.stop(vm, 'ended', 'the caller stopped it')
            elif self.clock() - vm.started > most * 60:
                self.stop(vm, 'ended', f'it ran for {most:g} minutes')

    def drain(self, why):
        if not self.draining:
            log(f'taking no more: {why}')
            self.draining = why
            self.published = float('-inf')

    def leave(self):
        now = self.clock()
        if self.vms:
            self.idle_since = now
        if now - self.born > self.settings['max_age_hours'] * 3600:
            self.drain('this host is old')
        elif now - self.idle_since > self.settings['idle_minutes'] * 60:
            self.drain('nothing to do for a while')

    def state(self):
        return {'at': int(self.clock()), 'provider': self.driver.provider, 'draining': self.draining, 'arch': self.machine.arch,
                'cores': self.machine.cores, 'memory_mb': self.memory_mb, 'available_mb': self.available_mb,
                'busy_cores': round(self.busy, 1), 'vms': len(self.vms), 'born': int(self.born),
                'snapshots': {name: {part: made[part] for part in ('cores', 'memory_mb')} for name, made in self.snapshots.items()},
                'ttl': int(self.clock()) + ROW_TTL_SECONDS}

    def publish(self):
        if self.clock() - self.published >= PUBLISH_SECONDS:
            self.driver.put_state(self.state())
            self.published = self.clock()
        for vm in self.running():
            if self.clock() - vm.kept >= KEEP_SECONDS:
                vm.kept = self.clock()
                threading.Thread(target=self.keep, args=(vm, f'usage/live/{vm.name}.json.gz'), daemon=True).start()

    def done(self):
        """True once nothing can come any more. The caller writes an item only while `state` says no `draining`, in one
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
        problem = ''
        try:
            given = self.driver.input(vm.name)
            process = self.machine.start(vm.name, self.snapshots[vm.row['snapshot']], vm.row['command'])
            pipes = [threading.Thread(target=self.feed, args=(process.stdin, given), daemon=True),
                     threading.Thread(target=self.listen, args=(process.stdout, vm), daemon=True)]
            for pipe in pipes:
                pipe.start()
            del given
            for line in process.stderr:
                word, _, rest = line.decode(errors='replace').strip().removeprefix('packing: ').partition(' ')
                if word == 'ready':
                    vm.status = 'running'
                    self.driver.update_vm(vm.name, {'status': 'running', 'ready_ms': int((self.clock() - vm.started) * 1000), **vm.held})
                elif word == 'exit':
                    vm.exit = int(rest)
                elif word == 'lost':
                    problem = rest
            process.wait()
            for pipe in pipes:
                pipe.join(10)
        except Exception as error:
            problem = f'{type(error).__name__}: {error}'
            self.machine.stop(vm.name)
        finally:
            self.finish(vm, problem)

    @staticmethod
    def feed(pipe, given):
        try:
            pipe.write(given.encode())
            pipe.close()
        except OSError:
            pass              # it ended already: its end says so

    @staticmethod
    def listen(pipe, vm):
        while some := pipe.read1(65536):
            vm.said = (vm.said + some)[-SAID:]

    def finish(self, vm, problem):
        started = vm.status == 'running'
        if vm.exit is not None:
            vm.status = 'ended'       # its own end came first, whatever was asked of it meanwhile
        elif vm.final:
            vm.status = vm.final
        else:
            vm.status, vm.why = ('lost' if started else 'refused'), problem or 'the VM is gone'
        ended = {'status': vm.status, 'ended_at': int(self.clock()), 'used': self.used(vm), 'said': vm.said.decode(errors='replace')}
        ended.update({} if vm.exit is None else {'exit': vm.exit}, **({'why': vm.why} if vm.why and vm.exit is None else {}))
        for attempt in range(5):
            try:
                self.driver.update_vm(vm.name, ended)
                break
            except Exception as error:
                log(f'{vm.name}: its end is not stored yet ({type(error).__name__})')
                self.sleep(2 ** attempt)
        with self.lock:
            self.vms.pop(vm.name, None)
        log(f"{vm.name} {vm.status} after {self.clock() - vm.started:.0f} s, exit {vm.exit} {ended.get('why', '')}")
        if started:
            day = datetime.fromtimestamp(vm.started, timezone.utc).strftime('%Y-%m-%d')
            self.keep(vm, usage_key(self.driver.provider, vm.row.get('labels'), vm.name, day))

    def used(self, vm):
        return {'seconds': int(self.clock() - vm.started), 'cpu_seconds': (vm.last[0] if vm.last else 0) // 10**6,
                'memory_mb': max([sample[2] for sample in vm.samples], default=0),
                'host_full_seconds': packing.full_seconds(vm.samples, self.machine.cores)}

    def keep(self, vm, key):
        row = vm.row
        record = {'v': 1, 'provider': self.driver.provider, 'vm': vm.name, 'host': self.id, 'host_cores': self.machine.cores,
                  'host_memory_mb': self.memory_mb, 'arch': self.machine.arch, 'snapshot': row.get('snapshot'), 'held': vm.held,
                  'labels': row.get('labels'), 'status': vm.status, 'exit': vm.exit, 'why': vm.why, 'started': int(vm.started),
                  'used': self.used(vm),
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
    """{name: {tag, held: the path of its memory, cores, memory_mb}}. `latest` is {name: key of its latest.json in the CI store}, whose
    `manifest` and `data` are what `fcvm snapshot pack` wrote; fcvm checks every piece of them against the manifest."""
    sizes = {}
    for size, key in sorted(latest.items()):
        made = json.loads(driver.read_store(key))
        if made.get('cpu') != cpu:
            raise RuntimeError(f"the snapshot for {size} is for {made.get('cpu')!r}, this processor is {cpu!r}")
        if not all(isinstance(made.get(part), int) and made[part] > 0 for part in ('cores', 'memory_mb')):
            raise RuntimeError(f'the snapshot {size} does not say its size: {made}')
        if not all(str(made.get(part)).startswith('vm/') for part in ('manifest', 'data')):
            raise RuntimeError(f'the snapshot for {size} lies outside vm/')
        held = machine.hold(size, {part: driver.address(made[part]) for part in ('manifest', 'data')})
        sizes[size] = {'tag': made['tag'], 'held': held, 'cores': made['cores'], 'memory_mb': made['memory_mb']}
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

    On every boot, before the first command, and not only in a test: the firewall, fcvm and the image each change alone."""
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
        raise RuntimeError('a guest reached what it must not, or the probe did not run: taking nothing')


def main():
    config = json.loads(os.environ['PACKING_CONFIG'])
    driver = packing_driver.Aws(config['key'], **config['driver']).open()
    settings = config.get('settings') or {}
    machine = Machine()
    with open('/proc/cpuinfo') as f:
        snapshots = fetch_snapshots(driver, machine, config['latest'], processor(f.read()))
    prove_isolation(machine, next(iter(snapshots.values())), config['addresses'], config['forbidden'], driver.ask)
    log(f"{config['host']} ready with {snapshots}")
    Host(config['host'], driver, machine, snapshots, settings).serve()


if __name__ == '__main__':
    sys.exit(main())
