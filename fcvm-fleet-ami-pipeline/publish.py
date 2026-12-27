"""Promote one independently validated image pair under Terraform's exact lock.

Factory publication requires a successful fixed-project CodeBuild event.
Reviewed, configuration-pinned transitions use the same image transaction.
Every new template version differs solely in ImageId.

The renders track (RENDERS_JSON in the bundle) publishes pages mode's arm64 host image from its
own project's builds to its own pointer and templates (the renders host's and the Starts host's,
which boots the same image), under the same lock and transaction, and retires and retains only its
own images; the pair's publication never reads or writes any of it.
"""
import base64
import copy
from contextlib import contextmanager, nullcontext
import datetime
import hashlib
import http.client
import json
import os
import re
import time
import uuid


SHA = re.compile(r"[0-9a-f]{40}\Z")
DIGEST = re.compile(r"[0-9a-f]{64}\Z")
IMAGE = re.compile(r"ami-[0-9a-f]{17}\Z")
COPY_REGION = re.compile(r"us-(east|west)-[12]\Z")
# What release_copies() and replicate() write as a copy's description.
COPY_DESCRIPTION = re.compile(r"copy of (ami-[0-9a-f]{17}) from (us-(?:east|west)-[12])\Z")
COPY_RETRY_SUFFIX = re.compile(r"-copy-[23]\Z")
COPY_ATTEMPTS = 3
FACTORY_NAME = re.compile(r"fcvm-factory-[0-9a-f]{24}-(host|tile)\Z")
HANDMADE_NAME = re.compile(r"fcvm-fleet-(host|tile)-x86_64-[A-Za-z0-9._-]{1,100}\Z")
HANDMADE_DAYS = 14
# Longer than a publication's 24-hour lease (dispatch.py PUBLICATION_SECONDS).
RETAIN_MIN_DAYS = 2
RETAIN_LIMIT = 16
COPY_SNAPSHOT_TAG = "FleetPublisherCopy"
# A published image's name: the factory's (dispatch.py seal) or a hand-built one's (build-ami.sh).
NAME = {kind: re.compile(r"(fcvm-factory-[0-9a-f]{24}-" + kind + r"|fcvm-fleet-" + kind + r"-x86_64-[0-9a-f]{8}-[0-9]{12})\Z")
        for kind in ("host", "tile")}
SLOTS = {"host-build", "tile-build", "host-verify", "tile-verify"}
# The renders track (dispatch.py RENDERS_SLOTS, RENDERS_TYPES; ejc3/fcvm fleet/ami/pipeline.py run_renders).
RENDERS_SLOTS = {"renders-build", "renders-verify"}
RENDERS_TYPE = "m8gd.metal-24xl"
# The host classes that boot the renders image, by template kind: each one's Purpose and instance type (fcvm-fleet.tf).
RENDERS_CLASSES = {"renders": ("fcvm-fleet-renders", RENDERS_TYPE), "starts": ("fcvm-fleet-starts", "c9gd.metal-48xl")}
RENDERS_NAME = re.compile(r"fcvm-factory-[0-9a-f]{24}-renders\Z")
# The build record's fields (ejc3/fcvm fleet/ami/renders/host-check.py RECORD_FIELDS, RELEASE).
RENDERS_RECORD = {"fcvm_commit", "kitesurf_commit", "bundle_sha256", "kernel_release", "boot_params", "hugepages"}
KERNEL_RELEASE = re.compile(r"[0-9]+\.[0-9]+(\.[0-9]+)?-fcvm-[0-9a-f]{12}\Z")
UUID = re.compile(r"[0-9a-f-]{36}\Z")
ARCHIVES = {f"part-{index:02d}.tar.zst" for index in range(16)} | {"dirs.tar.zst"}
STORE_FILES = ARCHIVES | {"parts", "sha256.json"}
EXECUTION_TIMEOUT_MINUTES = (240, 360)


class Refused(Exception):
    pass


class Busy(RuntimeError):
    """Terraform's backend lock is held by someone else (an apply, a plan, another release): nothing ran."""


# Lambda stops a function after at most 900 seconds, so an image publisher's lock older than that (plus a minute for
# clock skew) has no running publication behind it: publication_lock kept it for administrator reconciliation, or a
# timeout or a lost put_item response left it behind. Asking again cannot clear it.
ORPHANED_PUBLISHER_LOCK_SECONDS = 900 + 60


def need(value, message):
    if not value:
        raise Refused(message)


def production_image_ids(release, compute):
    """Both collectors must have a complete production pin before they can deregister anything."""
    need(isinstance(release, dict) and release.get("version") == 1 and type(release.get("generation")) is int
         and release["generation"] >= 0 and "previous" in release, "invalid production release; preserving images")
    previous = release["previous"]
    need(isinstance(previous, dict) or (release["generation"] == 0 and previous is None),
         "production rollback release is missing; preserving images")
    ids = {}
    for manifest in ([release, previous] if previous is not None else [release]):
        for kind in ("host_amis", "tile_amis"):
            catalog = manifest.get(kind)
            need(isinstance(catalog, dict) and isinstance(catalog.get(compute), dict)
                 and "x86_64" in catalog[compute], "production image catalog is incomplete; preserving images")
            for region, arches in catalog.items():
                need(isinstance(arches, dict) and arches and all(isinstance(i, str) and IMAGE.fullmatch(i)
                     for i in arches.values()), "invalid production AMI reference; preserving images")
                ids.setdefault(region, set()).update(arches.values())
    return ids


def production_renders_images(release):
    """The image ids production's renders pointer pins: its release's and the previous one's, in every region they
    name. An empty pointer (generation 0) pins none; one that does not say what prod runs refuses."""
    ids = set()
    for bundle in (release, release.get("previous") if isinstance(release, dict) else None):
        if isinstance(bundle, dict) and bundle.get("generation") == 0 and bundle.get("renders_amis") == {}:
            return ids
        catalog = bundle.get("renders_amis") if isinstance(bundle, dict) else None
        need(isinstance(catalog, dict) and catalog and bundle.get("version") == 1 and bundle.get("track") == "renders"
             and type(bundle.get("generation")) is int and all(isinstance(arches, dict) and arches for arches in catalog.values())
             and all(isinstance(image, str) and IMAGE.fullmatch(image) for arches in catalog.values() for image in arches.values()),
             "the production renders release does not say what it runs; preserving images")
        ids.update(image for arches in catalog.values() for image in arches.values())
    return ids


def renders_templates(value, region, taken):
    """Whether `value` is a stack's renders templates in `region`: none, the renders class's, or that and the Starts
    class's after it, and none of `taken`."""
    return (isinstance(value, list)
            and all(isinstance(t, dict) and set(t) == {"region", "id", "kind", "arch"} and t["arch"] == "arm64"
                    and t["region"] == region and re.fullmatch(r"lt-[0-9a-f]{17}", str(t["id"])) for t in value)
            and [t["kind"] for t in value] == list(RENDERS_CLASSES)[:len(value)]
            and len({t["id"] for t in value}) == len(value) and not {t["id"] for t in value} & taken)


def execution_lease_seconds(build):
    minutes = build.get("timeoutInMinutes")
    need(type(minutes) is int and minutes in EXECUTION_TIMEOUT_MINUTES,
         "CodeBuild execution lease is missing or unsupported")
    return minutes * 60


