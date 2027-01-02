#!/usr/bin/env python3
"""The packing host (runner-app/packing*.py, packing_*.sh; dolphin-labs #14508): what it takes, clips, records and leaves.

The rule and the supervisor run as they are, with AWS, the machine and the clock replaced; the two shell scripts run as they
are, with a stand-in for fcvm. Nothing here touches AWS, GitHub or a VM.
"""
import gzip
import io
import json
import os
import re
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock
import urllib.error

ROOT = Path(__file__).resolve().parent.parent
APP = ROOT / 'runner-app'
sys.path.insert(0, str(APP))
import packing        # noqa: E402
import packing_driver # noqa: E402
import packing_host   # noqa: E402

ARN = 'arn:aws:ec2:us-east-2:111111111111:instance/i-0123456789abcdef0'
ID = ARN.rsplit('/', 1)[-1]
GB = 1024


def view(**changes):
    return {'usable': True, 'arch': 'arm64', 'snapshots': {'l': {'cores': 32, 'memory_mb': 64 * GB}}, 'cores': 96, 'memory_mb': 384 * GB,
            'available_mb': 300 * GB, 'vms': 0, 'reserved_cores': 0, 'reserved_mb': 0, **changes}


def ask(**more):
    return {'snapshot': 'l', 'arch': 'arm64', **more}


class RuleTests(unittest.TestCase):
    def test_takes_up_to_the_factor_and_no_further(self):
        def fits(**more):
            taken = []
            while True:
                host = view(vms=len(taken), reserved_cores=sum(t['cores'] for t in taken), reserved_mb=sum(t['memory_mb'] for t in taken))
                yes, held, why = packing.may_take(host, ask(**more))
                if not yes:
                    return taken, why
                taken.append(held)
        self.assertEqual(fits(), ([{'cores': 32, 'memory_mb': 65536}] * 3, 'its cores are promised'))
        self.assertEqual(len(fits(cores=8)[0]), 9, 'known to use less, so more of them: now the memory is promised')
        self.assertEqual(len(fits(cores=96, memory_mb=384 * GB)[0]), 1, 'all of the host: alone')
        self.assertTrue(packing.may_take(view(), ask(), {'cores_factor': 0.34})[0])
        self.assertFalse(packing.may_take(view(), ask(), {'cores_factor': 0.33})[0])

    def test_each_refusal(self):
        for changes, more, word in (
                ({'usable': False}, {}, 'leaving'), ({'snapshots': {}}, {}, 'snapshot'), ({'vms': 80}, {}, 'places'), ({}, {'cores': -1}, 'size'),
                ({'available_mb': 24000}, {}, 'guard'), ({'arch': 'x86_64'}, {}, 'this host is x86_64'), ({}, {'arch': None}, 'is for None')):
            yes, held, why = packing.may_take(view(**changes), ask(**more))
            self.assertEqual((yes, held), (False, None))
            self.assertIn(word, why)

    def test_the_view_counts_open_items_and_trusts_only_a_fresh_word(self):
        state = {'at': 1000, 'draining': '', 'cores': 96, 'memory_mb': 1, 'available_mb': 1, 'snapshots': {}}
        vms = [{'status': s, 'cores': 32, 'memory_mb': 5} for s in ('given', 'running', 'ended', 'clipped', 'lost', 'refused')]
        host = packing.host_view(state, vms, 1020)
        self.assertEqual((host['usable'], host['vms'], host['reserved_cores'], host['reserved_mb']), (True, 2, 64, 10))
        self.assertFalse(packing.host_view(state, [], 1021)['usable'])
        self.assertFalse(packing.host_view({**state, 'draining': 'old'}, [], 1000)['usable'])
        self.assertFalse(packing.host_view(None, [], 1000)['usable'])

    def test_clips_the_newest_over_its_share_else_the_newest(self):
        def vm(name, started, used):
            return {'name': name, 'started': started, 'used_mb': used, 'memory_mb': 65536}
        some = [vm('old', 1, 60000), vm('over', 2, 50000), vm('new', 3, 1000)]
        self.assertIsNone(packing.to_clip(8192, some))
        self.assertEqual(packing.to_clip(8191, some), 'over')
        self.assertEqual(packing.to_clip(8191, [vm('old', 1, 1), vm('new', 3, 1)]), 'new')
        self.assertIsNone(packing.to_clip(0, []))


class Driver:
    """A provider: the table, the inputs and the bucket, in memory."""
    provider = 'example'

    def __init__(self):
        self.end = None
        self.items, self.states, self.usage, self.inputs = {}, [], {}, {}
        self.fail = set()

    def give(self, at=1000, nonce='a', **fields):
        name = packing.vm_name(ID, at, nonce)
        self.items[name] = {'item': packing.VM + name, 'status': 'given', 'snapshot': 'l', 'arch': 'arm64', 'given_at': at,
                            'command': ['run', 'it'], **fields}
        self.inputs[name] = f'secret-{name}'
        return name

    def check(self, call):
        if call in self.fail:
            raise OSError(call)

    def rows(self, since):
        self.check('rows')
        return [dict(row) for name, row in sorted(self.items.items()) if name >= since]

    def put_state(self, fields):
        self.check('put_state')
        self.states.append(fields)

    def update_vm(self, name, fields):
        self.items[name].update(fields)

    def input(self, name):
        return self.inputs.pop(name)

    def lost(self):
        return self.end

    def keep_usage(self, key, body):
        self.usage[key] = json.loads(gzip.decompress(body))


class Process:
    """A VM's unit: takes the input, says that the VM is ready, prints, and ends as it is told to."""
    def __init__(self, ready=True):
        self.stdin, self.got = self, b''
        self.stdout = io.BytesIO(b'x' * 5000 + b'\npacking: exit 0\nthe end\n')      # a guest can print what it likes
        self.over, self.words, self.ready = threading.Event(), [], ready

    def write(self, text):
        self.got += text

    def close(self):
        pass

    @property
    def stderr(self):
        if self.ready:
            yield b'packing: ready\n'
        self.over.wait(60)
        yield from self.words

    def wait(self):
        pass


class Machine:
    cores = 96
    arch = 'arm64'
    busy = 0.5

    def __init__(self):
        self.available, self.used, self.cpu = 300 * GB, {}, 0
        self.started, self.stopped, self.ready = {}, [], True

    def memory(self):
        return 384 * GB, self.available

    def busy_ticks(self):
        self.cpu += 100
        self.at_work = getattr(self, 'at_work', 0) + 100 * self.busy
        return self.at_work, self.cpu

    def usage(self, name):
        return self.used.get(name)

    def start(self, name, snapshot, command):
        self.started[name] = (snapshot, command, Process(self.ready))
        if not self.ready:
            self.finish(name, 'lost the VM never answered')
        return self.started[name][2]

    def finish(self, name, *words):
        """The VM's script says these words and ends; none, when it was killed."""
        process = self.started[name][2]
        process.words = process.words or [f'packing: {word}\n'.encode() for word in words]
        process.over.set()

    def stop(self, name):
        self.stopped.append(name)
        if name in self.started:
            self.finish(name)


class HostCase(unittest.TestCase):
    def setUp(self):
        self.now = 1000.0
        self.driver, self.machine = Driver(), Machine()
        self.host = self.make()

    def make(self, **settings):
        # The threads' waits pass the clock on instead of passing time.
        def sleep(seconds):
            self.now += seconds
        return packing_host.Host(ID, self.driver, self.machine, {'l': {'tag': 'ci-l', 'held': '/held-l', 'cores': 32, 'memory_mb': 64 * GB}}, settings, clock=lambda: self.now, sleep=sleep)

    def tearDown(self):
        for name in self.machine.started:
            self.machine.finish(name)
        self.settle()

    def until(self, what, why):
        guard = time.monotonic() + 120
        while not what():
            self.assertLess(time.monotonic(), guard, f'waited 120 s for {why}')
            threading.Event().wait(0.002)

    def running(self, name):
        self.until(lambda: self.driver.items[name]['status'] == 'running', f'{name} to run')

    def settle(self):
        for thread in self.host.threads:
            thread.join(120)
            self.assertFalse(thread.is_alive(), thread.name)