def encoded(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"))


def digest(value):
    return hashlib.sha256(value.encode()).hexdigest()


def without_image(value):
    return {key: item for key, item in value.items() if key != "ImageId"}


def copy_snapshot_tags():
    return [{"ResourceType": "snapshot", "Tags": [{"Key": COPY_SNAPSHOT_TAG, "Value": "true"}]}]


def canonical_image_name(name):
    return COPY_RETRY_SUFFIX.sub("", name)


def copy_sdk_status():
    """Check the managed runtime's SDK model without constructing any AWS client."""
    from botocore.session import get_session
    ec2 = get_session().get_service_model("ec2")
    tags = ec2.operation_model("CopyImage").input_shape.members.get("TagSpecifications")
    image = ec2.operation_model("DescribeImages").output_shape.members["Images"].member
    missing = ["DescribeImages." + field for field in ("SourceImageId", "SourceImageRegion") if field not in image.members]
    if not tags or "snapshot" not in tags.member.members["ResourceType"].enum:
        missing.append("CopyImage.TagSpecifications[snapshot]")
    return {"status": "incompatible", "missing": missing} if missing else {"status": "ready"}


# The publisher's bulky fixed configuration ships in its code bundle (Terraform writes it),
# not in the Lambda environment, which is limited to 4 KB.
BUNDLED_CONFIG = os.path.join(os.path.dirname(os.path.abspath(__file__)), "publisher-config.json")
BUNDLED_KEYS = {"TEMPLATES_JSON", "SEED_RELEASE_JSON", "PHONE_AMI_JSON", "RENDERER_AMI_JSON",
                "POTATO_AMI_JSON", "HOST_FIX_AMI_JSON", "PROD_RELEASE_PARAMETER", "RENDERS_JSON"}


def bundled_config(path):
    if not os.path.exists(path):
        return {}
    with open(path) as handle:
        value = json.load(handle)
    need(isinstance(value, dict) and set(value) <= BUNDLED_KEYS
         and all(isinstance(item, str) for item in value.values()), "bundled configuration is outside its fixed scope")
    return value


class Publisher:
    def __init__(self, env=None, clients=None, clock=time.time, sleep=time.sleep, config=None):
        given = dict(os.environ if env is None else env)
        bundled = bundled_config(BUNDLED_CONFIG if config is None else config)
        need(not set(bundled) & set(given), "a value is both bundled and in the environment")
        self.env = {**bundled, **given}
        self.clients = clients or {}
        self.clock = clock
        self.sleep = sleep
        # Regions that receive a copy of every published pair: the stack's other GPU host
        # regions and work kept off the compute region's quotas (agents' GPU boxes). Never the
        # compute region itself. Comma-separated, not JSON: the environment is close to Lambda's
        # 4 KB limit.
        self.copy_regions = self.env["COPY_REGIONS"].split(",") if self.env["COPY_REGIONS"] else []
        need(len(set(self.copy_regions)) == len(self.copy_regions)
             and all(COPY_REGION.fullmatch(region) for region in self.copy_regions)
             and self.env["COMPUTE_REGION"] not in self.copy_regions, "image copy configuration is outside its fixed scope")
        configured = json.loads(self.env["TEMPLATES_JSON"])
        need(isinstance(configured, list) and all(isinstance(t, dict) for t in configured),
             "template configuration is outside the fixed image-pair scope")
        # The release's four templates, all in the compute region. Everything else here (the
        # transaction, the gate, retirement, the reviewed transitions) acts on these only.
        self.templates = [t for t in configured if t.get("region") == self.env["COMPUTE_REGION"]]
        # The host template of each other region the stack's GPU hosts may run in: it boots that
        # region's copy of the released host, and follow_copies moves it after every replication.
        self.copy_templates = [t for t in configured if t.get("region") != self.env["COMPUTE_REGION"]]
        need(len(self.templates) == 4 and len({t["id"] for t in self.templates}) == 4,
             "exactly four distinct configured templates are required")
        need(all(set(t) == {"region", "id", "kind", "arch"}
                 and t["region"] == self.env["COMPUTE_REGION"] and t["arch"] == "x86_64"
                 and re.fullmatch(r"lt-[0-9a-f]{17}", t["id"])
                 and t["kind"] in {"host", "tile"} for t in self.templates)
             and sum(t["kind"] == "host" for t in self.templates) == 1,
             "template configuration is outside the fixed image-pair scope")
        need(all(set(t) == {"region", "id", "kind", "arch"}
                 and t["region"] in self.copy_regions and t["kind"] == "host" and t["arch"] == "x86_64"
                 and re.fullmatch(r"lt-[0-9a-f]{17}", str(t["id"])) for t in self.copy_templates)
             and len({t["region"] for t in self.copy_templates}) == len(self.copy_templates)
             and not {t["id"] for t in self.copy_templates} & {t["id"] for t in self.templates},
             "copy-region template configuration is outside the fixed host-copy scope")
        self.copies_parameter = self.env["RELEASE_PARAMETER"] + "-copies"
        # Where the factory builds and verifies candidates. The release (the launch templates) is in
        # COMPUTE_REGION; a candidate built elsewhere is copied there before it is promoted.
        self.build_region = self.env["BUILD_REGION"]
        need(COPY_REGION.fullmatch(self.build_region), "image build region is outside its fixed scope")
        try:
            self.renders = self.renders_config(self.env.get("RENDERS_JSON"))
        except (Refused, ValueError, TypeError) as error:
            # A bad renders configuration turns the renders publication off; the pair's runs as without it.
            self.renders = None
            print(json.dumps({"renders_track_error": "configuration", "message": str(error) if isinstance(error, Refused) else type(error).__name__}))
        self.build_id = None
        self.lock_info = None
        self.transaction = None
        self.committed = False
        self.recovery_failed = False

    def renders_config(self, raw):
        """The renders track: whether it is on, its project, its builders' instance profile, its pointer and
        its templates, each in the compute region: none until the renders host class exists, then that class's,
        then the Starts class's beside it. Absent, the publisher has no renders track."""
        if not raw:
            return None
        value = json.loads(raw)
        need(isinstance(value, dict) and set(value) == {"enabled", "project", "builder_profile", "release_parameter", "templates"}
             and type(value["enabled"]) is bool
             and isinstance(value["builder_profile"], str) and value["builder_profile"].startswith("arn:aws:iam::")
             and value["builder_profile"] != self.env["BUILDER_PROFILE"]
             and isinstance(value["project"], str) and re.fullmatch(r"[A-Za-z0-9_-]{1,100}", value["project"])
             and value["project"] != self.env["PROJECT_NAME"]
             and isinstance(value["release_parameter"], str) and value["release_parameter"].startswith("/")
             and value["release_parameter"] != self.env["RELEASE_PARAMETER"]
             and renders_templates(value["templates"], self.env["COMPUTE_REGION"], {t["id"] for t in self.templates + self.copy_templates}),
             "renders track configuration is outside its fixed scope")
        return value

    def request(self, source, input_sha):
        name = self.env["STATE_PREFIX"] + "/requests/" + input_sha
        value = self.load(name)
        need(value.get("request_id") == input_sha and value.get("input_sha256") == input_sha
             and value.get("source_sha") == source and value.get("build_id") == self.build_id
             and value.get("priority") in {"normal", "critical"}, "accepted request provenance changed")
        return name, value

    def current_request(self, source, input_sha):
        need(self.load(self.env["STATE_PREFIX"] + "/control").get("active") == self.build_id,
             "a superseded build cannot publish")
        _, request = self.request(source, input_sha)
        need(request.get("status") not in {"superseded", "failed"}, "a superseded build cannot publish")

    def reviewed_pair(self, config, *, host_only=False):
        need(set(config) == {"source_sha", "images", "expected"}
             and SHA.fullmatch(config["source_sha"]), "invalid reviewed image configuration")
        expected = config["expected"]
        need(set(expected) == {"version", "generation", "source_sha", "build_id", "guard_sha256",
                              "host_amis", "tile_amis", "versions", "previous"}
             and expected["version"] == 1 and type(expected["generation"]) is int
             and expected["guard_sha256"] == self.env["GUARD_SHA256"]
             and set(config["images"]) == {"host", "tile"}, "invalid reviewed release predecessor")
        images = []
        for kind in ("host", "tile"):
            maps = expected[kind + "_amis"]
            need(set(maps) == {self.env["COMPUTE_REGION"]}
                 and set(maps[self.env["COMPUTE_REGION"]]) == {"x86_64"}, "unexpected reviewed release topology")
            images.extend([config["images"][kind], maps[self.env["COMPUTE_REGION"]]["x86_64"]])
        need(len(set(images)) == (3 if host_only else 4) and (not host_only or images[2] == images[3])
             and all(IMAGE.fullmatch(item) for item in images), "invalid reviewed image identities")
        return config

    def reviewed_seed(self):
        config = self.reviewed_pair(json.loads(self.env["SEED_RELEASE_JSON"]))
        expected = config["expected"]
        need(expected["generation"] == 0 and expected["source_sha"] == expected["build_id"] == ""
             and expected["versions"] == {} and expected["previous"] is None,
             "reviewed transition is not an initial seed")
        return config

    def reviewed_phone_release(self):
        config = self.reviewed_pair(json.loads(self.env["PHONE_AMI_JSON"]))
        seed = self.reviewed_seed()
        expected = config["expected"]
        need(expected["generation"] == 1 and expected["source_sha"] == seed["source_sha"] != config["source_sha"]
             and expected["build_id"] == "reviewed-seed:" + digest(encoded(seed))
             and expected["previous"] == {k: v for k, v in seed["expected"].items() if k != "previous"}
             and all(expected[kind + "_amis"] == {self.env["COMPUTE_REGION"]: {"x86_64": image}}
                     for kind, image in seed["images"].items())
             and set(expected["versions"]) == {t["region"] + "/" + t["id"] for t in self.templates}
             and all(type(v) is int and v > 0 for v in expected["versions"].values()),
             "reviewed phone transition must follow the exact seed publication")
        return config

    def reviewed_renderer_release(self):
        config = json.loads(self.env["RENDERER_AMI_JSON"])
        need(set(config) == {"source_sha", "images", "versions"}, "invalid reviewed renderer configuration")
        phone = self.reviewed_phone_release()
        versions = config.pop("versions")
        need(phone["source_sha"] != config["source_sha"]
             and set(versions) == {t["region"] + "/" + t["id"] for t in self.templates}
             and all(type(v) is int and v > 0 for v in versions.values()),
             "reviewed renderer transition must follow the exact phone publication")
        config["expected"] = {
            "version": 1, "generation": 2, "source_sha": phone["source_sha"],
            "build_id": "reviewed-phone-release:" + digest(encoded(phone)),
            "guard_sha256": self.env["GUARD_SHA256"], "versions": versions,
            "previous": {k: v for k, v in phone["expected"].items() if k != "previous"},
            **{kind + "_amis": {self.env["COMPUTE_REGION"]: {"x86_64": image}}
               for kind, image in phone["images"].items()},
        }
        return self.reviewed_pair(config)

    def reviewed_potato_release(self):
        config = json.loads(self.env["POTATO_AMI_JSON"])
        need(set(config) == {"source_sha", "tile_source_sha", "images", "versions"},
             "invalid reviewed potato configuration")
        renderer = self.reviewed_renderer_release()
        versions, tile_source = config.pop("versions"), config.pop("tile_source_sha")
        need(renderer["source_sha"] != config["source_sha"]
             and SHA.fullmatch(tile_source) and tile_source != config["source_sha"]
             and isinstance(versions, dict)
             and set(versions) == {t["region"] + "/" + t["id"] for t in self.templates}
             and all(type(v) is int and v > 0 for v in versions.values()),
             "reviewed potato transition must follow the exact renderer publication")
        config["expected"] = {
            "version": 1, "generation": 3, "source_sha": renderer["source_sha"],
            "build_id": "reviewed-renderer-release:" + digest(encoded(renderer)),
            "guard_sha256": self.env["GUARD_SHA256"], "versions": versions,
            "previous": {k: v for k, v in renderer["expected"].items() if k != "previous"},
            **{kind + "_amis": {self.env["COMPUTE_REGION"]: {"x86_64": image}}
               for kind, image in renderer["images"].items()},
        }
        return self.reviewed_pair(config), tile_source

    def reviewed_potato_host_fix(self):
        fixed = json.loads(self.env["HOST_FIX_AMI_JSON"])
        need(set(fixed) == {"source_sha", "host_image", "versions"}, "invalid reviewed host fix configuration")
        potato, tile_source = self.reviewed_potato_release()
        versions = fixed["versions"]
        need(fixed["source_sha"] not in {potato["source_sha"], tile_source}
             and isinstance(versions, dict) and set(versions) == set(potato["expected"]["versions"])
             and all(type(v) is int and v > 0 for v in versions.values()),
             "reviewed host fix must follow the exact potato publication")
        return self.reviewed_pair({
            "source_sha": fixed["source_sha"],
            "images": {"host": fixed["host_image"], "tile": potato["images"]["tile"]},
            "expected": {
                "version": 1, "generation": 4, "source_sha": potato["source_sha"],
                "build_id": "reviewed-potato-release:" + digest(encoded({**potato, "tile_source_sha": tile_source})),
                "guard_sha256": self.env["GUARD_SHA256"], "versions": versions,
                "previous": {k: v for k, v in potato["expected"].items() if k != "previous"},
                **{kind + "_amis": {self.env["COMPUTE_REGION"]: {"x86_64": image}}
                   for kind, image in potato["images"].items()},
            },
        }, host_only=True)

    def reviewed_stride_release(self):
        # The reviewed #805 pair and observed generation-five host version are
        # fixed here so this transition needs no more Lambda environment space.
        prior = self.reviewed_potato_host_fix()
        host = next(t for t in self.templates if t["kind"] == "host")
        host_key = host["region"] + "/" + host["id"]
        return self.reviewed_pair({
            "source_sha": "92a26793a818b142e71ba7d96b014d033f014562",
            "images": {"host": "ami-09ac99f69700ec306", "tile": "ami-094ca9c62a284a389"},
            "expected": {
                "version": 1, "generation": 5, "source_sha": prior["source_sha"],
                "build_id": "reviewed-potato-host-fix:" + digest(encoded(prior)),
                "guard_sha256": self.env["GUARD_SHA256"],
                "versions": {**prior["expected"]["versions"], host_key: 21},
                "previous": {k: v for k, v in prior["expected"].items() if k != "previous"},
                **{kind + "_amis": {self.env["COMPUTE_REGION"]: {"x86_64": image}}
                   for kind, image in prior["images"].items()},
            },
        })

    def reviewed_retake_host_release(self):
        stride = self.reviewed_stride_release()
        host = next(t for t in self.templates if t["kind"] == "host")
        host_key = host["region"] + "/" + host["id"]
        # The generation-six receipt selected the next version on each tile
        # and version 23 on the host, after Terraform prepared version 22.
        versions = {key: number + 1 for key, number in stride["expected"]["versions"].items()}
        versions[host_key] = 23
        return self.reviewed_pair({
            "source_sha": "343b2287636d07b1726ab7a2d431c9a1ec854a67",
            "images": {"host": "ami-05923927f810a2ce9", "tile": stride["images"]["tile"]},
            "expected": {
                "version": 1, "generation": 6, "source_sha": stride["source_sha"],
                "build_id": "reviewed-stride-release:" + digest(encoded(stride)),
                "guard_sha256": self.env["GUARD_SHA256"], "versions": versions,
                "previous": {k: v for k, v in stride["expected"].items() if k != "previous"},
                **{kind + "_amis": {self.env["COMPUTE_REGION"]: {"x86_64": image}}
                   for kind, image in stride["images"].items()},
            },
        }, host_only=True)

    def reviewed_held_stamp_host_release(self):
        retake = self.reviewed_retake_host_release()
        host = next(t for t in self.templates if t["kind"] == "host")
        host_key = host["region"] + "/" + host["id"]
        # The generation-seven receipt selected version 25 on the host, after
        # Terraform prepared version 24, and kept every tile's version.
        return self.reviewed_pair({
            "source_sha": "fb2f5c361175bb8a0b5baac141e359906543e101",
            "images": {"host": "ami-0d176763f9f33416e", "tile": retake["images"]["tile"]},
            "expected": {
                "version": 1, "generation": 7, "source_sha": retake["source_sha"],
                "build_id": "reviewed-retake-host-release:" + digest(encoded(retake)),
                "guard_sha256": self.env["GUARD_SHA256"],
                "versions": {**retake["expected"]["versions"], host_key: 25},
                "previous": {k: v for k, v in retake["expected"].items() if k != "previous"},
                **{kind + "_amis": {self.env["COMPUTE_REGION"]: {"x86_64": image}}
                   for kind, image in retake["images"].items()},
            },
        }, host_only=True)

    # The publisher's us-east-1 copy of the fb2f5c36 host, which the generation-eight receipt names.
    HELD_STAMP_HOST_COPY = "ami-02217558b180d38fb"

    def reviewed_windows_host_release(self):
        held = self.reviewed_held_stamp_host_release()
        host = next(t for t in self.templates if t["kind"] == "host")
        host_key = host["region"] + "/" + host["id"]
        # The generation-eight receipt selected version 27 on the host, after Terraform prepared
        # version 26, kept every tile's version, and names the publisher's us-east-1 copy of the
        # fb2f5c36 host (the reviewed identity is the us-west-2 original).
        return self.reviewed_pair({
            "source_sha": "853eb034a4611e4e4d3b7e79caaf03cf5b2ed643",
            "images": {"host": "ami-0925206c2b9eac0fe", "tile": held["images"]["tile"]},
            "expected": {
                "version": 1, "generation": 8, "source_sha": held["source_sha"],
                "build_id": "reviewed-held-stamp-host-release:" + digest(encoded(held)),
                "guard_sha256": self.env["GUARD_SHA256"],
                "versions": {**held["expected"]["versions"], host_key: 27},
                "previous": {k: v for k, v in held["expected"].items() if k != "previous"},
                "host_amis": {self.env["COMPUTE_REGION"]: {"x86_64": self.HELD_STAMP_HOST_COPY}},
                "tile_amis": {self.env["COMPUTE_REGION"]: {"x86_64": held["images"]["tile"]}},
            },
        }, host_only=True)

    # The generation-nine receipt (/fcvm-fleet/ami-release, version 10, 2026-11-13): the publisher's
    # us-east-1 copy of the 853eb034 host it names, and the host template version it selects.
    WINDOWS_HOST_COPY = "ami-0aae929f9b7dfd764"
    WINDOWS_HOST_VERSION = 30

    def reviewed_restore_host_release(self):
        windows = self.reviewed_windows_host_release()
        host = next(t for t in self.templates if t["kind"] == "host")
        host_key = host["region"] + "/" + host["id"]
        # Generation ten: the 0e910245 host, whose Minecraft servers keep their bots connected
        # across a restore (ejc3/fcvm#1824). Its predecessor is the generation-nine receipt.
        return self.reviewed_pair({
            "source_sha": "0e910245f92d3ff093ec1fad1fdbe69fef948f3c",
            "images": {"host": "ami-0c1f87eea5c86c172", "tile": windows["images"]["tile"]},
            "expected": {
                "version": 1, "generation": 9, "source_sha": windows["source_sha"],
                "build_id": "reviewed-windows-host-release:" + digest(encoded(windows)),
                "guard_sha256": self.env["GUARD_SHA256"],
                "versions": {**windows["expected"]["versions"], host_key: self.WINDOWS_HOST_VERSION},
                "previous": {k: v for k, v in windows["expected"].items() if k != "previous"},
                "host_amis": {self.env["COMPUTE_REGION"]: {"x86_64": self.WINDOWS_HOST_COPY}},
                "tile_amis": {self.env["COMPUTE_REGION"]: {"x86_64": windows["images"]["tile"]}},
            },
        }, host_only=True)

    # The generation-ten receipt (/fcvm-fleet/ami-release, version 11, 2026-11-13): the publisher's
    # us-east-1 copy of the 0e910245 host it names, and the host template version it selects.
    RESTORE_HOST_COPY = "ami-0f80d4d1c02857480"
    RESTORE_HOST_VERSION = 32

    def reviewed_ipv4_host_release(self):
        restore = self.reviewed_restore_host_release()
        host = next(t for t in self.templates if t["kind"] == "host")
        host_key = host["region"] + "/" + host["id"]
        # Generation eleven: the cad0ddad host. Its Minecraft servers publish their view sockets on
        # the host's IPv4 address (ejc3/fcvm#1833), its Windows bridges are on an IPv6-enabled
        # network (ejc3/fcvm#1837), and the bridges' unauthenticated /still route is gone
        # (ejc3/fcvm#1839). Its predecessor is the generation-ten receipt.
        return self.reviewed_pair({
            "source_sha": "cad0ddad653808dcce3acc78264c7c84263fac6a",
            "images": {"host": "ami-05c06ef8ae037b10a", "tile": restore["images"]["tile"]},
            "expected": {
                "version": 1, "generation": 10, "source_sha": restore["source_sha"],
                "build_id": "reviewed-restore-host-release:" + digest(encoded(restore)),
                "guard_sha256": self.env["GUARD_SHA256"],
                "versions": {**restore["expected"]["versions"], host_key: self.RESTORE_HOST_VERSION},
                "previous": {k: v for k, v in restore["expected"].items() if k != "previous"},
                "host_amis": {self.env["COMPUTE_REGION"]: {"x86_64": self.RESTORE_HOST_COPY}},
                "tile_amis": {self.env["COMPUTE_REGION"]: {"x86_64": restore["images"]["tile"]}},
            },
        }, host_only=True)

    # The generation-eleven receipt (/fcvm-fleet/ami-release version 12, 2026-11-13): the publisher's
    # us-east-1 copy of the cad0ddad host it names, and the host template version it selects.
    IPV4_HOST_COPY = "ami-0ab1b335605d4902c"
    IPV4_HOST_VERSION = 34
    # The generation-twelve receipt (version 13, 2026-11-14), which the image factory published from
    # ejc3/fcvm 5cb0257d: its build, its images in us-east-1, and that it selected the next version of
    # every template (host 35, tiles 15, 18 and 18).
    FACTORY_TWELVE_BUILD = "fcvm-fleet-image-factory:4481950e-b4f6-4121-a8d5-4f6323d0c990"
    FACTORY_TWELVE_SOURCE = "5cb0257d07e95129ad91ab45d0f804bd669b5b58"
    FACTORY_TWELVE_HOST = "ami-0af4efcc4f8abe951"
    FACTORY_TWELVE_TILE = "ami-05219ce75766aea15"

    def ipv4_host_receipt(self):
        """The generation-eleven receipt, as reviewed_ipv4_host_release's publication wrote it."""
        ipv4 = self.reviewed_ipv4_host_release()
        host = next(t for t in self.templates if t["kind"] == "host")
        region = self.env["COMPUTE_REGION"]
        return {
            "version": 1, "generation": 11, "source_sha": ipv4["source_sha"],
            "build_id": "reviewed-ipv4-host-release:" + digest(encoded(ipv4)),
            "guard_sha256": self.env["GUARD_SHA256"],
            "versions": {**ipv4["expected"]["versions"], host["region"] + "/" + host["id"]: self.IPV4_HOST_VERSION},
            "previous": {k: v for k, v in ipv4["expected"].items() if k != "previous"},
            "host_amis": {region: {"x86_64": self.IPV4_HOST_COPY}},
            "tile_amis": {region: {"x86_64": ipv4["images"]["tile"]}},
        }

    def reviewed_generation_eleven_rollback(self):
        eleven = self.ipv4_host_receipt()
        region = self.env["COMPUTE_REGION"]
        # Generation twelve's host image boots fcvm's host kernel with no initramfs, so the network
        # driver loads after cloud-init's first stage has looked for a network interface. cloud-init
        # then never reaches the instance metadata service, runs no user data, and the host's fleet
        # agent has no arguments and does not start: no GPU slot, phone, Windows sandbox or Minecraft
        # server on staging. This puts back generation eleven's host and tile images, on which the
        # staging viewer smoke passed on every tile, as the next generation. Its predecessor is the
        # exact generation-twelve receipt.
        return self.reviewed_pair({
            "source_sha": eleven["source_sha"],
            "images": {"host": self.IPV4_HOST_COPY, "tile": eleven["tile_amis"][region]["x86_64"]},
            "expected": {
                "version": 1, "generation": 12, "source_sha": self.FACTORY_TWELVE_SOURCE,
                "build_id": self.FACTORY_TWELVE_BUILD,
                "guard_sha256": self.env["GUARD_SHA256"],
                "versions": {key: number + 1 for key, number in eleven["versions"].items()},
                "previous": {k: v for k, v in eleven.items() if k != "previous"},
                "host_amis": {region: {"x86_64": self.FACTORY_TWELVE_HOST}},
                "tile_amis": {region: {"x86_64": self.FACTORY_TWELVE_TILE}},
            },
        })

    def generation_eleven_rollback_receipt(self):
        """The generation-thirteen receipt, as reviewed_generation_eleven_rollback's publication wrote it:
        generation eleven's images, and the next version of every template after generation twelve's."""
        rollback = self.reviewed_generation_eleven_rollback()
        twelve = rollback["expected"]
        region = self.env["COMPUTE_REGION"]
        return {
            "version": 1, "generation": 13, "source_sha": rollback["source_sha"],
            "build_id": "reviewed-generation-eleven-rollback:" + digest(encoded(rollback)),
            "guard_sha256": self.env["GUARD_SHA256"],
            "versions": {key: number + 1 for key, number in twelve["versions"].items()},
            "previous": {k: v for k, v in twelve.items() if k != "previous"},
            "host_amis": {region: {"x86_64": rollback["images"]["host"]}},
            "tile_amis": {region: {"x86_64": rollback["images"]["tile"]}},
        }

    def reviewed_ena_host_release(self):
        thirteen = self.generation_eleven_rollback_receipt()
        # Generation fourteen: the c12ad070 host. Its host kernel has the EC2 network driver (ENA)
        # built in (ejc3/fcvm#1874), so a fresh boot finds its network interface before cloud-init's first
        # stage looks for one and runs its user data, which generation twelve's did not. A phone's GPU
        # retake starts beside the bring-up (ejc3/fcvm#1872), and the bake fails an image whose phone clone
        # does not restore from prefilled hugepages (ejc3/fcvm#1871). It also carries everything since
        # cad0ddad: the public Minecraft join limits (ejc3/fcvm#1844) and the GPU restore path (ejc3/fcvm#1850,
        # #1855, #1867, #1869). Its predecessor is the generation-thirteen receipt (the rollback).
        return self.reviewed_pair({
            "source_sha": "c12ad070012a74308ba37236127d6dbd5316ceda",
            "images": {"host": "ami-0c2656522631215d1", "tile": thirteen["tile_amis"][self.env["COMPUTE_REGION"]]["x86_64"]},
            "expected": thirteen,
        }, host_only=True)

    def github_source_json(self, path, proof):
        connection = http.client.HTTPSConnection("api.github.com", timeout=10)
        try:
            connection.request("GET", "/repos/ejc3/fcvm/" + path,
                               headers={"User-Agent": "fcvm-image-publisher", "Accept": "application/vnd.github+json"})
            response = connection.getresponse()
            need(response.status == 200, proof + " is unavailable")
            raw = response.read(2 * 1024 * 1024 + 1)
            need(len(raw) <= 2 * 1024 * 1024, proof + " exceeds its bound")
            return json.loads(raw)
        finally:
            connection.close()

    def compare_sources(self, base, head):
        # GitHub includes file patches only on page one; ancestry metadata remains on page two.
        return self.github_source_json("compare/" + base + "..." + head + "?per_page=1&page=2", "source ancestry")

    def strict_source_edge(self, floor, head):
        comparison = self.compare_sources(floor, head)
        need(comparison.get("status") == "ahead" and comparison.get("behind_by") == 0
             and comparison.get("base_commit", {}).get("sha") == floor
             and comparison.get("merge_base_commit", {}).get("sha") == floor,
             "factory source precedes the reviewed or active release")

    def reviewed_host_source_fence(self, predecessor, source):
        commit = self.github_source_json("commits/" + source, "reviewed host source signature")
        signature = commit.get("commit", {}).get("verification", {})
        need(commit.get("sha") == source and signature.get("verified") is True and signature.get("reason") == "valid",
             "reviewed host source signature is invalid")
        self.strict_source_edge(predecessor, source)

    def source_fence(self, source, tile_source=None):
        need(SHA.fullmatch(source), "invalid factory source")
        active = self.load(self.env["RELEASE_PARAMETER"], True)
        floors = {self.reviewed_seed()["source_sha"]}
        if active.get("source_sha"):
            need(SHA.fullmatch(active["source_sha"]), "active release source is invalid")
            floors.add(active["source_sha"])
        target = source
        if tile_source is not None:
            need(SHA.fullmatch(tile_source) and tile_source != source, "invalid reviewed tile source")
            # Prove both floors precede the reviewed tile, then the tile precedes
            # the host. GitHub can refuse the longer floor-to-host diff; the two
            # strict links also prevent publishing a tile older than either floor.
            target = tile_source
        edges = [(floor, target) for floor in sorted(floors - {target})]
        if tile_source is not None:
            edges.append((tile_source, source))
        for floor, head in edges:
            self.strict_source_edge(floor, head)

    def factory_fence(self, source, input_sha):
        self.current_request(source, input_sha)
        self.source_fence(source)

    def client(self, service, fleet=False, region=None):
        region = region or (self.env["PIPELINE_REGION"] if service == "s3" and not fleet
                            else self.env["COMPUTE_REGION" if fleet else "CONTROL_REGION"])
        key = (service, fleet, region)
        if key not in self.clients:
            import boto3
            from botocore.config import Config
            options = {"region_name": region,
                       "config": Config(retries={"total_max_attempts": 1}, connect_timeout=10, read_timeout=60)}
            if fleet:
                credentials = self.client("sts").assume_role(RoleArn=self.env["FLEET_ROLE"],
                    RoleSessionName="fleet-image-publisher", DurationSeconds=3600)["Credentials"]
                options.update(aws_access_key_id=credentials["AccessKeyId"],
                    aws_secret_access_key=credentials["SecretAccessKey"], aws_session_token=credentials["SessionToken"])
            self.clients[key] = boto3.client(service, **options)
        return self.clients[key]

    def load_versioned(self, name, fleet=False):
        parameter = self.client("ssm", fleet).get_parameter(Name=name, WithDecryption=False)["Parameter"]
        raw = parameter["Value"]
        need(len(raw.encode()) <= 4000, "publication metadata exceeds its fixed bound")
        return json.loads(raw), parameter.get("Version")

    def load(self, name, fleet=False):
        return self.load_versioned(name, fleet)[0]

    def save(self, name, value, fleet=False):
        raw = encoded(value)
        need(len(raw.encode()) <= 4000, "publication metadata exceeds its fixed bound")
        self.client("ssm", fleet).put_parameter(Name=name, Type="String", Value=raw, Overwrite=True)

    def commit(self, name, after):
        """Write the release pointer, which commits the publication: from an acknowledged write on, no failure
        may put the templates back. Only a write that got no answer is looked up."""
        try:
            self.save(name, after, True)
        except Exception:
            need(self.load(name, True) == after, "release pointer update was not confirmed")
        self.committed = True
        self.transaction["status"] = "committed"
        self.record()

    def prior_transaction(self, build_id=None):
        build_id = self.build_id if build_id is None else build_id
        try:
            value = self.load(self.env["STATE_PREFIX"] + "/publications/" + digest(build_id))
        except Exception as error:
            if getattr(error, "response", {}).get("Error", {}).get("Code") == "ParameterNotFound":
                return None
            raise
        need(value.get("build_id") == build_id, "publication receipt identity changed")
        return value

    def acquire(self):
        # This is the same LockID used by Terraform's S3 backend, not a parallel lock.
        self.lock_info = encoded({"ID": str(uuid.uuid4()), "Operation": "OperationTypeApply",
            "Who": "fcvm-image-publisher", "Version": "1.10.3",
            "Created": datetime.datetime.fromtimestamp(self.clock(), datetime.timezone.utc).isoformat(),
            "Path": self.env["LOCK_ID"], "Info": self.build_id})
        try:
            self.client("dynamodb").put_item(TableName=self.env["LOCK_TABLE"],
                Item={"LockID": {"S": self.env["LOCK_ID"]}, "Info": {"S": self.lock_info}},
                ConditionExpression="attribute_not_exists(LockID)")
        except Exception as error:
            self.lock_info = None
            if getattr(error, "response", {}).get("Error", {}).get("Code") == "ConditionalCheckFailedException":
                self.refuse_an_orphaned_publisher_lock()
                raise Busy("Terraform's backend lock is held") from None
            raise

    def refuse_an_orphaned_publisher_lock(self):
        """A held lock is busy (an apply, a plan, a running release) unless it is an image publisher's that no running
        function can still hold: that one needs an administrator, and asking again would wait on it forever."""
        held = self.client("dynamodb").get_item(TableName=self.env["LOCK_TABLE"],
            Key={"LockID": {"S": self.env["LOCK_ID"]}}, ConsistentRead=True,
            ProjectionExpression="#info", ExpressionAttributeNames={"#info": "Info"}).get("Item")
        try:
            info = json.loads(held["Info"]["S"])
        except (KeyError, TypeError, ValueError):
            return  # released since the put, or a holder whose Info is not JSON: busy
        if not isinstance(info, dict) or info.get("Who") != "fcvm-image-publisher":
            return
        try:
            created = datetime.datetime.fromisoformat(info["Created"])
            age = self.clock() - created.timestamp() if created.tzinfo else None
        except (KeyError, TypeError, ValueError):
            age = None
        if age is None or age > ORPHANED_PUBLISHER_LOCK_SECONDS:
            raise Refused("an image publication left Terraform's backend lock held; it needs administrator reconciliation")

    def release(self):
        if self.lock_info is not None:
            self.client("dynamodb").delete_item(TableName=self.env["LOCK_TABLE"],
                Key={"LockID": {"S": self.env["LOCK_ID"]}}, ConditionExpression="#info = :ours",
                ExpressionAttributeNames={"#info": "Info"}, ExpressionAttributeValues={":ours": {"S": self.lock_info}})
            self.lock_info = None

    @contextmanager
    def publication_lock(self):
        self.acquire()
        try:
            yield
        except Exception:
            if self.transaction and not self.committed:
                try:
                    self.rollback()
                except Exception:
                    self.recovery_failed = True
                    raise Refused("image publication recovery needs administrator reconciliation") from None
            raise
        finally:
            if not self.recovery_failed:
                self.release()

    def reviewed_fence(self, config):
        need(self.load(self.env["RELEASE_PARAMETER"], True) == config["expected"],
             "reviewed transition requires its unchanged predecessor")
        for kind, image_id in config["images"].items():
            self.check_validated_image(kind, image_id)

    def check_validated_image(self, kind, image_id, architecture="x86_64"):
        rows = self.client("ec2", True).describe_images(ImageIds=[image_id])["Images"]
        need(len(rows) == 1, "reviewed image is missing")
        image = rows[0]
        tags = {item["Key"]: item["Value"] for item in image.get("Tags", [])}
        need(image.get("ImageId") == image_id and image.get("OwnerId") == self.env["FLEET_ACCOUNT"]
             and image.get("Public") is False and image.get("State") == "available"
             and image.get("Architecture") == architecture and image.get("RootDeviceType") == "ebs"
             and all(tags.get(key) == value for key, value in {
                 "Purpose": "fcvm-fleet", "FleetImageKind": kind, "FleetImageValidated": "true",
                 "GuardHelperSHA256": self.env["GUARD_SHA256"]}.items()),
             "reviewed image is outside its private validated scope")

    def run_seed(self, event):
        need(event == {"action": "activate-reviewed-seed"}, "reviewed seed accepts no caller configuration")
        return self.run_reviewed(self.reviewed_seed(), "reviewed-seed")

    def run_phone_release(self, event):
        need(event == {"action": "activate-reviewed-phone-release"}, "reviewed release accepts no caller configuration")
        return self.run_reviewed(self.reviewed_phone_release(), "reviewed-phone-release", check_ancestry=True)

    def run_renderer_release(self, event):
        need(event == {"action": "activate-reviewed-renderer-release"}, "reviewed release accepts no caller configuration")
        return self.run_reviewed(self.reviewed_renderer_release(), "reviewed-renderer-release", check_ancestry=True)

    def run_potato_release(self, event):
        need(event == {"action": "activate-reviewed-potato-release"}, "reviewed release accepts no caller configuration")
        config, tile_source = self.reviewed_potato_release()
        return self.run_reviewed(config, "reviewed-potato-release", check_ancestry=True, tile_source=tile_source)

    def run_potato_host_fix(self, event):
        need(event == {"action": "activate-reviewed-potato-host-fix"}, "reviewed host fix accepts no caller configuration")
        host_user_data = self.env["HOST_FIX_BOOT_SHA"]
        need(DIGEST.fullmatch(host_user_data), "invalid reviewed host bootstrap digest")
        return self.run_reviewed(self.reviewed_potato_host_fix(), "reviewed-potato-host-fix",
                                 host_user_data=host_user_data, host_only=True)

    def run_stride_release(self, event):
        need(event == {"action": "activate-reviewed-stride-release"}, "reviewed stride release accepts no caller configuration")
        host_user_data = self.env["HOST_FIX_BOOT_SHA"]
        need(DIGEST.fullmatch(host_user_data), "invalid reviewed host bootstrap digest")
        return self.run_reviewed(self.reviewed_stride_release(), "reviewed-stride-release", host_user_data=host_user_data)

    def run_retake_host_release(self, event):
        need(event == {"action": "activate-reviewed-retake-host-release"},
             "reviewed host release accepts no caller configuration")
        host_user_data = self.env["HOST_FIX_BOOT_SHA"]
        need(DIGEST.fullmatch(host_user_data), "invalid reviewed host bootstrap digest")
        return self.run_reviewed(self.reviewed_retake_host_release(), "reviewed-retake-host-release",
                                 host_user_data=host_user_data, host_only=True)

    def reviewed_release_copy(self, original, kind):
        """The release-region copy of a reviewed image built by hand in BUILD_REGION.

        The copy is made the way release_copies makes a factory candidate's (same name, a
        CopyImage that carries the original's tags, found again by name on a replay), so the
        release names a us-east-1 copy, replicate records the original as the build region's
        image, and retention sees both. Returns None while the copy is pending."""
        compute = self.env["COMPUTE_REGION"]
        need(self.build_region != compute, "a reviewed build-region image needs a distinct build region")
        rows = self.client("ec2", True, self.build_region).describe_images(ImageIds=[original])["Images"]
        need(len(rows) == 1, "reviewed image is missing")
        image = rows[0]
        tags = {item["Key"]: item["Value"] for item in image.get("Tags", [])}
        validated = {"Purpose": "fcvm-fleet", "FleetImageKind": kind, "FleetImageValidated": "true",
                     "GuardHelperSHA256": self.env["GUARD_SHA256"]}
        need(image.get("ImageId") == original and image.get("OwnerId") == self.env["FLEET_ACCOUNT"]
             and image.get("Public") is False and image.get("State") == "available"
             and image.get("Architecture") == "x86_64" and image.get("RootDeviceType") == "ebs"
             and NAME[kind].fullmatch(image.get("Name", ""))
             # build-ami.sh's CreateImage, not a copy (both report a SourceImageId: a CreateImage
             # image's is the image its builder booted)
             and image.get("Description") == "fcvm fleet: " + image.get("Name", "")
             and all(tags.get(key) == value for key, value in validated.items()),
             "reviewed image is outside its private validated scope")
        return self.regional_copy(self.client("ec2", True), compute, original, self.build_region,
                                  image["Name"], validated, factory=True)

    def run_held_stamp_host_release(self, event):
        need(event == {"action": "activate-reviewed-held-stamp-host-release"},
             "reviewed host release accepts no caller configuration")
        return self.run_build_region_host_release(self.reviewed_held_stamp_host_release(), "reviewed-held-stamp-host-release")

    def run_restore_host_release(self, event):
        need(event == {"action": "activate-reviewed-restore-host-release"},
             "reviewed host release accepts no caller configuration")
        return self.run_build_region_host_release(self.reviewed_restore_host_release(), "reviewed-restore-host-release")

    def run_ipv4_host_release(self, event):
        need(event == {"action": "activate-reviewed-ipv4-host-release"},
             "reviewed host release accepts no caller configuration")
        return self.run_build_region_host_release(self.reviewed_ipv4_host_release(), "reviewed-ipv4-host-release")

    # Release gate drills. Each is one host image built by hand from an ejc3/fcvm drill/ branch: a
    # verified release's source merged with one change that makes the release fail the gate. Each is
    # published once, as a normal release, over the live release after the gate has verified it, and
    # the gate is expected to roll it back. The source fence requires each drill commit to descend
    # from the live release's source, so a drill built before a newer factory release refuses.
    # The 2026-11-18 drills (ejc3/aws #862, #886) are complete, so the
    # table is empty. A retired drill's source and build identity stay below, because release and
    # rollback records outlive the table and replication must never copy a drill.
    RETIRED_DRILL_SOURCES = (
        "7457a0ff977a3471f4e8a2502b8248417576f737",
        "c3831f6c43313e36db9ef461df87d6620755c6b4",
        "415ea4bdcfee38f17f6222a2f2f1f1905ebeceff",
        "df10f45d90593abdb70b564f1fb44042ce2144fc",
    )
    RETIRED_DRILL_IDENTITIES = ("reviewed-release-gate-drill", "reviewed-no-agent-drill")
    # action -> {"source", "image", "name", "branch", "identity"}; see scripts/test-fcvm-ami-publish.py
    # DRILL_FIXTURE for the shape.
    DRILLS = {}

    def drill_receipt_name(self, drill):
        # Under /publications/, a path the publisher role may already write (fcvm-fleet-ami-pipeline.tf).
        return self.env["STATE_PREFIX"] + "/publications/drill-" + drill["image"]

    def reserve_drill(self, drill, expected):
        """Spend one immutable attempt before any launch template or release pointer changes.

        An accepted write whose response is lost still blocks a retry. A later failure may
        leave the drill unused, but cannot repeat an outage over a recovered predecessor.
        """
        need(self.lock_info is not None, "a drill reservation requires the publication lock")
        receipt = {"image": drill["image"], "branch": drill["branch"], "source_sha": drill["source"],
                   "generation": expected["generation"] + 1, "replaced": expected["generation"],
                   "build_id": self.build_id, "status": "reserved"}
        raw = encoded(receipt)
        need(len(raw.encode()) <= 4000, "publication metadata exceeds its fixed bound")
        self.client("ssm").put_parameter(Name=self.drill_receipt_name(drill), Type="String",
                                         Value=raw, Overwrite=False)

    def reviewed_drill(self, drill):
        """A drill's transition: the live receipt, which must be a factory release or the gate's
        rollback to one, verified by the gate, to the drill host. It is not pinned to a generation:
        the second drill runs over the rollback the first one leaves, and whatever a drill replaces
        is what the gate rolls back to."""
        active = self.load(self.env["RELEASE_PARAMETER"], True)
        build = str(active.get("build_id", ""))
        need(re.fullmatch(re.escape(self.env["PROJECT_NAME"]) + r":[0-9a-f-]{36}", build)
             or build.startswith(self.ROLLBACK_PREFIX),
             "a drill replaces only a factory release or the gate's rollback")
        need(self.gate_receipt(active) == self.gate_record(),
             "a drill replaces only a release the gate verified")
        tile = active["tile_amis"][self.env["COMPUTE_REGION"]]["x86_64"]
        return self.reviewed_pair({"source_sha": drill["source"],
                                   "images": {"host": drill["image"], "tile": tile},
                                   "expected": active}, host_only=True)

    def run_drill(self, event):
        drill = self.DRILLS[event["action"]]
        need(event == {"action": event["action"]}, "a drill accepts no caller configuration")
        # Staging only: the us-east-1 fleet's release pointer, the one pointer this publisher writes.
        need(self.env["COMPUTE_REGION"] == "us-east-1", "a drill publishes only the staging fleet's release")
        try:
            done = self.load(self.drill_receipt_name(drill))
        except Exception as error:
            if getattr(error, "response", {}).get("Error", {}).get("Code") != "ParameterNotFound":
                raise
            done = None
        need(done is None, "the drill has run or was reserved: its image gets one attempt")
        rows = self.client("ec2", True, self.build_region).describe_images(ImageIds=[drill["image"]])["Images"]
        need(len(rows) == 1, "the drill image is missing")
        tags = {item["Key"]: item["Value"] for item in rows[0].get("Tags", [])}
        need(tags.get("fcvm-fleet-drill") == "release-gate-drill"
             and tags.get("fcvm-fleet-drill-branch") == drill["branch"] and drill["branch"].startswith("drill/")
             and tags.get("fcvm-fleet-drill-commit") == drill["source"],
             "the drill image is not tagged as built from the drill branch")
        config = self.reviewed_drill(drill)
        return self.run_build_region_host_release(
            config, drill["identity"], before_promote=lambda: self.reserve_drill(drill, config["expected"]))

    def run_ena_host_release(self, event):
        need(event == {"action": "activate-reviewed-ena-host-release"},
             "reviewed host release accepts no caller configuration")
        return self.run_build_region_host_release(self.reviewed_ena_host_release(), "reviewed-ena-host-release")

    ROLLBACK_PREFIX = "rollback-to-previous:"
    GATE_HOST_SETTLE_SECONDS = 300
    # A healthy host's agent registers within about two minutes of launch (staging, 2026-11-15:
    # launch to agent start 90 s). A no-agent rollback needs every release host up this long.
    GATE_NO_AGENT_SECONDS = 900
    # How old the staging workflow's reading of the coordinator's agents may be, and how far
    # ahead of this clock.
    GATE_NO_AGENT_FRESH_SECONDS = 300
    GATE_CLOCK_SKEW_SECONDS = 60

    @staticmethod
    def gate_receipt(release):
        return {key: release.get(key) for key in ("generation", "build_id")}

    def gate_record(self):
        try:
            return self.load(self.env["STATE_PREFIX"] + "/gate")
        except Exception as error:
            if getattr(error, "response", {}).get("Error", {}).get("Code") == "ParameterNotFound":
                return {}
            raise

    def gate_changed_kinds(self, release):
        previous = release.get("previous")
        if not isinstance(previous, dict):
            return []
        region = self.env["COMPUTE_REGION"]
        changed = []
        for kind in ("host", "tile"):
            old = (previous.get(kind + "_amis") or {}).get(region, {}).get("x86_64")
            if isinstance(old, str) and IMAGE.fullmatch(old) and old != release[kind + "_amis"][region]["x86_64"]:
                changed.append(kind)
        return changed

    def fleet_placement(self, release):
        """Read the EC2 placements; never infer a booted image from the current template default."""
        region = self.env["COMPUTE_REGION"]
        want = {kind: release[kind + "_amis"][region]["x86_64"] for kind in ("host", "tile")}
        templates = {item["id"]: item["kind"] for item in self.templates}
        instances = {}
        current, settled = True, True
        matches = {"host": [], "tile": []}
        # The release hosts' launch times, for a no-agent claim. Not part of the placement the
        # status reports: the workflow prints that in public.
        boots = self.gate_host_boots = {}
        host_count = 0
        now = self.clock()
        # Query by AWS's immutable template tag. A missing or changed mutable Purpose tag
        # must make the inventory unobservable instead of making a live instance disappear.
        arguments = {"Filters": [{"Name": "tag:aws:ec2launchtemplate:id", "Values": sorted(templates)},
                                 {"Name": "instance-state-name", "Values": ["pending", "running"]}]}
        for _ in range(20):
            page = self.client("ec2", True).describe_instances(**arguments)
            for reservation in page["Reservations"]:
                for item in reservation["Instances"]:
                    tags = {t["Key"]: t["Value"] for t in item.get("Tags", [])}
                    kind = templates.get(tags.get("aws:ec2launchtemplate:id"))
                    instance = item.get("InstanceId", "")
                    image = item.get("ImageId", "")
                    state = item.get("State", {}).get("Name")
                    boot = item.get("LaunchTime")
                    need(reservation.get("OwnerId") == self.env["FLEET_ACCOUNT"]
                         and kind in want and tags.get("Purpose") == "fcvm-fleet-" + kind
                         and re.fullmatch(r"i-[0-9a-f]{17}", instance) and IMAGE.fullmatch(image)
                         and state in {"pending", "running"}
                         and isinstance(boot, datetime.datetime) and boot.utcoffset() is not None
                         and instance not in instances,
                         "Fleet placement includes an unobservable or unowned instance")
                    boot = boot.timestamp()
                    instances[instance] = (kind, image, state, boot)
                    need(len(instances) <= 64, "Fleet placement exceeds its fixed bound")
                    host_count += kind == "host"
                    current = current and image == want[kind]
                    # Pending tiles cannot have served a viewer either; they make a verdict
                    # inconclusive even when the host is old enough and all AMIs match.
                    settled = settled and state == "running" and boot <= now
                    if kind == "host":
                        settled = settled and now - boot >= self.GATE_HOST_SETTLE_SECONDS
                    if image == want[kind] and state == "running":
                        matches[kind].append(instance)
                        if kind == "host":
                            boots[instance] = boot
            if not page.get("NextToken"):
                placement = {"current": current, "settled": settled, "release_hosts": sorted(matches["host"]),
                             "release_tiles": sorted(matches["tile"]), "changed_kinds": self.gate_changed_kinds(release),
                             "digest": digest(encoded({"region": region, "images": want, "instances": instances}))}
                return placement, host_count
            arguments["NextToken"] = page["NextToken"]
        raise Refused("Fleet placement exceeds its fixed bound")

    @staticmethod
    def gate_evidence(event):
        evidence = event.get("evidence")
        if isinstance(evidence, dict) and evidence.get("kind") == "no_agent":
            # The staging workflow read the coordinator's record of every host whose agent
            # registered since `coordinator_since`, its start or resume (ejc3/fcvm
            # stage-smoke.py --agents, /live fleet.agents), and found none of these hosts in it.
            hosts = evidence.get("hosts")
            need(set(evidence) == {"kind", "hosts", "observed_at", "coordinator_since"}
                 and isinstance(hosts, list) and 0 < len(hosts) <= 64
                 and all(isinstance(value, str) and DIGEST.fullmatch(value) for value in hosts)
                 and len(set(hosts)) == len(hosts)
                 and type(evidence["observed_at"]) is int and type(evidence["coordinator_since"]) is int
                 and 0 < evidence["coordinator_since"] <= evidence["observed_at"],
                 "a no-agent rollback names its hosts by digest, when the agents were read and since when")
            return evidence
        need(isinstance(evidence, dict) and set(evidence) == {"kind", "family", "hosts", "instances"}
             and evidence["kind"] == "image_failure" and evidence["family"] in ("v4", "v6"),
             "rollback requires an image-attributed failed viewer probe")
        for key in ("hosts", "instances"):
            ids = evidence[key]
            need(isinstance(ids, list) and len(ids) <= 64
                 and all(isinstance(value, str) and DIGEST.fullmatch(value) for value in ids),
                 "rollback probe attribution is invalid")
        need(len(evidence["hosts"]) + len(evidence["instances"]) == 1,
             "rollback probe does not identify exactly one direct instance")
        return evidence

    def require_gate_placement(self, active, expected_digest, evidence=None):
        placement, _ = self.fleet_placement(active)
        need(placement["current"] and placement["settled"] and placement["release_hosts"]
             and placement["digest"] == expected_digest,
             "the release placement has changed or is not observable, current and settled")
        if evidence is not None and evidence["kind"] == "no_agent":
            need("host" in placement["changed_kinds"], "the release's host image did not change")
            known = {digest("fcvm-release-gate\0" + instance): instance for instance in placement["release_hosts"]}
            need(set(evidence["hosts"]) == set(known), "a no-agent claim must name exactly the release's hosts")
            observed, since = evidence["observed_at"] / 1000, evidence["coordinator_since"] / 1000
            boots = [self.gate_host_boots[instance] for instance in known.values()]
            # The record began before each host launched, so it covers each host's whole life.
            need(all(since <= boot for boot in boots),
                 "the coordinator's registration record began after a release host launched")
            need(all(observed - boot >= self.GATE_NO_AGENT_SECONDS for boot in boots),
                 "a release host was not up long enough for its agent to register")
            return
        if evidence is not None:
            kind, report = ("host", "hosts") if evidence["hosts"] else ("tile", "instances")
            need(kind in placement["changed_kinds"], "the failed probe's image did not change in this release")
            known = {digest("fcvm-release-gate\0" + instance) for instance in placement[f"release_{kind}s"]}
            need(evidence[report][0] in known, "the failed probe was not served by the release's images")

    def rollback_to_previous(self, active, verified):
        """Build a reviewed transition from the checked live receipt to its own previous images."""
        need(not active["build_id"].startswith(self.ROLLBACK_PREFIX),
             "the live release is a rollback; it is not rolled back again")
        previous = active.get("previous")
        need(isinstance(previous, dict) and previous.get("version") == 1
             and type(previous.get("generation")) is int
             and previous["generation"] == active["generation"] - 1
             and SHA.fullmatch(str(previous.get("source_sha", ""))),
             "the live release has no previous release to roll back to")
        need(self.gate_receipt(previous) == verified,
             "the previous release was not verified by the gate; automatic rollback is refused")
        region = self.env["COMPUTE_REGION"]
        images = {kind: (previous.get(kind + "_amis") or {}).get(region, {}).get("x86_64")
                  for kind in ("host", "tile")}
        need(all(IMAGE.fullmatch(str(image)) for image in images.values()),
             "the previous release names no image pair")
        need(images["host"] != active["host_amis"][region]["x86_64"],
             "the previous release's host image is the live one")
        host_only = images["tile"] == active["tile_amis"][region]["x86_64"]
        config = self.reviewed_pair({"source_sha": previous["source_sha"], "images": images, "expected": active},
                                    host_only=host_only)
        return config, host_only

    def quarantine_factory_release(self, active):
        build_id = active["build_id"]
        if not re.fullmatch(re.escape(self.env["PROJECT_NAME"]) + r":[0-9a-f-]{36}", build_id):
            return
        prior = self.prior_transaction(build_id) or {"build_id": build_id}
        if prior.get("status") != "withdrawn":
            # Journal the exact rejected build under the publication lock before changing its
            # pointer. If that fails, refuse the rollback. If the pointer update fails, the
            # same live receipt can still finish idempotently; it cannot publish a second time.
            prior["status"] = "withdrawn"
            self.save(self.env["STATE_PREFIX"] + "/publications/" + digest(build_id), prior)

    def gate_rollback_answer(self, active):
        # The workflow prints this answer in public. Report counts only, not instance IDs.
        # An inventory read failure after committing cannot undo the pointer change.
        try:
            placement, total = self.fleet_placement(active)
            matching = len(placement["release_hosts"])
            hosts = {"release": matching, "other": total - matching}
        except Exception:
            hosts = {"observation": "unavailable"}
        return {"status": "rolled_back", "pointer": self.gate_receipt(active), "hosts": hosts}

    def gate(self, event):
        """The protected staging workflow supplies smoke verdicts for one receipt and placement."""
        actions = ("status", "verify", "rollback")
        keys = {"status": {"action"}, "verify": {"action", "receipt", "placement"},
                "rollback": {"action", "receipt", "placement", "evidence"}}
        need(isinstance(event, dict) and event.get("action") in actions and set(event) == keys[event["action"]],
             "the release gate takes status, or verify/rollback of an exact receipt and placement")
        action = event["action"]
        if action == "status":
            active = self.load(self.env["RELEASE_PARAMETER"], True)
            receipt = self.gate_receipt(active)
            rolled_back = str(receipt["build_id"]).startswith(self.ROLLBACK_PREFIX)
            placement, _ = self.fleet_placement(active)
            return {**receipt, "verified": receipt == self.gate_record(),
                    "rollback": rolled_back, "placement": placement}
        evidence = self.gate_evidence(event) if action == "rollback" else None
        receipt, expected = event["receipt"], event["placement"]
        need(isinstance(receipt, dict) and set(receipt) == {"generation", "build_id"}
             and type(receipt["generation"]) is int and receipt["generation"] > 0
             and isinstance(receipt["build_id"], str) and 0 < len(receipt["build_id"]) <= 200
             and isinstance(expected, str) and DIGEST.fullmatch(expected),
             "a gate verdict requires an exact release receipt and placement digest")
        # The separate publisher Lambda and Terraform use this same lock. Revalidate placement
        # and receipt under it, and keep it through selecting and recording the rollback.
        self.build_id = f"release-gate-{action}:" + digest(encoded(receipt))
        with self.publication_lock():
            active = self.load(self.env["RELEASE_PARAMETER"], True)
            live_receipt = self.gate_receipt(active)
            rolled_back = active["build_id"].startswith(self.ROLLBACK_PREFIX)
            if action == "rollback" and rolled_back and self.gate_receipt(active.get("previous") or {}) == receipt:
                # The previous attempt may have committed its pointer before recording verification,
                # or before its copies and the copy regions' host templates followed it.
                if self.gate_record() != live_receipt:
                    self.save(self.env["STATE_PREFIX"] + "/gate", live_receipt)
                self.retain(active, self.spread(active))
                return self.gate_rollback_answer(active)
            need(live_receipt == receipt, "the live release is not that exact receipt")
            if action == "verify":
                # A later scheduled smoke can verify a rolled-back receipt if the original caller
                # lost its response and cannot retry the exact rollback request.
                self.require_gate_placement(active, expected)
                self.save(self.env["STATE_PREFIX"] + "/gate", live_receipt)
                return {"status": "verified", **live_receipt}
            need(not rolled_back, "the live release is a rollback; it is not rolled back again")
            verified = self.gate_record()
            need(verified != live_receipt, "the gate verified this release; it is not rolled back")
            if evidence["kind"] == "no_agent":
                # Only a fresh observation may start a rollback. The exact committed replay
                # above can repair its verification record even if the rollback outlasted it.
                now = self.clock()
                need(now - self.GATE_NO_AGENT_FRESH_SECONDS <= evidence["observed_at"] / 1000
                     <= now + self.GATE_CLOCK_SKEW_SECONDS, "the agents were not read just now")
            config, host_only = self.rollback_to_previous(active, verified)

            def gate_fence():
                self.require_gate_placement(active, expected, evidence)
                self.quarantine_factory_release(active)

            result = self.run_reviewed(config, self.ROLLBACK_PREFIX.rstrip(":"), host_only=host_only,
                                       locked=True, placement_fence=gate_fence)
            need(result.get("status") == "promoted", "the rollback did not complete")
            after = self.load(self.env["RELEASE_PARAMETER"], True)
            rollback_receipt = {"generation": result["generation"], "build_id": self.build_id}
            need(self.gate_receipt(after) == rollback_receipt, "the committed rollback receipt changed")
            self.save(self.env["STATE_PREFIX"] + "/gate", rollback_receipt)
            return self.gate_rollback_answer(after)

    def run_generation_eleven_rollback(self, event):
        need(event == {"action": "activate-reviewed-generation-eleven-rollback"},
             "reviewed rollback accepts no caller configuration")
        # Both images are already in the release region, and Terraform's host bootstrap already
        # names the host's (it is in every boot-image list), so the templates change only their image.
        return self.run_reviewed(self.reviewed_generation_eleven_rollback(), "reviewed-generation-eleven-rollback")

    def run_windows_host_release(self, event):
        need(event == {"action": "activate-reviewed-windows-host-release"},
             "reviewed host release accepts no caller configuration")
        return self.run_build_region_host_release(self.reviewed_windows_host_release(), "reviewed-windows-host-release")

    def run_build_region_host_release(self, config, identity, *, before_promote=None):
        host_user_data = self.env["HOST_FIX_BOOT_SHA"]
        need(DIGEST.fullmatch(host_user_data), "invalid reviewed host bootstrap digest")
        # Built in us-west-2 (#807's build region): the release names the publisher's copy.
        copied = self.reviewed_release_copy(config["images"]["host"], "host")
        need(copied is not None, "release-region copies are still pending: host")
        # Potato mode is chosen by the boot image's id, so the reviewed bootstrap must name the copy.
        host = next(t for t in self.templates if t["kind"] == "host")
        boot = base64.b64decode(self.current(host["id"])["LaunchTemplateData"].get("UserData", "")).decode("utf-8", "replace")
        need(copied in boot, "Terraform's host bootstrap does not name the release-region copy yet")
        return self.run_reviewed(config, identity, host_user_data=host_user_data,
                                 host_only=True, release_images={**config["images"], "host": copied},
                                 before_promote=before_promote)

    def run_reviewed(self, config, identity, check_ancestry=False, tile_source=None, *, host_user_data=None, host_only=False,
                     release_images=None, locked=False, placement_fence=None, before_promote=None):
        transaction_config = config if tile_source is None else {**config, "tile_source_sha": tile_source}
        self.build_id = identity + ":" + digest(encoded(transaction_config))
        if release_images is not None:
            # The reviewed identity stays the build-region image; the release names its copy.
            config = self.reviewed_pair({**config, "images": release_images}, host_only=host_only)
        generation = config["expected"]["generation"] + 1

        def fence():
            self.reviewed_fence(config)
            if placement_fence is not None:
                placement_fence()
            if host_user_data is not None:
                # Bootstrap-bound transitions require the signed source to
                # descend directly from the exact published predecessor.
                self.reviewed_host_source_fence(config["expected"]["source_sha"], config["source_sha"])
            elif check_ancestry:
                self.source_fence(config["source_sha"], tile_source)

        need(not locked or self.lock_info is not None, "reviewed transition requires the publication lock")
        with nullcontext() if locked else self.publication_lock():
            active = self.load(self.env["RELEASE_PARAMETER"], True)
            if active.get("build_id") == self.build_id:
                need(active.get("generation") == generation and active.get("source_sha") == config["source_sha"]
                     and active.get("previous") == {k: v for k, v in config["expected"].items() if k != "previous"}
                     and all(active.get(kind + "_amis") == {self.env["COMPUTE_REGION"]: {"x86_64": image}}
                             for kind, image in config["images"].items()), "committed reviewed receipt differs")
                if host_user_data is not None:
                    if host_only:
                        need(all(active["versions"].get(key) == value
                                 for key, value in self.retained_tiles(config["expected"]).items()),
                             "committed reviewed tile versions differ")
                    else:
                        self.retained_tiles(active)
                    self.check_reviewed_host_default(active, host_user_data)
                self.committed = True
                self.retain(active, self.spread(active))
                return {"status": "promoted", "generation": generation}
            need(active == config["expected"], "reviewed transition requires its unchanged predecessor")
            prior = self.prior_transaction()
            if prior:
                need(prior.get("before") == config["expected"], "reviewed transaction identity changed")
                if prior.get("status") == "rolled_back":
                    return {"status": "failed", "reason": "rolled_back"}
                self.transaction = prior
                if not all(entry.get("candidate") for entry in prior.get("entries", {}).values()):
                    self.recovery_failed = True
                    self.transaction = None
                    raise Refused("uncertain reviewed version requires administrator reconciliation")
                raise Refused("interrupted reviewed publication must roll back before terminal replay")
            fence()
            if before_promote is not None:
                before_promote()
            manifest = {"images": {kind: {"image_id": image} for kind, image in config["images"].items()}}
            result = self.promote(manifest, config["source_sha"], None, [], fence=fence,
                                  host_user_data=host_user_data, host_only=host_only)
            self.retain(result, self.spread(result))
            return {"status": "promoted", "generation": result["generation"]}

    def event(self, event, project=None):
        project = self.env["PROJECT_NAME"] if project is None else project
        need(isinstance(event, dict) and event.get("source") == "aws.codebuild"
             and event.get("detail-type") == "CodeBuild Build State Change"
             and event.get("account") == self.env["CONTROL_ACCOUNT"]
             and event.get("region") == self.env["CONTROL_REGION"], "not the configured CodeBuild event")
        detail = event.get("detail", {})
        need(detail.get("build-status") == "SUCCEEDED"
             and detail.get("project-name") == project, "only successful factory builds may publish")
        build_id = detail.get("build-id", "")
        prefix = f"arn:aws:codebuild:{self.env['CONTROL_REGION']}:{self.env['CONTROL_ACCOUNT']}:build/"
        if build_id.startswith(prefix):
            build_id = build_id[len(prefix):]
        need(re.fullmatch(re.escape(project) + r":[0-9a-f-]{36}", build_id), "invalid factory build identity")
        self.build_id = build_id
        builds = self.client("codebuild").batch_get_builds(ids=[build_id])["builds"]
        need(len(builds) == 1, "factory build is missing")
        build = builds[0]
        need(build["id"] == build_id and build["projectName"] == project
             and build["buildStatus"] == "SUCCEEDED" and build["buildComplete"] is True,
             "actual CodeBuild result is not successful")
        variables = {item["name"]: item["value"] for item in build["environment"]["environmentVariables"]}
        source, input_sha = variables.get("SOURCE_SHA", ""), variables.get("INPUT_SHA256", "")
        need(SHA.fullmatch(source) and DIGEST.fullmatch(input_sha)
             and build.get("resolvedSourceVersion") == source, "factory source provenance changed")
        need(0 < (build["endTime"] - build["startTime"]).total_seconds() <= execution_lease_seconds(build),
             "build exceeded its fixed execution lease")
        return build, source, input_sha

    def proof(self, build, source, input_sha):
        prefix = self.env["STATE_PREFIX"]
        control = self.load(prefix + "/control")
        need(control.get("active") == self.build_id, "a superseded build cannot publish")
        journal = self.load(prefix + "/builds/" + digest(self.build_id))
        need(journal.get("build_id") == self.build_id and journal.get("source_sha") == source
             and journal.get("input_sha256") == input_sha and journal.get("request_id") == input_sha
             and set(journal.get("slots", {})) == SLOTS
             and set(journal.get("candidates", {})) == {"host", "tile"}
             and journal["deadline_unix"] == int(build["startTime"].timestamp()) + execution_lease_seconds(build)
             and build["endTime"].timestamp() <= journal["deadline_unix"], "broker proof does not match this completed build")
        ids = [journal["slots"][slot].get("instance_id", "") for slot in sorted(SLOTS)]
        need(len(set(ids)) == 4 and all(re.fullmatch(r"i-[0-9a-f]{17}", item) for item in ids),
             "broker has no four distinct instance receipts")
        slots = {journal["slots"][slot]["instance_id"]: slot for slot in SLOTS}
        need(all(entry.get("attempted") is True and entry.get("terminated_seen") is True
                 and not entry.get("no_instance") and not entry.get("rejected")
                 for entry in journal["slots"].values()), "broker has no durable termination proof for every slot")
        # Filters safely omit expired IDs; API errors still fail the publication.
        reservations = self.client("ec2", True, self.build_region).describe_instances(Filters=[{"Name": "instance-id", "Values": ids}])["Reservations"]
        seen = set()
        for reservation in reservations:
            for item in reservation["Instances"]:
                instance_id = item["InstanceId"]
                need(instance_id in slots and instance_id not in seen, "unexpected factory instance metadata")
                seen.add(instance_id)
                tags = {tag["Key"]: tag["Value"] for tag in item.get("Tags", [])}
                slot = slots[instance_id]
                need(reservation.get("OwnerId") == self.env["FLEET_ACCOUNT"]
                     and item["State"]["Name"] == "terminated"
                     and item.get("InstanceType") == {"host": "g4dn.metal", "tile": "g4dn.xlarge"}[slot.split("-", 1)[0]]
                     and tags.get("Purpose") == "fcvm-fleet-ami-builder"
                     and tags.get("FactoryBuild") == digest(self.build_id) and tags.get("FactorySlot") == slot
                     and ("IamInstanceProfile" not in item or item["IamInstanceProfile"].get("Arn") == self.env["BUILDER_PROFILE"]),
                     "instance metadata contradicts its recorded termination")
        key = "runs/" + digest(self.build_id) + "/manifest.json"
        response = self.client("s3").get_object(Bucket=self.env["PIPELINE_BUCKET"], Key=key)
        raw = response["Body"].read(32769)
        need(len(raw) <= 32768, "factory manifest exceeds its fixed bound")
        manifest = json.loads(raw)
        tls = manifest.get("tls", {})
        need(manifest.get("version") == 1 and manifest.get("build_id") == self.build_id
             and manifest.get("source_commit") == source and manifest.get("input_sha256") == input_sha
             and DIGEST.fullmatch(manifest.get("source_tree_sha256", ""))
             and manifest.get("guard_sha256") == self.env["GUARD_SHA256"]
             and manifest.get("deadline_unix") == journal["deadline_unix"]
             and set(manifest.get("images", {})) == {"host", "tile"}
             and set(tls) == {"build_cert_sha256", "test_cert_sha256"}
             and all(DIGEST.fullmatch(value) for value in tls.values())
             and tls["build_cert_sha256"] != tls["test_cert_sha256"], "factory manifest provenance does not match")
        for kind in ("host", "tile"):
            image = manifest["images"][kind]
            validation = image.get("validation", {})
            boots = validation.get("boot_ids", [])
            need(image.get("image_id") == journal["candidates"][kind] and IMAGE.fullmatch(image["image_id"])
                 and DIGEST.fullmatch(image.get("renderer_sha256", ""))
                 and re.fullmatch(r"sha256:[0-9a-f]{64}", image.get("renderer_image_id", ""))
                 and all(validation.get(field) is True for field in ("guard", "frames", "sanitized", "tls_rotation"))
                 and all(validation.get(key) == value for key, value in tls.items())
                 and (kind != "host" or validation.get("phone_clone") is True)
                 # Every mode's tiles answered a viewer over IPv4 and IPv6 on the host's cold boot
                 # (ejc3/fcvm fleet/tools/viewer-acceptance.sh, docs/fleet/ARCHITECTURE.md).
                 and (kind != "host" or validation.get("viewer_path") is True)
                 and len(boots) == len(set(boots)) == 3
                 and all(re.fullmatch(r"[0-9a-f-]{36}", value) for value in boots), "candidate lacks the full boot/security proof")
        need(manifest["images"]["host"]["image_id"] != manifest["images"]["tile"]["image_id"]
             and manifest["images"]["host"]["renderer_image_id"] == manifest["images"]["tile"]["renderer_image_id"]
             and manifest["images"]["host"]["renderer_sha256"] == manifest["images"]["tile"]["renderer_sha256"],
             "host and tile are not one paired renderer release")
        return manifest

    def images(self, manifest, source, input_sha):
        ec2 = self.client("ec2", True, self.build_region)
        resources = []
        for kind in ("host", "tile"):
            image_id = manifest["images"][kind]["image_id"]
            rows = ec2.describe_images(ImageIds=[image_id])["Images"]
            need(len(rows) == 1, "candidate image is missing")
            image = rows[0]
            expected = {"Purpose": "fcvm-fleet", "FleetImageKind": kind,
                "GuardHelperSHA256": self.env["GUARD_SHA256"], "SourceCommit": source,
                "InputSHA256": input_sha, "PipelineBuildId": self.build_id, "PipelineSanitized": "true"}
            tags = {item["Key"]: item["Value"] for item in image.get("Tags", [])}
            need(image["OwnerId"] == self.env["FLEET_ACCOUNT"] and image.get("Public") is False
                 and image.get("State") == "available" and image.get("Architecture") == "x86_64"
                 and image.get("RootDeviceType") == "ebs" and all(tags.get(key) == value for key, value in expected.items()),
                 "candidate image is outside the private validated factory lineage")
            snapshots = [item["Ebs"]["SnapshotId"] for item in image.get("BlockDeviceMappings", []) if item.get("Ebs", {}).get("SnapshotId")]
            need(0 < len(snapshots) <= 4, "candidate has no bounded EBS snapshot set")
            found = ec2.describe_snapshots(SnapshotIds=snapshots)["Snapshots"]
            need({item["SnapshotId"] for item in found} == set(snapshots), "candidate snapshot is missing")
            for snapshot in found:
                tags = {item["Key"]: item["Value"] for item in snapshot.get("Tags", [])}
                need(snapshot["OwnerId"] == self.env["FLEET_ACCOUNT"] and snapshot.get("State") == "completed"
                     and snapshot.get("Encrypted") is True and all(tags.get(key) == value for key, value in expected.items()),
                     "candidate snapshot provenance does not match")
            resources.extend([image_id, *snapshots])
        return {self.build_region: resources}

    def regional_copy(self, target, region, original, source_region, base, expected, *, reverse=None, factory=False,
                      architecture="x86_64"):
        """Retry proven failed copies under deterministic names without deleting their receipts."""
        names = [base] + [f"{base}-copy-{attempt}" for attempt in range(2, COPY_ATTEMPTS + 1)]
        found = target.describe_images(Owners=[self.env["FLEET_ACCOUNT"]],
            Filters=[{"Name": "name", "Values": names}])["Images"]
        by_name = {image["Name"]: image for image in found}
        need(len(by_name) == len(found) and by_name.keys() <= set(names), "ambiguous regional copy names")
        description = "copy of " + original + " from " + source_region

        def status(image, name):
            if image.get("State") == "pending":
                return "pending"
            image_id = image.get("ImageId", "")
            tags = {tag["Key"]: tag["Value"] for tag in image.get("Tags", [])}
            forward = (image.get("SourceImageId"), image.get("SourceImageRegion")) == (original, source_region)
            state = image.get("State")
            need(image.get("Name") == name and IMAGE.fullmatch(image_id)
                 and image.get("OwnerId") == self.env["FLEET_ACCOUNT"] and image.get("Public") is False
                 and all(tags.get(key) == value for key, value in expected.items())
                 and (forward or (reverse == image_id and state == "available"))
                 and (not (factory or state == "failed") or image.get("Description") == description),
                 "a regional copy is outside its private image lineage")
            if state == "available":
                need(image.get("Architecture") == architecture and image.get("RootDeviceType") == "ebs",
                     "a regional copy is not an " + architecture + " EBS image")
            else:
                need(state == "failed", "a regional copy is not pending, available or failed")
            return state

        # A release copied in from the target region can use its verified original, which
        # keeps its canonical name even when the released image needed a retry suffix.
        if reverse is not None and by_name.get(base, {}).get("ImageId") == reverse:
            return reverse if status(by_name[base], base) == "available" else None
        latest = max((names.index(name) for name in by_name), default=-1)
        if latest >= 0:
            image = by_name[names[latest]]
            state = status(image, names[latest])
            if state == "available":
                return image["ImageId"]
            if state == "pending":
                return None
        next_attempt = latest + 1
        need(next_attempt < COPY_ATTEMPTS, "regional copy attempts exhausted; inspect the failed AMIs")
        name = names[next_attempt]
        token = original + "/" + region + ("/" + str(next_attempt + 1) if next_attempt else "")
        copied = target.copy_image(SourceImageId=original, SourceRegion=source_region, Name=name,
            Description=description, Encrypted=True, CopyImageTags=True, TagSpecifications=copy_snapshot_tags(),
            ClientToken=digest(token))["ImageId"]
        need(IMAGE.fullmatch(copied), "image copy returned no image identity")
        try:
            rows = target.describe_images(ImageIds=[copied])["Images"]
        except Exception as error:
            if getattr(error, "response", {}).get("Error", {}).get("Code") != "InvalidAMIID.NotFound":
                raise
            return None
        need(len(rows) <= 1, "copy image returned more than one identity")
        if not rows:
            return None
        need(rows[0].get("ImageId") == copied, "copy image returned a different identity")
        return copied if status(rows[0], name) == "available" else None

    def release_copies(self, manifest, source, input_sha):
        """The candidate pair in the release region: the candidates themselves when the factory
        builds there, else their copies, started here and found again by name on a replay.

        A copy still pending refuses; the dispatcher redrives publication every five minutes
        until its fixed publication lease ends. Returns the release-region ids and the copies'
        image ids, which promote tags validated with the originals."""
        compute = self.env["COMPUTE_REGION"]
        if self.build_region == compute:
            return {kind: manifest["images"][kind]["image_id"] for kind in ("host", "tile")}, []
        source_ec2, target = self.client("ec2", True, self.build_region), self.client("ec2", True, compute)
        expected = {"Purpose": "fcvm-fleet", "GuardHelperSHA256": self.env["GUARD_SHA256"], "SourceCommit": source,
                    "InputSHA256": input_sha, "PipelineBuildId": self.build_id, "PipelineSanitized": "true"}
        ids, pending = {}, []
        for kind in ("host", "tile"):
            original = manifest["images"][kind]["image_id"]
            rows = source_ec2.describe_images(ImageIds=[original])["Images"]
            need(len(rows) == 1 and NAME[kind].fullmatch(rows[0].get("Name", "")), "candidate image has no factory name")
            copied = self.regional_copy(target, compute, original, self.build_region, rows[0]["Name"],
                                        {**expected, "FleetImageKind": kind}, factory=True)
            if copied is None:
                pending.append(kind)
            else:
                ids[kind] = copied
        need(not pending, "release-region copies are still pending: " + ",".join(pending))
        return ids, list(ids.values())

    def store(self, manifest, input_sha, directory="store/"):
        """Copy only immutable, proof-bound source versions into runtime assets.

        The backend lock serializes the sole Fleet-prefix writer. CodeBuild and
        builders cannot write this destination; differing existing bytes refuse
        publication rather than overwriting another release.
        """
        proof = manifest.get("store", {})
        source_prefix = "runs/" + digest(self.build_id) + "/store/"
        target_prefix = "factory/" + input_sha + "/" + directory
        destination = {"bucket": self.env["ASSET_BUCKET"], "region": self.env["ASSET_REGION"], "prefix": target_prefix}
        objects = proof.get("objects", {})
        need(proof.get("bucket") == self.env["PIPELINE_BUCKET"]
             and proof.get("region") == self.env["PIPELINE_REGION"] and proof.get("prefix") == source_prefix
             and proof.get("destination") == destination and set(objects) == STORE_FILES,
             "runtime store proof is outside the fixed source and destination")
        source = self.client("s3")
        target = self.client("s3", True, self.env["ASSET_REGION"])
        for name, item in objects.items():
            need(set(item) == {"sha256", "version_id", "size"} and DIGEST.fullmatch(item.get("sha256", ""))
                 and isinstance(item.get("version_id"), str) and item["version_id"] not in {"", "null"}
                 and len(item["version_id"]) <= 1024 and type(item.get("size")) is int
                 and 0 < item["size"] < (5 * 1024**3 if name in ARCHIVES else 65536),
                 "runtime store object has no bounded immutable digest receipt")
        for name in ("parts", "sha256.json"):
            item = objects[name]
            response = source.get_object(Bucket=proof["bucket"], Key=source_prefix + name,
                VersionId=item["version_id"], ExpectedBucketOwner=self.env["CONTROL_ACCOUNT"])
            data = response["Body"].read(65537)
            need(len(data) == item["size"] and hashlib.sha256(data).hexdigest() == item["sha256"],
                 "runtime store manifest digest changed")
            if name == "parts":
                need(data == ("\n".join(f"part-{i:02d}" for i in range(16)) + "\n").encode(),
                     "runtime store is not the complete sixteen-part image")
            else:
                need(json.loads(data) == {name: objects[name]["sha256"] for name in ARCHIVES},
                     "runtime archive digests disagree with their manifest")
        existing = set()
        arguments = {"Bucket": destination["bucket"], "Prefix": target_prefix,
                     "ExpectedBucketOwner": self.env["FLEET_ACCOUNT"]}
        for _ in range(5):
            page = target.list_objects_v2(**arguments)
            existing.update(item["Key"] for item in page.get("Contents", []))
            if not page.get("IsTruncated"):
                break
            arguments["ContinuationToken"] = page["NextContinuationToken"]
        else:
            raise Refused("runtime destination exceeds the fixed object bound")
        need(existing <= {target_prefix + name for name in STORE_FILES}, "runtime destination contains unrelated objects")
        for name in sorted(STORE_FILES):
            item = objects[name]
            head = source.head_object(Bucket=proof["bucket"], Key=source_prefix + name,
                VersionId=item["version_id"], ExpectedBucketOwner=self.env["CONTROL_ACCOUNT"], ChecksumMode="ENABLED")
            checksum = base64.b64encode(bytes.fromhex(item["sha256"])).decode()
            need(head.get("VersionId") == item["version_id"] and head["ContentLength"] == item["size"]
                 and head.get("Metadata", {}).get("sha256") == item["sha256"]
                 and head.get("ChecksumSHA256") == checksum, "immutable source object receipt changed")
            key = target_prefix + name
            if key not in existing:
                response = target.copy_object(Bucket=destination["bucket"], Key=key,
                    CopySource={"Bucket": proof["bucket"], "Key": source_prefix + name, "VersionId": item["version_id"]},
                    CopySourceIfMatch=head["ETag"], ExpectedBucketOwner=self.env["FLEET_ACCOUNT"],
                    ExpectedSourceBucketOwner=self.env["CONTROL_ACCOUNT"], MetadataDirective="REPLACE",
                    Metadata={"sha256": item["sha256"], "factory-input-sha256": input_sha},
                    ServerSideEncryption="AES256", ChecksumAlgorithm="SHA256")
                need(response.get("CopySourceVersionId") == item["version_id"]
                     and response.get("CopyObjectResult", {}).get("ChecksumSHA256") == checksum,
                     "runtime copy did not confirm its content checksum")
            copied = target.head_object(Bucket=destination["bucket"], Key=key,
                ExpectedBucketOwner=self.env["FLEET_ACCOUNT"], ChecksumMode="ENABLED")
            need(copied["ContentLength"] == item["size"] and copied.get("Metadata", {}).get("sha256") == item["sha256"]
                 and copied.get("Metadata", {}).get("factory-input-sha256") == input_sha
                 and copied.get("ChecksumSHA256") == checksum,
                 "runtime destination differs; existing assets were not overwritten")

    def current(self, template, region=None):
        ec2 = self.client("ec2", True, region)
        rows = ec2.describe_launch_templates(LaunchTemplateIds=[template])["LaunchTemplates"]
        need(len(rows) == 1 and rows[0]["LaunchTemplateId"] == template, "configured template is missing")
        number = rows[0]["DefaultVersionNumber"]
        need(type(number) is int and number > 0, "template has no explicit default version")
        versions = ec2.describe_launch_template_versions(LaunchTemplateId=template, Versions=[str(number)])["LaunchTemplateVersions"]
        need(len(versions) == 1 and versions[0]["VersionNumber"] == number, "default template version is missing")
        return versions[0]

    def version_description(self, template, label, identity=None):
        return "fleet-image-" + digest((self.build_id if identity is None else identity) + "/" + template + "/" + label)

    def labelled_versions(self, template, description, region=None, image=None):
        """Every version of the template carrying the label, or None past the discovery bound.

        Given an image, only versions booting it are read: a copy region's host template keeps
        every version it was ever moved to, and one image has few of them."""
        ec2 = self.client("ec2", True, region)
        found = []
        arguments = {"LaunchTemplateId": template, "MaxResults": 100}
        if image is not None:
            arguments["Filters"] = [{"Name": "image-id", "Values": [image]}]
        for _ in range(20):
            page = ec2.describe_launch_template_versions(**arguments)
            found.extend(item for item in page["LaunchTemplateVersions"]
                         if item.get("VersionDescription") == description)
            if not page.get("NextToken"):
                return found
            arguments["NextToken"] = page["NextToken"]
        return None

    def version(self, template, current, image, label, entry=None, *, region=None, identity=None, replayable=False):
        """A new version of the template that changes only its image. A replayable one (follow_copies)
        is labelled by its base version and image, and its ClientToken comes from that label, so the
        next run finds it by the label or makes it under the same token: a doubt about it is refused
        without holding Terraform's lock for an administrator."""
        ec2 = self.client("ec2", True, region)
        description = self.version_description(template, label, identity)
        try:
            response = ec2.create_launch_template_version(LaunchTemplateId=template,
                SourceVersion=str(current["VersionNumber"]), LaunchTemplateData={"ImageId": image},
                VersionDescription=description, ClientToken=digest(description))
            created = response["LaunchTemplateVersion"]
        except Exception:
            # Never replay an uncertain create. Discover only our immutable label.
            found = self.labelled_versions(template, description, region, image if replayable else None)
            if found is None:
                if not replayable:
                    self.recovery_failed = True
                raise Refused("uncertain template create exceeds the discovery bound") from None
            if len(found) != 1:
                if not replayable:
                    self.recovery_failed = True
                raise Refused("uncertain template create is left for the next run to find by its label" if replayable
                              else "uncertain template create needs administrator reconciliation") from None
            created = found[0]
        if not (created.get("LaunchTemplateId") == template and created.get("VersionDescription") == description
                and type(created.get("VersionNumber")) is int):
            if not replayable:
                self.recovery_failed = True
            raise Refused("created version identity cannot be reconciled")
        if entry is not None:
            entry["candidate"] = created["VersionNumber"]
            self.record()
        need(created.get("LaunchTemplateId") == template and created.get("VersionDescription") == description
             and type(created.get("VersionNumber")) is int
             and created["LaunchTemplateData"].get("ImageId") == image
             and without_image(created["LaunchTemplateData"]) == without_image(current["LaunchTemplateData"]),
             "candidate version changed infrastructure configuration")
        return created["VersionNumber"]

    def select(self, template, version, region=None, identity=None):
        ec2 = self.client("ec2", True, region)
        try:
            ec2.modify_launch_template(LaunchTemplateId=template, DefaultVersion=str(version),
                ClientToken=digest((self.build_id if identity is None else identity) + "/" + template
                                   + "/default/" + str(version)))
        except Exception:
            # A lost response is resolved by reading the actual explicit default.
            if self.current(template, region)["VersionNumber"] != version:
                raise Refused("template default update was not confirmed") from None
        need(self.current(template, region)["VersionNumber"] == version, "template default update was not confirmed")

    def record(self):
        self.save(self.env["STATE_PREFIX"] + "/publications/" + digest(self.build_id), self.transaction)

    def rollback(self):
        ec2 = self.client("ec2", True)
        for template, entry in reversed(list(self.transaction["entries"].items())):
            current = self.current(template)
            if current["VersionNumber"] == entry.get("candidate"):
                # Preserve the CURRENT configuration, even during failure recovery.
                restored = self.version(template, current, entry["old_image"], "rollback-" + str(current["VersionNumber"]))
                self.select(template, restored)
            else:
                need(current["LaunchTemplateData"].get("ImageId") == entry["old_image"],
                     "another default writer prevents automatic rollback")
            candidate = entry.get("candidate")
            if candidate:
                need(self.current(template)["VersionNumber"] != candidate, "cannot delete a selected candidate version")
                result = ec2.delete_launch_template_versions(LaunchTemplateId=template, Versions=[str(candidate)])
                need(not result.get("UnsuccessfullyDeletedLaunchTemplateVersions"), "candidate version cleanup was not confirmed")
        self.transaction["status"] = "rolled_back"
        self.record()

    def retained_tiles(self, before):
        versions = {}
        for template in self.templates:
            if template["kind"] == "tile":
                key = template["region"] + "/" + template["id"]
                current = self.current(template["id"])
                need(current["VersionNumber"] == before["versions"][key]
                     and current["LaunchTemplateData"].get("ImageId") == before["tile_amis"][template["region"]][template["arch"]],
                     "retained tile template default differs from the reviewed release")
                versions[key] = current["VersionNumber"]
        return versions

    def check_reviewed_host_default(self, release, host_user_data):
        host = next(t for t in self.templates if t["kind"] == "host")
        current = self.current(host["id"])
        data = current["LaunchTemplateData"]
        need(current["VersionNumber"] == release["versions"].get(host["region"] + "/" + host["id"])
             and data.get("ImageId") == release["host_amis"][host["region"]][host["arch"]]
             and digest(data.get("UserData", "")) == host_user_data,
             "reviewed host template default differs from the release")

    def promote(self, manifest, source, input_sha, resources, fence=None, *, host_user_data=None, host_only=False):
        name = self.env["RELEASE_PARAMETER"]
        before = self.load(name, True)
        need(before.get("version") == 1 and before.get("guard_sha256") == self.env["GUARD_SHA256"]
             and type(before.get("generation")) is int and before["generation"] >= 0,
             "active release schema is incompatible")
        if before.get("build_id") == self.build_id:
            return before
        templates = self.templates
        versions = {}
        prepared_host = None
        host = next(t for t in self.templates if t["kind"] == "host")
        if host_only or host_user_data is not None:
            retained = self.retained_tiles(before)
            if host_only:
                versions = retained
                templates = [host]
        if host_user_data is not None:
            prepared_host = self.current(host["id"])
            key = host["region"] + "/" + host["id"]
            data = prepared_host["LaunchTemplateData"]
            need(prepared_host["VersionNumber"] > before["versions"][key]
                 and data.get("ImageId") == before["host_amis"][host["region"]][host["arch"]]
                 and digest(data.get("UserData", "")) == host_user_data,
                 "Terraform has not prepared the exact reviewed host bootstrap")
        self.transaction = {"status": "preparing", "build_id": self.build_id, "entries": {}, "before": before}
        # Persist the rollback image identities before changing any default.
        self.record()
        for template in templates:
            current = (prepared_host if template["kind"] == "host" else None) or self.current(template["id"])
            old_image = before[template["kind"] + "_amis"][template["region"]][template["arch"]]
            need(current["LaunchTemplateData"].get("ImageId") == old_image, "release pointer and template default disagree")
            entry = {"old_image": old_image, "old_version": current["VersionNumber"]}
            self.transaction["entries"][template["id"]] = entry
            self.record()
            entry["candidate"] = self.version(template["id"], current, manifest["images"][template["kind"]]["image_id"], "candidate", entry)
            versions[template["region"] + "/" + template["id"]] = entry["candidate"]
            self.record()
        for region, names in sorted((resources or {}).items()):
            if names:
                self.client("ec2", True, region).create_tags(Resources=names, Tags=[{"Key": "FleetImageValidated", "Value": "true"}])
        for template, entry in self.transaction["entries"].items():
            need(self.current(template)["VersionNumber"] == entry["old_version"], "template default changed during publication")
            self.select(template, entry["candidate"])
        after = copy.deepcopy(before)
        after.update(generation=before["generation"] + 1, source_sha=source, build_id=self.build_id,
                     previous={key: value for key, value in before.items() if key != "previous"})
        after["versions"] = versions
        for kind in ("host", "tile"):
            after[kind + "_amis"][self.env["COMPUTE_REGION"]]["x86_64"] = manifest["images"][kind]["image_id"]
        if fence is None:
            self.factory_fence(source, input_sha)
        else:
            fence()
        if host_only or host_user_data is not None:
            self.retained_tiles(before if host_only else after)
        if host_user_data is not None:
            self.check_reviewed_host_default(after, host_user_data)
        self.commit(name, after)
        return after

    def retire(self, release):
        """Critical only: reclaim old-image Fleet placements, never dev machines.

        This runs AFTER the pair is committed. Failure must keep the new release
        and retry reclamation, rather than rolling back to vulnerable images.
        """
        templates = {item["id"]: item for item in self.templates}
        ec2 = self.client("ec2", True)

        def eligible(instance, owner):
            tags = {item["Key"]: item["Value"] for item in instance.get("Tags", [])}
            # DescribeInstances exposes these AWS-managed, immutable tags, not
            # a LaunchTemplate object. Never trust a synthetic fallback field.
            template = templates.get(tags.get("aws:ec2launchtemplate:id"))
            if (template is None or owner != self.env["FLEET_ACCOUNT"]
                    or not re.fullmatch(r"[1-9][0-9]*", tags.get("aws:ec2launchtemplate:version", ""))):
                return False
            kind = template["kind"]
            current = release[kind + "_amis"][template["region"]][template["arch"]]
            return (instance.get("InstanceType") == {"host": "g4dn.metal", "tile": "g4dn.xlarge"}[kind]
                and tags.get("Purpose") == "fcvm-fleet-" + kind
                and IMAGE.fullmatch(instance.get("ImageId", "")) and instance["ImageId"] != current
                and instance.get("State", {}).get("Name") in {"pending", "running", "stopping", "stopped", "shutting-down"})

        ids = set()
        arguments = {"Filters": [{"Name": "tag:Purpose", "Values": ["fcvm-fleet-host", "fcvm-fleet-tile"]},
            {"Name": "instance-state-name", "Values": ["pending", "running", "stopping", "stopped", "shutting-down"]}]}
        for _ in range(20):
            page = ec2.describe_instances(**arguments)
            for reservation in page["Reservations"]:
                ids.update(item["InstanceId"] for item in reservation["Instances"] if eligible(item, reservation.get("OwnerId")))
            if not page.get("NextToken"):
                break
            arguments["NextToken"] = page["NextToken"]
        else:
            raise Refused("critical Fleet inventory exceeds its fixed bound")
        need(len(ids) <= 64, "critical Fleet inventory exceeds its fixed bound")
        if not ids:
            return
        # Recheck exact identities immediately before the only runtime mutation.
        rows = ec2.describe_instances(InstanceIds=sorted(ids))["Reservations"]
        actual = {item["InstanceId"] for reservation in rows for item in reservation["Instances"]
                  if eligible(item, reservation.get("OwnerId"))}
        need(actual == ids, "critical Fleet placement changed before reclamation")
        instances = {item["InstanceId"]: item for reservation in rows for item in reservation["Instances"]}
        spot = {item["SpotInstanceRequestId"]: item for item in instances.values() if item.get("SpotInstanceRequestId")}
        if spot:
            requests = ec2.describe_spot_instance_requests(SpotInstanceRequestIds=sorted(spot))["SpotInstanceRequests"]
            need({item["SpotInstanceRequestId"] for item in requests} == set(spot), "Fleet Spot request receipt is incomplete")
            persistent = []
            for request in requests:
                instance = spot[request["SpotInstanceRequestId"]]
                need(request.get("InstanceId") == instance["InstanceId"] and request.get("Type") in {"one-time", "persistent"},
                     "Fleet Spot request is bound to a different placement")
                if request["Type"] == "persistent":
                    tags = {item["Key"]: item["Value"] for item in request.get("Tags", [])}
                    spec = request.get("LaunchSpecification", {})
                    need(tags.get("Purpose") == "fcvm-fleet-tile" and instance["InstanceType"] == "g4dn.xlarge"
                         and spec.get("InstanceType") == instance["InstanceType"] and spec.get("ImageId") == instance["ImageId"],
                         "persistent Spot request is outside the owned tile scope")
                    need(request.get("State") in {"open", "active", "disabled", "cancelled", "closed"}, "persistent Spot request state is unknown")
                    persistent.append(request["SpotInstanceRequestId"])
            if persistent:
                # A persistent request otherwise reopens its OLD launch
                # specification when the instance is terminated.
                pending = [item["SpotInstanceRequestId"] for item in requests
                           if item["SpotInstanceRequestId"] in persistent and item["State"] not in {"cancelled", "closed"}]
                if pending:
                    ec2.cancel_spot_instance_requests(SpotInstanceRequestIds=sorted(pending))
                verified = ec2.describe_spot_instance_requests(SpotInstanceRequestIds=sorted(persistent))["SpotInstanceRequests"]
                need({item["SpotInstanceRequestId"] for item in verified} == set(persistent)
                     and all(item["State"] in {"cancelled", "closed"} for item in verified), "persistent Spot cancellation is not confirmed")
        # Cancelling a disabled request can automatically terminate its stopped
        # instance. Never mistake that expected transition for lost ownership.
        rows = ec2.describe_instances(InstanceIds=sorted(ids))["Reservations"]
        remaining = []
        for reservation in rows:
            for instance in reservation["Instances"]:
                need(instance["InstanceId"] in ids, "unexpected placement appeared during reclamation")
                if instance["State"]["Name"] not in {"terminated", "shutting-down"}:
                    need(eligible(instance, reservation.get("OwnerId")), "Fleet placement changed during cancellation")
                    remaining.append(instance["InstanceId"])
        if remaining:
            ec2.terminate_instances(InstanceIds=sorted(remaining))
        for _ in range(12):
            rows = ec2.describe_instances(InstanceIds=sorted(ids))["Reservations"]
            found = {item["InstanceId"]: item["State"]["Name"] for reservation in rows for item in reservation["Instances"]}
            if set(found) == ids and all(value == "terminated" for value in found.values()):
                return
            self.sleep(10)
        raise Refused("critical release committed; old Fleet reclamation is still pending")

    def validated_image(self, ec2, image_id, kind):
        rows = ec2.describe_images(ImageIds=[image_id])["Images"]
        need(len(rows) == 1, "published image is missing")
        image = rows[0]
        tags = {item["Key"]: item["Value"] for item in image.get("Tags", [])}
        need(image.get("ImageId") == image_id and image.get("OwnerId") == self.env["FLEET_ACCOUNT"]
             and image.get("Public") is False and image.get("State") == "available" and image.get("Architecture") == "x86_64"
             and image.get("RootDeviceType") == "ebs" and NAME[kind].fullmatch(canonical_image_name(image.get("Name", "")))
             and all(tags.get(key) == value for key, value in {
                 "Purpose": "fcvm-fleet", "FleetImageKind": kind, "FleetImageValidated": "true",
                 "GuardHelperSHA256": self.env["GUARD_SHA256"]}.items()),
             "published image is outside its private validated scope")
        return image

    def replicate(self, release):
        """Copy the committed pair into every copy region and record each region's ids.

        Runs only after the release is committed, and never changes it: a failure
        leaves the release live and is retried by the next invocation. A copy is
        found again by its name (unique per region), so a replay never starts a
        second one. The copies are not in host_amis or tile_amis: the release's
        templates are the compute region's. A copy region's host template, where the
        stack lists that region for its GPU hosts, follows the record (follow_copies).
        """
        compute = self.env["COMPUTE_REGION"]
        need(release.get("version") == 1 and type(release.get("generation")) is int
             and release.get("guard_sha256") == self.env["GUARD_SHA256"], "active release schema is incompatible")
        if self.is_drill_release(release):
            # This parameter is also an input to ordinary developer GPU launches. A staging
            # exercise never changes their selectable pair, even on an explicit replicate retry.
            previous = release.get("previous")
            need(isinstance(previous, dict) and not self.is_drill_release(previous)
                 and type(previous.get("generation")) is int
                 and previous["generation"] < release["generation"],
                 "staging drill has no ordinary release to replicate")
            return self.replicate(previous)
        sources = {kind: release[kind + "_amis"][compute]["x86_64"] for kind in ("host", "tile")}
        need(all(IMAGE.fullmatch(item) for item in sources.values()) and sources["host"] != sources["tile"],
             "invalid published image identities")
        source = self.client("ec2", True)
        published = {kind: self.validated_image(source, image_id, kind) for kind, image_id in sources.items()}
        images, pending = {compute: dict(sources)}, []
        for region in self.copy_regions:
            ec2 = self.client("ec2", True, region)
            images[region] = {}
            for kind in ("host", "tile"):
                source_image = published[kind]
                reverse = source_image.get("SourceImageId") if source_image.get("SourceImageRegion") == region else None
                copied = self.regional_copy(ec2, region, sources[kind], compute, canonical_image_name(source_image["Name"]), {
                    "Purpose": "fcvm-fleet", "FleetImageKind": kind, "FleetImageValidated": "true",
                    "GuardHelperSHA256": self.env["GUARD_SHA256"]}, reverse=reverse)
                if copied is None:
                    pending.append(region + "/" + kind)
                else:
                    images[region][kind] = copied
        need(not pending, "regional AMI copies are still pending: " + ",".join(pending))
        try:
            current = self.load(self.copies_parameter, True)
        except Exception as error:
            if getattr(error, "response", {}).get("Error", {}).get("Code") != "ParameterNotFound":
                raise
            current = None
        # The previous release's images in every region stay named, so retention keeps them for rollback.
        if current and current.get("build_id") != release.get("build_id", ""):
            previous = current.get("images", {})
        else:
            previous = (current or {}).get("previous_images", {})
        record = {"version": 1, "generation": release["generation"], "build_id": release.get("build_id", ""),
                  "source_sha": release.get("source_sha", ""), "images": images, "previous_images": previous}
        if current != record:
            try:
                self.save(self.copies_parameter, record, True)
            except Exception:
                # A lost acknowledgement is resolved by reading the record back.
                pass
        need(self.load(self.copies_parameter, True) == record, "image copy record was not confirmed")
        return record

    # What a copy-region host version's label is made under, in place of a build: the label names
    # the region, the version it was made from and the image, so every run wanting that change
    # finds the same version.
    COPY_FOLLOW_IDENTITY = "copy-region-host"

    def follow_copies(self, record):
        """Point each copy region's host template at that region's copy of the released host.

        Runs after replicate() has confirmed the record, so a copy region's hosts follow every
        release and rollback of the compute region and never run ahead of their copy. It is not
        part of the release's transaction: the release is already committed, and a failure here
        leaves it live for the next publication, redrive or replicate-active-release to finish.
        Each new default differs from the current one only in ImageId and is labelled by its
        region, the version it was made from and the image, so a replay selects the version an
        earlier run made instead of making another. An uncertain create is never replayed in the
        same run (version()); it releases the lock, and the next run finds it by its label.
        """
        for template in self.copy_templates:
            region = template["region"]
            image = ((record.get("images") or {}).get(region) or {}).get("host")
            need(isinstance(image, str) and IMAGE.fullmatch(image), "the copy record names no host image in a copy region")
            self.validated_image(self.client("ec2", True, region), image, "host")
            current = self.current(template["id"], region)
            if current["LaunchTemplateData"].get("ImageId") == image:
                continue
            label = region + "/" + str(current["VersionNumber"]) + "/" + image
            description = self.version_description(template["id"], label, self.COPY_FOLLOW_IDENTITY)
            found = self.labelled_versions(template["id"], description, region, image)
            need(found is not None, "copy-region host version discovery exceeds its bound")
            need(len(found) <= 1, "a copy-region host version label is ambiguous")
            if found:
                made = found[0]
                need(made.get("LaunchTemplateId") == template["id"] and type(made.get("VersionNumber")) is int
                     and made["LaunchTemplateData"].get("ImageId") == image
                     and without_image(made["LaunchTemplateData"]) == without_image(current["LaunchTemplateData"]),
                     "candidate version changed infrastructure configuration")
                number = made["VersionNumber"]
            else:
                number = self.version(template["id"], current, image, label, region=region,
                                      identity=self.COPY_FOLLOW_IDENTITY, replayable=True)
            self.select(template["id"], number, region, self.COPY_FOLLOW_IDENTITY)

    def spread(self, release):
        """Replicate the committed release, then move the copy regions' host templates onto it."""
        record = self.replicate(release)
        self.follow_copies(record)
        return record

    @classmethod
    def is_drill_release(cls, release):
        source = release.get("source_sha")
        build = str(release.get("build_id", ""))
        identities = cls.RETIRED_DRILL_IDENTITIES + tuple(drill["identity"] for drill in cls.DRILLS.values())
        return (source in cls.RETIRED_DRILL_SOURCES or any(source == drill["source"] for drill in cls.DRILLS.values())
                or any(build.startswith(identity + ":") for identity in identities))

    def run_replicate(self, event):
        need(event == {"action": "replicate-active-release"}, "image copy accepts no caller configuration")
        self.build_id = "replicate-active-release"
        with self.publication_lock():
            release = self.load(self.env["RELEASE_PARAMETER"], True)
            record = self.spread(release)
            self.retain(release, record)
        return {"status": "replicated", "generation": record["generation"]}

    def retirable(self, image, region):
        """Whether retention may remove an image nothing needs. Only the fleet's own private
        images with Purpose=fcvm-fleet, and of those only:
        - a copy this publisher made with CopyImage (release-region and copy-region copies);
        - a factory candidate outside the build region (from before the factory moved; in the
          build region dispatch.py retains candidates);
        - an image built by hand with build-ami.sh that was never validated (the bootstrap
          catalog's images are validated, and Terraform tags them) and is HANDMADE_DAYS old.
        """
        tags = {item["Key"]: item["Value"] for item in image.get("Tags", [])}
        if not (IMAGE.fullmatch(image.get("ImageId", "")) and image.get("OwnerId") == self.env["FLEET_ACCOUNT"]
                and image.get("Public") is False and tags.get("Purpose") == "fcvm-fleet"
                and image.get("State") in {"available", "failed"}):
            return False
        try:
            age = self.clock() - datetime.datetime.fromisoformat(image.get("CreationDate", "").replace("Z", "+00:00")).timestamp()
        except ValueError:
            return False
        name = image.get("Name", "")
        described = COPY_DESCRIPTION.fullmatch(image.get("Description", ""))
        if described:
            # A copy younger than a publication lease may belong to a publication still in progress.
            return ((image.get("SourceImageId"), image.get("SourceImageRegion")) == described.groups()
                    and any(NAME[kind].fullmatch(canonical_image_name(name)) for kind in NAME) and age >= RETAIN_MIN_DAYS * 86400)
        if FACTORY_NAME.fullmatch(name):
            return (region != self.build_region and tags.get("PipelineSanitized") == "true"
                    and tags.get("PipelineBuildId", "").startswith(self.env["PROJECT_NAME"] + ":")
                    and age >= RETAIN_MIN_DAYS * 86400)
        if HANDMADE_NAME.fullmatch(name) and "FleetImageValidated" not in tags and "PipelineSanitized" not in tags:
            return age >= HANDMADE_DAYS * 86400
        return False

    def prod_pointer(self, name):
        """A production release pointer, or None while there is none."""
        try:
            return self.load(name, True)
        except Exception as error:
            if getattr(error, "response", {}).get("Error", {}).get("Code") == "ParameterNotFound":
                return None
            raise

    def prod_release(self):
        """The AMIs pinned by production. Only an absent pointer leaves nothing pinned."""
        value = self.prod_pointer(self.env["PROD_RELEASE_PARAMETER"])
        return {} if value is None else production_image_ids(value, self.env["COMPUTE_REGION"])

    def retain(self, release, record):
        """Deregister the retirable images (retirable()) that nothing needs, and delete their snapshots.

        Kept: the active release and the previous one (the release pointer and the copy record
        name both), every configured launch template's default image (a copy region's host
        template's too), every image an instance or an open Spot request in the region uses,
        and every copy of a kept image or image a kept copy was made from, in any region (so a
        record without previous_images still keeps the previous release's copies). At most
        RETAIN_LIMIT images go per region and run. A snapshot is eligible for deletion only if
        CopyImage stamped its provenance at creation. Eligible snapshots are tagged FleetRetired
        before deregistration, so a failed deletion is retried."""
        keep = set()
        # Prod's release and its previous one (ProdPublisher): prod launches from them while staging moves on.
        for ids in self.prod_release().values():
            keep.update(ids)
        for bundle in (release, release.get("previous") or {}):
            for key in ("host_amis", "tile_amis"):
                for arches in bundle.get(key, {}).values():
                    keep.update(arches.values())
        for field in ("images", "previous_images"):
            for kinds in record.get(field, {}).values():
                keep.update(kinds.values())
        keep.update(self.current(template["id"], template["region"])["LaunchTemplateData"].get("ImageId")
                    for template in self.templates + self.copy_templates)
        regions = sorted({self.env["COMPUTE_REGION"], self.build_region, *self.copy_regions})
        return self.remove_unneeded(keep, regions, self.retirable)

    def remove_unneeded(self, keep, regions, retirable, sweep=True):
        """Deregister the images `retirable` admits in `regions` that nothing in `keep` (or an instance, an
        open Spot request or a copy link to a kept image) needs, at most RETAIN_LIMIT per region and run.
        `sweep` also deletes snapshots an earlier run marked FleetRetired and could not delete; a mark does
        not say which track made it, so only the pair's run sweeps, as it did before the renders track."""
        listed = {}
        for region in regions:
            ec2 = self.client("ec2", True, region)
            arguments = {"Filters": [{"Name": "instance-state-name",
                                      "Values": ["pending", "running", "stopping", "stopped", "shutting-down"]}]}
            for _ in range(20):
                page = ec2.describe_instances(**arguments)
                keep.update(item.get("ImageId") for reservation in page["Reservations"] for item in reservation["Instances"])
                if not page.get("NextToken"):
                    break
                arguments["NextToken"] = page["NextToken"]
            else:
                raise Refused("instance inventory exceeds its fixed bound; nothing was removed")
            requests = ec2.describe_spot_instance_requests(Filters=[{"Name": "state", "Values": ["open", "active", "disabled"]}])
            keep.update(item.get("LaunchSpecification", {}).get("ImageId") for item in requests["SpotInstanceRequests"])
            listed[region] = ec2.describe_images(Owners=[self.env["FLEET_ACCOUNT"]],
                Filters=[{"Name": "tag:Purpose", "Values": ["fcvm-fleet"]}])["Images"]
        # Copies are linked to their sources across regions: keep both ends of every link to a kept image.
        links = [(image["ImageId"], image.get("SourceImageId")) for images in listed.values() for image in images
                 if image.get("SourceImageId")]
        for _ in range(len(links) + 1):
            grown = {a for a, b in links if b in keep} | {b for a, b in links if a in keep}
            if grown <= keep:
                break
            keep |= grown
        removed = {}
        for region in regions:
            ec2 = self.client("ec2", True, region)
            for snapshot in (self.copy_snapshots(ec2) if sweep else []):
                self.delete_retired_snapshot(ec2, snapshot)
            stale = sorted((image for image in listed[region] if retirable(image, region) and image["ImageId"] not in keep),
                           key=lambda image: image["ImageId"])
            removed[region] = []
            for image in stale[:RETAIN_LIMIT]:
                mapped = [item["Ebs"]["SnapshotId"] for item in image.get("BlockDeviceMappings", [])
                          if item.get("Ebs", {}).get("SnapshotId")]
                snapshots = self.copy_snapshots(ec2, mapped) if mapped else []
                if snapshots:
                    ec2.create_tags(Resources=snapshots, Tags=[{"Key": "FleetRetired", "Value": "true"}])
                ec2.deregister_image(ImageId=image["ImageId"])
                for snapshot in snapshots:
                    self.delete_retired_snapshot(ec2, snapshot)
                removed[region].append(image["ImageId"])
        return removed

    def copy_snapshots(self, ec2, mapped=None):
        scope = {"Name": "tag:FleetRetired", "Values": ["true"]} if mapped is None else {"Name": "snapshot-id", "Values": mapped}
        snapshots = ec2.describe_snapshots(OwnerIds=[self.env["FLEET_ACCOUNT"]], MaxResults=RETAIN_LIMIT, Filters=[
            {"Name": "tag:" + COPY_SNAPSHOT_TAG, "Values": ["true"]}, scope])["Snapshots"]
        owned = []
        for snapshot in snapshots:
            tags = {item["Key"]: item["Value"] for item in snapshot.get("Tags", [])}
            if (snapshot.get("OwnerId") == self.env["FLEET_ACCOUNT"] and tags.get(COPY_SNAPSHOT_TAG) == "true"
                    and (tags.get("FleetRetired") == "true" if mapped is None else snapshot["SnapshotId"] in mapped)):
                owned.append(snapshot["SnapshotId"])
        return owned

    @staticmethod
    def delete_retired_snapshot(ec2, snapshot):
        try:
            ec2.delete_snapshot(SnapshotId=snapshot)
        except Exception as error:
            # Still in use by an image whose deregistration has not landed: the next run retries.
            if getattr(error, "response", {}).get("Error", {}).get("Code") not in {"InvalidSnapshot.InUse", "InvalidSnapshot.NotFound"}:
                raise

    def finish(self, result, source, input_sha):
        name, request = self.request(source, input_sha)
        if request["priority"] == "critical":
            try:
                self.retire(result)
            except Exception:
                request["status"] = "awaiting-publish"
                self.save(name, request)
                raise
        # Before the request is promoted: a failure leaves it awaiting publication, and the
        # dispatcher redrives it until the copies, their record and the copy regions' host
        # templates are confirmed.
        record = self.spread(result)
        request.update(status="promoted", generation=result["generation"])
        self.save(name, request)
        # After promotion: a failure here is raised, and the next publication retries it.
        self.retain(result, record)
        return {"status": "promoted", "generation": result["generation"]}

    def factory_replay_superseded(self, active, prior):
        # A duplicate success event can arrive while dispatch still names this build active.
        # A completed publication may finish idempotently while it is the live receipt,
        # but there is never a second publication of that build after a move or withdrawal.
        previous = active.get("previous") or {}
        return ((prior is not None and prior.get("status") in {"committed", "withdrawn"})
                or (str(active.get("build_id", "")).startswith(self.ROLLBACK_PREFIX)
                    and previous.get("build_id") == self.build_id))

    def run(self, event):
        if isinstance(event, dict) and event.get("action") == "replicate-active-release":
            return self.run_replicate(event)
        if isinstance(event, dict) and event.get("action") == "activate-reviewed-seed":
            return self.run_seed(event)
        if isinstance(event, dict) and event.get("action") == "activate-reviewed-phone-release":
            return self.run_phone_release(event)
        if isinstance(event, dict) and event.get("action") == "activate-reviewed-renderer-release":
            return self.run_renderer_release(event)
        if isinstance(event, dict) and event.get("action") == "activate-reviewed-potato-release":
            return self.run_potato_release(event)
        if isinstance(event, dict) and event.get("action") == "activate-reviewed-potato-host-fix":
            return self.run_potato_host_fix(event)
        if isinstance(event, dict) and event.get("action") == "activate-reviewed-stride-release":
            return self.run_stride_release(event)
        if isinstance(event, dict) and event.get("action") == "activate-reviewed-retake-host-release":
            return self.run_retake_host_release(event)
        if isinstance(event, dict) and event.get("action") == "activate-reviewed-held-stamp-host-release":
            return self.run_held_stamp_host_release(event)
        if isinstance(event, dict) and event.get("action") == "activate-reviewed-windows-host-release":
            return self.run_windows_host_release(event)
        if isinstance(event, dict) and event.get("action") == "activate-reviewed-restore-host-release":
            return self.run_restore_host_release(event)
        if isinstance(event, dict) and event.get("action") == "activate-reviewed-ipv4-host-release":
            return self.run_ipv4_host_release(event)
        if isinstance(event, dict) and event.get("action") == "activate-reviewed-generation-eleven-rollback":
            return self.run_generation_eleven_rollback(event)
        if isinstance(event, dict) and event.get("action") == "activate-reviewed-ena-host-release":
            return self.run_ena_host_release(event)
        if isinstance(event, dict) and event.get("action") in self.DRILLS:
            return self.run_drill(event)
        # A factory build that was already running when the factory was paused
        # (fcvm_ami_factory_paused) still finishes and asks to publish: refuse it. The reviewed
        # actions above are how a release is changed while paused.
        need(self.env.get("FACTORY_PAUSED") != "true", "factory promotion is paused (fcvm_ami_factory_paused)")
        if (self.renders is not None and isinstance(event, dict) and isinstance(event.get("detail"), dict)
                and event["detail"].get("project-name") == self.renders["project"]):
            return self.run_renders(event)
        build, source, input_sha = self.event(event)
        active = self.load(self.env["RELEASE_PARAMETER"], True)
        manifest = None
        resources = None
        if active.get("build_id") != self.build_id:
            prior = self.prior_transaction()
            if self.factory_replay_superseded(active, prior):
                return {"status": "superseded", "reason": "committed_release_is_no_longer_live"}
            if prior and prior.get("status") == "rolled_back":
                name, request = self.request(source, input_sha)
                request.update(status="failed", message="publication rolled back; automatic replay refused")
                self.save(name, request)
                return {"status": "failed", "reason": "rolled_back"}
            self.request(source, input_sha)
            self.source_fence(source)
            manifest = self.proof(build, source, input_sha)
            resources = self.images(manifest, source, input_sha)
            # Large content transfers need not hold the infrastructure state lock.
            self.store(manifest, input_sha)
            targets, copies = self.release_copies(manifest, source, input_sha)
            if copies:
                resources[self.env["COMPUTE_REGION"]] = copies
        with self.publication_lock():
            active = self.load(self.env["RELEASE_PARAMETER"], True)
            if active.get("build_id") == self.build_id:
                self.committed = True
                return self.finish(active, source, input_sha)
            # An event that observed the same live receipt on entry did not prepare an image
            # pair and cannot start another publication if that receipt moves while it waits.
            if manifest is None or self.factory_replay_superseded(active, self.prior_transaction()):
                return {"status": "superseded", "reason": "committed_release_is_no_longer_live"}
            self.request(source, input_sha)
            self.factory_fence(source, input_sha)
            need(self.proof(build, source, input_sha) == manifest,
                 "factory proof changed before the publication lock")
            released = {"images": {kind: {"image_id": image} for kind, image in targets.items()}}
            result = self.promote(released, source, input_sha, resources)
            return self.finish(result, source, input_sha)

    # ---------------------------------------------------------------------------------------- renders track

    def renders_request(self, source, input_sha):
        name = self.env["STATE_PREFIX"] + "/renders/requests/" + input_sha
        value = self.load(name)
        need(value.get("request_id") == input_sha and value.get("input_sha256") == input_sha
             and value.get("source_sha") == source and value.get("build_id") == self.build_id
             and value.get("track") == "renders" and value.get("priority") in {"normal", "critical"},
             "accepted request provenance changed")
        return name, value

    def renders_fence(self, source, input_sha):
        """The renders queue still names this build, its request is live, and the source does not precede
        the active renders release's."""
        need(self.load(self.env["STATE_PREFIX"] + "/renders/control").get("active") == self.build_id,
             "a superseded build cannot publish")
        _, request = self.renders_request(source, input_sha)
        need(request.get("status") not in {"superseded", "failed"}, "a superseded build cannot publish")
        self.renders_source_fence(source)

    def renders_source_fence(self, source):
        need(SHA.fullmatch(source), "invalid factory source")
        active = self.load(self.renders["release_parameter"], True)
        if active.get("source_sha") and active["source_sha"] != source:
            need(SHA.fullmatch(active["source_sha"]), "active renders release source is invalid")
            self.strict_source_edge(active["source_sha"], source)

    def renders_proof(self, build, source, input_sha):
        """The renders build's journal, its two terminated builders and its manifest, as proof() checks the pair's."""
        prefix = self.env["STATE_PREFIX"]
        need(self.load(prefix + "/renders/control").get("active") == self.build_id, "a superseded build cannot publish")
        journal = self.load(prefix + "/builds/" + digest(self.build_id))
        need(journal.get("build_id") == self.build_id and journal.get("source_sha") == source
             and journal.get("input_sha256") == input_sha and journal.get("request_id") == input_sha
             and set(journal.get("slots", {})) == RENDERS_SLOTS and set(journal.get("candidates", {})) == {"renders"}
             and journal["deadline_unix"] == int(build["startTime"].timestamp()) + execution_lease_seconds(build)
             and build["endTime"].timestamp() <= journal["deadline_unix"], "broker proof does not match this completed build")
        slots = {journal["slots"][slot].get("instance_id", ""): slot for slot in RENDERS_SLOTS}
        need(len(slots) == 2 and all(re.fullmatch(r"i-[0-9a-f]{17}", item) for item in slots),
             "broker has no two distinct instance receipts")
        need(all(entry.get("attempted") is True and entry.get("terminated_seen") is True
                 and not entry.get("no_instance") and not entry.get("rejected")
                 for entry in journal["slots"].values()), "broker has no durable termination proof for every slot")
        reservations = self.client("ec2", True, self.build_region).describe_instances(
            Filters=[{"Name": "instance-id", "Values": sorted(slots)}])["Reservations"]
        seen = set()
        for reservation in reservations:
            for item in reservation["Instances"]:
                instance_id = item["InstanceId"]
                need(instance_id in slots and instance_id not in seen, "unexpected factory instance metadata")
                seen.add(instance_id)
                tags = {tag["Key"]: tag["Value"] for tag in item.get("Tags", [])}
                need(reservation.get("OwnerId") == self.env["FLEET_ACCOUNT"] and item["State"]["Name"] == "terminated"
                     and item.get("InstanceType") == RENDERS_TYPE and tags.get("Purpose") == "fcvm-fleet-ami-builder"
                     and tags.get("FactoryBuild") == digest(self.build_id) and tags.get("FactorySlot") == slots[instance_id]
                     and ("IamInstanceProfile" not in item or item["IamInstanceProfile"].get("Arn") == self.renders["builder_profile"]),
                     "instance metadata contradicts its recorded termination")
        response = self.client("s3").get_object(Bucket=self.env["PIPELINE_BUCKET"], Key="runs/" + digest(self.build_id) + "/manifest.json")
        raw = response["Body"].read(32769)
        need(len(raw) <= 32768, "factory manifest exceeds its fixed bound")
        manifest = json.loads(raw)
        need(manifest.get("version") == 1 and manifest.get("track") == "renders" and manifest.get("build_id") == self.build_id
             and manifest.get("source_commit") == source and manifest.get("input_sha256") == input_sha
             and DIGEST.fullmatch(manifest.get("source_tree_sha256", ""))
             and manifest.get("guard_sha256") == self.env["GUARD_SHA256"]
             and manifest.get("deadline_unix") == journal["deadline_unix"]
             and set(manifest.get("images", {})) == {"renders"} and "tls" not in manifest,
             "factory manifest provenance does not match")
        image = manifest["images"]["renders"]
        record, validation = image.get("build"), image.get("validation", {})
        need(isinstance(record, dict) and set(record) == RENDERS_RECORD and record["fcvm_commit"] == source
             and SHA.fullmatch(str(record["kitesurf_commit"])) and DIGEST.fullmatch(str(record["bundle_sha256"]))
             and KERNEL_RELEASE.fullmatch(str(record["kernel_release"]))
             and isinstance(record["boot_params"], str) and 0 < len(record["boot_params"]) <= 512
             and type(record["hugepages"]) is int and record["hugepages"] > 0,
             "the renders build record does not name this build's commit and an fcvm kernel")
        boots = validation.get("boot_ids", [])
        need(image.get("image_id") == journal["candidates"]["renders"] and IMAGE.fullmatch(image["image_id"])
             and image.get("architecture") == "arm64"
             and all(validation.get(field) is True for field in
                     ("guard", "sanitized", "launch_path", "renders_host", "renders_agent", "renders_unit"))
             and validation.get("renders_host_problem_count") == 0
             and validation.get("kernel_release") == record["kernel_release"]
             and len(boots) == len(set(boots)) == 3 and all(UUID.fullmatch(str(value)) for value in boots),
             "candidate lacks the full boot/security proof")
        need(validation.get("starts_unit") is True or all(t["kind"] != "starts" for t in self.renders["templates"]),
             "candidate has no proof of its Starts role, which the Starts host's template boots")
        return manifest

    def renders_resources(self, manifest, source, input_sha):
        """The candidate and its snapshots in the build region, which promotion marks validated."""
        ec2 = self.client("ec2", True, self.build_region)
        image_id = manifest["images"]["renders"]["image_id"]
        rows = ec2.describe_images(ImageIds=[image_id])["Images"]
        need(len(rows) == 1, "candidate image is missing")
        image = rows[0]
        expected = {"Purpose": "fcvm-fleet", "FleetImageKind": "renders", "GuardHelperSHA256": self.env["GUARD_SHA256"],
                    "SourceCommit": source, "InputSHA256": input_sha, "PipelineBuildId": self.build_id, "PipelineSanitized": "true"}
        tags = {item["Key"]: item["Value"] for item in image.get("Tags", [])}
        need(image["OwnerId"] == self.env["FLEET_ACCOUNT"] and image.get("Public") is False
             and image.get("State") == "available" and image.get("Architecture") == "arm64"
             and image.get("RootDeviceType") == "ebs" and RENDERS_NAME.fullmatch(image.get("Name", ""))
             and all(tags.get(key) == value for key, value in expected.items()),
             "candidate image is outside the private validated factory lineage")
        snapshots = [item["Ebs"]["SnapshotId"] for item in image.get("BlockDeviceMappings", []) if item.get("Ebs", {}).get("SnapshotId")]
        need(0 < len(snapshots) <= 4, "candidate has no bounded EBS snapshot set")
        found = ec2.describe_snapshots(SnapshotIds=snapshots)["Snapshots"]
        need({item["SnapshotId"] for item in found} == set(snapshots), "candidate snapshot is missing")
        for snapshot in found:
            tags = {item["Key"]: item["Value"] for item in snapshot.get("Tags", [])}
            need(snapshot["OwnerId"] == self.env["FLEET_ACCOUNT"] and snapshot.get("State") == "completed"
                 and snapshot.get("Encrypted") is True and all(tags.get(key) == value for key, value in expected.items()),
                 "candidate snapshot provenance does not match")
        return {self.build_region: [image_id, *snapshots]}, image["Name"], expected

    def renders_release_copy(self, manifest, name, expected):
        """The candidate in the release region: itself when built there, else its copy (pending refuses)."""
        compute = self.env["COMPUTE_REGION"]
        original = manifest["images"]["renders"]["image_id"]
        if self.build_region == compute:
            return original, []
        copied = self.regional_copy(self.client("ec2", True, compute), compute, original, self.build_region, name,
                                    expected, factory=True, architecture="arm64")
        need(copied is not None, "release-region copies are still pending: renders")
        return copied, [copied]

    def promote_renders(self, manifest, target, source, input_sha, resources):
        """The renders pointer and the template of each host class that exists: one transaction, each new
        version differing from the current default only in ImageId."""
        name = self.renders["release_parameter"]
        before = self.load(name, True)
        need(before.get("version") == 1 and before.get("track") == "renders" and before.get("guard_sha256") == self.env["GUARD_SHA256"]
             and type(before.get("generation")) is int and before["generation"] >= 0, "active renders release schema is incompatible")
        if before.get("build_id") == self.build_id:
            return before
        compute = self.env["COMPUTE_REGION"]
        self.transaction = {"status": "preparing", "build_id": self.build_id, "entries": {}, "before": before}
        self.record()
        versions = {}
        for template in self.renders["templates"]:
            current = self.current(template["id"])
            old_image = ((before.get("renders_amis") or {}).get(template["region"]) or {}).get("arm64")
            need(current["LaunchTemplateData"].get("ImageId") == old_image, "renders release pointer and template default disagree")
            entry = {"old_image": old_image, "old_version": current["VersionNumber"]}
            self.transaction["entries"][template["id"]] = entry
            self.record()
            entry["candidate"] = self.version(template["id"], current, target, "candidate", entry)
            versions[template["region"] + "/" + template["id"]] = entry["candidate"]
            self.record()
        for region, names in sorted(resources.items()):
            if names:
                self.client("ec2", True, region).create_tags(Resources=names, Tags=[{"Key": "FleetImageValidated", "Value": "true"}])
        for template, entry in self.transaction["entries"].items():
            need(self.current(template)["VersionNumber"] == entry["old_version"], "template default changed during publication")
            self.select(template, entry["candidate"])
        amis = {self.build_region: {"arm64": manifest["images"]["renders"]["image_id"]}, compute: {"arm64": target}}
        after = {"version": 1, "track": "renders", "generation": before["generation"] + 1, "source_sha": source,
                 "build_id": self.build_id, "guard_sha256": self.env["GUARD_SHA256"], "renders_amis": amis,
                 "versions": versions, "build": manifest["images"]["renders"]["build"],
                 "previous": {key: value for key, value in before.items() if key not in ("previous", "build")}}
        self.renders_fence(source, input_sha)
        self.commit(name, after)
        return after

    def retire_renders(self, release):
        """Critical only, after the release is committed: terminate the hosts of each class launched from the
        class's template on another image. A failure keeps the release and is retried, as retire() does."""
        classes = {item["id"]: RENDERS_CLASSES[item["kind"]] for item in self.renders["templates"]}
        current = release["renders_amis"][self.env["COMPUTE_REGION"]]["arm64"]
        ec2 = self.client("ec2", True)
        states = ["pending", "running", "stopping", "stopped", "shutting-down"]

        def eligible(instance, owner):
            tags = {item["Key"]: item["Value"] for item in instance.get("Tags", [])}
            return (owner == self.env["FLEET_ACCOUNT"]
                    and classes.get(tags.get("aws:ec2launchtemplate:id")) == (tags.get("Purpose"), instance.get("InstanceType"))
                    and re.fullmatch(r"[1-9][0-9]*", tags.get("aws:ec2launchtemplate:version", "")) is not None
                    and IMAGE.fullmatch(instance.get("ImageId", "")) is not None and instance["ImageId"] != current
                    and instance.get("State", {}).get("Name") in states)

        rows = ec2.describe_instances(Filters=[{"Name": "tag:Purpose", "Values": [purpose for purpose, _ in RENDERS_CLASSES.values()]},
                                               {"Name": "instance-state-name", "Values": states}])
        need(not rows.get("NextToken"), "renders inventory exceeds its fixed bound")
        instances = {item["InstanceId"]: item for reservation in rows["Reservations"] for item in reservation["Instances"]
                     if eligible(item, reservation.get("OwnerId"))}
        need(len(instances) <= 8, "renders inventory exceeds its fixed bound")
        if not instances:
            return
        spot = sorted(item["SpotInstanceRequestId"] for item in instances.values() if item.get("SpotInstanceRequestId"))
        if spot:
            requests = ec2.describe_spot_instance_requests(SpotInstanceRequestIds=spot)["SpotInstanceRequests"]
            need({item["SpotInstanceRequestId"] for item in requests} == set(spot)
                 and all(item.get("Type") == "one-time" for item in requests),
                 "a renders host's Spot request is not the coordinator's one-time request")
        live = [i for i, item in instances.items() if item["State"]["Name"] not in {"terminated", "shutting-down"}]
        if live:
            ec2.terminate_instances(InstanceIds=sorted(live))
        for _ in range(12):
            rows = ec2.describe_instances(InstanceIds=sorted(instances))["Reservations"]
            found = {item["InstanceId"]: item["State"]["Name"] for reservation in rows for item in reservation["Instances"]}
            if set(found) == set(instances) and all(value == "terminated" for value in found.values()):
                return
            self.sleep(10)
        raise Refused("critical renders release committed; old renders host reclamation is still pending")

    def retirable_renders(self, image, region):
        """The renders track's own images that retention may remove: its copies, and its factory candidates
        outside the build region (dispatch.py collects those inside it). Never a pair image."""
        tags = {item["Key"]: item["Value"] for item in image.get("Tags", [])}
        if not (IMAGE.fullmatch(image.get("ImageId", "")) and image.get("OwnerId") == self.env["FLEET_ACCOUNT"]
                and image.get("Public") is False and tags.get("Purpose") == "fcvm-fleet"
                and tags.get("FleetImageKind") == "renders" and image.get("State") in {"available", "failed"}):
            return False
        try:
            age = self.clock() - datetime.datetime.fromisoformat(image.get("CreationDate", "").replace("Z", "+00:00")).timestamp()
        except ValueError:
            return False
        name = image.get("Name", "")
        if not RENDERS_NAME.fullmatch(canonical_image_name(name)) or age < RETAIN_MIN_DAYS * 86400:
            return False
        described = COPY_DESCRIPTION.fullmatch(image.get("Description", ""))
        if described:
            return (image.get("SourceImageId"), image.get("SourceImageRegion")) == described.groups()
        return (region != self.build_region and tags.get("PipelineSanitized") == "true"
                and tags.get("PipelineBuildId", "").startswith(self.renders["project"] + ":"))

    def retain_renders(self, release):
        """Remove the renders images nothing needs: kept are the active and previous renders releases (both
        regions), production's two (ProdRendersPublisher), every class's template's default image, and what
        instances and Spot requests use."""
        prod = self.prod_pointer(self.env["PROD_RELEASE_PARAMETER"] + "-renders")
        keep = set() if prod is None else production_renders_images(prod)
        for bundle in (release, release.get("previous") or {}):
            for arches in (bundle.get("renders_amis") or {}).values():
                keep.update(arches.values())
        keep.update(self.current(template["id"], template["region"])["LaunchTemplateData"].get("ImageId")
                    for template in self.renders["templates"])
        return self.remove_unneeded(keep, sorted({self.env["COMPUTE_REGION"], self.build_region}), self.retirable_renders, sweep=False)

    def finish_renders(self, result, source, input_sha):
        name, request = self.renders_request(source, input_sha)
        if request["priority"] == "critical":
            try:
                self.retire_renders(result)
            except Exception:
                request["status"] = "awaiting-publish"
                self.save(name, request)
                raise
        request.update(status="promoted", generation=result["generation"])
        self.save(name, request)
        self.retain_renders(result)
        return {"status": "promoted", "generation": result["generation"]}

    def run_renders(self, event):
        """Publish a successful renders build: its own proof, store, copy, pointer and template."""
        need(self.renders["enabled"], "the renders track is off (fcvm_ami_renders_track_enabled)")
        build, source, input_sha = self.event(event, self.renders["project"])
        pointer = self.renders["release_parameter"]
        active = self.load(pointer, True)
        manifest = None
        if active.get("build_id") != self.build_id:
            prior = self.prior_transaction()
            if prior is not None and prior.get("status") == "committed":
                return {"status": "superseded", "reason": "committed_release_is_no_longer_live"}
            if prior and prior.get("status") == "rolled_back":
                name, request = self.renders_request(source, input_sha)
                request.update(status="failed", message="publication rolled back; automatic replay refused")
                self.save(name, request)
                return {"status": "failed", "reason": "rolled_back"}
            self.renders_request(source, input_sha)
            self.renders_source_fence(source)
            manifest = self.renders_proof(build, source, input_sha)
            resources, image_name, expected = self.renders_resources(manifest, source, input_sha)
            # Large content transfers need not hold the infrastructure state lock.
            self.store(manifest, input_sha, "renders/store/")
            target, copies = self.renders_release_copy(manifest, image_name, expected)
            if copies:
                resources[self.env["COMPUTE_REGION"]] = copies
        with self.publication_lock():
            active = self.load(pointer, True)
            if active.get("build_id") == self.build_id:
                self.committed = True
                return self.finish_renders(active, source, input_sha)
            prior = self.prior_transaction()
            if manifest is None or (prior is not None and prior.get("status") == "committed"):
                return {"status": "superseded", "reason": "committed_release_is_no_longer_live"}
            self.renders_fence(source, input_sha)
            need(self.renders_proof(build, source, input_sha) == manifest, "factory proof changed before the publication lock")
            result = self.promote_renders(manifest, target, source, input_sha, resources)
            return self.finish_renders(result, source, input_sha)



class ProdPublisher(Publisher):
    """Prod's image release (fcvm-fleet-prod-ci.tf): `prod-status`, `promote-prod` and `rollback-prod`.

    The prod function's own environment, never the staging bundle: TEMPLATES_JSON names prod's four
    templates, RELEASE_PARAMETER prod's pointer (/fcvm-fleet/prod/ami-release), STATE_PREFIX prod's
    journal. STAGE_RELEASE_PARAMETER and GATE_PARAMETER are staging's pointer and the release gate's
    record, read only. METRICS_REGION and METRIC_FLEET locate the coordinator's Power metric.

    promote-prod moves prod to a receipt only when the gate verified it and staging runs it; both
    actions change templates only while prod is asleep: Power{Fleet=prod} 0 for the last 5 minutes and
    no prod instance pending or running. Otherwise they return `held` and change nothing. Every new
    template version differs from the current default only in ImageId, and the prod pointer then
    names the staging receipt (generation, build_id, source_sha, images) with prod's versions.
    """
    QUIET_SECONDS = 300
    ATTEMPTS = 5
    STATUS, PROMOTE, ROLLBACK = "prod-status", "promote-prod", "rollback-prod"

    def __init__(self, env=None, clients=None, clock=time.time, sleep=time.sleep):
        # Never the staging bundle: its TEMPLATES_JSON names staging's templates.
        super().__init__(env, clients, clock, sleep, config=os.devnull + ".absent")
        # COPY_REGIONS is prod's listed host regions other than its own (fcvm-fleet-prod-ci.tf). A
        # move here commits only while prod sleeps and keeps no copy record, so it has no step that
        # copies into another region or moves a host template there; until one is built and reviewed,
        # any such configuration is refused rather than ignored (Terraform refuses it too).
        need(not self.copy_regions and not self.copy_templates,
             "prod's image release does not copy into other host regions yet")

    def gate_record(self):
        return self.load(self.env["GATE_PARAMETER"])

    def asleep(self):
        """None while prod is asleep, else the reason it is not."""
        now = datetime.datetime.fromtimestamp(self.clock(), datetime.timezone.utc)
        start = now.replace(second=0, microsecond=0) - datetime.timedelta(seconds=self.QUIET_SECONDS)
        result = self.client("cloudwatch", True, self.env["METRICS_REGION"]).get_metric_data(
            MetricDataQueries=[{"Id": "power", "ReturnData": True, "MetricStat": {
                "Metric": {"Namespace": "FCVM/Fleet", "MetricName": "Power",
                           "Dimensions": [{"Name": "Fleet", "Value": self.env["METRIC_FLEET"]}]},
                "Period": 60, "Stat": "Maximum"}}],
            StartTime=start, EndTime=now,
            ScanBy="TimestampDescending")["MetricDataResults"]
        values = result[0].get("Values", []) if len(result) == 1 and result[0].get("Id") == "power" else []
        if len(result) != 1 or result[0].get("StatusCode") != "Complete" or not values:
            return "no-power-data"
        if any(value != 0 for value in values):
            return "awake"
        stamps = result[0].get("Timestamps", [])
        required = {start + datetime.timedelta(seconds=i) for i in range(0, self.QUIET_SECONDS, 60)}
        if len(stamps) != len(values) or not required.issubset(stamps):
            return "no-power-data"
        if not self.templates:
            return None
        arguments = {"Filters": [{"Name": "tag:aws:ec2launchtemplate:id", "Values": sorted(t["id"] for t in self.templates)},
                                 {"Name": "instance-state-name", "Values": ["pending", "running"]}]}
        for _ in range(20):
            page = self.client("ec2", True).describe_instances(**arguments)
            if any(reservation.get("Instances") for reservation in page["Reservations"]):
                return "instances-running"
            if not page.get("NextToken"):
                return None
            arguments["NextToken"] = page["NextToken"]
        raise Refused("prod instance inventory exceeds its fixed bound")

    def images(self, release):
        region = self.env["COMPUTE_REGION"]
        need(all(set(release.get(kind + "_amis") or {}) == {region}
                 and set(release[kind + "_amis"][region]) == {"x86_64"} for kind in ("host", "tile")),
             "a release names exactly one x86_64 image pair in the compute region")
        images = {kind: release[kind + "_amis"][region]["x86_64"] for kind in ("host", "tile")}
        need(all(IMAGE.fullmatch(str(image)) for image in images.values()), "a release names no image pair")
        return images

    def stage(self):
        """Staging's live receipt, the gate's verified receipt, and the live release."""
        live = self.load(self.env["STAGE_RELEASE_PARAMETER"], True)
        return self.gate_receipt(live), self.gate_record(), live

    def prod(self):
        before, version = self.load_versioned(self.env["RELEASE_PARAMETER"], True)
        need(before.get("version") == 1 and before.get("guard_sha256") == self.env["GUARD_SHA256"]
             and type(before.get("generation")) is int and type(version) is int and version > 0,
             "prod release schema is incompatible")
        return before, version

    def status(self):
        live, verified, _ = self.stage()
        reason = self.asleep()
        # When the gate last wrote its record: a smoke that started after it ran against the verified release.
        written = self.client("ssm").get_parameter(Name=self.env["GATE_PARAMETER"], WithDecryption=False)["Parameter"]
        when = written.get("LastModifiedDate")
        need(isinstance(when, datetime.datetime) and when.utcoffset() is not None, "the gate record has no write time")
        return {"status": "ok", "stage": live, "verified": verified, "stage_verified": live == verified,
                "verified_at": int(when.timestamp()), "prod": self.gate_receipt(self.prod()[0]),
                "asleep": reason is None, "reason": reason}

    def attempt(self, action, receipt, pointer_version):
        """Retries share a predecessor; returning to the same AMIs after rollback has a new pointer version."""
        identity = f"{action}:{pointer_version}:{digest(encoded(receipt))}"
        for number in range(1, self.ATTEMPTS + 1):
            self.build_id = f"{identity}:{number}"
            prior = self.prior_transaction()
            if prior is None:
                return
            need(prior.get("status") == "rolled_back",
                 "an interrupted prod publication needs administrator reconciliation")
        raise Refused("this prod transition was rolled back too many times")

    def move(self, before, target, fence):
        """Point prod's templates at `target`'s images and prod's pointer at `target`, as one transaction."""
        want = self.images(target)
        for kind, image in want.items():
            self.check_validated_image(kind, image)
        have = self.images(before)
        self.transaction = {"status": "preparing", "build_id": self.build_id, "entries": {}, "before": before}
        self.record()
        versions = {}
        for template in self.templates:
            current = self.current(template["id"])
            key = template["region"] + "/" + template["id"]
            need(current["LaunchTemplateData"].get("ImageId") == have[template["kind"]],
                 "prod release pointer and template default disagree")
            if want[template["kind"]] == have[template["kind"]]:
                versions[key] = current["VersionNumber"]
                continue
            entry = {"old_image": have[template["kind"]], "old_version": current["VersionNumber"]}
            self.transaction["entries"][template["id"]] = entry
            self.record()
            versions[key] = self.version(template["id"], current, want[template["kind"]], "candidate", entry)
            self.record()
        for template, entry in self.transaction["entries"].items():
            need(self.current(template)["VersionNumber"] == entry["old_version"], "template default changed during publication")
            self.select(template, entry["candidate"])
        after = {**{k: copy.deepcopy(v) for k, v in target.items() if k != "previous"}, "versions": versions,
                 "previous": {k: v for k, v in before.items() if k != "previous"}}
        fence()
        name = self.env["RELEASE_PARAMETER"]
        self.commit(name, after)
        return after

    def unchanged(self, release):
        """The answer when prod's pointer already names `release`, whose images every template must boot too."""
        images = self.images(release)
        need(all(self.current(t["id"])["LaunchTemplateData"].get("ImageId") == images[t["kind"]] for t in self.templates),
             "prod release pointer and template default disagree")
        return {"status": "unchanged", **self.gate_receipt(release)}

    def asleep_fence(self):
        reason = self.asleep()
        need(reason is None, "prod woke during the publication")

    def promote_prod(self, receipt):
        live, verified, stage = self.stage()
        if not (receipt == verified == live):
            return {"status": "refused", "reason": "the receipt is not the gate-verified release staging runs"}
        before, pointer_version = self.prod()
        if self.gate_receipt(before) == receipt and self.images(before) == self.images(stage):
            return self.unchanged(before)
        reason = self.asleep()
        if reason:
            return {"status": "held", "reason": reason}
        need(stage.get("version") == 1 and stage.get("guard_sha256") == self.env["GUARD_SHA256"]
             and SHA.fullmatch(str(stage.get("source_sha", ""))), "staging release schema is incompatible")
        self.attempt("promote-prod", receipt, pointer_version)

        def fence():
            self.asleep_fence()
            need(self.stage()[:2] == (receipt, receipt), "staging's verified release changed during the publication")

        self.move(before, stage, fence)
        return {"status": "promoted", **receipt}

    def rollback_prod(self, receipt):
        before, pointer_version = self.prod()
        previous = before.get("previous")
        current = self.gate_receipt(before)
        if current != receipt:
            # A replay of a rollback that committed: prod now runs what `receipt` replaced.
            need(isinstance(previous, dict) and self.gate_receipt(previous) == receipt,
                 "prod does not run that receipt")
            return self.unchanged(before)
        need(isinstance(previous, dict) and previous.get("version") == 1
             and previous.get("guard_sha256") == self.env["GUARD_SHA256"]
             and type(previous.get("generation")) is int, "prod has no previous release to roll back to")
        reason = self.asleep()
        if reason:
            return {"status": "held", "reason": reason}
        self.attempt(self.ROLLBACK, receipt, pointer_version)
        after = self.move(before, previous, self.asleep_fence)
        return {"status": "rolled_back", **self.gate_receipt(after)}

    def prod_event(self, event):
        actions = {self.STATUS: {"action"}, self.PROMOTE: {"action", "receipt"}, self.ROLLBACK: {"action", "receipt"}}
        need(isinstance(event, dict) and event.get("action") in actions and set(event) == actions[event["action"]],
             f"the prod release takes {self.STATUS}, or {self.PROMOTE}/{self.ROLLBACK} of an exact receipt")
        if event["action"] == self.STATUS:
            return self.status()
        receipt = event["receipt"]
        need(isinstance(receipt, dict) and set(receipt) == {"generation", "build_id"}
             and type(receipt["generation"]) is int and receipt["generation"] >= 0
             and isinstance(receipt["build_id"], str) and len(receipt["build_id"]) <= 200,
             "a prod release names an exact receipt")
        with self.publication_lock():
            if event["action"] == self.PROMOTE:
                return self.promote_prod(receipt)
            return self.rollback_prod(receipt)


class ProdRendersPublisher(ProdPublisher):
    """Prod's renders release: `renders-status`, `promote-renders`, `rollback-renders` and `record-renders`, on the pointer beside
    the pair's (`<RELEASE_PARAMETER>-renders`) and prod's renders and Starts templates (RENDERS_TEMPLATES_JSON).

    The renders track has no release gate. Staging runs each release from its publication on, and what verifies
    it is staging's Pages and Starts smokes, which ejc3/fcvm's fleet-prod-renders-promote.yml runs between
    renders-status and promote-renders. This class answers for what makes those smokes a proof of one image:
    at both ends the receipt is the release staging runs, and every staging renders and Starts host runs its
    image. Staging's templates move before its pointer, so a host launched in between runs it too.

    Everything else is the pair's: the backend lock, the journal, the transaction and its rollback, asleep
    only, and versions that change only the image. The pointer starts empty. The first promotion writes it, and
    the classes' templates come with the next Terraform apply."""
    STATUS, PROMOTE, ROLLBACK, RECORD = "renders-status", "promote-renders", "rollback-renders", "record-renders"

    def __init__(self, env=None, clients=None, clock=time.time, sleep=time.sleep):
        super().__init__(env, clients, clock, sleep)
        templates = json.loads(self.env["RENDERS_TEMPLATES_JSON"])
        need(renders_templates(templates, self.env["COMPUTE_REGION"], {t["id"] for t in self.templates}),
             "prod's renders template configuration is outside its fixed scope")
        self.templates = templates
        self.env.update({name: self.env[name] + "-renders" for name in ("RELEASE_PARAMETER", "STAGE_RELEASE_PARAMETER")})

    def prod(self):
        """The empty pointer keeps the guard digest it was created with, and names no image that needs one."""
        before, version = self.load_versioned(self.env["RELEASE_PARAMETER"], True)
        if (before.get("version") == 1 and before.get("track") == "renders" and before.get("generation") == 0
                and before.get("renders_amis") == {}):
            return before, version
        return super().prod()

    def smoked(self, receipt):
        """The classes whose hosts prod's smoke passed on that release, from the record of it in the journal."""
        self.build_id = "smoked:" + digest(encoded(receipt))
        return (self.prior_transaction() or {}).get("classes", [])

    def record_smoke(self, event):
        """Record that prod's smoke passed on the release prod runs, on the hosts of `classes`."""
        classes, known = event.get("classes"), [t["kind"] for t in self.templates]
        receipt = self.gate_receipt(self.prod()[0])
        need(set(event) == {"action", "receipt", "classes"} and isinstance(classes, list) and classes
             and all(classes.count(kind) == 1 for kind in classes) and all(kind in known for kind in classes)
             and event["receipt"] == receipt and receipt["generation"] > 0,
             "a smoke is recorded for the release prod runs, on classes prod has")
        passed = self.smoked(receipt)
        self.transaction = {"status": "smoked", "build_id": self.build_id, "receipt": receipt,
                            "classes": [kind for kind in RENDERS_CLASSES if kind in passed or kind in classes]}
        self.record()
        return {"status": "recorded"}

    def prod_event(self, event):
        if isinstance(event, dict) and event.get("action") == self.RECORD:
            return self.record_smoke(event)
        return super().prod_event(event)

    def images(self, release):
        """Each class's image, which is the release's one; None from a pointer that names none."""
        arches = (release.get("renders_amis") or {}).get(self.env["COMPUTE_REGION"]) or {"arm64": None}
        need(release.get("track") == "renders" and set(arches) == {"arm64"}, "a renders release names one arm64 image")
        return dict.fromkeys(RENDERS_CLASSES, arches["arm64"])

    def check_validated_image(self, kind, image_id):
        need(IMAGE.fullmatch(str(image_id)), "that renders release names no image")
        super().check_validated_image("renders", image_id, "arm64")

    def stage_on_release(self, stage):
        """Whether every staging renders and Starts host, a stopping one included, runs `stage`'s image."""
        image = self.images(stage)["renders"]
        arguments = {"Filters": [{"Name": "tag:Purpose", "Values": [purpose for purpose, _ in RENDERS_CLASSES.values()]},
                                 {"Name": "instance-state-name", "Values": ["pending", "running", "stopping", "stopped", "shutting-down"]}]}
        for _ in range(20):
            page = self.client("ec2", True).describe_instances(**arguments)
            for instance in (item for reservation in page["Reservations"] for item in reservation["Instances"]):
                tags = {tag["Key"]: tag["Value"] for tag in instance.get("Tags", [])}
                if tags.get("Fleet") != self.env["METRIC_FLEET"] and instance.get("ImageId") != image:
                    return False
            if not page.get("NextToken"):
                return True
            arguments["NextToken"] = page["NextToken"]
        raise Refused("the renders host inventory exceeds its fixed bound")

    def status(self):
        stage, (prod, _) = self.load(self.env["STAGE_RELEASE_PARAMETER"], True), self.prod()
        reason = self.asleep()
        return {"status": "ok", "stage": self.gate_receipt(stage), "stage_on_release": self.stage_on_release(stage),
                "prod": self.gate_receipt(prod), "previous": self.gate_receipt(prod.get("previous") or {}),
                "smoked": self.smoked(self.gate_receipt(prod)),
                "asleep": reason is None, "reason": reason}

    def promote_prod(self, receipt):
        def staging():
            """Staging's release and why it cannot be promoted, if it cannot."""
            stage = self.load(self.env["STAGE_RELEASE_PARAMETER"], True)
            if self.gate_receipt(stage) != receipt:
                return stage, "staging-runs-another-release"
            return stage, None if self.stage_on_release(stage) else "staging-runs-another-image"

        stage, reason = staging()
        before, pointer_version = self.prod()
        if reason is None and self.gate_receipt(before) == receipt and self.images(before) == self.images(stage):
            return self.unchanged(before)
        reason = reason or self.asleep()
        if reason:
            return {"status": "held", "reason": reason}
        need(stage.get("version") == 1 and stage.get("guard_sha256") == self.env["GUARD_SHA256"]
             and SHA.fullmatch(str(stage.get("source_sha", ""))), "staging renders release schema is incompatible")
        self.attempt(self.PROMOTE, receipt, pointer_version)

        def fence():
            self.asleep_fence()
            need(staging()[1] is None, "staging's renders release or its hosts changed during the publication")

        self.move(before, stage, fence)
        return {"status": "promoted", **receipt}


SAFE_ERROR_TOKEN = re.compile(r"\A[A-Za-z0-9._-]{1,80}\Z")


def safe_failure_detail(error):
    """Name the exception class and, for an AWS error, its operation and code, with no message or request detail."""
    name = type(error).__name__
    kind = name if SAFE_ERROR_TOKEN.fullmatch(name) else "Exception"
    response = getattr(error, "response", None)
    err = response.get("Error") if isinstance(response, dict) else None
    code = err.get("Code") if isinstance(err, dict) else None
    operation = getattr(error, "operation_name", None)
    parts = [kind]
    if isinstance(operation, str) and SAFE_ERROR_TOKEN.fullmatch(operation):
        parts.append(operation)
    if isinstance(code, str) and SAFE_ERROR_TOKEN.fullmatch(code):
        parts.append(code)
    return ": ".join(parts)


def prod_handler(event, context):
    """The prod image release function: the pair's actions (ProdPublisher) and the renders track's (ProdRendersPublisher)."""
    try:
        renders = isinstance(event, dict) and event.get("action") in (
            ProdRendersPublisher.STATUS, ProdRendersPublisher.PROMOTE, ProdRendersPublisher.ROLLBACK, ProdRendersPublisher.RECORD)
        return (ProdRendersPublisher if renders else ProdPublisher)().prod_event(event)
    except Refused as refusal:
        return {"status": "refused", "reason": str(refusal)}
    except Busy:
        # Nothing ran: ejc3/fcvm prod_release.py asks again, as it does the coordinator release.
        return {"status": "busy"}
    except Exception as error:
        raise RuntimeError(
            f"prod image release failed ({safe_failure_detail(error)}); inspect the bounded publication journal"
        ) from None


def gate_handler(event, context):
    """The release gate's own function: it takes only the gate's three requests (Publisher.gate)."""
    try:
        return Publisher().gate(event)
    except Refused as refusal:
        # Refusals are fixed sentences in this file; a caller needs the reason to act on it.
        return {"status": "refused", "reason": str(refusal)}
    except Busy:
        # Terraform or another publisher holds the backend lock; nothing ran (#1411).
        return {"status": "busy"}
    except Exception as error:
        raise RuntimeError(
            f"release gate failed ({safe_failure_detail(error)}); inspect the bounded publication journal"
        ) from None


def lambda_handler(event, context):
    try:
        if event == {"action": "check-copy-sdk"}:
            return copy_sdk_status()
        return Publisher().run(event)
    except Exception as error:
        # SDK errors may contain request details; expose only the class and AWS operation/code tokens.
        raise RuntimeError(
            f"validated image publication failed ({safe_failure_detail(error)}); inspect the bounded publication journal"
        ) from None