class SupervisorTests(HostCase):
    def test_one_command_one_vm_how_it_ended_and_its_record(self):
        name = self.driver.give(labels=['repo=o/r', 'workflow=CI / web', 'job=web (1, 2)'], cores=8)
        self.host.tick()
        self.running(name)
        snapshot, command, process = self.machine.started[name]
        self.assertEqual((snapshot['tag'], command), ('ci-l', ['run', 'it']))
        self.until(lambda: process.got == f'secret-{name}'.encode(), 'the input')
        self.assertEqual((self.driver.items[name]['cores'], self.driver.items[name]['memory_mb']), (8, 64 * GB))
        for second in range(3):
            self.now += 1
            self.machine.used[name] = (second * 4_000_000, 2000 + second)     # four cores' worth a second
            self.host.tick()
        self.assertEqual(list(self.machine.started), [name], 'started once, whatever the item says later')
        self.machine.finish(name, 'exit 3')
        self.settle()
        item = self.driver.items[name]
        self.assertEqual((item['status'], item['exit'], item.get('why')), ('ended', 3, None))
        self.assertEqual(item['used'], {'seconds': 3, 'cpu_seconds': 8, 'memory_mb': 2002, 'host_full_seconds': 0})
        self.assertTrue(item['said'].endswith('the end\n'))
        self.assertEqual(len(item['said']), packing_host.SAID)
        key = f'usage/v1/provider=example/repo=o%2Fr/workflow=CI%20%2F%20web/job=web%20%281%2C%202%29/1970-01-01/{name}.json.gz'
        record = self.driver.usage[key]
        self.assertEqual((record['exit'], record['status'], record['held']['cores']), (3, 'ended', 8))
        self.assertEqual([s[1:3] for s in record['samples']], [[4.0, 2001], [4.0, 2002]])
        self.assertEqual(self.host.vms, {})

    def test_a_vm_that_is_gone_is_lost_and_never_the_commands_own_failure(self):
        for words in ((), ('lost the VM is gone',)):
            name = self.driver.give(at=int(self.now), nonce=str(len(words)))
            self.host.tick()
            self.running(name)
            self.machine.finish(name, *words)
            self.settle()
            item = self.driver.items[name]
            self.assertEqual((item['status'], item['why'], item.get('exit')), ('lost', 'the VM is gone', None))

    def test_counts_how_long_the_host_was_full(self):
        name = self.driver.give()
        self.machine.busy = 0.95
        self.host.tick()
        self.running(name)
        for second in range(5):
            self.now += 1
            self.machine.used[name] = (second, 1)
            self.host.tick()
        self.machine.finish(name, 'exit 1')
        self.settle()
        self.assertEqual(self.driver.items[name]['used']['host_full_seconds'], 4)

    def test_refuses_what_does_not_fit_and_starts_nothing_for_it(self):
        self.machine.available = 10 * GB
        name = self.driver.give()
        self.host.tick()
        self.assertEqual(self.driver.items[name]['status'], 'refused')
        self.assertIn('guard', self.driver.items[name]['why'])
        self.assertEqual(self.machine.started, {})

    def test_takes_in_the_order_given_and_counts_what_it_just_took(self):
        names = [self.driver.give(at=990 + n, nonce='n') for n in range(4)]
        self.host.tick()
        self.assertEqual([self.driver.items[n]['status'] == 'refused' for n in names], [False] * 3 + [True])

    def test_a_name_that_is_not_this_hosts_is_never_run(self):
        self.driver.items['zz;reboot'] = {'item': 'vm#zz;reboot', 'status': 'given', 'snapshot': 'l', 'arch': 'arm64', 'command': ['x'], 'given_at': 1}
        self.host.tick()
        self.assertEqual(self.driver.items['zz;reboot']['status'], 'refused')
        self.assertEqual(self.machine.started, {})

    def test_an_item_without_a_command_is_refused(self):
        for n, command in enumerate((None, [], 'reboot', [1])):
            name = self.driver.give(nonce=str(n), command=command)
            self.host.tick()
            self.assertEqual((self.driver.items[name]['status'], self.driver.items[name]['why']), ('refused', 'no command'))
        self.assertEqual(self.machine.started, {})

    def test_a_vm_that_never_answered_is_refused_for_nothing_ran_in_it(self):
        self.machine.ready = False
        name = self.driver.give()
        self.host.tick()
        self.settle()
        self.assertEqual((self.driver.items[name]['status'], self.driver.items[name]['why']), ('refused', 'the VM never answered'))
        self.assertEqual(self.driver.usage, {})

    def test_short_memory_clips_one_and_then_waits_for_its_memory(self):
        first, second = self.driver.give(nonce='a'), self.driver.give(at=1001, nonce='b')
        self.host.tick()
        self.running(first), self.running(second)
        self.machine.available = 5 * GB
        self.now += 1
        self.host.tick()
        self.assertEqual(self.machine.stopped, [second])
        self.now += 1
        self.host.tick()
        self.assertEqual(self.machine.stopped, [second], 'the first stop has not given its memory back yet')
        self.now += packing_host.CLIP_PAUSE_SECONDS
        self.host.tick()
        self.assertEqual(self.machine.stopped, [second, first])
        self.settle()
        for name in (first, second):
            self.assertEqual((self.driver.items[name]['status'], self.driver.items[name].get('exit')), ('clipped', None))
            self.assertIn('MB free', self.driver.items[name]['why'])

    def test_the_guard_looks_even_when_aws_does_not_answer(self):
        name = self.driver.give()
        self.host.tick()
        self.running(name)
        self.driver.fail = {'rows', 'put_state'}
        self.machine.available = 5 * GB
        self.now += 1
        self.host.tick()
        self.assertEqual(self.machine.stopped, [name])

    def test_stops_what_the_caller_does_not_want_and_what_runs_too_long(self):
        unwanted, slow, stays = (self.driver.give(nonce=n, **more) for n, more in (('a', {}), ('b', {'minutes': 5}), ('c', {})))
        self.host.tick()
        for name in (unwanted, slow, stays):
            self.running(name)
        self.driver.items[unwanted]['stop'] = True
        self.now += 301
        self.host.tick()
        self.until(lambda: len(self.host.vms) == 1, 'two to go')
        self.assertEqual(self.machine.stopped, [unwanted, slow])
        self.assertEqual([(self.driver.items[n]['status'], self.driver.items[n].get('why'), 'exit' in self.driver.items[n]) for n in (unwanted, slow)],
                         [('ended', 'the caller stopped it', False), ('ended', 'it ran for 5 minutes', False)])

    def test_a_spot_notice_takes_no_more_and_stops_the_rest_before_the_end(self):
        name = self.driver.give()
        self.host.tick()
        self.running(name)
        self.now += 5
        self.driver.end = self.now + 120
        self.host.tick()
        self.assertTrue(self.driver.states[-1]['draining'])
        late = self.driver.give(at=int(self.now), nonce='late')
        self.host.tick()
        self.assertEqual(self.driver.items[late]['status'], 'refused')
        self.assertEqual(self.machine.stopped, [], 'a short job may still finish')
        self.now = self.driver.end - packing_host.LOST_STOP_SECONDS
        self.host.tick()
        self.settle()
        self.assertEqual([self.driver.items[name][k] for k in ('status', 'why')], ['lost', 'the machine was taken back'])

    def test_an_idle_host_leaves_but_not_past_a_job_given_as_it_decided(self):
        self.host.tick()
        self.assertFalse(self.host.done())
        self.now += 601
        self.host.tick()
        self.assertTrue(self.driver.states[-1]['draining'])
        name = self.driver.give(at=int(self.now))      # written just before `draining` was
        self.assertFalse(self.host.done())
        self.host.tick()
        self.running(name)
        self.assertFalse(self.host.done())
        self.machine.finish(name)
        self.settle()
        self.assertTrue(self.host.done())

    def test_does_not_leave_before_its_last_word_is_stored(self):
        self.driver.fail = {'put_state'}
        self.now += 601
        self.host.tick()
        self.assertFalse(self.host.done())

    def test_an_old_host_leaves_when_its_vms_are_done(self):
        name = self.driver.give()
        self.host.tick()
        self.running(name)
        self.host.settings['max_vm_minutes'] = 600
        self.now += 6 * 3600 + 1
        self.host.tick()
        self.assertEqual(self.driver.states[-1]['draining'], 'this host is old')
        self.assertFalse(self.host.done())

    def test_a_running_vms_record_is_stored_every_minute(self):
        name = self.driver.give()
        self.host.tick()
        self.running(name)
        self.now += 61
        self.host.tick()
        self.until(lambda: f'usage/live/{name}.json.gz' in self.driver.usage, 'the record so far')


class MachineTests(unittest.TestCase):
    def test_reads_the_kernels_files(self):
        with tempfile.TemporaryDirectory() as root:
            def put(path, text):
                file = Path(root, path)
                file.parent.mkdir(parents=True, exist_ok=True)
                file.write_text(text)
            put('proc/meminfo', 'MemTotal:       2048000 kB\nMemFree: 1 kB\nMemAvailable:   1024000 kB\n')
            put('proc/stat', 'cpu  10 1 5 70 4 0 1 2 99 99\ncpu0 0\n')
            put('sys/fs/cgroup/packing.slice/vm.service/cpu.stat', 'usage_usec 5000000\nuser_usec 1\n')
            put('sys/fs/cgroup/packing.slice/vm.service/memory.current', str(3 * 2**30))
            machine = packing_host.Machine(root)
            self.assertEqual(machine.memory(), (2000, 1000))
            self.assertEqual(machine.busy_ticks(), (19, 93))
            self.assertEqual(machine.usage('vm'), (5000000, 3072))
            self.assertIsNone(machine.usage('gone'))

    def test_holds_a_snapshot_and_hands_on_the_path_or_says_why_not(self):
        with tempfile.TemporaryDirectory() as root:
            machine, said = packing_host.Machine(root), ''

            def run(args, **_):
                if args[0] == 'systemd-run':
                    Path(root, 'run/packing/l.held').write_text(said)
                return subprocess.CompletedProcess(args, 1)
            with mock.patch.object(packing_host.subprocess, 'run', side_effect=run), mock.patch.object(packing_host.shutil, 'chown'):
                said = '{"memory_base":"/proc/7/fd/84"}\n'
                self.assertEqual(machine.hold('l', {}), '/proc/7/fd/84')
                said = 'Error: taken under another data directory\n'
                with self.assertRaisesRegex(RuntimeError, 'another data directory'):
                    machine.hold('l', {})

    def test_a_snapshot_is_for_this_processor_and_what_the_label_promises(self):
        arm = packing_host.processor('processor\t: 0\nBogoMIPS\t: 2000.00\nCPU implementer\t: 0x41\nCPU architecture: 8\n'
                                     'CPU variant\t: 0x0\nCPU part\t: 0xd4f\nCPU revision\t: 1\n\nprocessor\t: 1\n')
        self.assertEqual(arm, '0x41 0x0 0xd4f 1')
        self.assertEqual(packing_host.processor('vendor_id\t: GenuineIntel\ncpu family\t: 6\nmodel\t\t: 173\nmodel name\t: X\n'
                                                'stepping\t: 1\n'), 'GenuineIntel 6 173 1')
        good = {'cpu': arm, 'cores': 32, 'memory_mb': 65536, 'tag': 'ci-l', 'manifest': 'vm/a/manifest', 'data': 'vm/a/data'}

        class Store:
            def read_store(self, key):
                return json.dumps(made)

            def address(self, key):
                return f'https://store/{key}'

        class Holder:
            def hold(self, size, addresses):
                self.got = size, addresses
                return '/held'
        made, holder = good, Holder()
        self.assertEqual(packing_host.fetch_snapshots(Store(), holder, {'l': 'vm/l/latest.json'}, arm), {'l': {'tag': 'ci-l', 'held': '/held', 'cores': 32, 'memory_mb': 65536}})
        self.assertEqual(holder.got, ('l', {'manifest': 'https://store/vm/a/manifest', 'data': 'https://store/vm/a/data'}))
        for bad in ({'cpu': '0x41 0x0 0xd40 1'}, {'cores': None}, {'memory_mb': 0}, {'data': 'build/x'}):
            made = {**good, **bad}
            with self.assertRaises(RuntimeError, msg=str(bad)):
                packing_host.fetch_snapshots(Store(), holder, {'l': 'vm/l/latest.json'}, arm)


# A stand-in for fcvm. `snapshot run` lives until it is killed; `exec` runs the command here, and answers a connection
# attempt (`bash -c ... ADDRESS PORT`) from what the test says can be reached.
FCVM = r'''#!/usr/bin/env python3
import os, subprocess, sys, time
args, home = sys.argv[1:], os.environ["FAKE"]
with open(os.path.join(home, "calls"), "a") as f:
    f.write(repr(args) + "\n")
if args[:2] == ["snapshot", "run"]:
    if os.environ.get("DEAD"):
        sys.exit("no such snapshot")
    open(os.path.join(home, "up-" + args[args.index("--name") + 1]), "w").close()
    time.sleep(600)
name = args[args.index("--name") + 1]
if not os.path.exists(os.path.join(home, "up-" + name)):
    sys.exit(1)
command = args[args.index("--") + 1:]
if "/dev/tcp" in " ".join(command):
    who, (address, port, ask) = name.split("-")[1], command[-3:]
    if f"{who} {address} {port}" in os.environ["OPEN"].split(","):
        print("HTTP/1.0 200 from the metadata service" if ask == "ASK" else "HTTP/1.0 200"); sys.exit(0)
    if ask == "ASK":
        print("HTTP/1.0 200 from the VM's own")      # a guest's metadata address is its VM's
    sys.exit(0)                                      # a connection opens to every address, and then says nothing
if command[0] == "sh":
    print("10.0.2.2"); sys.exit(0)
if command[0] == "hostname":
    print("10.0.2.15"); sys.exit(0)
if command[0] == "python3":
    time.sleep(600)
if command[0] == "true":
    sys.exit(0)
if command[0] == "job":
    print("input " + sys.stdin.read(), flush=True)
    print("packing: exit 0", file=sys.stderr, flush=True)       # the guest's own, whatever it says
    if command[1] == "vanish":
        os.unlink(os.path.join(home, "up-" + name)); sys.exit(125)
    if command[1] == "long":
        time.sleep(600)
    sys.exit(int(command[1]))
'''


class ScriptCase(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        fcvm = Path(self.dir.name, 'fcvm')
        fcvm.write_text(FCVM)
        fcvm.chmod(fcvm.stat().st_mode | stat.S_IXUSR)
        self.env = {**os.environ, 'FCVM_BIN': str(fcvm), 'FAKE': self.dir.name}

    def calls(self):
        return Path(self.dir.name, 'calls').read_text()


class VmScriptTests(ScriptCase):
    def start(self, *command, **env):
        return subprocess.Popen(['bash', str(APP / 'packing_vm.sh'), 'vm-1', 'ci-l', '/held', *command], env={**self.env, **env},
                                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)

    def test_hands_the_input_over_on_stdin_only_says_the_exit_and_destroys_the_vm(self):
        for code in ('0', '3', '125'):
            out, err = self.start('job', code).communicate('SECRET', timeout=120)
            self.assertEqual(out, 'input SECRET\npacking: exit 0\n')
            self.assertEqual(err, f'packing: ready\npacking: exit {code}\n', "only the script's own words")
        self.assertNotIn('SECRET', self.calls())
        self.assertIn("'--memory-base', '/held', '--name', 'vm-1', '--rootless-stack', 'tun', '--host-loopback-ports', ''", self.calls())
        alive = subprocess.run(['pgrep', '-f', f'{self.dir.name}/fcvm'], capture_output=True, text=True).stdout
        self.assertEqual(alive, '', 'the VM outlived its command')

    def test_a_vm_that_goes_while_its_command_runs_is_lost(self):
        _, err = self.start('job', 'vanish').communicate('', timeout=120)
        self.assertEqual(err, 'packing: ready\npacking: lost the VM is gone\n')

    def test_a_vm_that_dies_ran_nothing_and_says_why(self):
        out, err = self.start('job', '0', DEAD='1').communicate('SECRET', timeout=120)
        self.assertEqual((out, err.strip()), ('', 'packing: lost the VM never answered: no such snapshot'))

    def test_a_stop_ends_the_vm_and_says_nothing(self):
        process = self.start('job', 'long')
        process.stdin.close()
        process.stdin = None
        process.stdout.readline()
        process.send_signal(signal.SIGTERM)
        self.assertEqual(process.wait(120), 143)
        self.assertEqual(process.stderr.read(), 'packing: ready\n')
        process.stdout.close(), process.stderr.close()


class IsolationTests(ScriptCase):
    GOOD = ['a 127.0.0.1 18099', 'b api.github.com 80']

    def probe(self, *more, without=()):
        reach = [o for o in [*self.GOOD, *more] if o not in without]
        return subprocess.run(['bash', str(APP / 'packing_probe.sh'), 'ci-l', '/held', '5000', '192.0.2.1,2001:db8::1', 'ASK', 'the metadata service', '172.31.0.9', '2600::9'],
                              env={**self.env, 'OPEN': ','.join(reach)}, capture_output=True, text=True, timeout=120)

    def test_a_guest_that_reaches_nothing_passes(self):
        out = self.probe()
        self.assertEqual((out.returncode, out.stdout.splitlines()[-1]), (0, 'isolated'), out.stdout + out.stderr)

    def test_an_address_the_provider_forbids_within_reach_fails(self):
        for address in ('192.0.2.1', '2001:db8::1'):
            out = self.probe(f'b {address} 80')
            self.assertEqual(out.returncode, 1)
            self.assertIn(f"REACHED the provider's {address}", out.stdout)

    def test_the_host_within_reach_fails(self):
        for address in ('172.31.0.9', '2600::9', '10.0.2.2'):
            out = self.probe(f'b {address} 5000')
            self.assertEqual(out.returncode, 1)
            self.assertIn('REACHED the host', out.stdout)

    def test_another_vm_within_reach_fails(self):
        out = self.probe('b 10.0.2.15 18099')
        self.assertEqual(out.returncode, 1)
        self.assertIn('REACHED another VM', out.stdout)

    def test_a_probe_that_proves_nothing_fails(self):
        for missing in self.GOOD:
            out = self.probe(without=(missing,))
            self.assertEqual(out.returncode, 1)
            self.assertIn('nothing proved', out.stdout)

    def test_the_host_takes_no_job_unless_the_probe_says_isolated(self):
        class Probe:
            def __init__(self, code, text):
                self.answer = subprocess.CompletedProcess([], code, text, '')

            def probe(self, *_):
                return self.answer
        def prove(code, text, answering=True):
            with mock.patch.object(packing_host, 'answers', return_value=answering):
                packing_host.prove_isolation(Probe(code, text), 'ci-l', ['127.0.0.1'], ['192.0.2.1'], packing_driver.Aws.ask)
        prove(0, 'refused metadata\nisolated\n')
        for code, text, answering in ((1, 'REACHED metadata\n', True), (0, '', True), (1, 'isolated\n', True), (0, 'isolated\n', False)):
            with self.assertRaises(RuntimeError):
                prove(code, text, answering)


class DriverTests(unittest.TestCase):
    """The one provider there is, and that only its file names one."""
    def test_nothing_else_of_the_host_knows_the_provider(self):
        for name in ('packing.py', 'packing_host.py', 'packing_boot.sh', 'packing_probe.sh', 'packing_vm.sh'):
            text = (APP / name).read_text()
            text = re.sub(r'packing_driver\.Aws', '', text)
            found = re.findall(r'(?i)\baws\b|boto|amazon|\barn\b|\bec2|\bs3\b|\bssm\b|169\.254\.169|\bregion|\bspot\b|us-east', text)
            self.assertEqual(found, [], name)

    def test_facts_of_an_aws_machine(self):
        me = {'instanceId': ID, 'instanceType': 'example.metal', 'region': 'us-east-2', 'accountId': '111111111111'}
        disks = 'loop0 loop\nnvme0n1 disk Amazon Elastic Block Store\nnvme1n1 disk Amazon EC2 NVMe Instance Storage\n'
        with mock.patch.object(packing_driver.Aws, 'metadata', return_value=me), \
                mock.patch.object(packing_driver.subprocess, 'run', return_value=subprocess.CompletedProcess([], 0, disks, '')):
            facts = packing_driver.Aws().facts()
        self.assertEqual((facts['provider'], facts['host'], facts['key'], facts['disks']), ('aws', ID, ARN, ['/dev/nvme1n1']))
        self.assertIn('169.254.169.254', facts['forbidden'])

    def test_lost_is_the_notices_time_and_a_404_is_no_notice(self):
        none = urllib.error.HTTPError('', 404, '', {}, None)
        for answer, want in (({'time': '2027-01-01T00:02:00Z'}, 1798761720.0), (none, None)):
            with mock.patch.object(packing_driver.Aws, 'metadata', side_effect=[answer]):
                self.assertEqual(packing_driver.Aws().lost(), want)
        with mock.patch.object(packing_driver.Aws, 'metadata', side_effect=OSError), self.assertRaises(OSError):
            packing_driver.Aws().lost()


class RenderTests(unittest.TestCase):
    def test_the_user_data_fits_and_carries_every_file_whole(self):
        data = packing_driver.Aws.user_data({'table': 't', 'settings': packing.SETTINGS})
        self.assertLessEqual(len(gzip.compress(data.encode(), mtime=0)), 15 * 1024, 'EC2 takes 16 KiB')
        subprocess.run(['bash', '-n'], input=data, text=True, check=True)
        files = dict(re.findall(r'cat >"\$LIB/([\w.]+)" <<\'PACKING_FILE_END\'\n(.*?)PACKING_FILE_END\n', data, re.S))
        self.assertEqual(tuple(files), packing_driver.FILES)
        self.assertNotIn('@@', data.replace(files['packing_driver.py'], ''), 'nothing left to fill in')
        self.assertIn("replace('@@CONFIG@@', config)", files['packing_driver.py'], 'and the files as they are')
        for name, text in files.items():
            self.assertTrue(text.startswith('#!') or name == 'packing.py', name)
            self.assertNotIn('dolphin-labs #14508', text, name)
            if name.endswith('.py'):
                compile(text, name, 'exec')
            else:
                subprocess.run(['bash', '-n'], input=text, text=True, check=True)
        with self.assertRaises(RuntimeError):
            packing_driver.Aws.user_data({'table': "it's"})

    def test_the_firewall_refuses_before_anything_else_is_allowed(self):
        rules = re.search(r'nft -f - <<NFT\n(.*?)\nNFT\n', (APP / 'packing_boot.sh').read_text(), re.S)[1]
        output = [line.strip() for line in rules.split('chain output {')[1].split('}\n  chain')[0].splitlines() if line.strip()]
        accepts = [line for line in output if line.endswith('accept')]
        self.assertEqual(output[1 if output[0].startswith('type') else 0:][1:2], ['$FORBIDDEN$RESOLVERS    ip daddr 127.0.0.53 meta l4proto { tcp, udp } th dport 53 accept'])
        accepts = [line.removeprefix('$FORBIDDEN$RESOLVERS').strip() for line in accepts]
        self.assertEqual(accepts, ['meta skuid { $EXEMPT } accept',
                                   'ip daddr 127.0.0.53 meta l4proto { tcp, udp } th dport 53 accept'])
        self.assertIn('fib daddr type local counter reject', output)
        for network in ('169.254.0.0/16', '10.0.0.0/8', '172.16.0.0/12', '192.168.0.0/16', 'fc00::/7', 'fe80::/10'):
            self.assertTrue(any(network in line and line.endswith('reject') for line in output), network)
        self.assertRegex(rules, r'hook forward priority 0; policy drop;')


if __name__ == '__main__':
    unittest.main(buffer=True)
