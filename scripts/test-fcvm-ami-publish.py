#!/usr/bin/env python3
"""Credential-free publisher transactions against strict in-memory AWS fakes."""
import base64
import contextlib
import copy
import inspect
import re
import datetime
import time
import hashlib
import http.client
import importlib.util
import io
import json
import os
from pathlib import Path
import sys
import types
import unittest
from unittest import mock


SOURCE = Path(__file__).resolve().parents[1] / "fcvm-fleet-ami-pipeline/publish.py"
SPEC = importlib.util.spec_from_file_location("fleet_image_publisher", SOURCE)
MODULE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(MODULE)
# The table as shipped (empty once a round of drills is retired), and the drills the tests run:
# the shape of the 2026-11-18 pair, with made-up commits and image ids.
SHIPPED_DRILLS = dict(MODULE.Publisher.DRILLS)
DRILL_FIXTURE = {
    "activate-release-gate-drill": {
        "source": "1a2b3c4d" + "1" * 32, "image": "ami-0a1a1a1a1a1a1a1a1",
        "name": "fcvm-fleet-host-x86_64-1a2b3c4d-202601010000", "branch": "drill/unframed-renderer",
        "identity": "reviewed-release-gate-drill"},
    "activate-no-agent-drill": {
        "source": "5e6f7a8b" + "2" * 32, "image": "ami-0b2b2b2b2b2b2b2b2",
        "name": "fcvm-fleet-host-x86_64-5e6f7a8b-202601010000", "branch": "drill/agent-never-registers",
        "identity": "reviewed-no-agent-drill"},
}


class ParameterNotFound(Exception):
    response = {"Error": {"Code": "ParameterNotFound"}}


class ParameterAlreadyExists(Exception):
    response = {"Error": {"Code": "ParameterAlreadyExists"}}


class SSM:
    def __init__(self):
        self.values = {}
        self.versions = {}

    def get_parameter(self, Name, WithDecryption):
        assert WithDecryption is False
        if Name not in self.values:
            raise ParameterNotFound()
        return {"Parameter": {"Value": MODULE.encoded(self.values[Name]), "Version": self.versions.get(Name, 1),
                              "LastModifiedDate": datetime.datetime(2026, 11, 19, tzinfo=datetime.timezone.utc)}}

    def put_parameter(self, Name, Type, Value, Overwrite):
        assert Type == "String" and type(Overwrite) is bool
        if not Overwrite and Name in self.values:
            raise ParameterAlreadyExists()
        self.versions[Name] = self.versions.get(Name, int(Name in self.values)) + 1
        self.values[Name] = json.loads(Value)
        return {"Version": self.versions[Name]}


class ConditionalCheckFailed(RuntimeError):
    """What DynamoDB raises for a conditional put on an item that exists (a botocore ClientError's response)."""
    response = {"Error": {"Code": "ConditionalCheckFailedException", "Message": "The conditional request failed"}}


class DDB:
    def __init__(self):
        self.item = None
        self.puts = 0

    def put_item(self, TableName, Item, ConditionExpression):
        self.puts += 1
        assert TableName == "locks" and ConditionExpression == "attribute_not_exists(LockID)"
        if self.item is not None:
            raise ConditionalCheckFailed("locked")
        self.item = copy.deepcopy(Item)

    def get_item(self, TableName, Key, ConsistentRead, ProjectionExpression, ExpressionAttributeNames):
        assert TableName == "locks" and ConsistentRead is True
        assert ProjectionExpression == "#info" and ExpressionAttributeNames == {"#info": "Info"}
        if getattr(self, "get_error", None):
            raise self.get_error
        if self.item is None or Key != {"LockID": self.item["LockID"]}:
            return {}
        return {"Item": {"Info": copy.deepcopy(self.item["Info"])}}

    def delete_item(self, TableName, Key, ConditionExpression, ExpressionAttributeNames, ExpressionAttributeValues):
        assert TableName == "locks" and Key == {"LockID": self.item["LockID"]}
        assert ConditionExpression == "#info = :ours" and ExpressionAttributeNames == {"#info": "Info"}
        assert ExpressionAttributeValues[":ours"] == self.item["Info"]
        self.item = None


class S3:
    def __init__(self, source=None):
        self.objects = {}
        self.source = source
        self.copies = []
        self.bad_copy_checksum = False

    def get_object(self, Bucket, Key, VersionId=None, **_kwargs):
        data, metadata, version = self.objects[Key]
        if VersionId is not None:
            assert VersionId == version
        return {"Body": io.BytesIO(data), "VersionId": version}

    def head_object(self, Bucket, Key, VersionId=None, **_kwargs):
        data, metadata, version = self.objects[Key]
        if VersionId is not None:
            assert VersionId == version
        value = {"ContentLength": len(data), "Metadata": metadata, "VersionId": version, "ETag": "etag-" + version}
        if _kwargs.get("ChecksumMode") == "ENABLED":
            value["ChecksumSHA256"] = base64.b64encode(hashlib.sha256(data).digest()).decode()
        return value

    def list_objects_v2(self, Bucket, Prefix, **_kwargs):
        return {"Contents": [{"Key": name} for name in self.objects if name.startswith(Prefix)]}

    def copy_object(self, Bucket, Key, CopySource, CopySourceIfMatch, Metadata, **_kwargs):
        assert Key not in self.objects, "a different destination must never be overwritten"
        data, _metadata, version = self.source.objects[CopySource["Key"]]
        assert CopySource["VersionId"] == version and CopySourceIfMatch == "etag-" + version
        self.objects[Key] = (data, Metadata, "copied-" + version)
        self.copies.append(Key)
        return {"VersionId": "copied-" + version, "CopySourceVersionId": version,
                "CopyObjectResult": {"ChecksumSHA256": "wrong" if self.bad_copy_checksum
                                     else base64.b64encode(hashlib.sha256(data).digest()).decode()}}


class EC2:
    """One region of the fleet account; `peers` maps every region to its fake, for CopyImage."""
    def __init__(self, region="us-east-1", peers=None):
        self.region, self.peers = region, peers if peers is not None else {}
        self.peers[region] = self
        self.copies, self.fail_copy = [], False
        self.deregistered, self.deleted_snapshots, self.fail_snapshot_delete = [], [], False
        self.templates, self.images, self.snapshots, self.instances = {}, {}, {}, {}
        self.created, self.selected, self.deleted, self.terminated = [], [], [], []
        self.fail_select = None
        self.fail_terminate = False
        self.corrupt_candidate = False
        self.lose_create_response = False
        self.unknown_create_response = False
        self.spot_requests = {}
        self.cancelled_spot = []
        self.reopened_spot = []
        self.runtime_order = []
        self.tagged = []
        self.fail_cancel = False

    def describe_instances(self, InstanceIds=None, Filters=None, **_kwargs):
        values = [self.instances[item] for item in InstanceIds] if InstanceIds else list(self.instances.values())
        for item in Filters or []:
            if item["Name"] == "instance-id":
                values = [instance for instance in values if instance["InstanceId"] in item["Values"]]
            elif item["Name"].startswith("tag:"):
                key = item["Name"][4:]
                values = [instance for instance in values if {t["Key"]: t["Value"] for t in instance.get("Tags", [])}.get(key) in item["Values"]]
            elif item["Name"] == "instance-state-name":
                values = [instance for instance in values if instance["State"]["Name"] in item["Values"]]
            else:
                raise AssertionError("unexpected instance filter")
        return {"Reservations": [{"OwnerId": "222222222222", "Instances": copy.deepcopy(values)}]}

    def describe_images(self, ImageIds=None, Owners=None, Filters=None):
        if ImageIds is not None:
            assert Owners is None and Filters is None
            return {"Images": [copy.deepcopy(self.images[name]) for name in ImageIds]}
        assert Owners == ["222222222222"] and len(Filters) == 1
        name, values = Filters[0]["Name"], Filters[0]["Values"]
        if name == "name":
            rows = [item for item in self.images.values() if item.get("Name") in values]
        else:
            assert name.startswith("tag:")
            rows = [item for item in self.images.values()
                    if {t["Key"]: t["Value"] for t in item.get("Tags", [])}.get(name[4:]) in values]
        return {"Images": copy.deepcopy(rows)}

    def deregister_image(self, ImageId):
        self.deregistered.append(ImageId)
        del self.images[ImageId]

    def delete_snapshot(self, SnapshotId):
        if self.fail_snapshot_delete:
            self.fail_snapshot_delete = False
            raise RuntimeError("snapshot deletion unavailable")
        if any(item.get("Ebs", {}).get("SnapshotId") == SnapshotId for image in self.images.values()
               for item in image.get("BlockDeviceMappings", [])):
            error = RuntimeError("in use")
            error.response = {"Error": {"Code": "InvalidSnapshot.InUse"}}
            raise error
        self.deleted_snapshots.append(SnapshotId)
        self.snapshots.pop(SnapshotId, None)

    def copy_image(self, SourceImageId, SourceRegion, Name, Description, Encrypted, CopyImageTags, TagSpecifications, ClientToken):
        """A pending image carrying the source's tags; `available()` completes it."""
        assert SourceRegion != self.region and Encrypted is True and CopyImageTags is True
        assert TagSpecifications == [{"ResourceType": "snapshot", "Tags": [{"Key": "FleetPublisherCopy", "Value": "true"}]}]
        suffix = Name[-1] if Name.endswith(("-copy-2", "-copy-3")) else ""
        assert ClientToken == MODULE.digest(SourceImageId + "/" + self.region + ("/" + suffix if suffix else ""))
        if self.fail_copy:
            raise RuntimeError("copy unavailable")
        assert all(item.get("Name") != Name for item in self.images.values()), "a name is never copied twice"
        source = self.peers[SourceRegion].images[SourceImageId]
        image_id = "ami-" + format(0xc0000 + 16 * len(self.peers) + len(self.images) + 4096 * (self.region == "us-east-1"), "017x")
        snapshot = "snap-" + image_id[4:]
        self.snapshots[snapshot] = {"SnapshotId": snapshot, "OwnerId": source["OwnerId"], "Tags": copy.deepcopy(TagSpecifications[0]["Tags"])}
        self.images[image_id] = {"ImageId": image_id, "Name": Name, "Description": Description, "OwnerId": source["OwnerId"],
            "Public": False, "State": getattr(self, "copy_state", "pending" if self.region == "us-east-1" else "available"),
            "Architecture": "x86_64", "RootDeviceType": "ebs",
            "BlockDeviceMappings": [{"Ebs": {"SnapshotId": snapshot}}],
            "SourceImageId": SourceImageId, "SourceImageRegion": SourceRegion, "Tags": copy.deepcopy(source["Tags"])}
        self.copies.append((SourceImageId, image_id))
        return {"ImageId": image_id}

    def available(self):
        for item in self.images.values():
            if item["State"] == "pending":
                item["State"] = "available"

    def describe_snapshots(self, SnapshotIds=None, OwnerIds=None, Filters=None, MaxResults=None):
        if SnapshotIds is not None:
            return {"Snapshots": [copy.deepcopy(self.snapshots[name]) for name in SnapshotIds]}
        assert OwnerIds == ["222222222222"] and MaxResults == MODULE.RETAIN_LIMIT
        values = [item for item in self.snapshots.values() if item.get("OwnerId") in OwnerIds]
        for scope in Filters:
            name = scope["Name"]
            if name == "snapshot-id":
                values = [item for item in values if item["SnapshotId"] in scope["Values"]]
            else:
                assert name in {"tag:FleetRetired", "tag:FleetPublisherCopy"}
                values = [item for item in values if {t["Key"]: t["Value"] for t in item.get("Tags", [])}.get(name[4:]) in scope["Values"]]
        return {"Snapshots": copy.deepcopy(values[:MaxResults])}

    def describe_launch_templates(self, LaunchTemplateIds):
        return {"LaunchTemplates": [{"LaunchTemplateId": key, "DefaultVersionNumber": self.templates[key]["default"]}
                                    for key in LaunchTemplateIds]}

    def describe_launch_template_versions(self, LaunchTemplateId, Versions=None, Filters=None, **_kwargs):
        values = self.templates[LaunchTemplateId]["versions"]
        rows = [copy.deepcopy(values[int(value)]) for value in Versions] if Versions else copy.deepcopy(list(values.values()))
        for item in Filters or []:
            assert item["Name"] == "image-id" and len(item["Values"]) == 1
            rows = [row for row in rows if row["LaunchTemplateData"].get("ImageId") in item["Values"]]
        if getattr(self, "hide_labelled_versions", False):
            # DescribeLaunchTemplateVersions lagging a create whose answer was lost.
            rows = [row for row in rows if not row.get("VersionDescription", "").startswith("fleet-image-")]
        return {"LaunchTemplateVersions": rows}

    def create_launch_template_version(self, LaunchTemplateId, SourceVersion, LaunchTemplateData, VersionDescription, ClientToken):
        assert set(LaunchTemplateData) == {"ImageId"} and SourceVersion.isdigit()
        assert ClientToken == MODULE.digest(VersionDescription)
        if self.unknown_create_response:
            raise RuntimeError("uncertain without visible version")
        template = self.templates[LaunchTemplateId]
        data = copy.deepcopy(template["versions"][int(SourceVersion)]["LaunchTemplateData"])
        data.update(LaunchTemplateData)
        if self.corrupt_candidate:
            data["SecurityGroupIds"] = ["unexpected-group"]
        number = max(template["versions"]) + 1
        value = {"LaunchTemplateId": LaunchTemplateId, "VersionNumber": number,
                 "VersionDescription": VersionDescription, "LaunchTemplateData": data}
        template["versions"][number] = value
        self.created.append((LaunchTemplateId, int(SourceVersion), number))
        if self.lose_create_response:
            self.lose_create_response = False
            raise RuntimeError("lost after creation")
        return {"LaunchTemplateVersion": copy.deepcopy(value)}

    def modify_launch_template(self, LaunchTemplateId, DefaultVersion, ClientToken):
        if self.fail_select == LaunchTemplateId:
            self.fail_select = None
            raise RuntimeError("selection failed")
        self.templates[LaunchTemplateId]["default"] = int(DefaultVersion)
        self.selected.append((LaunchTemplateId, int(DefaultVersion)))
        return {}

    def delete_launch_template_versions(self, LaunchTemplateId, Versions):
        template = self.templates[LaunchTemplateId]
        for value in Versions:
            assert int(value) != template["default"]
            assert template["versions"][int(value)]["VersionDescription"].startswith("fleet-image-")
            del template["versions"][int(value)]
            self.deleted.append((LaunchTemplateId, int(value)))
        return {}

    def create_tags(self, Resources, Tags):
        if Tags == [{"Key": "FleetRetired", "Value": "true"}]:
            assert all(name.startswith("snap-") for name in Resources)
            for name in Resources:
                item = self.snapshots[name]
                assert {tag["Key"]: tag["Value"] for tag in item["Tags"]}.get("FleetPublisherCopy") == "true"
                item["Tags"] = [t for t in item.get("Tags", []) if t["Key"] != "FleetRetired"] + copy.deepcopy(Tags)
            return
        assert Tags == [{"Key": "FleetImageValidated", "Value": "true"}]
        assert all(name in self.images or name in self.snapshots for name in Resources)
        self.tagged.extend(Resources)
        for name in Resources:
            item = self.images.get(name) or self.snapshots[name]
            item["Tags"] = [tag for tag in item.get("Tags", []) if tag["Key"] != "FleetImageValidated"] + copy.deepcopy(Tags)

    def terminate_instances(self, InstanceIds):
        if self.fail_terminate:
            raise RuntimeError("termination unavailable")
        self.terminated.extend(InstanceIds)
        for name in InstanceIds:
            request = self.spot_requests.get(self.instances[name].get("SpotInstanceRequestId"))
            if request and request["Type"] == "persistent" and request["State"] not in {"cancelled", "closed"}:
                self.reopened_spot.append(request["SpotInstanceRequestId"])
                request["State"] = "open"
            self.instances[name]["State"]["Name"] = "terminated"
        self.runtime_order.append("terminate")
        return {}

    def describe_spot_instance_requests(self, SpotInstanceRequestIds=None, Filters=None):
        if SpotInstanceRequestIds is None:
            assert [item["Name"] for item in Filters] == ["state"]
            return {"SpotInstanceRequests": [copy.deepcopy(item) for item in self.spot_requests.values()
                                             if item["State"] in Filters[0]["Values"]]}
        return {"SpotInstanceRequests": [copy.deepcopy(self.spot_requests[name]) for name in SpotInstanceRequestIds]}

    def cancel_spot_instance_requests(self, SpotInstanceRequestIds):
        if self.fail_cancel:
            raise RuntimeError("Spot cancellation unavailable")
        self.runtime_order.append("cancel")
        for name in SpotInstanceRequestIds:
            request = self.spot_requests[name]
            assert request["Type"] == "persistent" and request["Tags"] == [{"Key": "Purpose", "Value": "fcvm-fleet-tile"}]
            self.cancelled_spot.append(name)
            request["State"] = "cancelled"
            if self.instances[request["InstanceId"]]["State"]["Name"] == "stopped":
                self.instances[request["InstanceId"]]["State"]["Name"] = "terminated"
        return {"CancelledSpotInstanceRequests": [{"SpotInstanceRequestId": name, "State": "cancelled"} for name in SpotInstanceRequestIds]}


class CodeBuild:
    def __init__(self, value):
        self.value = value

    def batch_get_builds(self, ids):
        assert ids == [self.value["id"]]
        return {"builds": [copy.deepcopy(self.value)]}


class PublisherTests(unittest.TestCase):
    def setUp(self):
        network = mock.patch.object(http.client, "HTTPSConnection", side_effect=AssertionError("offline fixture forbids network"))
        network.start()
        self.addCleanup(network.stop)
        drills = mock.patch.object(MODULE.Publisher, "DRILLS", DRILL_FIXTURE)
        drills.start()
        self.addCleanup(drills.stop)
        self.build = "factory:00000000-0000-0000-0000-000000000001"
        self.source, self.input = "a" * 40, "b" * 64
        self.ids = ["lt-" + format(i, "017x") for i in range(1, 5)]
        self.templates = [{"region": "us-east-1", "id": name, "kind": "host" if i == 0 else "tile", "arch": "x86_64"}
                          for i, name in enumerate(self.ids)]
        self.env = {"TEMPLATES_JSON": json.dumps(self.templates), "CONTROL_REGION": "us-west-1",
            "COMPUTE_REGION": "us-east-1", "ASSET_REGION": "us-east-2", "PIPELINE_REGION": "us-east-2", "CONTROL_ACCOUNT": "111111111111",
            "FLEET_ACCOUNT": "222222222222", "PROJECT_NAME": "factory", "STATE_PREFIX": "/factory",
            "PIPELINE_BUCKET": "private-stage", "ASSET_BUCKET": "runtime-assets", "GUARD_SHA256": "c" * 64,
            "BUILDER_PROFILE": "arn:aws:iam::222222222222:instance-profile/factory-builder",
            "RELEASE_PARAMETER": "/release", "PROD_RELEASE_PARAMETER": "/prod/release", "LOCK_ID": "exact-backend/key", "LOCK_TABLE": "locks",
            "COPY_REGIONS": "us-west-2", "BUILD_REGION": "us-east-1"}
        start = datetime.datetime(2026, 10, 31, tzinfo=datetime.timezone.utc)
        build = {"id": self.build, "projectName": "factory", "buildStatus": "SUCCEEDED", "buildComplete": True,
            "resolvedSourceVersion": self.source, "startTime": start, "endTime": start + datetime.timedelta(hours=2),
            "timeoutInMinutes": 360,
            "environment": {"environmentVariables": [{"name": "SOURCE_SHA", "value": self.source}, {"name": "INPUT_SHA256", "value": self.input}]}}
        self.main_ssm, self.fleet_ssm, self.ddb, self.ec2 = SSM(), SSM(), DDB(), EC2()
        self.west = EC2("us-west-2", self.ec2.peers)
        self.s3, self.assets = S3(), S3()
        self.assets.source = self.s3
        self.codebuild = CodeBuild(build)
        self.event = {"source": "aws.codebuild", "detail-type": "CodeBuild Build State Change", "account": self.env["CONTROL_ACCOUNT"],
            "region": "us-west-1", "detail": {"build-status": "SUCCEEDED", "project-name": "factory", "build-id": self.build}}
        old = {"host": "ami-" + "1" * 17, "tile": "ami-" + "2" * 17}
        new = {"host": "ami-" + "3" * 17, "tile": "ami-" + "4" * 17}
        self.old, self.new = old, new
        release = {"version": 1, "generation": 0, "source_sha": "", "build_id": "", "guard_sha256": self.env["GUARD_SHA256"],
            "host_amis": {"us-east-1": {"x86_64": old["host"]}}, "tile_amis": {"us-east-1": {"x86_64": old["tile"]}}, "versions": {}, "previous": None}
        self.fleet_ssm.values["/release"] = release
        self.env["SEED_RELEASE_JSON"] = json.dumps({"source_sha": self.source, "images": new, "expected": copy.deepcopy(release)})
        journal = {"build_id": self.build, "source_sha": self.source, "input_sha256": self.input, "request_id": self.input,
                   "deadline_unix": int(start.timestamp()) + 21600, "slots": {}, "candidates": new}
        for i, slot in enumerate(sorted(MODULE.SLOTS), 10):
            instance = "i-" + format(i, "017x")
            journal["slots"][slot] = {"instance_id": instance, "attempted": True, "terminated_seen": True}
            self.ec2.instances[instance] = {"InstanceId": instance, "State": {"Name": "terminated"},
                "InstanceType": "g4dn.metal" if slot.startswith("host-") else "g4dn.xlarge",
                "IamInstanceProfile": {"Arn": self.env["BUILDER_PROFILE"]},
                "Tags": [{"Key": "Purpose", "Value": "fcvm-fleet-ami-builder"},
                    {"Key": "FactoryBuild", "Value": MODULE.digest(self.build)}, {"Key": "FactorySlot", "Value": slot}]}
        self.main_ssm.values["/factory/control"] = {"active": self.build}
        self.main_ssm.values["/factory/builds/" + MODULE.digest(self.build)] = journal
        self.main_ssm.values["/factory/requests/" + self.input] = {"request_id": self.input, "input_sha256": self.input,
            "source_sha": self.source, "build_id": self.build, "priority": "normal", "status": "building"}
        self.manifest = {"version": 1, "build_id": self.build, "source_commit": self.source, "input_sha256": self.input,
            "source_tree_sha256": "f" * 64, "tls": {"build_cert_sha256": "7" * 64, "test_cert_sha256": "8" * 64},
            "guard_sha256": self.env["GUARD_SHA256"], "deadline_unix": journal["deadline_unix"], "images": {}}
        for kind in ("host", "tile"):
            self.manifest["images"][kind] = {"image_id": new[kind], "renderer_sha256": "d" * 64,
                "renderer_image_id": "sha256:" + "e" * 64, "validation": {"guard": True, "frames": True,
                    "sanitized": True, "tls_rotation": True, "phone_clone": kind == "host",
                    "viewer_path": kind == "host", **self.manifest["tls"],
                    "boot_ids": [f"00000000-0000-0000-0000-{i:012d}" for i in range(3)]}}
            tags = {"Purpose": "fcvm-fleet", "FleetImageKind": kind, "GuardHelperSHA256": self.env["GUARD_SHA256"],
                "SourceCommit": self.source, "InputSHA256": self.input, "PipelineBuildId": self.build, "PipelineSanitized": "true"}
            snapshot = "snap-" + ("5" if kind == "host" else "6") * 17
            self.ec2.images[new[kind]] = {"ImageId": new[kind], "Name": f"fcvm-fleet-{kind}-x86_64-{self.source[:8]}-202610310000",
                "OwnerId": self.env["FLEET_ACCOUNT"], "Public": False,
                "State": "available", "Architecture": "x86_64", "RootDeviceType": "ebs", "Tags": [{"Key": k, "Value": v} for k, v in tags.items()],
                "BlockDeviceMappings": [{"Ebs": {"SnapshotId": snapshot}}]}
            self.ec2.snapshots[snapshot] = {"SnapshotId": snapshot, "OwnerId": self.env["FLEET_ACCOUNT"], "State": "completed",
                "Encrypted": True, "Tags": [{"Key": k, "Value": v} for k, v in tags.items()]}
        for item in self.templates:
            self.ec2.templates[item["id"]] = {"default": 1, "versions": {1: {"LaunchTemplateId": item["id"], "VersionNumber": 1,
                "VersionDescription": "terraform", "LaunchTemplateData": {"ImageId": old[item["kind"]], "UserData": "unchanged-private-userdata",
                    "InstanceType": "g4dn.metal" if item["kind"] == "host" else "g4dn.xlarge", "SecurityGroupIds": ["known-group"]}}}}
        self.stage_prefix = "runs/" + MODULE.digest(self.build) + "/store/"
        self.target_prefix = "factory/" + self.input + "/store/"
        data = {name: name.encode() for name in MODULE.ARCHIVES}
        hashes = {name: hashlib.sha256(value).hexdigest() for name, value in data.items()}
        data["parts"] = ("\n".join(f"part-{i:02d}" for i in range(16)) + "\n").encode()
        data["sha256.json"] = json.dumps(hashes).encode()
        objects = {}
        for i, (name, value) in enumerate(sorted(data.items())):
            sha, version = hashlib.sha256(value).hexdigest(), "version-" + str(i)
            self.s3.objects[self.stage_prefix + name] = (value, {"sha256": sha}, version)
            objects[name] = {"sha256": sha, "version_id": version, "size": len(value)}
        self.manifest["store"] = {"bucket": "private-stage", "region": "us-east-2", "prefix": self.stage_prefix,
            "destination": {"bucket": "runtime-assets", "region": "us-east-2", "prefix": self.target_prefix}, "objects": objects}
        self.update_manifest()

    def update_manifest(self):
        self.s3.objects["runs/" + MODULE.digest(self.build) + "/manifest.json"] = (json.dumps(self.manifest).encode(), {}, "manifest-version")

    def publisher(self):
        clients = {("ssm", False, "us-west-1"): self.main_ssm, ("ssm", True, "us-east-1"): self.fleet_ssm,
            ("dynamodb", False, "us-west-1"): self.ddb, ("ec2", True, "us-east-1"): self.ec2, ("ec2", True, "us-west-2"): self.west,
            ("codebuild", False, "us-west-1"): self.codebuild, ("s3", False, "us-east-2"): self.s3,
            ("s3", True, "us-east-2"): self.assets}
        publisher = MODULE.Publisher(self.env, clients, sleep=lambda _: None)
        # Any missing fake is a test error, never an implicit real boto3 client.
        regions = {("s3", False): "us-east-2", ("s3", True): "us-east-2",
                   ("ec2", True): "us-east-1", ("ssm", True): "us-east-1",
                   ("ssm", False): "us-west-1", ("dynamodb", False): "us-west-1", ("codebuild", False): "us-west-1"}
        publisher.client = lambda service, fleet=False, region=None: clients[(service, fleet, region or regions[(service, fleet)])]
        return publisher

    def legacy_seed(self):
        for image in self.ec2.images.values():
            image["Tags"] = [tag for tag in image["Tags"]
                             if tag["Key"] in {"Purpose", "FleetImageKind", "GuardHelperSHA256"}]
            image["Tags"].append({"Key": "FleetImageValidated", "Value": "true"})
        return {"action": "activate-reviewed-seed"}

    def seed_success(self, publisher, event):
        try:
            return publisher.run(event)
        except MODULE.Refused as error:
            self.fail("reviewed seed transition was refused: " + str(error))

    def test_reviewed_seed_uses_only_the_existing_image_transaction(self):
        event = self.legacy_seed()
        before = copy.deepcopy(self.fleet_ssm.values["/release"])
        requests = copy.deepcopy(self.main_ssm.values)
        with mock.patch.object(self.codebuild, "batch_get_builds", side_effect=AssertionError("no paid build path")):
            self.assertEqual(self.seed_success(self.publisher(), event), {"status": "promoted", "generation": 1})
        release = self.fleet_ssm.values["/release"]
        self.assertEqual(release["previous"], {k: v for k, v in before.items() if k != "previous"})
        self.assertTrue(release["build_id"].startswith("reviewed-seed:"))
        self.assertEqual(release["source_sha"], self.source)
        self.assertEqual(len(self.ec2.created), 4)
        for item in self.templates:
            template = self.ec2.templates[item["id"]]
            self.assertEqual(template["versions"][template["default"]]["LaunchTemplateData"],
                             {**template["versions"][1]["LaunchTemplateData"], "ImageId": self.new[item["kind"]]})
        self.assertEqual((self.ec2.tagged, self.assets.copies, self.ec2.terminated), ([], [], []))
        self.assertTrue(all(self.main_ssm.values[key] == value for key, value in requests.items()))
        self.assertIsNone(self.ddb.item)

    def test_reviewed_seed_refuses_caller_overrides_nonseed_and_unvalidated_images(self):
        variants = ("caller-image", "caller-source", "published", "changed-seed", "wrong-config",
                    "OwnerId", "Public", "State", "FleetImageKind", "FleetImageValidated", "GuardHelperSHA256")
        for variant in variants:
            with self.subTest(variant=variant):
                self.setUp()
                event = self.legacy_seed()
                if variant == "caller-image": event["images"] = self.old
                elif variant == "caller-source": event["source_sha"] = "f" * 40
                elif variant == "published": self.fleet_ssm.values["/release"]["generation"] = 1
                elif variant == "changed-seed": self.fleet_ssm.values["/release"]["host_amis"]["us-east-1"]["x86_64"] = self.new["host"]
                elif variant == "wrong-config": self.env["SEED_RELEASE_JSON"] = '{}'
                else:
                    image = self.ec2.images[self.new["host"]]
                    if variant == "Public": image[variant] = True
                    elif variant in {"OwnerId", "State"}: image[variant] = "foreign"
                    else: next(tag for tag in image["Tags"] if tag["Key"] == variant)["Value"] = "foreign"
                with self.assertRaises(MODULE.Refused): self.publisher().run(event)
                self.assertEqual((self.ec2.created, self.ec2.tagged, self.assets.copies), ([], [], []))
                self.assertIsNone(self.ddb.item)

    def test_reviewed_seed_partial_selection_rolls_back_and_never_replays(self):
        event = self.legacy_seed()
        self.ec2.fail_select = self.ids[2]
        publisher = self.publisher()
        with self.assertRaises(MODULE.Refused): publisher.run(event)
        self.assertGreater(len(self.ec2.created), 4, "actual seed transaction must reach rollback")
        self.assertEqual(self.fleet_ssm.values["/release"]["generation"], 0)
        for item in self.templates:
            template = self.ec2.templates[item["id"]]
            self.assertEqual(template["versions"][template["default"]]["LaunchTemplateData"],
                             template["versions"][1]["LaunchTemplateData"])
        created = list(self.ec2.created)
        self.assertEqual(self.publisher().run(event), {"status": "failed", "reason": "rolled_back"})
        self.assertEqual(self.ec2.created, created)
        self.assertEqual(len(self.ec2.deleted), 4)
        self.assertIsNone(self.ddb.item)

    def test_reviewed_seed_lost_commit_ack_replays_and_interrupted_transaction_recovers(self):
        event = self.legacy_seed()
        original = self.fleet_ssm.put_parameter
        def lost_ack(**arguments):
            original(**arguments)
            raise RuntimeError("response lost after durable commit")
        with mock.patch.object(self.fleet_ssm, "put_parameter", side_effect=lost_ack):
            self.assertEqual(self.seed_success(self.publisher(), event), {"status": "promoted", "generation": 1})
        self.assertEqual(self.publisher().run(event), {"status": "promoted", "generation": 1})
        self.assertEqual(len(self.ec2.created), 4)
        self.setUp()
        event = self.legacy_seed()
        original_select = self.ec2.modify_launch_template
        class Interrupted(BaseException):
            pass
        def interrupt(**arguments):
            original_select(**arguments)
            raise Interrupted()
        with mock.patch.object(self.ec2, "modify_launch_template", side_effect=interrupt):
            try:
                self.publisher().run(event)
            except MODULE.Refused as error:
                self.fail("seed transaction never reached the interruption: " + str(error))
            except Interrupted:
                pass
        with self.assertRaises(MODULE.Refused): self.publisher().run(event)
        self.assertEqual(self.publisher().run(event), {"status": "failed", "reason": "rolled_back"})
        self.assertEqual(len(self.ec2.deleted), 4)
        self.assertEqual(self.fleet_ssm.values["/release"]["generation"], 0)
        self.assertIsNone(self.ddb.item)

    def test_factory_source_fence_refuses_older_or_unknown_sources_and_keeps_full_proof(self):
        self.assertTrue(hasattr(self.publisher(), "compare_sources"), "publication needs a native source ancestry fence")
        with mock.patch.object(http.client, "HTTPSConnection") as transport:
            response = transport.return_value.getresponse.return_value
            response.status = 200
            response.read.return_value = b'{"status":"ahead"}'
            self.assertEqual(self.publisher().compare_sources("9" * 40, self.source), {"status": "ahead"})
            transport.assert_called_once_with("api.github.com", timeout=10)
            request = transport.return_value.request.call_args
            self.assertEqual(request.args, ("GET", "/repos/ejc3/fcvm/compare/" + "9" * 40 + "..." + self.source + "?per_page=1&page=2"))
            response.read.assert_called_once_with(2 * 1024 * 1024 + 1)
            transport.return_value.close.assert_called_once_with()
        for variant in ("older", "network", "descendant", "missing-proof", "changed-under-lock"):
            with self.subTest(variant=variant):
                self.setUp()
                config = json.loads(self.env["SEED_RELEASE_JSON"])
                config["source_sha"] = "9" * 40
                self.env["SEED_RELEASE_JSON"] = json.dumps(config)
                publisher = self.publisher()
                comparison = {"status": "ahead", "behind_by": 0, "base_commit": {"sha": "9" * 40},
                              "merge_base_commit": {"sha": "9" * 40}}
                if variant == "network": publisher.compare_sources = mock.Mock(side_effect=OSError("network unavailable"))
                elif variant == "older": publisher.compare_sources = mock.Mock(return_value={**comparison, "status": "behind"})
                elif variant == "changed-under-lock": publisher.compare_sources = mock.Mock(side_effect=[comparison, {**comparison, "status": "behind"}])
                else: publisher.compare_sources = mock.Mock(return_value=comparison)
                if variant == "missing-proof":
                    self.ec2.images[self.new["host"]]["Tags"] = [tag for tag in self.ec2.images[self.new["host"]]["Tags"]
                                                                if tag["Key"] != "PipelineSanitized"]
                if variant == "descendant":
                    self.assertEqual(publisher.run(self.event), {"status": "promoted", "generation": 1})
                    self.assertEqual(len(self.assets.copies), 19)
                    self.assertGreaterEqual(publisher.compare_sources.call_count, 3)
                else:
                    with self.assertRaises((MODULE.Refused, OSError)): publisher.run(self.event)
                    self.assertEqual(self.ec2.created, [])
                if variant in {"older", "network"}: self.assertEqual(self.assets.copies, [])

    def reviewed_phone_fixture(self):
        self.assertEqual(self.publisher().run(self.legacy_seed()), {"status": "promoted", "generation": 1})
        self.ec2.created.clear()
        before = copy.deepcopy(self.fleet_ssm.values["/release"])
        images = {kind: "ami-" + digit * 17 for kind, digit in (("host", "7"), ("tile", "8"))}
        for kind, image_id in images.items():
            image = copy.deepcopy(self.ec2.images[self.new[kind]])
            # An AMI name is unique in its region.
            image.update(ImageId=image_id, Name=f"fcvm-fleet-{kind}-x86_64-{image_id[4:12]}-202611010000")
            self.ec2.images[image_id] = image
        source = "d" * 40
        self.env["PHONE_AMI_JSON"] = json.dumps({"source_sha": source, "images": images, "expected": before})
        ancestry = {"status": "ahead", "behind_by": 0, "base_commit": {"sha": self.source},
                    "merge_base_commit": {"sha": self.source}}
        publisher = self.publisher()
        publisher.compare_sources = mock.Mock(return_value=ancestry)
        return publisher, {"action": "activate-reviewed-phone-release"}, before, images, source, ancestry

    def test_reviewed_phone_pair_uses_exact_predecessor_and_replays_without_writes(self):
        publisher, event, before, images, source, _ = self.reviewed_phone_fixture()
        with mock.patch.object(self.codebuild, "batch_get_builds", side_effect=AssertionError("not a factory build")):
            try:
                result = publisher.run(event)
            except MODULE.Refused as error:
                self.fail("reviewed phone transition was refused: " + str(error))
        self.assertEqual(result, {"status": "promoted", "generation": 2})
        self.assertEqual(publisher.compare_sources.call_args_list, [mock.call(self.source, source)] * 2)
        after = self.fleet_ssm.values["/release"]
        self.assertEqual(after["previous"], {k: v for k, v in before.items() if k != "previous"})
        self.assertEqual(after["source_sha"], source)
        self.assertTrue(after["build_id"].startswith("reviewed-phone-release:"))
        for template in self.templates:
            name, kind = template["id"], template["kind"]
            table = self.ec2.templates[name]
            version = after["versions"]["us-east-1/" + name]
            self.assertEqual(table["default"], version)
            self.assertEqual(table["versions"][version]["LaunchTemplateData"],
                             {**table["versions"][1]["LaunchTemplateData"], "ImageId": images[kind]})
        self.assertEqual(self.publisher().run(event), {"status": "promoted", "generation": 2})
        self.assertEqual(len(self.ec2.created), 4)
        self.assertEqual((self.ec2.tagged, self.assets.copies, self.ec2.terminated), ([], [], []))
        self.assertIsNone(self.ddb.item)

    def test_reviewed_phone_rejects_overrides_changed_predecessor_and_unreviewed_targets(self):
        for variant in ("override", "predecessor", "untagged", "diverged"):
            with self.subTest(variant=variant):
                self.setUp()
                publisher, event, _, images, _, ancestry = self.reviewed_phone_fixture()
                if variant == "override":
                    event["images"] = images
                elif variant == "predecessor":
                    self.fleet_ssm.values["/release"]["versions"]["us-east-1/" + self.ids[0]] += 1
                elif variant == "untagged":
                    tags = self.ec2.images[images["tile"]]["Tags"]
                    tags[:] = [tag for tag in tags if tag["Key"] != "FleetImageValidated"]
                else:
                    publisher.compare_sources.return_value = {**ancestry, "status": "diverged"}
                unchanged = copy.deepcopy(self.fleet_ssm.values["/release"])
                with self.assertRaises(MODULE.Refused):
                    publisher.run(event)
                self.assertEqual(self.fleet_ssm.values["/release"], unchanged)
                self.assertEqual(self.ec2.created, [])
                self.assertIsNone(self.ddb.item)

    def test_reviewed_phone_rolls_back_when_ancestry_fails_at_commit(self):
        publisher, event, before, _, _, ancestry = self.reviewed_phone_fixture()
        publisher.compare_sources.side_effect = [ancestry, {**ancestry, "status": "diverged"}]
        with self.assertRaises(MODULE.Refused):
            publisher.run(event)
        self.assertEqual(len(self.ec2.deleted), 4)
        self.assertEqual(self.fleet_ssm.values["/release"], before)
        for template in self.templates:
            table = self.ec2.templates[template["id"]]
            self.assertEqual(table["versions"][table["default"]]["LaunchTemplateData"]["ImageId"],
                             self.new[template["kind"]])
        self.assertIsNone(self.ddb.item)

    def reviewed_renderer_fixture(self):
        phone, event, _, _, phone_source, _ = self.reviewed_phone_fixture()
        self.assertEqual(phone.run(event), {"status": "promoted", "generation": 2})
        self.ec2.created.clear()
        before = copy.deepcopy(self.fleet_ssm.values["/release"])
        images = {kind: "ami-" + digit * 17 for kind, digit in (("host", "9"), ("tile", "a"))}
        for kind, image_id in images.items():
            image = copy.deepcopy(self.ec2.images[self.new[kind]])
            # An AMI name is unique in its region.
            image.update(ImageId=image_id, Name=f"fcvm-fleet-{kind}-x86_64-{image_id[4:12]}-202611010000")
            self.ec2.images[image_id] = image
        source = "e" * 40
        self.env["RENDERER_AMI_JSON"] = json.dumps({"source_sha": source, "images": images,
                                                  "versions": before["versions"]})
        publisher = self.publisher()
        publisher.compare_sources = mock.Mock(side_effect=lambda base, head: {
            "status": "ahead", "behind_by": 0, "base_commit": {"sha": base}, "merge_base_commit": {"sha": base},
        })
        return publisher, {"action": "activate-reviewed-renderer-release"}, before, images, source, phone_source

    def test_reviewed_renderer_only_updates_default_images_and_preserves_phone_rollback(self):
        publisher, event, before, images, source, phone_source = self.reviewed_renderer_fixture()
        self.assertEqual(publisher.reviewed_renderer_release()["expected"], before)
        with mock.patch.object(self.codebuild, "batch_get_builds", side_effect=AssertionError("not a factory build")):
            self.assertEqual(publisher.run(event), {"status": "promoted", "generation": 3})
        self.assertEqual(publisher.compare_sources.call_args_list,
                         [mock.call(self.source, source), mock.call(phone_source, source)] * 2)
        after = self.fleet_ssm.values["/release"]
        self.assertEqual(after["source_sha"], source)
        self.assertEqual(after["previous"], {key: value for key, value in before.items() if key != "previous"})
        self.assertTrue(after["build_id"].startswith("reviewed-renderer-release:"))
        for template in self.templates:
            name, kind = template["id"], template["kind"]
            table = self.ec2.templates[name]
            key = "us-east-1/" + name
            self.assertEqual(table["default"], after["versions"][key])
            self.assertEqual(table["versions"][table["default"]]["LaunchTemplateData"],
                             {**table["versions"][before["versions"][key]]["LaunchTemplateData"],
                              "ImageId": images[kind]})
        self.assertEqual(self.publisher().run(event), {"status": "promoted", "generation": 3})
        self.assertEqual(len(self.ec2.created), 4)
        self.assertEqual((self.ec2.tagged, self.assets.copies, self.ec2.terminated), ([], [], []))
        self.assertIsNone(self.ddb.item)

    def test_reviewed_renderer_refuses_overrides_and_changed_predecessor(self):
        publisher, event, before, images, _, _ = self.reviewed_renderer_fixture()
        with self.assertRaisesRegex(MODULE.Refused, "no caller configuration"):
            publisher.run({**event, "images": images})
        self.assertEqual(self.fleet_ssm.values["/release"], before)
        self.fleet_ssm.values["/release"]["previous"]["generation"] = 0
        with self.assertRaisesRegex(MODULE.Refused, "unchanged predecessor"):
            publisher.run(event)
        self.assertEqual(self.ec2.created, [])
        self.assertIsNone(self.ddb.item)

    def reviewed_potato_fixture(self):
        renderer, event, _, _, renderer_source, _ = self.reviewed_renderer_fixture()
        self.assertEqual(renderer.run(event), {"status": "promoted", "generation": 3})
        self.ec2.created.clear()
        before = copy.deepcopy(self.fleet_ssm.values["/release"])
        images = {kind: "ami-" + digit * 17 for kind, digit in (("host", "b"), ("tile", "c"))}
        for kind, image_id in images.items():
            image = copy.deepcopy(self.ec2.images[self.new[kind]])
            # An AMI name is unique in its region.
            image.update(ImageId=image_id, Name=f"fcvm-fleet-{kind}-x86_64-{image_id[4:12]}-202611010000")
            self.ec2.images[image_id] = image
        source, tile_source = "f" * 40, "9" * 40
        self.env["POTATO_AMI_JSON"] = json.dumps({
            "source_sha": source, "tile_source_sha": tile_source, "images": images, "versions": before["versions"],
        })
        publisher = self.publisher()
        publisher.compare_sources = mock.Mock(side_effect=lambda base, head: {
            "status": "ahead", "behind_by": 0, "base_commit": {"sha": base}, "merge_base_commit": {"sha": base},
        })
        return publisher, {"action": "activate-reviewed-potato-release"}, before, images, source, tile_source, renderer_source

    def test_reviewed_potato_pair_pins_both_sources_and_keeps_renderer_rollback(self):
        publisher, event, before, images, source, tile_source, renderer_source = self.reviewed_potato_fixture()
        self.assertEqual(publisher.reviewed_potato_release()[0]["expected"], before)
        with mock.patch.object(self.codebuild, "batch_get_builds", side_effect=AssertionError("not a factory build")):
            self.assertEqual(publisher.run(event), {"status": "promoted", "generation": 4})
        self.assertEqual(publisher.compare_sources.call_args_list,
                         ([mock.call(base, tile_source) for base in sorted({self.source, renderer_source})]
                          + [mock.call(tile_source, source)]) * 2)
        after = self.fleet_ssm.values["/release"]
        self.assertEqual(after["source_sha"], source)
        self.assertEqual(after["previous"], {key: value for key, value in before.items() if key != "previous"})
        self.assertTrue(after["build_id"].startswith("reviewed-potato-release:"))
        for template in self.templates:
            name, kind = template["id"], template["kind"]
            table = self.ec2.templates[name]
            key = "us-east-1/" + name
            self.assertEqual(table["default"], after["versions"][key])
            self.assertEqual(table["versions"][table["default"]]["LaunchTemplateData"],
                             {**table["versions"][before["versions"][key]]["LaunchTemplateData"],
                              "ImageId": images[kind]})
        self.assertEqual(self.publisher().run(event), {"status": "promoted", "generation": 4})
        self.assertEqual(len(self.ec2.created), 4)
        self.assertEqual((self.ec2.tagged, self.assets.copies, self.ec2.terminated), ([], [], []))
        self.assertIsNone(self.ddb.item)

    def test_reviewed_potato_refuses_overrides_newer_release_and_divergent_tile(self):
        for variant in ("override", "newer", "divergent-tile", "divergent-active"):
            with self.subTest(variant=variant):
                self.setUp()
                publisher, event, _, _, _, tile_source, renderer_source = self.reviewed_potato_fixture()
                if variant == "override":
                    event["tile_source_sha"] = "b" * 40
                elif variant == "newer":
                    self.fleet_ssm.values["/release"]["generation"] = 4
                else:
                    compare = publisher.compare_sources.side_effect
                    divergent_base = tile_source if variant == "divergent-tile" else renderer_source
                    publisher.compare_sources.side_effect = lambda base, head: (
                        {"status": "diverged"} if base == divergent_base else compare(base, head)
                    )
                before = copy.deepcopy(self.fleet_ssm.values["/release"])
                with self.assertRaises(MODULE.Refused):
                    publisher.run(event)
                self.assertEqual(self.fleet_ssm.values["/release"], before)
                self.assertEqual(self.ec2.created, [])
                self.assertIsNone(self.ddb.item)

    def reviewed_host_fix_fixture(self):
        potato, event, _, _, _, _, _ = self.reviewed_potato_fixture()
        self.assertEqual(potato.run(event), {"status": "promoted", "generation": 4})
        before = copy.deepcopy(self.fleet_ssm.values["/release"])
        host, image_id, source = self.ids[0], "ami-" + "d" * 17, "7" * 40
        image = copy.deepcopy(self.ec2.images[before["host_amis"]["us-east-1"]["x86_64"]])
        self.ec2.images[image_id] = {**image, "ImageId": image_id, "Name": f"fcvm-fleet-host-x86_64-{image_id[4:12]}-202611010000"}
        self.env["HOST_FIX_AMI_JSON"] = json.dumps({
            "source_sha": source, "host_image": image_id, "versions": before["versions"],
        })
        # Terraform prepares a new host default without changing the published image or tile defaults.
        table = self.ec2.templates[host]
        prepared = table["default"] + 1
        table["versions"][prepared] = copy.deepcopy(table["versions"][table["default"]])
        user_data = base64.b64encode(b"exact Terraform-managed bootstrap for both reviewed hosts").decode()
        table["versions"][prepared].update(VersionNumber=prepared, VersionDescription="terraform")
        table["versions"][prepared]["LaunchTemplateData"]["UserData"] = user_data
        table["default"] = prepared
        self.env["HOST_FIX_BOOT_SHA"] = MODULE.digest(user_data)
        self.ec2.created.clear()
        self.ec2.selected.clear()
        publisher = self.publisher()
        publisher.compare_sources = mock.Mock(return_value={
            "status": "ahead", "behind_by": 0, "base_commit": {"sha": before["source_sha"]},
            "merge_base_commit": {"sha": before["source_sha"]},
        })
        publisher.github_source_json = mock.Mock(return_value={
            "sha": source, "commit": {"verification": {"verified": True, "reason": "valid"}},
        })
        return publisher, {"action": "activate-reviewed-potato-host-fix"}, before, source, image_id

    def test_reviewed_host_fix_changes_one_image_and_keeps_exact_tiles_and_rollback(self):
        publisher, event, before, source, image_id = self.reviewed_host_fix_fixture()
        self.assertEqual(publisher.reviewed_potato_host_fix()["expected"], before)
        old_templates = copy.deepcopy(self.ec2.templates)
        host = self.ids[0]
        host_key = "us-east-1/" + host
        prepared = old_templates[host]["default"]
        with mock.patch.object(self.codebuild, "batch_get_builds", side_effect=AssertionError("not a factory build")):
            self.assertEqual(publisher.run(event), {"status": "promoted", "generation": 5})
        self.assertEqual(publisher.github_source_json.call_args_list,
                         [mock.call("commits/" + source, "reviewed host source signature")] * 2)
        self.assertEqual(publisher.compare_sources.call_args_list, [mock.call(before["source_sha"], source)] * 2)
        after = self.fleet_ssm.values["/release"]
        self.assertEqual(after["source_sha"], source)
        self.assertEqual(after["tile_amis"], before["tile_amis"])
        self.assertEqual(after["host_amis"], {"us-east-1": {"x86_64": image_id}})
        self.assertEqual(after["previous"], {k: v for k, v in before.items() if k != "previous"})
        default = self.ec2.templates[host]["default"]
        self.assertEqual(after["versions"], {**before["versions"], host_key: default})
        self.assertEqual(self.ec2.templates[host]["versions"][default]["LaunchTemplateData"],
                         {**old_templates[host]["versions"][prepared]["LaunchTemplateData"], "ImageId": image_id})
        for tile in self.ids[1:]:
            self.assertEqual(self.ec2.templates[tile], old_templates[tile])
        self.assertEqual(self.publisher().run(event), {"status": "promoted", "generation": 5})
        self.assertEqual(self.ec2.created, [(host, prepared, default)])
        self.assertEqual(self.ec2.selected, [(host, default)])
        self.assertEqual((self.ec2.deleted, self.ec2.tagged, self.assets.copies, self.ec2.terminated), ([], [], [], []))
        self.ec2.templates[host]["default"] = prepared
        with self.assertRaisesRegex(MODULE.Refused, "host template default differs"):
            self.publisher().run(event)
        self.assertEqual(self.ec2.created, [(host, prepared, default)])
        self.assertIsNone(self.ddb.item)

    def test_reviewed_host_fix_refuses_unprepared_or_unproven_inputs_before_mutation(self):
        for variant in ("override", "generation", "unsigned", "wrong-commit", "divergent", "public-host",
                        "wrong-tile-tag", "tile-default", "old-host-default", "wrong-user-data"):
            with self.subTest(variant=variant):
                self.setUp()
                publisher, event, before, _, image_id = self.reviewed_host_fix_fixture()
                host, tile = (self.ec2.templates[name] for name in self.ids[:2])
                signature = publisher.github_source_json.return_value
                if variant == "override": event["host_image"] = image_id
                elif variant == "generation": self.fleet_ssm.values["/release"]["generation"] += 1
                elif variant == "unsigned": signature["commit"]["verification"]["verified"] = False
                elif variant == "wrong-commit": signature["sha"] = "8" * 40
                elif variant == "divergent": publisher.compare_sources.return_value["merge_base_commit"]["sha"] = "8" * 40
                elif variant == "public-host": self.ec2.images[image_id]["Public"] = True
                elif variant == "wrong-tile-tag":
                    tile_id = before["tile_amis"]["us-east-1"]["x86_64"]
                    next(tag for tag in self.ec2.images[tile_id]["Tags"] if tag["Key"] == "FleetImageValidated")["Value"] = "false"
                elif variant == "tile-default": tile["default"] -= 1
                elif variant == "old-host-default": host["default"] -= 1
                elif variant == "wrong-user-data": host["versions"][host["default"]]["LaunchTemplateData"]["UserData"] = "eA=="
                original = copy.deepcopy(self.fleet_ssm.values["/release"])
                journal = copy.deepcopy(self.main_ssm.values)
                with self.assertRaises(MODULE.Refused): publisher.run(event)
                self.assertEqual(self.fleet_ssm.values["/release"], original)
                self.assertEqual(self.main_ssm.values, journal)
                self.assertEqual((self.ec2.created, self.ec2.selected), ([], []))
                self.assertIsNone(self.ddb.item)

    def test_reviewed_host_fix_failed_pointer_write_rolls_back_host_only(self):
        publisher, event, before, _, _ = self.reviewed_host_fix_fixture()
        old_templates = copy.deepcopy(self.ec2.templates)
        with mock.patch.object(self.fleet_ssm, "put_parameter", side_effect=RuntimeError("no write")):
            with self.assertRaisesRegex(MODULE.Refused, "pointer update was not confirmed"):
                publisher.run(event)
        self.assertEqual(self.fleet_ssm.values["/release"], before)
        host = self.ids[0]
        table = self.ec2.templates[host]
        self.assertEqual(table["versions"][table["default"]]["LaunchTemplateData"],
                         old_templates[host]["versions"][old_templates[host]["default"]]["LaunchTemplateData"])
        for tile in self.ids[1:]:
            self.assertEqual(self.ec2.templates[tile], old_templates[tile])
        self.assertEqual(self.publisher().run(event), {"status": "failed", "reason": "rolled_back"})
        self.assertEqual([item[0] for item in self.ec2.created], [host, host])
        self.assertEqual([item[0] for item in self.ec2.deleted], [host])
        self.assertIsNone(self.ddb.item)

    def test_reviewed_host_fix_refuses_default_drift_during_final_source_fence(self):
        publisher, event, before, _, _ = self.reviewed_host_fix_fixture()
        host = self.ids[0]
        table = self.ec2.templates[host]
        prepared = table["default"]
        proof = publisher.compare_sources.return_value
        def compare(*_args):
            if publisher.compare_sources.call_count == 2:
                table["default"] = prepared
            return proof
        publisher.compare_sources.side_effect = compare
        with self.assertRaisesRegex(MODULE.Refused, "host template default differs"):
            publisher.run(event)
        self.assertEqual(self.fleet_ssm.values["/release"], before)
        self.assertEqual(table["default"], prepared)
        self.assertEqual([item[0] for item in self.ec2.deleted], [host])
        self.assertIsNone(self.ddb.item)

    def reviewed_stride_fixture(self):
        host_fix, event, _, _, _ = self.reviewed_host_fix_fixture()
        self.assertEqual(host_fix.run(event), {"status": "promoted", "generation": 5})
        before = self.fleet_ssm.values["/release"]
        host = self.ec2.templates[self.ids[0]]
        # Model the observed production generation-five host receipt and the
        # subsequent Terraform-only bootstrap change before #805 publication.
        prior = copy.deepcopy(host["versions"][host["default"]])
        host["versions"][21] = {**prior, "VersionNumber": 21}
        before["versions"]["us-east-1/" + self.ids[0]] = 21
        user_data = base64.b64encode(b"reviewed bootstrap for candidate, current and rollback hosts").decode()
        host["versions"][22] = {**prior, "VersionNumber": 22, "VersionDescription": "terraform",
                                "LaunchTemplateData": {**prior["LaunchTemplateData"], "UserData": user_data}}
        host["default"] = 22
        self.env["HOST_FIX_BOOT_SHA"] = MODULE.digest(user_data)
        catalog = (SOURCE.parents[1] / "fcvm-fleet-ami-release.tf").read_text()
        images = {"host": "ami-09ac99f69700ec306", "tile": "ami-094ca9c62a284a389"}
        for kind, image_id in images.items():
            self.assertRegex(catalog, rf'"{kind}/x86_64/92a26793"\s*=\s*{{ image = "{image_id}", kind = "{kind}" }}')
            old_id = before[kind + "_amis"]["us-east-1"]["x86_64"]
            self.ec2.images[image_id] = {**copy.deepcopy(self.ec2.images[old_id]), "ImageId": image_id,
                "Name": "fcvm-fleet-" + kind + "-x86_64-92a26793-202611070000"}
        self.ec2.created.clear()
        self.ec2.selected.clear()
        publisher = self.publisher()
        source = "92a26793a818b142e71ba7d96b014d033f014562"
        publisher.github_source_json = mock.Mock(return_value={
            "sha": source, "commit": {"verification": {"verified": True, "reason": "valid"}},
        })
        publisher.compare_sources = mock.Mock(return_value={
            "status": "ahead", "behind_by": 0, "base_commit": {"sha": before["source_sha"]},
            "merge_base_commit": {"sha": before["source_sha"]},
        })
        return publisher, {"action": "activate-reviewed-stride-release"}, copy.deepcopy(before), images, source

    def test_reviewed_stride_pair_changes_only_images_and_preserves_generation_five(self):
        publisher, event, before, images, source = self.reviewed_stride_fixture()
        old_templates = copy.deepcopy(self.ec2.templates)
        with mock.patch.object(self.codebuild, "batch_get_builds", side_effect=AssertionError("not a factory build")):
            self.assertEqual(publisher.run(event), {"status": "promoted", "generation": 6})
        after = self.fleet_ssm.values["/release"]
        self.assertEqual(after["source_sha"], source)
        self.assertEqual(after["previous"], {k: v for k, v in before.items() if k != "previous"})
        self.assertEqual(publisher.compare_sources.call_args_list, [mock.call(before["source_sha"], source)] * 2)
        self.assertEqual(len(self.ec2.created), 4)
        for template, kind in zip(self.ids, ("host", "tile", "tile", "tile"), strict=True):
            table, old = self.ec2.templates[template], old_templates[template]
            self.assertEqual(table["versions"][table["default"]]["LaunchTemplateData"],
                             {**old["versions"][old["default"]]["LaunchTemplateData"], "ImageId": images[kind]})
            self.assertEqual(after["versions"]["us-east-1/" + template], table["default"])
        self.assertEqual(self.publisher().run(event), {"status": "promoted", "generation": 6})
        self.assertEqual(len(self.ec2.created), 4)
        self.assertEqual((self.ec2.tagged, self.ec2.terminated, self.assets.copies), ([], [], []))
        self.assertIsNone(self.ddb.item)

    def test_reviewed_stride_pair_refuses_unprepared_or_unproven_inputs_before_mutation(self):
        for variant in ("override", "predecessor", "unsigned", "unvalidated-tile", "bootstrap", "tile-default"):
            with self.subTest(variant=variant):
                self.setUp()
                publisher, event, _, images, _ = self.reviewed_stride_fixture()
                if variant == "override":
                    event["host_image"] = images["host"]
                elif variant == "predecessor":
                    self.fleet_ssm.values["/release"]["previous"]["generation"] = 3
                elif variant == "unsigned":
                    publisher.github_source_json.return_value["commit"]["verification"]["verified"] = False
                elif variant == "unvalidated-tile":
                    tags = self.ec2.images[images["tile"]]["Tags"]
                    next(tag for tag in tags if tag["Key"] == "FleetImageValidated")["Value"] = "false"
                elif variant == "bootstrap":
                    self.ec2.templates[self.ids[0]]["default"] = 21
                elif variant == "tile-default":
                    self.ec2.templates[self.ids[1]]["default"] -= 1
                before = copy.deepcopy(self.fleet_ssm.values["/release"])
                journal = copy.deepcopy(self.main_ssm.values)
                with self.assertRaises(MODULE.Refused):
                    publisher.run(event)
                self.assertEqual(self.fleet_ssm.values["/release"], before)
                self.assertEqual(self.main_ssm.values, journal)
                self.assertEqual((self.ec2.created, self.ec2.selected), ([], []))
                self.assertIsNone(self.ddb.item)

    def test_reviewed_stride_pair_restores_all_defaults_if_pointer_write_fails(self):
        publisher, event, before, _, _ = self.reviewed_stride_fixture()
        old_templates = copy.deepcopy(self.ec2.templates)
        with mock.patch.object(self.fleet_ssm, "put_parameter", side_effect=RuntimeError("no write")):
            with self.assertRaisesRegex(MODULE.Refused, "pointer update was not confirmed"):
                publisher.run(event)
        self.assertEqual(self.fleet_ssm.values["/release"], before)
        for template in self.ids:
            table, old = self.ec2.templates[template], old_templates[template]
            self.assertEqual(table["versions"][table["default"]]["LaunchTemplateData"],
                             old["versions"][old["default"]]["LaunchTemplateData"])
        self.assertEqual(self.publisher().run(event), {"status": "failed", "reason": "rolled_back"})
        self.assertCountEqual([item[0] for item in self.ec2.deleted], self.ids)
        self.assertIsNone(self.ddb.item)

    def reviewed_retake_host_fixture(self):
        stride, event, _, images, _ = self.reviewed_stride_fixture()
        self.assertEqual(stride.run(event), {"status": "promoted", "generation": 6})
        before = copy.deepcopy(self.fleet_ssm.values["/release"])
        before_copies = copy.deepcopy(self.fleet_ssm.values["/release-copies"])
        host, image_id = self.ids[0], "ami-05923927f810a2ce9"
        source = "343b2287636d07b1726ab7a2d431c9a1ec854a67"
        catalog = (SOURCE.parents[1] / "fcvm-fleet-ami-release.tf").read_text()
        self.assertRegex(catalog, rf'"host/x86_64/343b2287"\s*=\s*{{ image = "{image_id}", kind = "host" }}')
        self.ec2.images[image_id] = {
            **copy.deepcopy(self.ec2.images[images["host"]]), "ImageId": image_id,
            "Name": "fcvm-fleet-host-x86_64-343b2287-202611071247",
        }
        table = self.ec2.templates[host]
        self.assertEqual(table["default"], 23)
        prepared = copy.deepcopy(table["versions"][23])
        user_data = base64.b64encode(b"reviewed bootstrap includes both gen6 and gen7 hosts").decode()
        prepared.update(VersionNumber=24, VersionDescription="terraform")
        prepared["LaunchTemplateData"]["UserData"] = user_data
        table["versions"][24] = prepared
        table["default"] = 24
        self.env["HOST_FIX_BOOT_SHA"] = MODULE.digest(user_data)
        self.ec2.created.clear()
        self.ec2.selected.clear()
        self.west.copies.clear()
        publisher = self.publisher()
        publisher.github_source_json = mock.Mock(return_value={
            "sha": source, "commit": {"verification": {"verified": True, "reason": "valid"}},
        })
        publisher.compare_sources = mock.Mock(return_value={
            "status": "ahead", "behind_by": 0, "base_commit": {"sha": before["source_sha"]},
            "merge_base_commit": {"sha": before["source_sha"]},
        })
        return publisher, {"action": "activate-reviewed-retake-host-release"}, before, before_copies, source, image_id

    def test_reviewed_retake_host_commits_once_and_reuses_the_generation_six_west_tile(self):
        publisher, event, before, before_copies, source, image_id = self.reviewed_retake_host_fixture()
        old_templates = copy.deepcopy(self.ec2.templates)
        host, *tiles = self.ids
        self.west.copy_state = "pending"
        with self.assertRaisesRegex(MODULE.Refused, "regional AMI copies are still pending: us-west-2/host"):
            publisher.run(event)
        after = copy.deepcopy(self.fleet_ssm.values["/release"])
        self.assertEqual(after["generation"], 7)
        self.assertEqual(after["source_sha"], source)
        self.assertEqual(after["host_amis"], {"us-east-1": {"x86_64": image_id}})
        self.assertEqual(after["tile_amis"], before["tile_amis"])
        self.assertEqual(after["previous"], {k: v for k, v in before.items() if k != "previous"})
        self.assertEqual(after["versions"], {**before["versions"], "us-east-1/" + host: 25})
        self.assertEqual(self.ec2.templates[host]["versions"][25]["LaunchTemplateData"],
                         {**old_templates[host]["versions"][24]["LaunchTemplateData"], "ImageId": image_id})
        for tile in tiles:
            self.assertEqual(self.ec2.templates[tile], old_templates[tile])
        self.assertEqual(publisher.compare_sources.call_args_list, [mock.call(before["source_sha"], source)] * 2)
        self.assertEqual(self.fleet_ssm.values["/release-copies"], before_copies)
        self.assertEqual([image for image, _ in self.west.copies], [image_id])
        self.assertIsNone(self.ddb.item)

        with self.assertRaisesRegex(MODULE.Refused, "regional AMI copies are still pending: us-west-2/host"):
            self.publisher().run(event)
        self.assertEqual(self.fleet_ssm.values["/release-copies"], before_copies)
        self.west.available()
        self.assertEqual(self.publisher().run({"action": "replicate-active-release"}), {"status": "replicated", "generation": 7})
        self.assertEqual(self.publisher().run(event), {"status": "promoted", "generation": 7})
        copies = self.fleet_ssm.values["/release-copies"]
        self.assertEqual(copies["generation"], 7)
        self.assertEqual(copies["build_id"], after["build_id"])
        self.assertEqual(copies["images"]["us-west-2"], {
            "host": self.west.copies[0][1], "tile": before_copies["images"]["us-west-2"]["tile"],
        })
        self.assertEqual(copies["previous_images"], before_copies["images"])
        self.assertEqual(self.fleet_ssm.values["/release"], after)
        self.assertEqual(self.ec2.created, [(host, 24, 25)])
        self.assertEqual(self.ec2.selected, [(host, 25)])
        self.assertEqual(len(self.west.copies), 1)
        self.assertEqual((self.ec2.deleted, self.ec2.tagged, self.assets.copies, self.ec2.terminated), ([], [], [], []))
        self.assertIsNone(self.ddb.item)

    def test_reviewed_retake_host_requires_exact_predecessor_and_candidate(self):
        reasons = {
            "caller-image": "accepts no caller configuration",
            "predecessor": "requires its unchanged predecessor",
            "rollback": "requires its unchanged predecessor",
            "unsigned": "reviewed host source signature is invalid",
            "candidate-tag": "reviewed image is outside its private validated scope",
            "host-default": "Terraform has not prepared the exact reviewed host bootstrap",
            "tile-default": "retained tile template default differs",
        }
        for variant, reason in reasons.items():
            with self.subTest(variant=variant):
                self.setUp()
                publisher, event, _, _, _, image_id = self.reviewed_retake_host_fixture()
                if variant == "caller-image":
                    event["host_image"] = image_id
                elif variant == "predecessor":
                    self.fleet_ssm.values["/release"]["versions"]["us-east-1/" + self.ids[1]] += 1
                elif variant == "rollback":
                    self.fleet_ssm.values["/release"]["previous"]["build_id"] = "changed"
                elif variant == "unsigned":
                    publisher.github_source_json.return_value["commit"]["verification"]["verified"] = False
                elif variant == "candidate-tag":
                    tags = self.ec2.images[image_id]["Tags"]
                    next(tag for tag in tags if tag["Key"] == "FleetImageValidated")["Value"] = "false"
                elif variant == "host-default":
                    self.ec2.templates[self.ids[0]]["default"] = 23
                elif variant == "tile-default":
                    self.ec2.templates[self.ids[1]]["default"] -= 1
                before = copy.deepcopy(self.fleet_ssm.values)
                journal = copy.deepcopy(self.main_ssm.values)
                with self.assertRaisesRegex(MODULE.Refused, reason):
                    publisher.run(event)
                self.assertEqual(self.fleet_ssm.values, before)
                self.assertEqual(self.main_ssm.values, journal)
                self.assertEqual((self.ec2.created, self.ec2.selected, self.west.copies), ([], [], []))
                self.assertIsNone(self.ddb.item)

    def test_reviewed_retake_host_failed_pointer_restores_only_the_generation_six_host(self):
        publisher, event, before, before_copies, _, _ = self.reviewed_retake_host_fixture()
        old = copy.deepcopy(self.ec2.templates)
        host, *tiles = self.ids
        with mock.patch.object(self.fleet_ssm, "put_parameter", side_effect=RuntimeError("no write")):
            with self.assertRaisesRegex(MODULE.Refused, "pointer update was not confirmed"):
                publisher.run(event)
        table = self.ec2.templates[host]
        self.assertEqual(table["versions"][table["default"]]["LaunchTemplateData"],
                         old[host]["versions"][24]["LaunchTemplateData"])
        for tile in tiles:
            self.assertEqual(self.ec2.templates[tile], old[tile])
        self.assertEqual(self.fleet_ssm.values["/release"], before)
        self.assertEqual(self.fleet_ssm.values["/release-copies"], before_copies)
        self.assertEqual(self.west.copies, [])
        self.assertEqual([name for name, _ in self.ec2.deleted], [host])
        self.assertEqual(self.publisher().run(event), {"status": "failed", "reason": "rolled_back"})
        self.assertIsNone(self.ddb.item)

    HELD_STAMP_SOURCE = "fb2f5c361175bb8a0b5baac141e359906543e101"
    HELD_STAMP_IMAGE = "ami-0d176763f9f33416e"
    HELD_STAMP_NAME = "fcvm-fleet-host-x86_64-fb2f5c36-202611072303"

    def held_stamp_publisher(self, before):
        publisher = self.publisher()
        publisher.github_source_json = mock.Mock(return_value={
            "sha": self.HELD_STAMP_SOURCE, "commit": {"verification": {"verified": True, "reason": "valid"}},
        })
        publisher.compare_sources = mock.Mock(return_value={
            "status": "ahead", "behind_by": 0, "base_commit": {"sha": before["source_sha"]},
            "merge_base_commit": {"sha": before["source_sha"]},
        })
        return publisher

    def prepare_held_stamp_bootstrap(self, copied):
        # Terraform's second apply: the potato list names the copy, which changes the host bootstrap.
        table = self.ec2.templates[self.ids[0]]
        self.assertEqual(table["default"], 25)
        prepared = copy.deepcopy(table["versions"][25])
        user_data = base64.b64encode(b"reviewed bootstrap names the gen6, gen7 and gen8 hosts: " + copied.encode()).decode()
        prepared.update(VersionNumber=26, VersionDescription="terraform")
        prepared["LaunchTemplateData"]["UserData"] = user_data
        table["versions"][26] = prepared
        table["default"] = 26
        self.env["HOST_FIX_BOOT_SHA"] = MODULE.digest(user_data)

    def reviewed_held_stamp_host_fixture(self, prepared=True):
        """Generation seven live, and the fb2f5c36 host built by hand in us-west-2 (#807's build
        region) and tagged validated there by Terraform. Prepared: the publisher has copied it to
        us-east-1 and Terraform's bootstrap names the copy."""
        retake, event, _, _, _, _ = self.reviewed_retake_host_fixture()
        self.assertEqual(retake.run(event), {"status": "promoted", "generation": 7})
        self.env["BUILD_REGION"] = "us-west-2"   # production's, since #807
        before = copy.deepcopy(self.fleet_ssm.values["/release"])
        before_copies = copy.deepcopy(self.fleet_ssm.values["/release-copies"])
        original = self.HELD_STAMP_IMAGE
        catalog = (SOURCE.parents[1] / "fcvm-fleet-ami-release.tf").read_text()
        self.assertRegex(catalog, rf'"host/x86_64/fb2f5c36"\s*=\s*{{ image = "{original}", kind = "host", '
                                  rf'name = "{self.HELD_STAMP_NAME}" }}')
        image = copy.deepcopy(self.ec2.images[before["host_amis"]["us-east-1"]["x86_64"]])
        # what build-ami.sh's CreateImage reports: its builder's base image as the ancestry
        image.update(ImageId=original, Name=self.HELD_STAMP_NAME, State="available",
                     Description="fcvm fleet: " + self.HELD_STAMP_NAME,
                     SourceImageId="ami-0ddddddddddddddd0", SourceImageRegion="us-west-2")
        self.west.images[original] = image
        self.ec2.created.clear()
        self.ec2.selected.clear()
        self.ec2.copies.clear()
        self.west.copies.clear()
        event = {"action": "activate-reviewed-held-stamp-host-release"}
        if prepared:
            with self.assertRaisesRegex(MODULE.Refused, "release-region copies are still pending: host"):
                self.held_stamp_publisher(before).run(event)
            self.ec2.available()
            self.prepare_held_stamp_bootstrap(self.ec2.copies[0][1])
        return self.held_stamp_publisher(before), event, before, before_copies, original

    def test_reviewed_held_stamp_host_releases_the_publishers_copy_of_the_west_build(self):
        publisher, event, before, before_copies, original = self.reviewed_held_stamp_host_fixture(prepared=False)
        host, *tiles = self.ids
        old_templates = copy.deepcopy(self.ec2.templates)
        with self.assertRaisesRegex(MODULE.Refused, "release-region copies are still pending: host"):
            publisher.run(event)
        [(source_image, copied)] = self.ec2.copies
        self.assertEqual(source_image, original)
        made = self.ec2.images[copied]
        self.assertEqual((made["Name"], made["SourceImageId"], made["SourceImageRegion"], made["Description"]),
                         (self.HELD_STAMP_NAME, original, "us-west-2", "copy of " + original + " from us-west-2"))
        with self.assertRaisesRegex(MODULE.Refused, "release-region copies are still pending: host"):
            self.held_stamp_publisher(before).run(event)
        self.assertEqual(len(self.ec2.copies), 1)
        self.ec2.available()
        with self.assertRaisesRegex(MODULE.Refused, "host bootstrap does not name the release-region copy yet"):
            self.held_stamp_publisher(before).run(event)
        self.assertEqual(self.ec2.templates, old_templates)
        self.assertEqual(self.fleet_ssm.values["/release"], before)
        self.assertEqual(self.fleet_ssm.values["/release-copies"], before_copies)

        self.prepare_held_stamp_bootstrap(copied)
        old_templates = copy.deepcopy(self.ec2.templates)
        publisher = self.held_stamp_publisher(before)
        self.assertEqual(publisher.run(event), {"status": "promoted", "generation": 8})
        after = copy.deepcopy(self.fleet_ssm.values["/release"])
        self.assertEqual(after["generation"], 8)
        self.assertEqual(after["source_sha"], self.HELD_STAMP_SOURCE)
        self.assertEqual(after["build_id"], "reviewed-held-stamp-host-release:"
                         + MODULE.digest(MODULE.encoded(publisher.reviewed_held_stamp_host_release())))
        self.assertEqual(after["host_amis"], {"us-east-1": {"x86_64": copied}})
        self.assertEqual(after["tile_amis"], before["tile_amis"])
        self.assertEqual(after["previous"], {k: v for k, v in before.items() if k != "previous"})
        self.assertEqual(after["versions"], {**before["versions"], "us-east-1/" + host: 27})
        self.assertEqual(self.ec2.templates[host]["versions"][27]["LaunchTemplateData"],
                         {**old_templates[host]["versions"][26]["LaunchTemplateData"], "ImageId": copied})
        for tile in tiles:
            self.assertEqual(self.ec2.templates[tile], old_templates[tile])
        record = self.fleet_ssm.values["/release-copies"]
        self.assertEqual((record["generation"], record["build_id"], record["source_sha"]),
                         (8, after["build_id"], self.HELD_STAMP_SOURCE))
        self.assertEqual(record["images"], {
            "us-east-1": {"host": copied, "tile": before["tile_amis"]["us-east-1"]["x86_64"]},
            # the build region's entry is the hand-built original, not a copy of the copy
            "us-west-2": {"host": original, "tile": before_copies["images"]["us-west-2"]["tile"]},
        })
        self.assertEqual(record["previous_images"], before_copies["images"])
        self.assertEqual(self.west.copies, [])
        self.assertEqual(self.ec2.created, [(host, 26, 27)])
        self.assertEqual(self.ec2.selected, [(host, 27)])

        self.assertEqual(self.publisher().run(event), {"status": "promoted", "generation": 8})
        self.assertEqual(self.fleet_ssm.values["/release"], after)
        self.assertEqual(self.fleet_ssm.values["/release-copies"], record)
        self.assertEqual((len(self.ec2.copies), self.west.copies, self.ec2.created), (1, [], [(host, 26, 27)]))
        self.assertEqual((self.ec2.deleted, self.ec2.tagged, self.assets.copies, self.ec2.terminated), ([], [], [], []))
        self.assertIsNone(self.ddb.item)

    def test_reviewed_held_stamp_host_requires_exact_predecessor_and_candidate(self):
        reasons = {
            "caller-image": "accepts no caller configuration",
            "predecessor": "requires its unchanged predecessor",
            "rollback": "requires its unchanged predecessor",
            "unsigned": "reviewed host source signature is invalid",
            "west-unvalidated": "reviewed image is outside its private validated scope",
            "west-a-copy": "reviewed image is outside its private validated scope",
            "candidate-tag": "a regional copy is outside its private image lineage",
            "bootstrap-without-copy": "host bootstrap does not name the release-region copy yet",
            "host-default": "Terraform has not prepared the exact reviewed host bootstrap",
            "tile-default": "retained tile template default differs",
        }
        for variant, reason in reasons.items():
            with self.subTest(variant=variant):
                self.setUp()
                publisher, event, _, _, original = self.reviewed_held_stamp_host_fixture()
                copied = self.ec2.copies[0][1]
                if variant == "caller-image":
                    event["host_image"] = original
                elif variant == "predecessor":
                    self.fleet_ssm.values["/release"]["versions"]["us-east-1/" + self.ids[1]] += 1
                elif variant == "rollback":
                    self.fleet_ssm.values["/release"]["previous"]["build_id"] = "changed"
                elif variant == "unsigned":
                    publisher.github_source_json.return_value["commit"]["verification"]["verified"] = False
                elif variant == "west-unvalidated":
                    tags = self.west.images[original]["Tags"]
                    next(tag for tag in tags if tag["Key"] == "FleetImageValidated")["Value"] = "false"
                elif variant == "west-a-copy":
                    self.west.images[original].update(Description="copy of ami-0bbbbbbbbbbbbbbb0 from us-east-1",
                                                      SourceImageId="ami-0bbbbbbbbbbbbbbb0", SourceImageRegion="us-east-1")
                elif variant == "candidate-tag":
                    tags = self.ec2.images[copied]["Tags"]
                    next(tag for tag in tags if tag["Key"] == "FleetImageValidated")["Value"] = "false"
                elif variant == "bootstrap-without-copy":
                    data = self.ec2.templates[self.ids[0]]["versions"][26]["LaunchTemplateData"]
                    data["UserData"] = base64.b64encode(b"reviewed bootstrap names only the gen6 and gen7 hosts").decode()
                    self.env["HOST_FIX_BOOT_SHA"] = MODULE.digest(data["UserData"])
                elif variant == "host-default":
                    self.ec2.templates[self.ids[0]]["default"] = 25
                    self.ec2.templates[self.ids[0]]["versions"][25]["LaunchTemplateData"]["UserData"] = \
                        self.ec2.templates[self.ids[0]]["versions"][26]["LaunchTemplateData"]["UserData"]
                elif variant == "tile-default":
                    self.ec2.templates[self.ids[1]]["default"] -= 1
                before = copy.deepcopy(self.fleet_ssm.values)
                journal = copy.deepcopy(self.main_ssm.values)
                with self.assertRaisesRegex(MODULE.Refused, reason):
                    publisher.run(event)
                self.assertEqual(self.fleet_ssm.values, before)
                self.assertEqual(self.main_ssm.values, journal)
                self.assertEqual((self.ec2.created, self.ec2.selected, self.west.copies, len(self.ec2.copies)), ([], [], [], 1))
                self.assertIsNone(self.ddb.item)

    def test_reviewed_held_stamp_host_failed_pointer_restores_only_the_generation_seven_host(self):
        publisher, event, before, before_copies, _ = self.reviewed_held_stamp_host_fixture()
        old = copy.deepcopy(self.ec2.templates)
        host, *tiles = self.ids
        with mock.patch.object(self.fleet_ssm, "put_parameter", side_effect=RuntimeError("no write")):
            with self.assertRaisesRegex(MODULE.Refused, "pointer update was not confirmed"):
                publisher.run(event)
        table = self.ec2.templates[host]
        self.assertEqual(table["versions"][table["default"]]["LaunchTemplateData"],
                         old[host]["versions"][26]["LaunchTemplateData"])
        for tile in tiles:
            self.assertEqual(self.ec2.templates[tile], old[tile])
        self.assertEqual(self.fleet_ssm.values["/release"], before)
        self.assertEqual(self.fleet_ssm.values["/release-copies"], before_copies)
        self.assertEqual(self.west.copies, [])
        self.assertEqual([name for name, _ in self.ec2.deleted], [host])
        self.assertEqual(self.publisher().run(event), {"status": "failed", "reason": "rolled_back"})
        self.assertIsNone(self.ddb.item)

    WINDOWS_SOURCE = "853eb034a4611e4e4d3b7e79caaf03cf5b2ed643"
    WINDOWS_IMAGE = "ami-0925206c2b9eac0fe"
    WINDOWS_NAME = "fcvm-fleet-host-x86_64-853eb034-202611091050"

    def windows_publisher(self, before):
        publisher = self.publisher()
        publisher.github_source_json = mock.Mock(return_value={
            "sha": self.WINDOWS_SOURCE, "commit": {"verification": {"verified": True, "reason": "valid"}},
        })
        publisher.compare_sources = mock.Mock(return_value={
            "status": "ahead", "behind_by": 0, "base_commit": {"sha": before["source_sha"]},
            "merge_base_commit": {"sha": before["source_sha"]},
        })
        return publisher

    def prepare_windows_bootstrap(self, copied):
        # Terraform's second apply: the potato list names the copy, which changes the host bootstrap.
        table = self.ec2.templates[self.ids[0]]
        self.assertEqual(table["default"], 27)
        prepared = copy.deepcopy(table["versions"][27])
        user_data = base64.b64encode(b"reviewed bootstrap with --windows 4 names the gen6, gen7, gen8 and gen9 hosts: " + copied.encode()).decode()
        prepared.update(VersionNumber=28, VersionDescription="terraform")
        prepared["LaunchTemplateData"]["UserData"] = user_data
        table["versions"][28] = prepared
        table["default"] = 28
        self.env["HOST_FIX_BOOT_SHA"] = MODULE.digest(user_data)

    def reviewed_windows_host_fixture(self, prepared=True):
        """Generation eight live, and the 853eb034 host built by hand in us-west-2 and tagged
        validated there by Terraform. Prepared: the publisher has copied it to us-east-1 and
        Terraform's bootstrap names the copy."""
        held, event, _, _, _ = self.reviewed_held_stamp_host_fixture()
        self.assertEqual(held.run(event), {"status": "promoted", "generation": 8})
        # The generation-eight receipt names the publisher's copy, whose id this fake EC2 chose.
        held_copy = self.fleet_ssm.values["/release"]["host_amis"]["us-east-1"]["x86_64"]
        patcher = mock.patch.object(MODULE.Publisher, "HELD_STAMP_HOST_COPY", held_copy)
        patcher.start()
        self.addCleanup(patcher.stop)
        before = copy.deepcopy(self.fleet_ssm.values["/release"])
        before_copies = copy.deepcopy(self.fleet_ssm.values["/release-copies"])
        original = self.WINDOWS_IMAGE
        catalog = (SOURCE.parents[1] / "fcvm-fleet-ami-release.tf").read_text()
        self.assertRegex(catalog, rf'"host/x86_64/853eb034"\s*=\s*{{ image = "{original}", kind = "host", '
                                  rf'name = "{self.WINDOWS_NAME}" }}')
        image = copy.deepcopy(self.ec2.images[before["host_amis"]["us-east-1"]["x86_64"]])
        # what build-ami.sh's CreateImage reports: its builder's base image as the ancestry
        image.update(ImageId=original, Name=self.WINDOWS_NAME, State="available",
                     Description="fcvm fleet: " + self.WINDOWS_NAME,
                     SourceImageId="ami-0ddddddddddddddd0", SourceImageRegion="us-west-2")
        self.west.images[original] = image
        self.ec2.created.clear()
        self.ec2.selected.clear()
        self.ec2.copies.clear()
        self.west.copies.clear()
        event = {"action": "activate-reviewed-windows-host-release"}
        if prepared:
            with self.assertRaisesRegex(MODULE.Refused, "release-region copies are still pending: host"):
                self.windows_publisher(before).run(event)
            self.ec2.available()
            self.prepare_windows_bootstrap(self.ec2.copies[0][1])
        return self.windows_publisher(before), event, before, before_copies, original

    def test_reviewed_windows_host_releases_the_publishers_copy_of_the_west_build(self):
        publisher, event, before, before_copies, original = self.reviewed_windows_host_fixture(prepared=False)
        host, *tiles = self.ids
        old_templates = copy.deepcopy(self.ec2.templates)
        with self.assertRaisesRegex(MODULE.Refused, "release-region copies are still pending: host"):
            publisher.run(event)
        [(source_image, copied)] = self.ec2.copies
        self.assertEqual(source_image, original)
        made = self.ec2.images[copied]
        self.assertEqual((made["Name"], made["SourceImageId"], made["SourceImageRegion"], made["Description"]),
                         (self.WINDOWS_NAME, original, "us-west-2", "copy of " + original + " from us-west-2"))
        with self.assertRaisesRegex(MODULE.Refused, "release-region copies are still pending: host"):
            self.windows_publisher(before).run(event)
        self.assertEqual(len(self.ec2.copies), 1)
        self.ec2.available()
        with self.assertRaisesRegex(MODULE.Refused, "host bootstrap does not name the release-region copy yet"):
            self.windows_publisher(before).run(event)
        self.assertEqual(self.ec2.templates, old_templates)
        self.assertEqual(self.fleet_ssm.values["/release"], before)
        self.assertEqual(self.fleet_ssm.values["/release-copies"], before_copies)

        self.prepare_windows_bootstrap(copied)
        old_templates = copy.deepcopy(self.ec2.templates)
        publisher = self.windows_publisher(before)
        self.assertEqual(publisher.run(event), {"status": "promoted", "generation": 9})
        after = copy.deepcopy(self.fleet_ssm.values["/release"])
        self.assertEqual(after["generation"], 9)
        self.assertEqual(after["source_sha"], self.WINDOWS_SOURCE)
        self.assertEqual(after["build_id"], "reviewed-windows-host-release:"
                         + MODULE.digest(MODULE.encoded(publisher.reviewed_windows_host_release())))
        self.assertEqual(after["host_amis"], {"us-east-1": {"x86_64": copied}})
        self.assertEqual(after["tile_amis"], before["tile_amis"])
        self.assertEqual(after["previous"], {k: v for k, v in before.items() if k != "previous"})
        self.assertEqual(after["versions"], {**before["versions"], "us-east-1/" + host: 29})
        self.assertEqual(self.ec2.templates[host]["versions"][29]["LaunchTemplateData"],
                         {**old_templates[host]["versions"][28]["LaunchTemplateData"], "ImageId": copied})
        for tile in tiles:
            self.assertEqual(self.ec2.templates[tile], old_templates[tile])
        record = self.fleet_ssm.values["/release-copies"]
        self.assertEqual((record["generation"], record["build_id"], record["source_sha"]),
                         (9, after["build_id"], self.WINDOWS_SOURCE))
        self.assertEqual(record["images"], {
            "us-east-1": {"host": copied, "tile": before["tile_amis"]["us-east-1"]["x86_64"]},
            # the build region's entry is the hand-built original, not a copy of the copy
            "us-west-2": {"host": original, "tile": before_copies["images"]["us-west-2"]["tile"]},
        })
        self.assertEqual(record["previous_images"], before_copies["images"])
        self.assertEqual(self.west.copies, [])
        self.assertEqual(self.ec2.created, [(host, 28, 29)])
        self.assertEqual(self.ec2.selected, [(host, 29)])

        self.assertEqual(self.publisher().run(event), {"status": "promoted", "generation": 9})
        self.assertEqual(self.fleet_ssm.values["/release"], after)
        self.assertEqual(self.fleet_ssm.values["/release-copies"], record)
        self.assertEqual((len(self.ec2.copies), self.west.copies, self.ec2.created), (1, [], [(host, 28, 29)]))
        self.assertEqual((self.ec2.deleted, self.ec2.tagged, self.assets.copies, self.ec2.terminated), ([], [], [], []))
        self.assertIsNone(self.ddb.item)

    def test_reviewed_windows_host_requires_exact_predecessor_and_candidate(self):
        reasons = {
            "caller-image": "accepts no caller configuration",
            "predecessor": "requires its unchanged predecessor",
            "rollback": "requires its unchanged predecessor",
            "unsigned": "reviewed host source signature is invalid",
            "west-unvalidated": "reviewed image is outside its private validated scope",
            "west-a-copy": "reviewed image is outside its private validated scope",
            "candidate-tag": "a regional copy is outside its private image lineage",
            "bootstrap-without-copy": "host bootstrap does not name the release-region copy yet",
            "host-default": "Terraform has not prepared the exact reviewed host bootstrap",
            "tile-default": "retained tile template default differs",
        }
        for variant, reason in reasons.items():
            with self.subTest(variant=variant):
                self.setUp()
                publisher, event, _, _, original = self.reviewed_windows_host_fixture()
                copied = self.ec2.copies[0][1]
                if variant == "caller-image":
                    event["host_image"] = original
                elif variant == "predecessor":
                    self.fleet_ssm.values["/release"]["versions"]["us-east-1/" + self.ids[1]] += 1
                elif variant == "rollback":
                    self.fleet_ssm.values["/release"]["previous"]["build_id"] = "changed"
                elif variant == "unsigned":
                    publisher.github_source_json.return_value["commit"]["verification"]["verified"] = False
                elif variant == "west-unvalidated":
                    tags = self.west.images[original]["Tags"]
                    next(tag for tag in tags if tag["Key"] == "FleetImageValidated")["Value"] = "false"
                elif variant == "west-a-copy":
                    self.west.images[original].update(Description="copy of ami-0bbbbbbbbbbbbbbb0 from us-east-1",
                                                      SourceImageId="ami-0bbbbbbbbbbbbbbb0", SourceImageRegion="us-east-1")
                elif variant == "candidate-tag":
                    tags = self.ec2.images[copied]["Tags"]
                    next(tag for tag in tags if tag["Key"] == "FleetImageValidated")["Value"] = "false"
                elif variant == "bootstrap-without-copy":
                    data = self.ec2.templates[self.ids[0]]["versions"][28]["LaunchTemplateData"]
                    data["UserData"] = base64.b64encode(b"reviewed bootstrap names only the gen6, gen7 and gen8 hosts").decode()
                    self.env["HOST_FIX_BOOT_SHA"] = MODULE.digest(data["UserData"])
                elif variant == "host-default":
                    self.ec2.templates[self.ids[0]]["default"] = 27
                    self.ec2.templates[self.ids[0]]["versions"][27]["LaunchTemplateData"]["UserData"] = \
                        self.ec2.templates[self.ids[0]]["versions"][28]["LaunchTemplateData"]["UserData"]
                elif variant == "tile-default":
                    self.ec2.templates[self.ids[1]]["default"] -= 1
                before = copy.deepcopy(self.fleet_ssm.values)
                journal = copy.deepcopy(self.main_ssm.values)
                with self.assertRaisesRegex(MODULE.Refused, reason):
                    publisher.run(event)
                self.assertEqual(self.fleet_ssm.values, before)
                self.assertEqual(self.main_ssm.values, journal)
                self.assertEqual((self.ec2.created, self.ec2.selected, self.west.copies, len(self.ec2.copies)), ([], [], [], 1))
                self.assertIsNone(self.ddb.item)

    def test_reviewed_windows_host_failed_pointer_restores_only_the_generation_eight_host(self):
        publisher, event, before, before_copies, _ = self.reviewed_windows_host_fixture()
        old = copy.deepcopy(self.ec2.templates)
        host, *tiles = self.ids
        with mock.patch.object(self.fleet_ssm, "put_parameter", side_effect=RuntimeError("no write")):
            with self.assertRaisesRegex(MODULE.Refused, "pointer update was not confirmed"):
                publisher.run(event)
        table = self.ec2.templates[host]
        self.assertEqual(table["versions"][table["default"]]["LaunchTemplateData"],
                         old[host]["versions"][28]["LaunchTemplateData"])
        for tile in tiles:
            self.assertEqual(self.ec2.templates[tile], old[tile])
        self.assertEqual(self.fleet_ssm.values["/release"], before)
        self.assertEqual(self.fleet_ssm.values["/release-copies"], before_copies)
        self.assertEqual(self.west.copies, [])
        self.assertEqual([name for name, _ in self.ec2.deleted], [host])
        self.assertEqual(self.publisher().run(event), {"status": "failed", "reason": "rolled_back"})
        self.assertIsNone(self.ddb.item)

    RESTORE_SOURCE = "0e910245f92d3ff093ec1fad1fdbe69fef948f3c"
    RESTORE_IMAGE = "ami-0c1f87eea5c86c172"
    RESTORE_NAME = "fcvm-fleet-host-x86_64-0e910245-202611121727"

    def reviewed_restore_host_fixture(self):
        """Generation nine live (the 853eb034 host, released by its own action), and the 0e910245
        host built by hand in us-west-2 and tagged validated there by Terraform."""
        publisher, event, _, _, _ = self.reviewed_windows_host_fixture()
        self.assertEqual(publisher.run(event), {"status": "promoted", "generation": 9})
        nine = copy.deepcopy(self.fleet_ssm.values["/release"])
        # Generation ten's predecessor constants, as they are filled from the generation-nine receipt.
        for name, value in (("WINDOWS_HOST_COPY", nine["host_amis"]["us-east-1"]["x86_64"]),
                            ("WINDOWS_HOST_VERSION", nine["versions"]["us-east-1/" + self.ids[0]])):
            patcher = mock.patch.object(MODULE.Publisher, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        before_copies = copy.deepcopy(self.fleet_ssm.values["/release-copies"])
        original = self.RESTORE_IMAGE
        catalog = (SOURCE.parents[1] / "fcvm-fleet-ami-release.tf").read_text()
        self.assertRegex(catalog, rf'"host/x86_64/{self.RESTORE_SOURCE[:8]}"\s*=\s*{{ image = "{original}", kind = "host", '
                                  rf'name = "{self.RESTORE_NAME}" }}')
        image = copy.deepcopy(self.west.images[self.WINDOWS_IMAGE])
        image.update(ImageId=original, Name=self.RESTORE_NAME, State="available",
                     Description="fcvm fleet: " + self.RESTORE_NAME, SourceImageId=self.WINDOWS_IMAGE,
                     SourceImageRegion="us-west-2")
        self.west.images[original] = image
        self.ec2.created.clear()
        self.ec2.selected.clear()
        self.ec2.copies.clear()
        publisher = self.windows_publisher(nine)
        publisher.github_source_json.return_value["sha"] = self.RESTORE_SOURCE
        return publisher, {"action": "activate-reviewed-restore-host-release"}, nine, before_copies, original

    def test_reviewed_restore_host_releases_generation_ten_after_generation_nine(self):
        publisher, event, nine, nine_copies, original = self.reviewed_restore_host_fixture()
        host, *tiles = self.ids
        with self.assertRaisesRegex(MODULE.Refused, "release-region copies are still pending: host"):
            publisher.run(event)
        [(source_image, copied)] = self.ec2.copies
        self.assertEqual(source_image, original)
        self.ec2.available()
        with self.assertRaisesRegex(MODULE.Refused, "host bootstrap does not name the release-region copy yet"):
            publisher.run(event)
        # Terraform's second apply: the bootstrap names the generation-ten copy too.
        table = self.ec2.templates[host]
        version = table["default"]
        prepared = copy.deepcopy(table["versions"][version])
        user_data = base64.b64encode(b"reviewed bootstrap with --windows 4 and --minecraft 4 names the gen9 and gen10 hosts: "
                                     + copied.encode()).decode()
        prepared.update(VersionNumber=version + 1, VersionDescription="terraform")
        prepared["LaunchTemplateData"]["UserData"] = user_data
        table["versions"][version + 1] = prepared
        table["default"] = version + 1
        self.env["HOST_FIX_BOOT_SHA"] = MODULE.digest(user_data)
        old_templates = copy.deepcopy(self.ec2.templates)
        # A publisher reads its environment when it starts: the next invocation sees the new digest.
        publisher = self.windows_publisher(nine)
        publisher.github_source_json.return_value["sha"] = self.RESTORE_SOURCE
        self.assertEqual(publisher.run(event), {"status": "promoted", "generation": 10})
        after = self.fleet_ssm.values["/release"]
        self.assertEqual((after["generation"], after["source_sha"]), (10, self.RESTORE_SOURCE))
        self.assertEqual(after["build_id"], "reviewed-restore-host-release:"
                         + MODULE.digest(MODULE.encoded(publisher.reviewed_restore_host_release())))
        self.assertEqual(after["host_amis"], {"us-east-1": {"x86_64": copied}})
        self.assertEqual(after["tile_amis"], nine["tile_amis"])
        self.assertEqual(after["previous"], {k: v for k, v in nine.items() if k != "previous"})
        self.assertEqual(after["versions"], {**nine["versions"], "us-east-1/" + host: version + 2})
        for tile in tiles:
            self.assertEqual(self.ec2.templates[tile], old_templates[tile])
        self.assertEqual(self.fleet_ssm.values["/release-copies"]["images"]["us-west-2"]["host"], original)
        # A replay is the same receipt.
        self.assertEqual(self.publisher().run(event), {"status": "promoted", "generation": 10})
        self.assertIsNone(self.ddb.item)

    def test_reviewed_restore_host_names_the_generation_nine_receipt(self):
        # Filled from the live generation-nine receipt: an image id and a template version.
        self.assertRegex(MODULE.Publisher.WINDOWS_HOST_COPY, r"^ami-[0-9a-f]{17}$")
        self.assertIs(type(MODULE.Publisher.WINDOWS_HOST_VERSION), int)
        self.assertGreater(MODULE.Publisher.WINDOWS_HOST_VERSION, 0)

    def test_reviewed_restore_host_refuses_a_predecessor_other_than_the_one_it_names(self):
        # The constants name a generation-nine receipt that is not the live one (here the host
        # version differs): the action refuses at the predecessor check and changes nothing.
        publisher, event, nine, _, _ = self.reviewed_restore_host_fixture()
        host = self.ids[0]
        patcher = mock.patch.object(MODULE.Publisher, "WINDOWS_HOST_VERSION", nine["versions"]["us-east-1/" + host] + 1)
        patcher.start()
        self.addCleanup(patcher.stop)
        with self.assertRaisesRegex(MODULE.Refused, "release-region copies are still pending: host"):
            publisher.run(event)
        [(_, copied)] = self.ec2.copies
        self.ec2.available()
        table = self.ec2.templates[host]
        version = table["default"]
        prepared = copy.deepcopy(table["versions"][version])
        user_data = base64.b64encode(b"reviewed bootstrap names the gen10 host: " + copied.encode()).decode()
        prepared.update(VersionNumber=version + 1, VersionDescription="terraform")
        prepared["LaunchTemplateData"]["UserData"] = user_data
        table["versions"][version + 1] = prepared
        table["default"] = version + 1
        self.env["HOST_FIX_BOOT_SHA"] = MODULE.digest(user_data)
        publisher = self.windows_publisher(nine)
        publisher.github_source_json.return_value["sha"] = self.RESTORE_SOURCE
        before = copy.deepcopy(self.fleet_ssm.values)
        with self.assertRaisesRegex(MODULE.Refused, "reviewed transition requires its unchanged predecessor"):
            publisher.run(event)
        self.assertEqual(self.fleet_ssm.values, before)
        self.assertEqual(self.ec2.selected, [])

    IPV4_SOURCE = "cad0ddad653808dcce3acc78264c7c84263fac6a"
    IPV4_IMAGE = "ami-05c06ef8ae037b10a"
    IPV4_NAME = "fcvm-fleet-host-x86_64-cad0ddad-202611131412"

    def release_through_second_apply(self, publisher_for, event, previous, source):
        """Run a build-region host release to its receipt: the copy, Terraform's second apply naming
        it in the bootstrap, and the promotion. Returns the copy and the template version before."""
        host = self.ids[0]
        with self.assertRaisesRegex(MODULE.Refused, "release-region copies are still pending: host"):
            publisher_for(previous).run(event)
        copied = self.ec2.copies[-1][1]
        self.ec2.available()
        table = self.ec2.templates[host]
        version = table["default"]
        prepared = copy.deepcopy(table["versions"][version])
        user_data = base64.b64encode(b"reviewed bootstrap names the host: " + copied.encode()).decode()
        prepared.update(VersionNumber=version + 1, VersionDescription="terraform")
        prepared["LaunchTemplateData"]["UserData"] = user_data
        table["versions"][version + 1] = prepared
        table["default"] = version + 1
        self.env["HOST_FIX_BOOT_SHA"] = MODULE.digest(user_data)
        publisher = publisher_for(previous)
        publisher.github_source_json.return_value["sha"] = source
        return publisher, copied, version

    def reviewed_ipv4_host_fixture(self):
        """Generation ten live (the 0e910245 host, released by its own action after generation nine),
        and the cad0ddad host built by hand in us-west-2 and tagged validated there by Terraform."""
        publisher, event, nine, _, _ = self.reviewed_restore_host_fixture()
        publisher, _, _ = self.release_through_second_apply(self.windows_publisher, event, nine, self.RESTORE_SOURCE)
        self.assertEqual(publisher.run(event), {"status": "promoted", "generation": 10})
        ten = copy.deepcopy(self.fleet_ssm.values["/release"])
        # Generation eleven's predecessor constants, as they are filled from the generation-ten receipt.
        for name, value in (("RESTORE_HOST_COPY", ten["host_amis"]["us-east-1"]["x86_64"]),
                            ("RESTORE_HOST_VERSION", ten["versions"]["us-east-1/" + self.ids[0]])):
            patcher = mock.patch.object(MODULE.Publisher, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        catalog = (SOURCE.parents[1] / "fcvm-fleet-ami-release.tf").read_text()
        self.assertRegex(catalog, rf'"host/x86_64/{self.IPV4_SOURCE[:8]}"\s*=\s*{{ image = "{self.IPV4_IMAGE}", kind = "host", '
                                  rf'name = "{self.IPV4_NAME}" }}')
        image = copy.deepcopy(self.west.images[self.RESTORE_IMAGE])
        image.update(ImageId=self.IPV4_IMAGE, Name=self.IPV4_NAME, State="available",
                     Description="fcvm fleet: " + self.IPV4_NAME, SourceImageId=self.RESTORE_IMAGE,
                     SourceImageRegion="us-west-2")
        self.west.images[self.IPV4_IMAGE] = image
        self.ec2.created.clear()
        self.ec2.selected.clear()
        return {"action": "activate-reviewed-ipv4-host-release"}, ten

    def test_reviewed_ipv4_host_releases_generation_eleven_after_generation_ten(self):
        event, ten = self.reviewed_ipv4_host_fixture()
        host, *tiles = self.ids
        old_templates = copy.deepcopy(self.ec2.templates)
        publisher, copied, version = self.release_through_second_apply(self.windows_publisher, event, ten, self.IPV4_SOURCE)
        self.assertEqual(self.ec2.copies[-1][0], self.IPV4_IMAGE)
        self.assertEqual(publisher.run(event), {"status": "promoted", "generation": 11})
        after = self.fleet_ssm.values["/release"]
        self.assertEqual((after["generation"], after["source_sha"]), (11, self.IPV4_SOURCE))
        self.assertEqual(after["build_id"], "reviewed-ipv4-host-release:"
                         + MODULE.digest(MODULE.encoded(publisher.reviewed_ipv4_host_release())))
        self.assertEqual(after["host_amis"], {"us-east-1": {"x86_64": copied}})
        self.assertEqual(after["tile_amis"], ten["tile_amis"])
        self.assertEqual(after["previous"], {k: v for k, v in ten.items() if k != "previous"})
        self.assertEqual(after["versions"], {**ten["versions"], "us-east-1/" + host: version + 2})
        for tile in tiles:
            self.assertEqual(self.ec2.templates[tile], old_templates[tile])
        self.assertEqual(self.fleet_ssm.values["/release-copies"]["images"]["us-west-2"]["host"], self.IPV4_IMAGE)
        # A replay is the same receipt.
        self.assertEqual(self.publisher().run(event), {"status": "promoted", "generation": 11})
        self.assertIsNone(self.ddb.item)

    def test_reviewed_ipv4_host_names_the_generation_ten_receipt(self):
        # Filled from the live generation-ten receipt: an image id and a template version.
        self.assertRegex(MODULE.Publisher.RESTORE_HOST_COPY, r"^ami-[0-9a-f]{17}$")
        self.assertIs(type(MODULE.Publisher.RESTORE_HOST_VERSION), int)
        self.assertGreater(MODULE.Publisher.RESTORE_HOST_VERSION, 0)

    def test_reviewed_ipv4_host_refuses_a_predecessor_other_than_the_one_it_names(self):
        event, ten = self.reviewed_ipv4_host_fixture()
        patcher = mock.patch.object(MODULE.Publisher, "RESTORE_HOST_VERSION", ten["versions"]["us-east-1/" + self.ids[0]] + 1)
        patcher.start()
        self.addCleanup(patcher.stop)
        publisher, _, _ = self.release_through_second_apply(self.windows_publisher, event, ten, self.IPV4_SOURCE)
        before = copy.deepcopy(self.fleet_ssm.values)
        with self.assertRaisesRegex(MODULE.Refused, "reviewed transition requires its unchanged predecessor"):
            publisher.run(event)
        self.assertEqual(self.fleet_ssm.values, before)
        self.assertEqual(self.ec2.selected, [])

    FACTORY_BUILD = "fcvm-fleet-image-factory:00000000-0000-4000-8000-000000000012"
    FACTORY_SOURCE = "5cb0257d07e95129ad91ab45d0f804bd669b5b58"
    FACTORY_HOST = "ami-0f00000000000012a"
    FACTORY_TILE = "ami-0f00000000000012b"

    def generation_eleven_rollback_fixture(self, *, factory_build=None):
        """Generation eleven live (the cad0ddad host), then the image factory's generation twelve: a new
        version of every template naming its host and tile, selected, and its receipt. The publisher's
        constants are filled from both receipts, as they are from the live ones."""
        event, ten = self.reviewed_ipv4_host_fixture()
        publisher, _, _ = self.release_through_second_apply(self.windows_publisher, event, ten, self.IPV4_SOURCE)
        self.assertEqual(publisher.run(event), {"status": "promoted", "generation": 11})
        eleven = copy.deepcopy(self.fleet_ssm.values["/release"])
        host = self.ids[0]
        versions = {}
        for template in self.ids:
            table = self.ec2.templates[template]
            number = table["default"] + 1
            factory = copy.deepcopy(table["versions"][table["default"]])
            factory.update(VersionNumber=number, VersionDescription="fleet-image-factory")
            factory["LaunchTemplateData"]["ImageId"] = self.FACTORY_HOST if template == host else self.FACTORY_TILE
            table["versions"][number] = factory
            table["default"] = number
            versions["us-east-1/" + template] = number
        twelve = copy.deepcopy(eleven)
        twelve.update(generation=12, source_sha=self.FACTORY_SOURCE, build_id=self.FACTORY_BUILD, versions=versions,
                      previous={k: v for k, v in eleven.items() if k != "previous"},
                      host_amis={"us-east-1": {"x86_64": self.FACTORY_HOST}},
                      tile_amis={"us-east-1": {"x86_64": self.FACTORY_TILE}})
        self.fleet_ssm.values["/release"] = copy.deepcopy(twelve)
        for name, value in (("IPV4_HOST_COPY", eleven["host_amis"]["us-east-1"]["x86_64"]),
                            ("IPV4_HOST_VERSION", eleven["versions"]["us-east-1/" + host]),
                            ("FACTORY_TWELVE_BUILD", factory_build or self.FACTORY_BUILD),
                            ("FACTORY_TWELVE_SOURCE", self.FACTORY_SOURCE),
                            ("FACTORY_TWELVE_HOST", self.FACTORY_HOST),
                            ("FACTORY_TWELVE_TILE", self.FACTORY_TILE)):
            patcher = mock.patch.object(MODULE.Publisher, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.ec2.created.clear()
        self.ec2.selected.clear()
        return {"action": "activate-reviewed-generation-eleven-rollback"}, eleven, twelve

    def test_reviewed_rollback_puts_generation_eleven_back_after_the_factory_generation_twelve(self):
        event, eleven, twelve = self.generation_eleven_rollback_fixture()
        before = copy.deepcopy(self.ec2.templates)
        publisher = self.publisher()
        self.assertEqual(publisher.run(event), {"status": "promoted", "generation": 13})
        after = self.fleet_ssm.values["/release"]
        self.assertEqual((after["generation"], after["source_sha"]), (13, self.IPV4_SOURCE))
        self.assertEqual(after["build_id"], "reviewed-generation-eleven-rollback:"
                         + MODULE.digest(MODULE.encoded(publisher.reviewed_generation_eleven_rollback())))
        self.assertEqual(after["host_amis"], eleven["host_amis"])
        self.assertEqual(after["tile_amis"], eleven["tile_amis"])
        self.assertEqual(after["previous"], {k: v for k, v in twelve.items() if k != "previous"})
        for template in self.ids:
            table = self.ec2.templates[template]
            old = before[template]["versions"][before[template]["default"]]
            new = table["versions"][table["default"]]
            # A new version of the factory's: generation eleven's image and nothing else changed.
            self.assertEqual(table["default"], before[template]["default"] + 1)
            self.assertEqual(after["versions"]["us-east-1/" + template], table["default"])
            kind = "host" if template == self.ids[0] else "tile"
            self.assertEqual(new["LaunchTemplateData"]["ImageId"], eleven[kind + "_amis"]["us-east-1"]["x86_64"])
            self.assertEqual(MODULE.without_image(new["LaunchTemplateData"]), MODULE.without_image(old["LaunchTemplateData"]))
        # A replay is the same receipt.
        self.assertEqual(self.publisher().run(event), {"status": "promoted", "generation": 13})
        self.assertIsNone(self.ddb.item)

    def test_reviewed_rollback_refuses_a_predecessor_other_than_the_factory_receipt_it_names(self):
        event, _, _ = self.generation_eleven_rollback_fixture(
            factory_build="fcvm-fleet-image-factory:00000000-0000-4000-8000-000000000099")
        before = copy.deepcopy(self.fleet_ssm.values)
        with self.assertRaisesRegex(MODULE.Refused, "reviewed transition requires its unchanged predecessor"):
            self.publisher().run(event)
        self.assertEqual(self.fleet_ssm.values, before)
        self.assertEqual(self.ec2.selected, [])

    def test_reviewed_rollback_names_the_live_receipts(self):
        self.assertRegex(MODULE.Publisher.IPV4_HOST_COPY, r"^ami-[0-9a-f]{17}$")
        self.assertRegex(MODULE.Publisher.FACTORY_TWELVE_HOST, r"^ami-[0-9a-f]{17}$")
        self.assertRegex(MODULE.Publisher.FACTORY_TWELVE_TILE, r"^ami-[0-9a-f]{17}$")
        self.assertRegex(MODULE.Publisher.FACTORY_TWELVE_SOURCE, r"^[0-9a-f]{40}$")
        self.assertRegex(MODULE.Publisher.FACTORY_TWELVE_BUILD, r"^fcvm-fleet-image-factory:[0-9a-f-]{36}$")
        self.assertIs(type(MODULE.Publisher.IPV4_HOST_VERSION), int)

    ENA_SOURCE = "c12ad070012a74308ba37236127d6dbd5316ceda"
    ENA_IMAGE = "ami-0c2656522631215d1"
    ENA_NAME = "fcvm-fleet-host-x86_64-c12ad070-202611141114"

    def reviewed_ena_host_fixture(self):
        """Generation thirteen live (the rollback to generation eleven's images after the factory's
        generation twelve), and the c12ad070 host built by hand in us-west-2 and tagged validated there."""
        event, _, _ = self.generation_eleven_rollback_fixture()
        self.assertEqual(self.publisher().run(event), {"status": "promoted", "generation": 13})
        thirteen = copy.deepcopy(self.fleet_ssm.values["/release"])
        catalog = (SOURCE.parents[1] / "fcvm-fleet-ami-release.tf").read_text()
        self.assertRegex(catalog, rf'"host/x86_64/{self.ENA_SOURCE[:8]}"\s*=\s*{{ image = "{self.ENA_IMAGE}", kind = "host", '
                                  rf'name = "{self.ENA_NAME}" }}')
        image = copy.deepcopy(self.west.images[self.IPV4_IMAGE])
        image.update(ImageId=self.ENA_IMAGE, Name=self.ENA_NAME, State="available",
                     Description="fcvm fleet: " + self.ENA_NAME, SourceImageId=self.IPV4_IMAGE,
                     SourceImageRegion="us-west-2")
        self.west.images[self.ENA_IMAGE] = image
        self.ec2.created.clear()
        self.ec2.selected.clear()
        return {"action": "activate-reviewed-ena-host-release"}, thirteen

    def test_reviewed_ena_host_releases_generation_fourteen_after_the_rollback(self):
        event, thirteen = self.reviewed_ena_host_fixture()
        host, *tiles = self.ids
        old_templates = copy.deepcopy(self.ec2.templates)
        publisher, copied, version = self.release_through_second_apply(self.windows_publisher, event, thirteen, self.ENA_SOURCE)
        self.assertEqual(self.ec2.copies[-1][0], self.ENA_IMAGE)
        self.assertEqual(publisher.run(event), {"status": "promoted", "generation": 14})
        after = self.fleet_ssm.values["/release"]
        self.assertEqual((after["generation"], after["source_sha"]), (14, self.ENA_SOURCE))
        self.assertEqual(after["build_id"], "reviewed-ena-host-release:"
                         + MODULE.digest(MODULE.encoded(publisher.reviewed_ena_host_release())))
        self.assertEqual(after["host_amis"], {"us-east-1": {"x86_64": copied}})
        self.assertEqual(after["tile_amis"], thirteen["tile_amis"])
        self.assertEqual(after["previous"], {k: v for k, v in thirteen.items() if k != "previous"})
        self.assertEqual(after["versions"], {**thirteen["versions"], "us-east-1/" + host: version + 2})
        for tile in tiles:
            self.assertEqual(self.ec2.templates[tile], old_templates[tile])
        # A replay is the same receipt.
        self.assertEqual(self.publisher().run(event), {"status": "promoted", "generation": 14})
        self.assertIsNone(self.ddb.item)

    RENDERER_DRILL, NO_AGENT_DRILL = "activate-release-gate-drill", "activate-no-agent-drill"

    def drill_image(self, action, *, tags=None):
        """The drill host for one action, built by hand in us-west-2 from its drill branch, tagged as
        a drill and validated."""
        drill = MODULE.Publisher.DRILLS[action]
        self.env["BUILD_REGION"] = "us-west-2"
        image = copy.deepcopy(self.west.images[self.IPV4_IMAGE])
        image.update(ImageId=drill["image"], Name=drill["name"], State="available",
                     Description="fcvm fleet: " + drill["name"], SourceImageId=self.IPV4_IMAGE, SourceImageRegion="us-west-2")
        drill_tags = {"fcvm-fleet-drill": "release-gate-drill", "fcvm-fleet-drill-branch": drill["branch"],
                      "fcvm-fleet-drill-commit": drill["source"]}
        drill_tags.update(tags or {})
        image["Tags"] = [t for t in image.get("Tags", []) if not t["Key"].startswith("fcvm-fleet-drill")] + [
            {"Key": key, "Value": value} for key, value in drill_tags.items() if value is not None]
        self.west.images[drill["image"]] = image
        self.ec2.created.clear()
        self.ec2.selected.clear()
        return {"action": action}

    def drill_fixture(self, action=RENDERER_DRILL, *, tags=None):
        """A factory release live and verified by the gate (the first drill's predecessor), and the
        drill host."""
        _, active = self.gate_factory_live()
        self.publisher().gate(self.gate_event("verify"))
        return self.drill_image(action, tags=tags), active

    def run_drill_and_roll_back(self, event, active, number):
        """Publish one drill over the verified live release, check its receipt, then let the gate
        roll it back on the drill's actual failure evidence. Returns the drill and rollback receipts."""
        drill = MODULE.Publisher.DRILLS[event["action"]]
        publisher, copied, _ = self.release_through_second_apply(self.windows_publisher, event, active, drill["source"])
        self.assertEqual(publisher.run(event), {"status": "promoted", "generation": active["generation"] + 1})
        promoted = copy.deepcopy(self.fleet_ssm.values["/release"])
        self.assertEqual(promoted["host_amis"], {"us-east-1": {"x86_64": copied}})
        self.assertEqual(promoted["tile_amis"], active["tile_amis"])
        self.assertEqual(promoted["source_sha"], drill["source"])
        self.assertTrue(promoted["build_id"].startswith(drill["identity"] + ":"))
        self.assertEqual(self.main_ssm.values["/factory/publications/drill-" + drill["image"]],
                         {"image": drill["image"], "branch": drill["branch"], "source_sha": drill["source"],
                          "generation": active["generation"] + 1, "replaced": active["generation"],
                          "build_id": promoted["build_id"], "status": "reserved"})
        # Single use: a second invocation is refused, and the release is unchanged.
        with self.assertRaisesRegex(MODULE.Refused, "the drill has run"):
            self.windows_publisher(active).run(event)
        self.assertEqual(self.fleet_ssm.values["/release"], promoted)
        # The renderer fails an image probe; the no-agent drill supplies no probeable tile and
        # must instead prove that the coordinator observed these hosts' complete lifetime.
        for name in list(self.ec2.instances):
            self.ec2.instances[name]["State"]["Name"] = "terminated"
        no_agent = event["action"] == self.NO_AGENT_DRILL
        self.gate_instance(promoted, number=number,
                           age=MODULE.Publisher.GATE_NO_AGENT_SECONDS + 60 if no_agent else 600)
        status = self.publisher().gate({"action": "status"})
        self.assertEqual((status["generation"], status["verified"], status["rollback"]),
                         (active["generation"] + 1, False, False))
        self.assertIn("host", status["placement"]["changed_kinds"])
        if no_agent:
            incomplete = self.no_agent_event(status, since=time.time() - 30)
            with self.assertRaisesRegex(MODULE.Refused, "record began after a release host"):
                self.publisher().gate(incomplete)
            self.assertEqual(self.fleet_ssm.values["/release"], promoted)
            verdict = self.no_agent_event(status)
            self.assertEqual(verdict["evidence"]["kind"], "no_agent")
        else:
            verdict = self.gate_event("rollback", status=status)
        self.assertEqual(self.publisher().gate(verdict)["status"], "rolled_back")
        after = copy.deepcopy(self.fleet_ssm.values["/release"])
        self.assertEqual((after["host_amis"], after["tile_amis"]), (active["host_amis"], active["tile_amis"]))
        with self.assertRaisesRegex(MODULE.Refused, "the drill has run"):
            self.windows_publisher(after).run(event)
        return promoted, after

    def test_both_drills_publish_once_and_the_gate_rolls_each_back(self):
        event, active = self.drill_fixture()
        _, rolled = self.run_drill_and_roll_back(event, active, 950)
        self.assertTrue(rolled["build_id"].startswith(MODULE.Publisher.ROLLBACK_PREFIX))
        # The gate records its rollback as verified, so the second drill runs over it, and the
        # gate rolls the second drill back to that rollback's images.
        self.assertEqual(self.main_ssm.values["/factory/gate"], self.publisher().gate_receipt(rolled))
        second = self.drill_image(self.NO_AGENT_DRILL)
        self.run_drill_and_roll_back(second, rolled, 970)

    def test_a_drill_reserves_its_attempt_under_the_lock_before_changing_templates(self):
        event, active = self.drill_fixture()
        drill = MODULE.Publisher.DRILLS[event["action"]]
        publisher, _, _ = self.release_through_second_apply(self.windows_publisher, event, active, drill["source"])
        name = publisher.drill_receipt_name(drill)
        saved = self.main_ssm.put_parameter
        created, selected = list(self.ec2.created), list(self.ec2.selected)
        witnessed = []

        def reserve(**kwargs):
            if kwargs["Name"] == name:
                self.assertIsNotNone(self.ddb.item, "reserve within the infrastructure publication lock")
                self.assertEqual(kwargs["Overwrite"], False, "one image must never overwrite its attempt")
                self.assertEqual(self.ec2.created, created, "no candidate may exist before the attempt is reserved")
                self.assertEqual(self.ec2.selected, selected)
                self.assertEqual(self.fleet_ssm.values["/release"], active)
                witnessed.append(kwargs)
            return saved(**kwargs)

        with mock.patch.object(self.main_ssm, "put_parameter", side_effect=reserve):
            self.assertEqual(publisher.run(event)["status"], "promoted")
        self.assertEqual(len(witnessed), 1)
        self.assertIsNone(self.ddb.item)

    def test_a_refused_drill_reservation_changes_no_template_or_release(self):
        event, active = self.drill_fixture()
        drill = MODULE.Publisher.DRILLS[event["action"]]
        publisher, _, _ = self.release_through_second_apply(self.windows_publisher, event, active, drill["source"])
        name = publisher.drill_receipt_name(drill)
        saved = self.main_ssm.put_parameter
        before, created, selected = copy.deepcopy(self.fleet_ssm.values), list(self.ec2.created), list(self.ec2.selected)

        def denied(**kwargs):
            if kwargs["Name"] == name:
                raise RuntimeError("reservation denied")
            return saved(**kwargs)

        with mock.patch.object(self.main_ssm, "put_parameter", side_effect=denied):
            with self.assertRaisesRegex(RuntimeError, "reservation denied"):
                publisher.run(event)
        self.assertEqual(self.fleet_ssm.values, before)
        self.assertEqual(self.ec2.created, created)
        self.assertEqual(self.ec2.selected, selected)
        self.assertNotIn(name, self.main_ssm.values)
        self.assertIsNone(self.ddb.item)

    def test_a_lost_drill_reservation_response_cannot_start_or_repeat_the_attempt(self):
        event, active = self.drill_fixture()
        drill = MODULE.Publisher.DRILLS[event["action"]]
        publisher, _, _ = self.release_through_second_apply(self.windows_publisher, event, active, drill["source"])
        name = publisher.drill_receipt_name(drill)
        saved = self.main_ssm.put_parameter
        before, created, selected = copy.deepcopy(self.fleet_ssm.values), list(self.ec2.created), list(self.ec2.selected)

        def lost_ack(**kwargs):
            response = saved(**kwargs)
            if kwargs["Name"] == name:
                raise RuntimeError("reservation response lost")
            return response

        with mock.patch.object(self.main_ssm, "put_parameter", side_effect=lost_ack):
            with self.assertRaisesRegex(RuntimeError, "reservation response lost"):
                publisher.run(event)
        self.assertEqual(self.fleet_ssm.values, before)
        self.assertEqual(self.ec2.created, created)
        self.assertEqual(self.ec2.selected, selected)
        self.assertEqual(self.main_ssm.values[name]["status"], "reserved")
        with self.assertRaisesRegex(MODULE.Refused, "the drill has run or was reserved"):
            self.windows_publisher(active).run(event)
        self.assertIsNone(self.ddb.item)

    def test_a_drill_cannot_reserve_twice_even_if_its_read_is_stale(self):
        event, active = self.drill_fixture()
        drill = MODULE.Publisher.DRILLS[event["action"]]
        publisher, _, _ = self.release_through_second_apply(self.windows_publisher, event, active, drill["source"])
        name = publisher.drill_receipt_name(drill)
        original = {"status": "reserved", "attempt": "earlier"}
        self.main_ssm.values[name] = original
        saved = self.main_ssm.get_parameter

        def missing(**kwargs):
            if kwargs["Name"] == name:
                raise ParameterNotFound()
            return saved(**kwargs)

        before, selected = copy.deepcopy(self.fleet_ssm.values), list(self.ec2.selected)
        with mock.patch.object(self.main_ssm, "get_parameter", side_effect=missing):
            with self.assertRaises(ParameterAlreadyExists):
                publisher.run(event)
        self.assertEqual(self.main_ssm.values[name], original)
        self.assertEqual(self.fleet_ssm.values, before)
        self.assertEqual(self.ec2.selected, selected)
        self.assertIsNone(self.ddb.item)

    def test_a_postcommit_failure_and_rollback_cannot_renew_the_drill_attempt(self):
        event, active = self.drill_fixture()
        drill = MODULE.Publisher.DRILLS[event["action"]]
        publisher, _, _ = self.release_through_second_apply(self.windows_publisher, event, active, drill["source"])
        with mock.patch.object(publisher, "retain", side_effect=RuntimeError("retention failed after commit")):
            with self.assertRaisesRegex(RuntimeError, "retention failed after commit"):
                publisher.run(event)
        promoted = copy.deepcopy(self.fleet_ssm.values["/release"])
        self.assertEqual(promoted["generation"], active["generation"] + 1)
        self.assertEqual(self.main_ssm.values[publisher.drill_receipt_name(drill)]["status"], "reserved")
        self.assertIsNone(self.ddb.item)
        for instance in self.ec2.instances.values():
            instance["State"]["Name"] = "terminated"
        self.gate_instance(promoted, number=990)
        status = self.publisher().gate({"action": "status"})
        self.assertEqual(self.publisher().gate(self.gate_event("rollback", status=status))["status"], "rolled_back")
        restored = copy.deepcopy(self.fleet_ssm.values["/release"])
        self.assertEqual(restored["host_amis"], active["host_amis"])
        selected = list(self.ec2.selected)
        with self.assertRaisesRegex(MODULE.Refused, "the drill has run or was reserved"):
            self.windows_publisher(restored).run(event)
        self.assertEqual(self.fleet_ssm.values["/release"], restored)
        self.assertEqual(self.ec2.selected, selected)

    def test_a_drill_refuses_an_image_not_tagged_as_built_from_its_drill_branch(self):
        for action in MODULE.Publisher.DRILLS:
            other = next(d for a, d in MODULE.Publisher.DRILLS.items() if a != action)
            for tags in ({"fcvm-fleet-drill": None}, {"fcvm-fleet-drill-branch": "main"},
                         {"fcvm-fleet-drill-branch": other["branch"]}, {"fcvm-fleet-drill-commit": other["source"]}):
                with self.subTest(action=action, tags=tags):
                    self.setUp()
                    event, active = self.drill_fixture(action, tags=tags)
                    before, copies = copy.deepcopy(self.fleet_ssm.values), list(self.ec2.copies)
                    with self.assertRaisesRegex(MODULE.Refused, "not tagged as built from the drill branch"):
                        self.windows_publisher(active).run(event)
                    self.assertEqual(self.fleet_ssm.values, before)
                    self.assertEqual(self.ec2.copies, copies)

    def test_a_drill_replaces_only_a_verified_factory_release_or_rollback(self):
        event, active = self.drill_fixture()
        copies = list(self.ec2.copies)
        # The gate has not verified the live release.
        self.main_ssm.values["/factory/gate"] = {"generation": 1, "build_id": "other"}
        with self.assertRaisesRegex(MODULE.Refused, "only a release the gate verified"):
            self.windows_publisher(active).run(event)
        # A live release a reviewed action published: the gate's receipt matches it, and the drill
        # still refuses.
        reviewed = dict(active, build_id="reviewed-ena-host-release:example")
        self.fleet_ssm.values["/release"] = reviewed
        self.main_ssm.values["/factory/gate"] = self.publisher().gate_receipt(reviewed)
        with self.assertRaisesRegex(MODULE.Refused, "only a factory release or the gate's rollback"):
            self.windows_publisher(reviewed).run(event)
        self.fleet_ssm.values["/release"] = active
        self.main_ssm.values["/factory/gate"] = self.publisher().gate_receipt(active)
        # Any other fleet region than the staging fleet's. (A publisher configured for another region
        # also refuses earlier, at its template scope; the action checks for itself.)
        publisher = self.windows_publisher(active)
        publisher.env = dict(publisher.env, COMPUTE_REGION="us-west-2")
        with self.assertRaisesRegex(MODULE.Refused, "only the staging fleet"):
            publisher.run_drill(event)
        self.assertEqual(self.ec2.copies, copies)

    def test_a_drill_source_must_descend_from_the_live_release_source(self):
        # The source fence binds drills like any reviewed host: a drill commit that does not contain
        # the live release's source (generation seventeen published while the first drill images,
        # built on generation sixteen, waited) is refused and the release is unchanged.
        event, active = self.drill_fixture()
        drill = MODULE.Publisher.DRILLS[event["action"]]
        publisher, _, _ = self.release_through_second_apply(self.windows_publisher, event, active, drill["source"])
        publisher.compare_sources = mock.Mock(return_value={
            "status": "diverged", "behind_by": 3, "base_commit": {"sha": active["source_sha"]},
            "merge_base_commit": {"sha": "0" * 40}})
        before = copy.deepcopy(self.fleet_ssm.values)
        with self.assertRaisesRegex(MODULE.Refused, "precedes the reviewed or active release"):
            publisher.run(event)
        self.assertEqual(self.fleet_ssm.values, before)
        self.assertNotIn("/factory/publications/drill-" + drill["image"], self.main_ssm.values)

    def test_a_drill_takes_no_caller_configuration(self):
        for action in MODULE.Publisher.DRILLS:
            with self.subTest(action=action):
                self.setUp()
                event, active = self.drill_fixture(action)
                with self.assertRaisesRegex(MODULE.Refused, "no caller configuration"):
                    self.windows_publisher(active).run(dict(event, image="ami-0123456789abcdef0"))

    def test_the_publisher_role_may_write_the_drill_receipts(self):
        # Attempt reservations must be writable under the same publication-prefix scope as
        # ordinary transaction receipts.
        import fnmatch
        pipeline = (SOURCE.parents[1] / "fcvm-fleet-ami-pipeline.tf").read_text()
        policy = re.search(r'resource "aws_iam_role_policy" "fcvm_ami_publish" \{(.*?)\n\}', pipeline, re.S)
        self.assertIsNotNone(policy)
        put = re.search(r'Action = "ssm:PutParameter", Resource = \[(.*?)\] \}', policy.group(1))
        self.assertIsNotNone(put)
        granted = re.findall(r'parameter\$\{local\.fcvm_ami_state_prefix\}([^"]*)"', put.group(1))
        self.assertTrue(granted)
        publisher = MODULE.Publisher.__new__(MODULE.Publisher)
        publisher.env = {"STATE_PREFIX": ""}
        for drill in MODULE.Publisher.DRILLS.values():
            name = publisher.drill_receipt_name(drill)
            self.assertTrue(any(fnmatch.fnmatchcase(name, pattern) for pattern in granted), (name, granted))

    def test_reviewed_ena_host_refuses_a_live_receipt_other_than_the_rollback(self):
        # The live receipt is still the factory's generation twelve: the rollback has not run.
        event, _, _ = self.generation_eleven_rollback_fixture()
        image = copy.deepcopy(self.west.images[self.IPV4_IMAGE])
        image.update(ImageId=self.ENA_IMAGE, Name=self.ENA_NAME, State="available",
                     Description="fcvm fleet: " + self.ENA_NAME, SourceImageId=self.IPV4_IMAGE,
                     SourceImageRegion="us-west-2")
        self.west.images[self.ENA_IMAGE] = image
        twelve = copy.deepcopy(self.fleet_ssm.values["/release"])
        ena = {"action": "activate-reviewed-ena-host-release"}
        publisher, _, _ = self.release_through_second_apply(self.windows_publisher, ena, twelve, self.ENA_SOURCE)
        before = copy.deepcopy(self.fleet_ssm.values)
        with self.assertRaisesRegex(MODULE.Refused, "reviewed transition requires its unchanged predecessor"):
            publisher.run(ena)
        self.assertEqual(self.fleet_ssm.values, before)
        self.assertEqual(self.ec2.selected, [])

    def generation_eleven_live(self):
        """Generation eleven live (the cad0ddad host, released after generation ten): a receipt whose
        previous names generation ten's pair."""
        event, ten = self.reviewed_ipv4_host_fixture()
        publisher, _, _ = self.release_through_second_apply(self.windows_publisher, event, ten, self.IPV4_SOURCE)
        self.assertEqual(publisher.run(event), {"status": "promoted", "generation": 11})
        self.ec2.created.clear()
        self.ec2.selected.clear()
        self.main_ssm.values["/factory/gate"] = self.publisher().gate_receipt(ten)
        return ten, copy.deepcopy(self.fleet_ssm.values["/release"])

    def gate_factory_live(self):
        build_region = self.env["BUILD_REGION"]
        candidates = {image: copy.deepcopy(self.ec2.images[image]) for image in self.new.values()}
        snapshots = {block["Ebs"]["SnapshotId"]: copy.deepcopy(self.ec2.snapshots[block["Ebs"]["SnapshotId"]])
                     for image in candidates.values() for block in image["BlockDeviceMappings"]}
        _, previous = self.generation_eleven_live()
        self.env["BUILD_REGION"] = build_region
        # Retention prunes the initial fixture's unvalidated build during publication of the
        # predecessor. In production the factory builds these new candidates afterwards.
        self.ec2.images.update(candidates)
        self.ec2.snapshots.update(snapshots)
        # The prior host and tile passed before this full, independently built factory pair.
        prior_host = self.gate_instance(previous, number=900)
        self.publisher().gate(self.gate_event("verify"))
        self.ec2.instances[prior_host]["State"]["Name"] = "terminated"
        with mock.patch.object(MODULE.Publisher, "source_fence"):
            result = self.publisher().run(self.event)
        self.assertEqual(result, {"status": "promoted", "generation": previous["generation"] + 1})
        active = copy.deepcopy(self.fleet_ssm.values["/release"])
        self.assertEqual(active["build_id"], self.build)
        self.assertEqual(self.publisher().gate_changed_kinds(active), ["host", "tile"])
        self.gate_instance(active)
        self.ec2.created.clear()
        self.ec2.selected.clear()
        return previous, active

    def gate_instance(self, release, *, kind="host", number=200, state="running", image=None, age=600):
        name = "i-" + format(number, "017x")
        self.ec2.instances[name] = {
            "InstanceId": name, "ImageId": image or release[kind + "_amis"]["us-east-1"]["x86_64"],
            "LaunchTime": datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(seconds=age),
            "Tags": [{"Key": "Purpose", "Value": "fcvm-fleet-" + kind},
                     {"Key": "aws:ec2launchtemplate:id", "Value": self.ids[0 if kind == "host" else 1]}],
            "State": {"Name": state},
        }
        return name

    def gate_event(self, action, *, status=None, evidence=None):
        status = self.publisher().gate({"action": "status"}) if status is None else status
        event = {"action": action, "receipt": {key: status[key] for key in ("generation", "build_id")},
                 "placement": status["placement"]["digest"]}
        if action == "rollback":
            event["evidence"] = evidence if evidence is not None else {
                "kind": "image_failure", "family": "v6",
                "hosts": [MODULE.digest("fcvm-release-gate\0" + i) for i in status["placement"]["release_hosts"][:1]],
                "instances": [],
            }
        return event

    def test_the_gate_rolls_an_attributed_failed_release_back_to_its_previous(self):
        ten, eleven = self.generation_eleven_live()
        host, *tiles = self.ids
        instance = self.gate_instance(eleven)
        before = copy.deepcopy(self.ec2.templates)
        status = self.publisher().gate({"action": "status"})
        self.assertEqual({key: status[key] for key in ("generation", "build_id", "verified", "rollback")},
                         {"generation": 11, "build_id": eleven["build_id"], "verified": False, "rollback": False})
        self.assertEqual(status["placement"],
                         {"current": True, "settled": True, "release_hosts": [instance], "release_tiles": [],
                          "changed_kinds": ["host"], "digest": status["placement"]["digest"]})
        self.assertRegex(status["placement"]["digest"], r"^[0-9a-f]{64}$")
        event = self.gate_event("rollback", status=status)
        answer = self.publisher().gate(event)
        after = self.fleet_ssm.values["/release"]
        self.assertEqual((after["generation"], after["source_sha"]), (12, ten["source_sha"]))
        self.assertTrue(after["build_id"].startswith("rollback-to-previous:"))
        self.assertEqual((after["host_amis"], after["tile_amis"]), (ten["host_amis"], ten["tile_amis"]))
        self.assertEqual(after["previous"], {k: v for k, v in eleven.items() if k != "previous"})
        self.assertEqual(answer, {"status": "rolled_back",
                                  "pointer": {"generation": 12, "build_id": after["build_id"]},
                                  "hosts": {"release": 0, "other": 1}})
        self.assertNotIn(instance, json.dumps(answer))
        table = self.ec2.templates[host]
        current = table["versions"][table["default"]]["LaunchTemplateData"]
        self.assertEqual(current["ImageId"], ten["host_amis"]["us-east-1"]["x86_64"])
        self.assertEqual(MODULE.without_image(current),
                         MODULE.without_image(before[host]["versions"][before[host]["default"]]["LaunchTemplateData"]))
        self.assertEqual([self.ec2.templates[tile] for tile in tiles], [before[tile] for tile in tiles])
        self.assertEqual(self.main_ssm.values["/factory/gate"], answer["pointer"])
        self.assertTrue(self.publisher().gate({"action": "status"})["verified"])
        created = list(self.ec2.created)
        self.assertEqual(self.publisher().gate(event), answer)
        self.assertEqual(self.ec2.created, created)
        self.assertIsNone(self.ddb.item)

    def test_a_gate_rollback_moves_a_copy_regions_host_back_to_the_previous_copy(self):
        ten, eleven = self.generation_eleven_live()
        record = copy.deepcopy(self.fleet_ssm.values["/release-copies"])
        self.assertEqual(record["build_id"], eleven["build_id"])
        current, previous = record["images"]["us-west-2"]["host"], record["previous_images"]["us-west-2"]["host"]
        self.assertNotEqual(current, previous)
        self.west_host_template(current)
        self.gate_instance(eleven)
        self.assertEqual(self.publisher().gate(self.gate_event("rollback"))["status"], "rolled_back")
        after = self.fleet_ssm.values["/release-copies"]
        self.assertTrue(after["build_id"].startswith("rollback-to-previous:"))
        self.assertEqual(after["images"]["us-west-2"]["host"], previous)
        made = self.west_default()
        self.assertEqual((made["VersionNumber"], made["LaunchTemplateData"]["ImageId"]), (2, previous))
        self.assertIsNone(self.ddb.item)

    def test_a_retried_gate_rollback_finishes_moving_the_copy_regions_host(self):
        ten, eleven = self.generation_eleven_live()
        record = copy.deepcopy(self.fleet_ssm.values["/release-copies"])
        current, previous = record["images"]["us-west-2"]["host"], record["previous_images"]["us-west-2"]["host"]
        self.west_host_template(current)
        self.gate_instance(eleven)
        event = self.gate_event("rollback")
        self.west.fail_select = self.WEST_HOST
        with self.assertRaisesRegex(MODULE.Refused, "template default update was not confirmed"):
            self.publisher().gate(event)
        # The rollback committed; its copy region did not follow, and the lock is free for the retry.
        self.assertTrue(self.fleet_ssm.values["/release"]["build_id"].startswith("rollback-to-previous:"))
        self.assertEqual(self.west_default()["LaunchTemplateData"]["ImageId"], current)
        self.assertIsNone(self.ddb.item)
        answer = self.publisher().gate(event)
        self.assertEqual(answer["status"], "rolled_back")
        self.assertEqual(self.main_ssm.values["/factory/gate"], answer["pointer"])
        made = self.west_default()
        self.assertEqual((made["VersionNumber"], made["LaunchTemplateData"]["ImageId"]), (2, previous))
        self.assertEqual([entry for entry in self.west.created if entry[0] == self.WEST_HOST], [(self.WEST_HOST, 1, 2)])
        self.assertIsNone(self.ddb.item)

    def test_the_gate_refuses_a_rollback_with_no_previous_release(self):
        _, eleven = self.generation_eleven_live()
        self.gate_instance(eleven)
        orphan = dict(eleven, previous=None)
        self.fleet_ssm.values["/release"] = copy.deepcopy(orphan)
        with self.assertRaisesRegex(MODULE.Refused, "no previous release to roll back to"):
            self.publisher().gate(self.gate_event("rollback"))
        self.assertEqual(self.fleet_ssm.values["/release"], orphan)
        self.assertEqual(self.ec2.selected, [])

    def test_the_gate_refuses_a_rollback_whose_previous_image_is_gone(self):
        ten, eleven = self.generation_eleven_live()
        self.gate_instance(eleven)
        del self.ec2.images[ten["host_amis"]["us-east-1"]["x86_64"]]
        before = copy.deepcopy(self.fleet_ssm.values)
        # EC2 answers a missing image with an SDK error (the fake raises KeyError).
        with self.assertRaises(KeyError):
            self.publisher().gate(self.gate_event("rollback"))
        self.assertEqual(self.fleet_ssm.values, before)
        self.assertEqual(self.ec2.selected, [])

    def test_the_gate_never_rolls_back_a_verified_receipt(self):
        _, eleven = self.generation_eleven_live()
        self.gate_instance(eleven)
        event = self.gate_event("verify")
        self.assertEqual(self.publisher().gate(event), {"status": "verified", **event["receipt"]})
        with self.assertRaisesRegex(MODULE.Refused, "the gate verified this release"):
            self.publisher().gate(self.gate_event("rollback"))
        with self.assertRaisesRegex(MODULE.Refused, "the live release is not that exact receipt"):
            self.publisher().gate(dict(event, receipt=dict(event["receipt"], build_id="other-build")))
        self.assertEqual(self.fleet_ssm.values["/release"], eleven)
        self.assertEqual(self.ec2.selected, [])

    def test_the_gate_reports_exact_stable_placement_and_rejects_old_mixed_or_unready_instances(self):
        old, eleven = self.generation_eleven_live()
        self.assertTrue(self.publisher().gate({"action": "status"})["placement"]["current"])
        with self.assertRaisesRegex(MODULE.Refused, "placement has changed or"):
            self.publisher().gate(self.gate_event("verify"))
        host = self.gate_instance(eleven, age=60)
        self.assertFalse(self.publisher().gate({"action": "status"})["placement"]["settled"])
        with self.assertRaisesRegex(MODULE.Refused, "placement has changed or"):
            self.publisher().gate(self.gate_event("verify"))
        self.ec2.instances[host]["LaunchTime"] -= datetime.timedelta(minutes=10)
        tile = self.gate_instance(eleven, kind="tile", number=202, state="pending")
        self.assertFalse(self.publisher().gate({"action": "status"})["placement"]["settled"])
        self.ec2.instances[tile]["State"]["Name"] = "running"
        other = self.gate_instance(old, number=203)
        self.assertFalse(self.publisher().gate({"action": "status"})["placement"]["current"])
        with self.assertRaisesRegex(MODULE.Refused, "placement has changed or"):
            self.publisher().gate(self.gate_event("rollback"))
        self.ec2.instances[other]["State"]["Name"] = "terminated"
        status = self.publisher().gate({"action": "status"})
        self.assertEqual(status["placement"]["release_hosts"], [host])
        self.assertEqual(status["placement"]["release_tiles"], [tile])
        self.assertEqual(self.publisher().gate(self.gate_event("verify", status=status))["status"], "verified")
        self.assertEqual(self.ec2.selected, [])

    def test_the_gate_refuses_synthetic_or_unobservable_placements(self):
        _, eleven = self.generation_eleven_live()
        i = self.gate_instance(eleven)
        original = copy.deepcopy(self.ec2.instances[i])
        for instance in (dict(original, LaunchTime=None), dict(original, Tags=original["Tags"][1:])):
            with self.subTest(instance=instance):
                self.ec2.instances[i] = instance
                with self.assertRaisesRegex(MODULE.Refused, "unobservable or unowned"):
                    self.publisher().gate({"action": "status"})
        self.assertEqual(self.ec2.selected, [])

    def test_the_gate_refuses_unattributed_or_wrong_image_failures(self):
        _, eleven = self.generation_eleven_live()
        self.gate_instance(eleven)
        tile = self.gate_instance(eleven, kind="tile", number=201)
        status = self.publisher().gate({"action": "status"})
        valid = self.gate_event("rollback", status=status)["evidence"]
        for evidence in (dict(valid, kind="transport"), dict(valid, hosts=[]), dict(valid, family="v5"),
                         dict(valid, hosts=[tile]), dict(valid, hosts=[MODULE.digest("wrong host")]),
                         dict(valid, hosts=[MODULE.digest("fcvm-release-gate\0" + tile)])):
            with self.subTest(evidence=evidence):
                with self.assertRaises(MODULE.Refused):
                    self.publisher().gate(self.gate_event("rollback", status=status, evidence=evidence))
        self.assertEqual(self.ec2.selected, [])
        # A standalone tile that did not change cannot block or undo a host-only rollout.
        evidence = dict(valid, hosts=[], instances=[MODULE.digest("fcvm-release-gate\0" + tile)])
        with self.assertRaisesRegex(MODULE.Refused, "image did not change"):
            self.publisher().gate(self.gate_event("rollback", status=status, evidence=evidence))
        with self.assertRaisesRegex(MODULE.Refused, "exactly one direct instance"):
            self.publisher().gate(self.gate_event("rollback", status=status, evidence=dict(evidence, hosts=valid["hosts"])))
        self.assertEqual(self.ec2.selected, [])

    def test_the_gate_allows_a_failed_ec2_tile_only_when_that_image_changed(self):
        _, active = self.gate_factory_live()
        tile = self.gate_instance(active, kind="tile", number=901)
        evidence = {"kind": "image_failure", "family": "v6", "hosts": [],
                    "instances": [MODULE.digest("fcvm-release-gate\0" + tile)]}
        event = self.gate_event("rollback", evidence=evidence)
        self.assertEqual(self.publisher().gate(event)["status"], "rolled_back")

    def no_agent_event(self, status, *, hosts=None, observed=None, since=None):
        hosts = status["placement"]["release_hosts"] if hosts is None else hosts
        observed = time.time() if observed is None else observed
        # The coordinator has been up since well before the hosts launched (an hour by default).
        since = observed - 3600 if since is None else since
        return self.gate_event("rollback", status=status, evidence={
            "kind": "no_agent", "hosts": sorted(MODULE.digest("fcvm-release-gate\0" + i) for i in hosts),
            "observed_at": int(observed * 1000), "coordinator_since": int(since * 1000)})

    def test_the_gate_rolls_back_a_release_whose_hosts_registered_no_agent(self):
        # A host image whose agent never starts gives the viewer smoke no tile to probe. The
        # protected staging workflow reads the coordinator's agents (ejc3/fcvm stage-smoke.py
        # --agents); the gate checks the EC2 half: those are all the live release hosts, and
        # each was up long enough that its agent would have registered.
        ten, eleven = self.generation_eleven_live()
        self.gate_instance(eleven, age=MODULE.Publisher.GATE_NO_AGENT_SECONDS + 120)
        self.gate_instance(eleven, number=201, age=MODULE.Publisher.GATE_NO_AGENT_SECONDS + 60)
        status = self.publisher().gate({"action": "status"})
        answer = self.publisher().gate(self.no_agent_event(status))
        self.assertEqual(answer["status"], "rolled_back")
        after = self.fleet_ssm.values["/release"]
        self.assertEqual((after["generation"], after["host_amis"]), (12, ten["host_amis"]))

    def test_the_gate_refuses_a_no_agent_claim_it_cannot_lay_on_the_release_hosts(self):
        _, eleven = self.generation_eleven_live()
        old = self.gate_instance(eleven, age=MODULE.Publisher.GATE_NO_AGENT_SECONDS + 120)
        other = self.gate_instance(eleven, number=202, age=MODULE.Publisher.GATE_NO_AGENT_SECONDS + 120)
        status = self.publisher().gate({"action": "status"})
        now = time.time()
        stranger = "i-" + format(999, "017x")
        cases = {
            "a release host is missing from the claim": (dict(hosts=[old]), "exactly the release's hosts"),
            "a host outside the release is in it": (dict(hosts=[old, other, stranger]), "exactly the release's hosts"),
            "the observation is stale": (dict(observed=now - MODULE.Publisher.GATE_NO_AGENT_FRESH_SECONDS - 100),
                                         "not read just now"),
            "the observation is in the future": (dict(observed=now + MODULE.Publisher.GATE_CLOCK_SKEW_SECONDS + 120),
                                                 "not read just now"),
            # A coordinator that restarted after the hosts launched has a record that does not
            # cover their first minutes: their agents may have registered before it began.
            "the record began after a host launched": (dict(since=now - 300), "record began after a release host"),
        }
        for label, (kwargs, reason) in cases.items():
            with self.subTest(label):
                with self.assertRaisesRegex(MODULE.Refused, reason):
                    self.publisher().gate(self.no_agent_event(status, **kwargs))
        ms, since = int(now * 1000), int((now - 3600) * 1000)
        for evidence in ({"kind": "no_agent", "hosts": [], "observed_at": ms, "coordinator_since": since},
                         {"kind": "no_agent", "hosts": ["0" * 64], "observed_at": "now", "coordinator_since": since},
                         {"kind": "no_agent", "hosts": ["0" * 64], "observed_at": ms, "coordinator_since": since,
                          "family": "v4"},
                         {"kind": "no_agent", "hosts": ["0" * 64, "0" * 64], "observed_at": ms, "coordinator_since": since},
                         {"kind": "no_agent", "hosts": ["0" * 64], "observed_at": ms},
                         {"kind": "no_agent", "hosts": ["0" * 64], "observed_at": ms, "coordinator_since": ms + 1}):
            with self.subTest(evidence=evidence):
                with self.assertRaisesRegex(MODULE.Refused, "names its hosts by digest"):
                    self.publisher().gate(self.gate_event("rollback", status=status, evidence=evidence))
        # A release host that came up too recently for its agent to have registered.
        self.gate_instance(eleven, number=201, age=MODULE.Publisher.GATE_NO_AGENT_SECONDS - 60)
        status = self.publisher().gate({"action": "status"})
        with self.assertRaisesRegex(MODULE.Refused, "not up long enough"):
            self.publisher().gate(self.no_agent_event(status))
        self.assertEqual(self.ec2.selected, [])

    def test_the_gate_refuses_no_agent_when_the_release_did_not_change_the_host_image(self):
        _, eleven = self.generation_eleven_live()
        self.gate_instance(eleven, age=MODULE.Publisher.GATE_NO_AGENT_SECONDS + 120)
        with mock.patch.object(MODULE.Publisher, "gate_changed_kinds", return_value=["tile"]):
            status = self.publisher().gate({"action": "status"})
            with self.assertRaisesRegex(MODULE.Refused, "host image did not change"):
                self.publisher().gate(self.no_agent_event(status))
        self.assertEqual(self.ec2.selected, [])

    def test_the_gate_never_rolls_back_to_a_predecessor_without_its_exact_verification(self):
        previous, active = self.generation_eleven_live()
        self.gate_instance(active)
        verdict = self.gate_event("rollback")
        for verified in (None, dict(generation=previous["generation"], build_id="different-build"),
                         dict(generation=previous["generation"] - 1, build_id="earlier-verified-build")):
            with self.subTest(verified=verified):
                self.main_ssm.values.pop("/factory/gate", None)
                if verified is not None:
                    self.main_ssm.values["/factory/gate"] = verified
                with self.assertRaisesRegex(MODULE.Refused, "previous release was not verified"):
                    self.publisher().gate(verdict)
        self.assertEqual(self.fleet_ssm.values["/release"], active)
        self.assertEqual(self.ec2.selected, [])
        # Positive verification still works on the first rollout and enables safe later rollbacks.
        self.main_ssm.values.pop("/factory/gate", None)
        event = self.gate_event("verify")
        self.assertEqual(self.publisher().gate(event), {"status": "verified", **event["receipt"]})

    def test_the_gate_rejects_a_changed_placement_before_moving_templates(self):
        _, eleven = self.generation_eleven_live()
        host = self.gate_instance(eleven)
        event = self.gate_event("rollback")
        self.ec2.instances[host]["LaunchTime"] -= datetime.timedelta(seconds=1)
        with self.assertRaisesRegex(MODULE.Refused, "placement has changed or"):
            self.publisher().gate(event)
        self.assertEqual(self.fleet_ssm.values["/release"], eleven)
        self.assertEqual(self.ec2.selected, [])

    def test_the_gate_rechecks_moving_placement_before_committing_the_pointer(self):
        previous, eleven = self.generation_eleven_live()
        self.gate_instance(eleven)
        verdict = self.gate_event("rollback")
        host = self.ids[0]
        template = self.ec2.templates[host]
        default = copy.deepcopy(template["versions"][template["default"]]["LaunchTemplateData"])
        choose = self.ec2.modify_launch_template

        def changed_at_selection(**kwargs):
            self.gate_instance(eleven, number=201)
            return choose(**kwargs)

        with mock.patch.object(self.ec2, "modify_launch_template", side_effect=changed_at_selection):
            with self.assertRaisesRegex(MODULE.Refused, "placement has changed or"):
                self.publisher().gate(verdict)
        self.assertEqual(self.fleet_ssm.values["/release"], eleven)
        self.assertEqual(template["versions"][template["default"]]["LaunchTemplateData"], default)
        self.assertEqual(self.main_ssm.values["/factory/gate"], self.publisher().gate_receipt(previous))

    def test_the_gate_cannot_roll_back_a_release_published_before_it_gets_the_lock(self):
        _, eleven = self.generation_eleven_live()
        self.gate_instance(eleven)
        verdict = self.gate_event("rollback")
        newer = dict(eleven, generation=12, build_id="another-build")
        publisher = self.publisher()
        acquire = publisher.acquire

        def published_first():
            self.fleet_ssm.values["/release"] = newer
            return acquire()

        with mock.patch.object(publisher, "acquire", side_effect=published_first):
            with self.assertRaisesRegex(MODULE.Refused, "the live release is not that exact receipt"):
                publisher.gate(verdict)
        self.assertEqual(self.fleet_ssm.values["/release"], newer)
        self.assertEqual(self.ec2.selected, [])

    def test_the_gate_marks_only_its_completed_rollback_before_unlocking(self):
        _, eleven = self.generation_eleven_live()
        self.gate_instance(eleven)
        verdict = self.gate_event("rollback")
        publisher = self.publisher()
        release = publisher.release
        newer = dict(eleven, generation=13, build_id="another-build")

        def next_promotion():
            self.assertIsNotNone(self.ddb.item)
            recorded = self.main_ssm.values["/factory/gate"]
            self.assertEqual(recorded, publisher.gate_receipt(self.fleet_ssm.values["/release"]))
            self.assertEqual(recorded["generation"], 12)
            release()
            self.fleet_ssm.values["/release"] = newer

        with mock.patch.object(publisher, "release", side_effect=next_promotion):
            response = publisher.gate(verdict)
        self.assertEqual(response["pointer"], self.main_ssm.values["/factory/gate"])
        self.assertEqual(self.fleet_ssm.values["/release"], newer)
        self.assertFalse(self.publisher().gate({"action": "status"})["verified"])

    def test_the_gate_reports_its_committed_pointer_when_later_host_observation_fails(self):
        _, eleven = self.generation_eleven_live()
        self.gate_instance(eleven)
        verdict = self.gate_event("rollback")
        publisher = self.publisher()
        observe = publisher.fleet_placement

        def skip_post_commit(release):
            if publisher.committed:
                raise RuntimeError("EC2 inventory unavailable")
            return observe(release)

        with mock.patch.object(publisher, "fleet_placement", side_effect=skip_post_commit):
            answer = publisher.gate(verdict)
        self.assertEqual(answer, {"status": "rolled_back", "pointer": publisher.gate_receipt(self.fleet_ssm.values["/release"]),
                                  "hosts": {"observation": "unavailable"}})
        self.assertEqual(answer["pointer"]["generation"], 12)
        self.assertIsNone(self.ddb.item)

    def test_factory_success_event_never_republishes_its_withdrawn_images(self):
        self.gate_factory_live()
        publisher = self.publisher()
        # While it is still live, a duplicate must finish idempotently despite its committed journal.
        self.assertEqual(publisher.run(self.event), {"status": "promoted", "generation": 12})
        self.assertEqual(self.ec2.created, [])
        self.publisher().gate(self.gate_event("rollback"))
        pointer = copy.deepcopy(self.fleet_ssm.values["/release"])
        before = copy.deepcopy(self.ec2.templates)
        retry = self.main_ssm.values["/factory/requests/" + self.input]
        retry["build_id"] = "other-retry-of-the-same-input"
        request_snapshot = copy.deepcopy(retry)
        self.assertEqual(self.publisher().run(self.event),
                         {"status": "superseded", "reason": "committed_release_is_no_longer_live"})
        self.assertEqual(self.fleet_ssm.values["/release"], pointer)
        self.assertEqual(self.ec2.templates, before)
        self.assertEqual(self.main_ssm.values["/factory/requests/" + self.input], request_snapshot)

    def test_the_gate_quarantines_a_failed_factory_build_before_changing_the_pointer(self):
        _, active = self.gate_factory_live()
        key = "/factory/publications/" + MODULE.digest(self.build)
        self.main_ssm.values[key]["status"] = "preparing"  # A failed final journal write after publishing.
        verdict = self.gate_event("rollback")
        save = self.fleet_ssm.put_parameter

        def before_commit(**kwargs):
            if kwargs["Name"] == "/release":
                self.assertIsNotNone(self.ddb.item)
                self.assertEqual(self.main_ssm.values[key]["status"], "withdrawn")
            return save(**kwargs)

        with mock.patch.object(self.fleet_ssm, "put_parameter", side_effect=before_commit):
            self.publisher().gate(verdict)
        rolled_back = copy.deepcopy(self.fleet_ssm.values["/release"])
        # A later receipt no longer directly mentions the withdrawn factory build.
        later = dict(rolled_back, generation=rolled_back["generation"] + 1, build_id="another-reviewed-release",
                     previous={k: v for k, v in rolled_back.items() if k != "previous"})
        self.fleet_ssm.values["/release"] = later
        created = copy.deepcopy(self.ec2.created)
        self.assertEqual(self.publisher().run(self.event)["status"], "superseded")
        self.assertEqual(self.ec2.created, created)
        self.assertEqual(self.fleet_ssm.values["/release"], later)
        self.assertEqual(self.main_ssm.values[key]["build_id"], active["build_id"])

    def test_factory_event_waiting_for_its_live_receipt_cannot_republish_after_a_gate_rollback(self):
        self.gate_factory_live()
        verdict = self.gate_event("rollback")
        publisher = self.publisher()
        acquire = publisher.acquire
        changes = {}

        def gate_locked_first():
            self.publisher().gate(verdict)
            changes["created"] = list(self.ec2.created)
            changes["pointer"] = copy.deepcopy(self.fleet_ssm.values["/release"])
            return acquire()

        with mock.patch.object(publisher, "acquire", side_effect=gate_locked_first):
            self.assertEqual(publisher.run(self.event),
                             {"status": "superseded", "reason": "committed_release_is_no_longer_live"})
        self.assertEqual(self.ec2.created, changes["created"])
        self.assertEqual(self.fleet_ssm.values["/release"], changes["pointer"])

    def gate_rollback_with_lost_verify_write(self, *, no_agent=False):
        _, active = self.generation_eleven_live()
        if no_agent:
            old_host = self.gate_instance(active, age=MODULE.Publisher.GATE_NO_AGENT_SECONDS + 60)
            verdict = self.no_agent_event(self.publisher().gate({"action": "status"}))
        else:
            old_host = self.gate_instance(active)
            verdict = self.gate_event("rollback")
        publisher = self.publisher()
        save = publisher.save

        def fail_final_verification(name, value, fleet=False):
            if name == "/factory/gate":
                self.assertIsNotNone(self.ddb.item)
                self.assertEqual(publisher.gate_receipt(self.fleet_ssm.values["/release"]), value)
                raise RuntimeError("verification unavailable after pointer committed")
            return save(name, value, fleet)

        with mock.patch.object(publisher, "save", side_effect=fail_final_verification):
            with self.assertRaisesRegex(RuntimeError, "verification unavailable"):
                publisher.gate(verdict)
        status = self.publisher().gate({"action": "status"})
        self.assertTrue(status["rollback"])
        self.assertFalse(status["verified"])
        return verdict, old_host, copy.deepcopy(self.fleet_ssm.values["/release"])

    def test_exact_rollback_replay_repairs_interrupted_verification_under_lock(self):
        verdict, _, active = self.gate_rollback_with_lost_verify_write()
        created = list(self.ec2.created)
        publisher = self.publisher()
        save = publisher.save

        def check_locked(name, value, fleet=False):
            self.assertEqual(name, "/factory/gate")
            self.assertEqual(value, publisher.gate_receipt(active))
            self.assertIsNotNone(self.ddb.item)
            return save(name, value, fleet)

        with mock.patch.object(publisher, "save", side_effect=check_locked):
            self.assertEqual(publisher.gate(verdict)["status"], "rolled_back")
        self.assertEqual(self.ec2.created, created)
        self.assertTrue(self.publisher().gate({"action": "status"})["verified"])

    def test_the_gate_replays_a_committed_no_agent_rollback_after_the_observation_expires(self):
        verdict, _, active = self.gate_rollback_with_lost_verify_write(no_agent=True)
        created = list(self.ec2.created)
        publisher = self.publisher()
        publisher.clock = lambda: verdict["evidence"]["observed_at"] / 1000 + publisher.GATE_NO_AGENT_FRESH_SECONDS + 60
        self.assertEqual(publisher.gate(verdict)["pointer"], publisher.gate_receipt(active))
        self.assertEqual(self.fleet_ssm.values["/release"], active)
        self.assertEqual(self.ec2.created, created)
        self.assertTrue(publisher.gate({"action": "status"})["verified"])

    def test_a_new_smoke_can_verify_rollback_if_the_original_request_was_lost(self):
        _, old_host, active = self.gate_rollback_with_lost_verify_write()
        self.ec2.instances[old_host]["State"]["Name"] = "terminated"
        self.gate_instance(active, number=884)
        with self.assertRaisesRegex(MODULE.Refused, "not rolled back again"):
            self.publisher().gate(self.gate_event("rollback"))
        event = self.gate_event("verify")
        self.assertEqual(self.publisher().gate(event), {"status": "verified", **event["receipt"]})
        self.assertTrue(self.publisher().gate({"action": "status"})["verified"])

    def test_the_gate_handler_takes_only_its_three_requests(self):
        for event in ({"action": "rollback"}, {"action": "rollback", "generation": "11"},
                      {"action": "rollback", "receipt": {"generation": 11, "build_id": "x"}, "placement": "a" * 64},
                      {"action": "activate-reviewed-seed"}, {"action": "status", "generation": 1}, []):
            with mock.patch.object(MODULE.Publisher, "__init__", lambda this, *a, **k: None):
                self.assertEqual(MODULE.gate_handler(event, None)["status"], "refused", event)

    def test_the_gate_handler_returns_busy_when_the_backend_lock_is_held(self):
        # #1411: acquire() raises Busy when Terraform or another publisher holds the lock; gate_handler must return
        # {"status": "busy"} like prod_handler rather than raising an unhandled RuntimeError.
        with mock.patch.object(MODULE.Publisher, "__init__", lambda this, *a, **k: None), \
                mock.patch.object(MODULE.Publisher, "gate", side_effect=MODULE.Busy("Terraform's backend lock is held")):
            self.assertEqual(MODULE.gate_handler({"action": "verify"}, None), {"status": "busy"})

    def test_the_release_gate_is_its_own_function_invoked_by_staging_ci_only(self):
        root = SOURCE.parents[1]
        pipeline = (root / "fcvm-fleet-ami-pipeline.tf").read_text()
        gate = re.search(r'resource "aws_lambda_function" "fcvm_ami_release_gate" \{\n(.*?)\n\}', pipeline, re.S).group(1)
        self.assertIn('handler                        = "publish.gate_handler"', gate)
        self.assertIn("role                           = aws_iam_role.fcvm_ami_publish.arn", gate)
        self.assertIn("variables = aws_lambda_function.fcvm_ami_publish.environment[0].variables", gate)
        self.assertIn("reserved_concurrent_executions = 1", gate)
        self.assertNotIn("aws_lambda_function.fcvm_ami_release_gate.arn", pipeline)
        self.assertNotIn('"rollback-to-previous"', inspect.getsource(MODULE.Publisher.run))
        ci = (root / "fcvm-fleet-ci.tf").read_text()
        stage = re.search(r'resource "aws_iam_role_policy" "fcvm_stage_ci" \{\n(.*?)\n\}', ci, re.S).group(1)
        self.assertEqual(re.findall(r'Action = "lambda:InvokeFunction", Resource = ([^ }]+)', stage),
                         ["aws_lambda_function.fcvm_coordinator_release.arn", "aws_lambda_function.fcvm_ami_release_gate.arn"])
        self.assertIn("RELEASE_GATE        = aws_lambda_function.fcvm_ami_release_gate.function_name", ci)
        handler = inspect.getsource(MODULE.gate_handler)
        self.assertIn("Publisher().gate(event)", handler)
        self.assertNotIn(".run(", handler)

    def test_native_client_factory_separates_staging_from_control_and_compute_regions(self):
        sdk = types.SimpleNamespace(client=mock.Mock(side_effect=lambda *_args, **_kwargs: object()))
        modules = {"boto3": sdk, "botocore": types.ModuleType("botocore"),
                   "botocore.config": types.SimpleNamespace(Config=lambda **_kwargs: None)}
        publisher = MODULE.Publisher(dict(self.env, FLEET_ROLE="arn:aws:iam::222222222222:role/publish"))
        sts = mock.Mock()
        sts.assume_role.return_value = {"Credentials": {"AccessKeyId": "dummy", "SecretAccessKey": "dummy", "SessionToken": "dummy"}}
        publisher.clients[("sts", False, "us-west-1")] = sts
        with mock.patch.dict(sys.modules, modules):
            stage = publisher.client("s3")
            self.assertIs(publisher.client("s3"), stage)
            publisher.client("ssm")
            publisher.client("codebuild")
            publisher.client("ec2", True)
            self.assertIsNot(publisher.client("s3", True, "us-east-2"), stage)
        self.assertEqual([(call.args[0], call.kwargs["region_name"]) for call in sdk.client.call_args_list],
                         [("s3", "us-east-2"), ("ssm", "us-west-1"), ("codebuild", "us-west-1"),
                          ("ec2", "us-east-1"), ("s3", "us-east-2")])

    def test_a_host_without_the_viewer_path_proof_is_not_published(self):
        # A host image whose tiles did not answer a viewer over both families (ejc3/fcvm
        # viewer-acceptance.sh) never reaches the launch templates, and neither does one built
        # before the factory ran that proof.
        for value in (False, None):
            with self.subTest(viewer_path=value):
                self.setUp()
                validation = self.manifest["images"]["host"]["validation"]
                if value is None:
                    del validation["viewer_path"]
                else:
                    validation["viewer_path"] = value
                self.update_manifest()
                with self.assertRaises(MODULE.Refused):
                    self.publisher().run(self.event)
                self.assertEqual(self.ec2.created, [])

    def test_staging_proof_cannot_substitute_the_control_region(self):
        self.manifest["store"]["region"] = "us-west-1"
        self.update_manifest()
        with self.assertRaises(MODULE.Refused):
            self.publisher().run(self.event)
        self.assertEqual(self.ec2.created, [])

    def test_success_changes_only_images_and_copies_exact_immutable_store(self):
        result = self.publisher().run(self.event)
        self.assertEqual(result, {"status": "promoted", "generation": 1})
        self.assertEqual(len(self.assets.copies), 19)
        self.assertIsNone(self.ddb.item)
        release = self.fleet_ssm.values["/release"]
        self.assertEqual(release["previous"]["generation"], 0)
        self.assertEqual(len(release["versions"]), 4)
        for item in self.templates:
            template = self.ec2.templates[item["id"]]
            self.assertEqual(template["versions"][template["default"]]["LaunchTemplateData"], {
                **template["versions"][1]["LaunchTemplateData"], "ImageId": self.new[item["kind"]]})

    def test_expired_early_builder_metadata_does_not_block_completed_publication(self):
        for all_expired in (False, True):
            with self.subTest(all_expired=all_expired):
                self.setUp()
                self.codebuild.value["endTime"] = self.codebuild.value["startTime"] + datetime.timedelta(hours=3)
                journal = self.main_ssm.values["/factory/builds/" + MODULE.digest(self.build)]
                for slot, entry in journal["slots"].items():
                    if all_expired or slot.endswith("-build"):
                        del self.ec2.instances[entry["instance_id"]]
                try:
                    result = self.publisher().run(self.event)
                except Exception as error:
                    self.fail("expired metadata blocked a validated pair: " + type(error).__name__)
                self.assertEqual(result, {"status": "promoted", "generation": 1})
                self.assertEqual((len(self.ec2.created), len(self.assets.copies)), (4, 19))

    def test_missing_metadata_requires_strict_exact_slot_receipts_before_writes(self):
        for variant in ("missing", "false", "string", "attempted-false", "attempted-string", "invalid-id", "duplicate-id", "no-instance", "rejected"):
            with self.subTest(variant=variant):
                self.setUp()
                journal = self.main_ssm.values["/factory/builds/" + MODULE.digest(self.build)]
                entry = journal["slots"]["host-build"]
                del self.ec2.instances[entry["instance_id"]]
                if variant == "missing": entry.pop("terminated_seen")
                elif variant == "false": entry["terminated_seen"] = False
                elif variant == "string": entry["terminated_seen"] = "true"
                elif variant == "attempted-false": entry["attempted"] = False
                elif variant == "attempted-string": entry["attempted"] = "true"
                elif variant == "invalid-id": entry["instance_id"] = "not-an-instance"
                elif variant == "duplicate-id": entry["instance_id"] = journal["slots"]["tile-build"]["instance_id"]
                elif variant == "no-instance": entry["no_instance"] = True
                else: entry["rejected"] = True
                with self.assertRaises(MODULE.Refused): self.publisher().run(self.event)
                self.assertEqual((self.ec2.created, self.assets.copies), ([], []))

    def test_expired_builder_cannot_hide_a_returned_live_or_foreign_sibling(self):
        for variant in ("running", "pending", "stopped", "shutting-down", "wrong-type", "wrong-profile", "empty-profile",
                        "Purpose", "FactoryBuild", "FactorySlot", "wrong-id", "wrong-owner"):
            with self.subTest(variant=variant):
                self.setUp()
                journal = self.main_ssm.values["/factory/builds/" + MODULE.digest(self.build)]
                del self.ec2.instances[journal["slots"]["host-build"]["instance_id"]]
                original = self.ec2.describe_instances
                def contradict(**arguments):
                    reply = original(**arguments)
                    reservation = reply["Reservations"][0]
                    row = reservation["Instances"][0]
                    if variant in ("running", "pending", "stopped", "shutting-down"): row["State"]["Name"] = variant
                    elif variant == "wrong-type": row["InstanceType"] = "foreign"
                    elif variant == "wrong-profile": row["IamInstanceProfile"] = {"Arn": "foreign"}
                    elif variant == "empty-profile": row["IamInstanceProfile"] = {}
                    elif variant == "wrong-id": row["InstanceId"] = "i-" + "f" * 17
                    elif variant == "wrong-owner": reservation["OwnerId"] = "foreign"
                    else: next(t for t in row["Tags"] if t["Key"] == variant)["Value"] = "foreign"
                    return reply
                with mock.patch.object(self.ec2, "describe_instances", side_effect=contradict):
                    with self.assertRaises(MODULE.Refused): self.publisher().run(self.event)
                self.assertEqual((self.ec2.created, self.assets.copies), ([], []))

    def test_known_terminated_profileless_rows_still_publish(self):
        for instance in self.ec2.instances.values(): instance.pop("IamInstanceProfile")
        self.assertEqual(self.publisher().run(self.event), {"status": "promoted", "generation": 1})

    def test_receipts_do_not_swallow_ec2_errors(self):
        with mock.patch.object(self.ec2, "describe_instances", side_effect=RuntimeError("AccessDenied")):
            with self.assertRaisesRegex(RuntimeError, "AccessDenied"): self.publisher().run(self.event)
        self.assertEqual((self.ec2.created, self.assets.copies), ([], []))

    def test_publisher_uses_the_managed_builder_profile(self):
        text = (SOURCE.parents[1] / "fcvm-fleet-ami-pipeline.tf").read_text()
        block = text.split('resource "aws_lambda_function" "fcvm_ami_publish" {', 1)[1].split('\n}\n', 1)[0]
        self.assertIn('BUILDER_PROFILE   = aws_iam_instance_profile.fcvm_ami_builder.arn', block)

    def test_success_after_240_minutes_and_at_exactly_360_can_publish(self):
        for seconds in (9001, 14401, 21600):
            with self.subTest(seconds=seconds):
                self.setUp()
                self.codebuild.value["endTime"] = self.codebuild.value["startTime"] + datetime.timedelta(seconds=seconds)
                try:
                    result = self.publisher().run(self.event)
                except MODULE.Refused as error:
                    self.fail("the approved 360-minute build was refused: " + str(error))
                self.assertEqual(result, {"status": "promoted", "generation": 1})
                self.assertEqual(len(self.ec2.created), 4)

    def set_execution_receipt(self, timeout_minutes, elapsed_seconds, journal_seconds):
        build = self.codebuild.value
        if timeout_minutes is None:
            del build["timeoutInMinutes"]
        else:
            build["timeoutInMinutes"] = timeout_minutes
        build["endTime"] = build["startTime"] + datetime.timedelta(seconds=elapsed_seconds)
        journal = self.main_ssm.values["/factory/builds/" + MODULE.digest(self.build)]
        journal["deadline_unix"] = int(build["startTime"].timestamp()) + journal_seconds
        self.manifest["deadline_unix"] = journal["deadline_unix"]
        self.update_manifest()

    def test_legacy_execution_receipt_and_proof_still_publish(self):
        self.set_execution_receipt(240, 14400, 14400)
        self.assertEqual(self.publisher().run(self.event), {"status": "promoted", "generation": 1})
        self.assertEqual(len(self.ec2.created), 4)

    def test_overlong_or_mismatched_execution_lease_cannot_change_templates(self):
        for timeout_minutes, elapsed_seconds, journal_seconds in (
            (240, 14401, 14400), (240, 1000, 21600), (360, 21601, 21600),
            (360, 1000, 14400), (360, 1000, 21601),
            (None, 1000, 21600), (300, 1000, 18000), ("360", 1000, 21600),
        ):
            with self.subTest(timeout=timeout_minutes, elapsed=elapsed_seconds, journal=journal_seconds):
                self.setUp()
                self.set_execution_receipt(timeout_minutes, elapsed_seconds, journal_seconds)
                with self.assertRaises(MODULE.Refused):
                    self.publisher().run(self.event)
                self.assertEqual((self.ec2.created, self.assets.copies), ([], []))

    def test_event_and_actual_build_must_both_be_successful(self):
        self.event["detail"]["build-status"] = "FAILED"
        with self.assertRaises(MODULE.Refused): self.publisher().run(self.event)
        self.event["detail"]["build-status"] = "SUCCEEDED"
        self.codebuild.value["buildStatus"] = "FAILED"
        with self.assertRaises(MODULE.Refused): self.publisher().run(self.event)
        self.assertFalse(self.ec2.created)

    def test_foreign_event_account_is_refused(self):
        self.event["account"] = "333333333333"
        with self.assertRaises(MODULE.Refused): self.publisher().run(self.event)
        self.assertIsNone(self.ddb.item)

    def test_live_terraform_lock_is_never_stolen(self):
        self.ddb.item = {"LockID": {"S": "exact-backend/key"}, "Info": {"S": "terraform-owner"}}
        with self.assertRaises(RuntimeError): self.publisher().run(self.event)
        self.assertEqual(self.ddb.item["Info"]["S"], "terraform-owner")
        self.assertFalse(self.ec2.created)

    def test_boot_proof_or_pair_mismatch_refuses_before_versions(self):
        baseline = copy.deepcopy(self.manifest)
        for mutation in (lambda: self.manifest["images"]["host"]["validation"].update(boot_ids=["same"] * 3),
                         lambda: self.manifest["images"]["tile"].update(renderer_image_id="sha256:" + "f" * 64)):
            self.manifest = copy.deepcopy(baseline)
            mutation(); self.update_manifest()
            with self.assertRaises(MODULE.Refused): self.publisher().run(self.event)
            self.assertFalse(self.ec2.created)

    def test_foreign_public_unavailable_or_unsanitized_image_refuses(self):
        image = self.ec2.images[self.new["host"]]
        for key, value in (("OwnerId", "333333333333"), ("Public", True), ("State", "pending")):
            old = image[key]; image[key] = value
            with self.assertRaises(MODULE.Refused): self.publisher().run(self.event)
            image[key] = old
        image["Tags"] = [item for item in image["Tags"] if item["Key"] != "PipelineSanitized"]
        with self.assertRaises(MODULE.Refused): self.publisher().run(self.event)
        self.assertFalse(self.ec2.created)

    def test_tls_canaries_must_be_distinct_and_bound_to_each_validator(self):
        baseline = copy.deepcopy(self.manifest)
        for change in (lambda: self.manifest["tls"].update(test_cert_sha256=self.manifest["tls"]["build_cert_sha256"]),
                       lambda: self.manifest["images"]["host"]["validation"].update(test_cert_sha256="9" * 64)):
            self.manifest = copy.deepcopy(baseline)
            change(); self.update_manifest()
            with self.assertRaises(MODULE.Refused): self.publisher().run(self.event)
            self.assertFalse(self.ec2.created)

    def test_superseded_build_or_running_builder_cannot_publish(self):
        self.main_ssm.values["/factory/control"]["active"] = "a-different-build"
        with self.assertRaises(MODULE.Refused): self.publisher().run(self.event)
        self.main_ssm.values["/factory/control"]["active"] = self.build
        next(iter(self.ec2.instances.values()))["State"]["Name"] = "running"
        with self.assertRaises(MODULE.Refused): self.publisher().run(self.event)
        self.assertFalse(self.ec2.created)

    def test_snapshot_owner_and_encryption_are_required(self):
        snapshot = next(iter(self.ec2.snapshots.values()))
        for key, value in (("OwnerId", "333333333333"), ("Encrypted", False)):
            previous = snapshot[key]; snapshot[key] = value
            with self.assertRaises(MODULE.Refused): self.publisher().run(self.event)
            snapshot[key] = previous
        self.assertFalse(self.ec2.created)

    def test_store_extra_object_or_manifest_digest_change_refuses(self):
        self.assets.objects[self.target_prefix + "unrelated"] = (b"foreign", {}, "foreign")
        with self.assertRaises(MODULE.Refused): self.publisher().run(self.event)
        self.assets.objects.clear()
        data, metadata, version = self.s3.objects[self.stage_prefix + "parts"]
        self.s3.objects[self.stage_prefix + "parts"] = (b"wrong", metadata, version)
        with self.assertRaises(MODULE.Refused): self.publisher().run(self.event)
        self.assertFalse(self.ec2.created)

    def test_mutable_source_version_or_foreign_destination_is_refused(self):
        obj = self.manifest["store"]["objects"]["parts"]
        obj["version_id"] = "null"; self.update_manifest()
        with self.assertRaises(MODULE.Refused): self.publisher().run(self.event)
        obj["version_id"] = self.s3.objects[self.stage_prefix + "parts"][2]
        self.update_manifest()
        self.assets.objects[self.target_prefix + "dirs.tar.zst"] = (b"foreign", {"sha256": "f" * 64}, "foreign")
        with self.assertRaises(MODULE.Refused): self.publisher().run(self.event)
        self.assertEqual(self.assets.objects[self.target_prefix + "dirs.tar.zst"][0], b"foreign")
        self.assertFalse(self.ec2.created)

    def test_configuration_change_is_rejected_and_only_owned_candidate_deleted(self):
        self.ec2.corrupt_candidate = True
        with self.assertRaises(MODULE.Refused): self.publisher().run(self.event)
        self.assertEqual(self.ec2.deleted, [(self.ids[0], 2)])
        self.assertEqual(self.ec2.templates[self.ids[0]]["default"], 1)
        self.assertIsNone(self.ddb.item)

    def test_second_default_failure_restores_old_images_using_current_configuration(self):
        self.ec2.fail_select = self.ids[1]
        with self.assertRaises(MODULE.Refused): self.publisher().run(self.event)
        self.assertEqual(self.fleet_ssm.values["/release"]["generation"], 0)
        first = self.ec2.templates[self.ids[0]]
        self.assertEqual(first["default"], 3)
        self.assertEqual(first["versions"][3]["LaunchTemplateData"], first["versions"][1]["LaunchTemplateData"])
        self.assertIn((self.ids[0], 2, 3), self.ec2.created)
        self.assertEqual(len(self.ec2.deleted), 4)
        self.assertIsNone(self.ddb.item)

    def test_rolled_back_event_is_terminal_without_lock_or_creation_replay(self):
        self.ec2.fail_select = self.ids[1]
        with self.assertRaises(MODULE.Refused): self.publisher().run(self.event)
        created, selected, puts = list(self.ec2.created), list(self.ec2.selected), self.ddb.puts
        result = self.publisher().run(self.event)
        self.assertEqual(result, {"status": "failed", "reason": "rolled_back"})
        self.assertEqual(self.main_ssm.values["/factory/requests/" + self.input]["status"], "failed")
        self.assertEqual(self.fleet_ssm.values["/release"]["generation"], 0)
        self.assertEqual(self.ec2.created, created)
        self.assertEqual(self.ec2.selected, selected)
        self.assertEqual(self.ddb.puts, puts)
        self.assertIsNone(self.ddb.item)

    def test_lost_create_response_is_discovered_without_replay(self):
        self.ec2.lose_create_response = True
        self.publisher().run(self.event)
        self.assertEqual(len(self.ec2.created), 4)

    def test_unresolved_create_retains_lock_and_does_not_replay(self):
        self.ec2.unknown_create_response = True
        with self.assertRaises(MODULE.Refused): self.publisher().run(self.event)
        self.assertIsNotNone(self.ddb.item)
        self.assertFalse(self.ec2.created)

    def old_fleet_instance(self, number, *, template=None, image=None, purpose="fcvm-fleet-host"):
        name = "i-" + format(number, "017x")
        self.ec2.instances[name] = {"InstanceId": name, "ImageId": image or self.old["host"], "InstanceType": "g4dn.metal",
            "Tags": [{"Key": "Purpose", "Value": purpose}, {"Key": "aws:ec2launchtemplate:id", "Value": template or self.ids[0]},
                     {"Key": "aws:ec2launchtemplate:version", "Value": "9"}], "State": {"Name": "running"}}
        return name

    def test_normal_release_never_terminates_running_instances(self):
        self.old_fleet_instance(100)
        self.publisher().run(self.event)
        self.assertFalse(self.ec2.terminated)

    def test_critical_retires_only_old_images_from_exact_fleet_templates(self):
        self.main_ssm.values["/factory/requests/" + self.input]["priority"] = "critical"
        allowed = self.old_fleet_instance(100)
        two_generations_behind = self.old_fleet_instance(104, image="ami-" + "9" * 17)
        tile = self.old_fleet_instance(105, template=self.ids[1], image=self.old["tile"], purpose="fcvm-fleet-tile")
        self.ec2.instances[tile]["InstanceType"] = "g4dn.xlarge"
        self.old_fleet_instance(101, template="lt-" + "9" * 17)
        self.old_fleet_instance(102, image=self.new["host"])
        self.old_fleet_instance(103, purpose="nextjs-dev")
        self.publisher().run(self.event)
        self.assertEqual(self.ec2.terminated, [allowed, two_generations_behind, tile])

    def test_critical_requires_real_immutable_template_tags_not_a_synthetic_field(self):
        self.main_ssm.values["/factory/requests/" + self.input]["priority"] = "critical"
        synthetic = self.old_fleet_instance(100)
        self.ec2.instances[synthetic]["Tags"] = [{"Key": "Purpose", "Value": "fcvm-fleet-host"}]
        self.ec2.instances[synthetic]["LaunchTemplate"] = {"LaunchTemplateId": self.ids[0]}
        malformed = self.old_fleet_instance(101)
        self.ec2.instances[malformed]["Tags"][-1]["Value"] = "$Latest"
        self.publisher().run(self.event)
        self.assertFalse(self.ec2.terminated)

    def persistent_tile(self, *, stopped=False):
        instance = self.old_fleet_instance(120, template=self.ids[3], image=self.old["tile"], purpose="fcvm-fleet-tile")
        self.ec2.instances[instance].update(InstanceType="g4dn.xlarge", SpotInstanceRequestId="sir-12345678")
        if stopped:
            self.ec2.instances[instance]["State"]["Name"] = "stopped"
        self.ec2.spot_requests["sir-12345678"] = {"SpotInstanceRequestId": "sir-12345678", "InstanceId": instance,
            "Type": "persistent", "State": "disabled" if stopped else "active", "Tags": [{"Key": "Purpose", "Value": "fcvm-fleet-tile"}],
            "LaunchSpecification": {"ImageId": self.old["tile"], "InstanceType": "g4dn.xlarge"}}
        self.main_ssm.values["/factory/requests/" + self.input]["priority"] = "critical"
        return instance

    def test_critical_cancels_persistent_request_before_termination_without_reopening(self):
        instance = self.persistent_tile()
        self.publisher().run(self.event)
        self.assertEqual(self.ec2.cancelled_spot, ["sir-12345678"])
        self.assertEqual(self.ec2.runtime_order, ["cancel", "terminate"])
        self.assertFalse(self.ec2.reopened_spot)
        self.assertEqual(self.ec2.instances[instance]["State"]["Name"], "terminated")

    def test_cancelled_stopped_spot_auto_termination_is_success_without_an_extra_terminate(self):
        instance = self.persistent_tile(stopped=True)
        self.publisher().run(self.event)
        self.assertEqual(self.ec2.cancelled_spot, ["sir-12345678"])
        self.assertFalse(self.ec2.terminated)
        self.assertFalse(self.ec2.reopened_spot)
        self.assertEqual(self.ec2.instances[instance]["State"]["Name"], "terminated")

    def test_spot_cancel_failure_preserves_new_release_and_retry_never_recreates_versions(self):
        self.persistent_tile()
        self.ec2.fail_cancel = True
        with self.assertRaises(RuntimeError): self.publisher().run(self.event)
        self.assertEqual(self.fleet_ssm.values["/release"]["generation"], 1)
        self.assertEqual(self.main_ssm.values["/factory/requests/" + self.input]["status"], "awaiting-publish")
        self.assertFalse(self.ec2.terminated)
        self.ec2.fail_cancel = False
        self.publisher().run(self.event)
        self.assertEqual(len(self.ec2.created), 4)
        self.assertEqual(self.ec2.cancelled_spot, ["sir-12345678"])

    def test_persistent_request_must_be_bound_to_the_exact_owned_instance(self):
        self.persistent_tile()
        self.ec2.spot_requests["sir-12345678"]["InstanceId"] = "i-" + "9" * 17
        with self.assertRaises(MODULE.Refused): self.publisher().run(self.event)
        self.assertFalse(self.ec2.cancelled_spot)
        self.assertFalse(self.ec2.terminated)

    def test_source_metadata_cannot_lie_about_actual_archive_checksum(self):
        key = self.stage_prefix + "dirs.tar.zst"
        data, metadata, version = self.s3.objects[key]
        self.s3.objects[key] = (b"x" * len(data), metadata, version)
        with self.assertRaises(MODULE.Refused): self.publisher().run(self.event)
        self.assertFalse(self.ec2.created)

    def test_copy_must_return_the_verified_content_checksum(self):
        self.assets.bad_copy_checksum = True
        with self.assertRaises(MODULE.Refused): self.publisher().run(self.event)
        self.assertFalse(self.ec2.created)

    def test_preemption_during_asset_copy_is_rechecked_under_backend_lock(self):
        publisher = self.publisher()
        original = publisher.store
        def preempt(manifest, input_sha):
            original(manifest, input_sha)
            self.main_ssm.values["/factory/control"]["active"] = "critical-replacement"
        publisher.store = preempt
        with self.assertRaises(MODULE.Refused): publisher.run(self.event)
        self.assertFalse(self.ec2.created)
        self.assertIsNone(self.ddb.item)

    def test_critical_failure_keeps_new_pair_and_retries_cleanup_without_new_versions(self):
        self.main_ssm.values["/factory/requests/" + self.input]["priority"] = "critical"
        allowed = self.old_fleet_instance(100)
        self.ec2.fail_terminate = True
        with self.assertRaises(RuntimeError): self.publisher().run(self.event)
        self.assertEqual(self.fleet_ssm.values["/release"]["generation"], 1)
        self.assertEqual(self.main_ssm.values["/factory/requests/" + self.input]["status"], "awaiting-publish")
        self.ec2.fail_terminate = False
        self.main_ssm.values["/factory/control"]["active"] = "newer-build"
        self.publisher().run(self.event)
        self.assertEqual(self.ec2.terminated, [allowed])
        self.assertEqual(len(self.ec2.created), 4)
        self.assertIsNone(self.ddb.item)

    def copies(self):
        return {source: copied for source, copied in self.west.copies}

    def test_published_pair_is_copied_to_each_copy_region_and_recorded(self):
        self.assertEqual(self.publisher().run(self.event), {"status": "promoted", "generation": 1})
        copies = self.copies()
        self.assertEqual(set(copies), set(self.new.values()))
        self.assertEqual(self.fleet_ssm.values["/release-copies"], {"version": 1, "generation": 1, "build_id": self.build,
            "source_sha": self.source, "images": {"us-east-1": self.new,
                "us-west-2": {kind: copies[image] for kind, image in self.new.items()}}, "previous_images": {}})
        for source, copied in copies.items():
            self.assertEqual(self.west.images[copied]["Name"], self.ec2.images[source]["Name"])
        self.assertEqual(self.fleet_ssm.values["/release"]["host_amis"], {"us-east-1": {"x86_64": self.new["host"]}},
                         "a copy region must never gain launch templates")
        self.publisher().run(self.event)
        self.assertEqual(len(self.west.copies), 2, "a replay must find its copies, not start new ones")

    def test_reviewed_seed_is_copied_too(self):
        self.assertEqual(self.seed_success(self.publisher(), self.legacy_seed()), {"status": "promoted", "generation": 1})
        self.assertEqual(set(self.copies()), set(self.new.values()))
        self.assertEqual(self.fleet_ssm.values["/release-copies"]["images"]["us-east-1"], self.new)

    def test_copy_failure_keeps_the_release_and_the_next_run_completes_it(self):
        self.west.fail_copy = True
        with self.assertRaises(RuntimeError): self.publisher().run(self.event)
        self.assertEqual(self.fleet_ssm.values["/release"]["generation"], 1)
        # Not promoted until the copies are recorded, so the dispatcher keeps redriving it.
        self.assertNotEqual(self.main_ssm.values["/factory/requests/" + self.input]["status"], "promoted")
        self.assertNotIn("/release-copies", self.fleet_ssm.values)
        self.west.fail_copy = False
        self.assertEqual(self.publisher().run(self.event), {"status": "promoted", "generation": 1})
        self.assertEqual(set(self.copies()), set(self.new.values()))
        self.assertEqual(len(self.ec2.created), 4, "completing the copy must never touch the templates")
        self.assertIsNone(self.ddb.item)

    def active_new_pair(self):
        release = self.fleet_ssm.values["/release"]
        release.update(generation=6, build_id="factory:example", source_sha=self.source)
        for kind in ("host", "tile"):
            release[kind + "_amis"] = {"us-east-1": {"x86_64": self.new[kind]}}
            self.ec2.images[self.new[kind]]["Tags"].append({"Key": "FleetImageValidated", "Value": "true"})

    def test_replicate_action_copies_the_active_release_and_takes_no_configuration(self):
        self.active_new_pair()
        with self.assertRaises(MODULE.Refused):
            self.publisher().run({"action": "replicate-active-release", "images": self.old})
        self.assertEqual(self.west.copies, [])
        before = copy.deepcopy(self.fleet_ssm.values["/release"])
        self.assertEqual(self.publisher().run({"action": "replicate-active-release"}), {"status": "replicated", "generation": 6})
        self.assertEqual(set(self.copies()), set(self.new.values()))
        self.assertEqual(self.fleet_ssm.values["/release"], before)
        self.assertEqual((self.ec2.created, self.ec2.tagged), ([], []))

    def test_staging_drills_leave_ordinary_gpu_image_copies_on_the_healthy_predecessor(self):
        for drill in MODULE.Publisher.DRILLS.values():
            for marker in ("identity", "source"):
                with self.subTest(drill=drill["identity"], marker=marker):
                    self.setUp()
                    self.active_new_pair()
                    self.publisher().run({"action": "replicate-active-release"})
                    safe = copy.deepcopy(self.fleet_ssm.values["/release"])
                    copies = copy.deepcopy(self.fleet_ssm.values["/release-copies"])
                    before_copies = list(self.west.copies)
                    release = copy.deepcopy(safe)
                    release.update(generation=safe["generation"] + 1,
                                   build_id=drill["identity"] + ":example" if marker == "identity" else "unknown:example",
                                   source_sha=drill["source"] if marker == "source" else "e" * 40,
                                   previous={k: v for k, v in safe.items() if k != "previous"})
                    release["host_amis"]["us-east-1"]["x86_64"] = drill["image"]
                    self.fleet_ssm.values["/release"] = release
                    self.assertEqual(self.publisher().run({"action": "replicate-active-release"}),
                                     {"status": "replicated", "generation": safe["generation"]})
                    self.assertEqual(self.fleet_ssm.values["/release"], release)
                    self.assertEqual(self.fleet_ssm.values["/release-copies"], copies)
                    self.assertEqual(self.west.copies, before_copies)

    def test_repinning_cannot_make_a_source_only_drill_eligible_for_replication(self):
        # Release and rollback records can outlive the activation catalog.
        sources = (
            "7457a0ff977a3471f4e8a2502b8248417576f737", "c3831f6c43313e36db9ef461df87d6620755c6b4",
            "415ea4bdcfee38f17f6222a2f2f1f1905ebeceff", "df10f45d90593abdb70b564f1fb44042ce2144fc",
        )
        self.active_new_pair()
        release = self.fleet_ssm.values["/release"]
        healthy = copy.deepcopy(release)
        release.update(generation=healthy["generation"] + 1)
        del release["build_id"]
        for source in sources:
            with self.subTest(source=source):
                release["source_sha"] = source
                release["previous"] = healthy
                result = self.publisher().run({"action": "replicate-active-release"})
                self.assertEqual(result["generation"], healthy["generation"])
                self.assertEqual(self.fleet_ssm.values["/release-copies"]["source_sha"], healthy["source_sha"])
                release["previous"] = dict(healthy, source_sha=source, build_id="unknown:example")
                with self.assertRaisesRegex(MODULE.Refused, "no ordinary release to replicate"):
                    self.publisher().run({"action": "replicate-active-release"})

    def test_retired_drills_stay_drill_releases_after_the_table_is_emptied(self):
        self.assertEqual(SHIPPED_DRILLS, {})
        with mock.patch.object(MODULE.Publisher, "DRILLS", {}):
            for identity in ("reviewed-release-gate-drill", "reviewed-no-agent-drill"):
                with self.subTest(identity=identity):
                    self.assertTrue(MODULE.Publisher.is_drill_release({"source_sha": "e" * 40, "build_id": identity + ":x"}))
            for source in MODULE.Publisher.RETIRED_DRILL_SOURCES:
                with self.subTest(source=source):
                    self.assertTrue(MODULE.Publisher.is_drill_release({"source_sha": source, "build_id": "unknown:x"}))
            self.assertFalse(MODULE.Publisher.is_drill_release({"source_sha": "e" * 40, "build_id": "fcvm-fleet-image-factory:x"}))
            with self.assertRaises(MODULE.Refused):
                self.publisher().run({"action": "activate-release-gate-drill"})

    def test_drill_replication_refuses_a_missing_or_drill_predecessor(self):
        self.active_new_pair()
        release = self.fleet_ssm.values["/release"]
        drill = next(iter(MODULE.Publisher.DRILLS.values()))
        release.update(build_id=drill["identity"] + ":example")
        for previous in (None, copy.deepcopy(release), dict(release, generation=5)):
            with self.subTest(previous=previous):
                release["previous"] = previous
                with self.assertRaisesRegex(MODULE.Refused, "no ordinary release to replicate"):
                    self.publisher().run({"action": "replicate-active-release"})
                self.assertEqual(self.west.copies, [])
                self.assertNotIn("/release-copies", self.fleet_ssm.values)

    def test_pending_or_failed_copies_preserve_the_previous_available_record(self):
        self.active_new_pair()
        previous = {"version": 1, "generation": 5, "images": {"us-west-2": self.old}}
        self.fleet_ssm.values["/release-copies"] = copy.deepcopy(previous)
        self.west.copy_state = "pending"
        event = {"action": "replicate-active-release"}
        for _ in range(2):
            with self.assertRaisesRegex(MODULE.Refused, "regional AMI copies are still pending"):
                self.publisher().run(event)
            self.assertEqual(self.fleet_ssm.values["/release-copies"], previous)
            self.assertEqual(len(self.west.copies), 2)
        host = self.west.images[self.copies()[self.new["host"]]]
        host["State"] = "failed"
        with self.assertRaisesRegex(MODULE.Refused, "regional AMI copies are still pending"):
            self.publisher().run(event)
        self.assertEqual(self.fleet_ssm.values["/release-copies"], previous)
        retry = self.copies()[self.new["host"]]
        self.assertEqual(self.west.images[retry]["Name"], host["Name"] + "-copy-2")
        self.assertEqual(self.west.deregistered, [])
        with self.assertRaisesRegex(MODULE.Refused, "regional AMI copies are still pending"):
            self.publisher().run(event)
        self.west.available()
        self.assertEqual(self.publisher().run(event), {"status": "replicated", "generation": 6})
        self.assertEqual(len(self.west.copies), 3)
        self.assertEqual(self.fleet_ssm.values["/release-copies"]["images"]["us-west-2"]["host"], retry)

    def test_foreign_failed_copies_are_not_replaced_and_own_retries_are_bounded(self):
        self.active_new_pair()
        self.west.copy_state = "failed"
        event = {"action": "replicate-active-release"}
        with self.assertRaisesRegex(MODULE.Refused, "still pending"):
            self.publisher().run(event)
        image = self.west.images[self.copies()[self.new["host"]]]
        source = image["SourceImageId"]
        image["SourceImageId"] = "ami-" + "f" * 17
        with self.assertRaisesRegex(MODULE.Refused, "lineage"):
            self.publisher().run(event)
        self.assertEqual(len(self.west.copies), 2)
        image["SourceImageId"] = source
        for _ in range(2):
            with self.assertRaisesRegex(MODULE.Refused, "still pending"):
                self.publisher().run(event)
        with self.assertRaisesRegex(MODULE.Refused, "attempts exhausted"):
            self.publisher().run(event)
        self.assertEqual(len(self.west.copies), 6)
        self.assertEqual(self.west.deregistered, [])
        self.assertNotIn("/release-copies", self.fleet_ssm.values)

    def test_unvalidated_public_or_misnamed_image_is_never_copied(self):
        for variant in ("FleetImageValidated", "Purpose", "Public", "OwnerId", "Name"):
            with self.subTest(variant=variant):
                self.setUp()
                self.active_new_pair()
                image = self.ec2.images[self.new["tile"]]
                if variant == "Public": image["Public"] = True
                elif variant == "OwnerId": image["OwnerId"] = "333333333333"
                elif variant == "Name": image["Name"] = "something-else"
                else: image["Tags"] = [tag for tag in image["Tags"] if tag["Key"] != variant]
                with self.assertRaises(MODULE.Refused): self.publisher().run({"action": "replicate-active-release"})
                self.assertEqual(self.west.copies, [])
                self.assertNotIn("/release-copies", self.fleet_ssm.values)

    def test_an_existing_copy_is_reused_and_a_foreign_image_holding_the_name_refuses(self):
        for foreign in (False, True, "source"):
            with self.subTest(foreign=foreign):
                self.setUp()
                self.active_new_pair()
                source = self.ec2.images[self.new["host"]]
                tags = copy.deepcopy(source["Tags"])
                if foreign is True:
                    tags = [tag for tag in tags if tag["Key"] != "FleetImageKind"] + [{"Key": "FleetImageKind", "Value": "tile"}]
                self.west.images["ami-" + "9" * 17] = {"ImageId": "ami-" + "9" * 17, "Name": source["Name"],
                    "OwnerId": "222222222222", "Public": False, "State": "available", "Architecture": "x86_64",
                    "RootDeviceType": "ebs", "Tags": tags,
                    "SourceImageId": self.new["host"] if foreign != "source" else "ami-" + "7" * 17, "SourceImageRegion": "us-east-1"}
                if foreign:
                    with self.assertRaises(MODULE.Refused): self.publisher().run({"action": "replicate-active-release"})
                    self.assertNotIn("/release-copies", self.fleet_ssm.values)
                    continue
                self.publisher().run({"action": "replicate-active-release"})
                self.assertEqual([item for item, _ in self.west.copies], [self.new["tile"]])
                self.assertEqual(self.fleet_ssm.values["/release-copies"]["images"]["us-west-2"]["host"], "ami-" + "9" * 17)

    def test_copy_regions_are_fixed_and_never_the_compute_region(self):
        for regions in ("us-east-1", "eu-west-1", "us-west-2,us-west-2", "us-west-2,", "[\"us-west-2\"]"):
            with self.subTest(regions=regions):
                self.env["COPY_REGIONS"] = regions
                with self.assertRaises(MODULE.Refused): MODULE.Publisher(self.env, {})

    # ------------------------------------------------------------------ a listed copy region's host template
    WEST_HOST = "lt-" + format(0xb1, "017x")

    def west_host_template(self, image):
        """The host template of us-west-2, a GPU host region the stack lists (fcvm-fleet.tf,
        local.fcvm_fleet_host_regions): Terraform made it booting `image`."""
        self.env["TEMPLATES_JSON"] = json.dumps(self.templates + [
            {"region": "us-west-2", "id": self.WEST_HOST, "kind": "host", "arch": "x86_64"}])
        self.west.templates[self.WEST_HOST] = {"default": 1, "versions": {1: {
            "LaunchTemplateId": self.WEST_HOST, "VersionNumber": 1, "VersionDescription": "terraform",
            "LaunchTemplateData": {"ImageId": image, "UserData": "west-userdata", "InstanceType": "g4dn.metal",
                                   "SecurityGroupIds": ["west-group"]}}}}

    def west_default(self):
        table = self.west.templates[self.WEST_HOST]
        return table["versions"][table["default"]]

    def test_a_listed_copy_regions_host_template_follows_each_publication(self):
        self.west_host_template(self.old["host"])
        self.assertEqual(self.publisher().run(self.event), {"status": "promoted", "generation": 1})
        record = self.fleet_ssm.values["/release-copies"]
        self.assertEqual(record["images"]["us-west-2"]["host"], self.copies()[self.new["host"]])
        made = self.west_default()
        self.assertEqual((made["VersionNumber"], made["LaunchTemplateData"]["ImageId"]),
                         (2, record["images"]["us-west-2"]["host"]))
        self.assertEqual(MODULE.without_image(made["LaunchTemplateData"]),
                         MODULE.without_image(self.west.templates[self.WEST_HOST]["versions"][1]["LaunchTemplateData"]))
        self.assertEqual(self.west.created, [(self.WEST_HOST, 1, 2)])
        # The release is still the compute region's four templates and image pair.
        release = self.fleet_ssm.values["/release"]
        self.assertEqual(len(self.ec2.created), 4)
        self.assertEqual(release["host_amis"], {"us-east-1": {"x86_64": self.new["host"]}})
        self.assertEqual(set(release["versions"]), {"us-east-1/" + name for name in self.ids})
        self.assertEqual(self.main_ssm.values["/factory/requests/" + self.input]["status"], "promoted")
        self.assertEqual(self.publisher().run(self.event), {"status": "promoted", "generation": 1})
        self.assertEqual(self.publisher().run({"action": "replicate-active-release"}), {"status": "replicated", "generation": 1})
        self.assertEqual(self.west.created, [(self.WEST_HOST, 1, 2)], "a replay finds the template already on its copy")
        self.assertIsNone(self.ddb.item)

    def test_a_failed_copy_region_move_keeps_the_release_and_the_redrive_selects_the_same_version(self):
        self.west_host_template(self.old["host"])
        self.west.fail_select = self.WEST_HOST
        with self.assertRaisesRegex(MODULE.Refused, "template default update was not confirmed"):
            self.publisher().run(self.event)
        # Committed: the compute region keeps the release. Not promoted, so the dispatcher redrives it.
        self.assertEqual(self.fleet_ssm.values["/release"]["generation"], 1)
        self.assertNotEqual(self.main_ssm.values["/factory/requests/" + self.input]["status"], "promoted")
        self.assertEqual((self.west_default()["VersionNumber"], self.ec2.deleted), (1, []))
        self.assertIsNone(self.ddb.item)
        self.assertEqual(self.publisher().run(self.event), {"status": "promoted", "generation": 1})
        self.assertEqual(self.west.created, [(self.WEST_HOST, 1, 2)], "the redrive selects the version the first run made")
        self.assertEqual(self.west_default()["VersionNumber"], 2)
        self.assertEqual(len(self.ec2.created), 4)

    def test_a_copy_region_create_is_found_by_its_label_and_an_uncertain_one_releases_the_lock(self):
        self.west_host_template(self.old["host"])
        self.west.lose_create_response = True
        self.assertEqual(self.publisher().run(self.event), {"status": "promoted", "generation": 1})
        self.assertEqual((self.west.created, self.west_default()["VersionNumber"]), ([(self.WEST_HOST, 1, 2)], 2))
        # A create whose answer is lost and which a lagging list does not show yet: the release is committed and
        # the step is replay-safe, so Terraform's lock is released, and the next run selects that version by its label.
        self.setUp()
        self.west_host_template(self.old["host"])
        self.west.lose_create_response = True
        self.west.hide_labelled_versions = True
        with self.assertRaisesRegex(MODULE.Refused, "uncertain template create"):
            self.publisher().run(self.event)
        self.assertEqual(self.fleet_ssm.values["/release"]["generation"], 1)
        self.assertEqual((self.west.created, self.west_default()["VersionNumber"]), ([(self.WEST_HOST, 1, 2)], 1))
        self.assertIsNone(self.ddb.item, "a replay-safe copy-region create never holds Terraform's lock")
        self.west.hide_labelled_versions = False
        self.assertEqual(self.publisher().run(self.event), {"status": "promoted", "generation": 1})
        self.assertEqual((self.west.created, self.west_default()["VersionNumber"]), ([(self.WEST_HOST, 1, 2)], 2))
        self.assertIsNone(self.ddb.item)

    def test_copy_region_templates_are_one_x86_64_host_per_copy_region(self):
        west = {"region": "us-west-2", "id": self.WEST_HOST, "kind": "host", "arch": "x86_64"}
        publisher = MODULE.Publisher({**self.env, "TEMPLATES_JSON": json.dumps(self.templates + [west])}, {})
        self.assertEqual((publisher.templates, publisher.copy_templates), (self.templates, [west]))
        for variant in ({**west, "kind": "tile"}, {**west, "arch": "arm64"}, {**west, "region": "us-east-2"},
                        {**west, "id": "lt-short"}, {**west, "id": self.ids[1]}, {**west, "extra": True},
                        [west, {**west, "id": "lt-" + format(0xb2, "017x")}]):
            with self.subTest(variant=variant):
                extra = variant if isinstance(variant, list) else [variant]
                with self.assertRaises(MODULE.Refused):
                    MODULE.Publisher({**self.env, "TEMPLATES_JSON": json.dumps(self.templates + extra)}, {})
        # A copy region's host template is not the release's: the compute region still needs its four.
        with self.assertRaises(MODULE.Refused):
            MODULE.Publisher({**self.env, "TEMPLATES_JSON": json.dumps(self.templates[1:] + [west])}, {})

    def test_a_copy_region_host_moves_only_to_a_validated_copy_the_record_names(self):
        self.west_host_template(self.old["host"])
        image = "ami-" + "9" * 17
        self.west.images[image] = dict(copy.deepcopy(self.ec2.images[self.new["host"]]), ImageId=image)
        publisher = self.publisher()
        for record in ({"images": {}}, {"images": {"us-west-2": {"tile": image}}},
                       {"images": {"us-west-2": {"host": "--version"}}}, {"images": {"us-west-2": {"host": image}}}):
            with self.subTest(record=record):
                with self.assertRaises(MODULE.Refused): publisher.follow_copies(record)
        self.assertEqual(self.west.created, [])
        self.west.images[image]["Tags"].append({"Key": "FleetImageValidated", "Value": "true"})
        publisher.follow_copies({"images": {"us-west-2": {"host": image}}})
        self.assertEqual(self.west_default()["LaunchTemplateData"]["ImageId"], image)

    def planted_west_version(self, image, number, **data):
        """A version of the us-west-2 host template carrying the label follow_copies gives the move from
        version 1 to `image`, as an earlier run would have made it (with `data` changed)."""
        label = "us-west-2/1/" + image
        description = self.publisher().version_description(self.WEST_HOST, label, MODULE.Publisher.COPY_FOLLOW_IDENTITY)
        table = self.west.templates[self.WEST_HOST]
        made = copy.deepcopy(table["versions"][1])
        made.update(VersionNumber=number, VersionDescription=description)
        made["LaunchTemplateData"].update(ImageId=image, **data)
        table["versions"][number] = made

    def test_a_labelled_copy_region_version_is_selected_only_if_unique_and_only_its_image_changed(self):
        image = "ami-" + "9" * 17
        self.west.images[image] = dict(copy.deepcopy(self.ec2.images[self.new["host"]]), ImageId=image)
        self.west.images[image]["Tags"].append({"Key": "FleetImageValidated", "Value": "true"})
        record = {"images": {"us-west-2": {"host": image}}}
        for variant in ("configuration", "ambiguous"):
            with self.subTest(variant=variant):
                self.west_host_template(self.old["host"])
                if variant == "configuration":
                    self.planted_west_version(image, 2, SecurityGroupIds=["another-group"])
                    expected = "changed infrastructure configuration"
                else:
                    self.planted_west_version(image, 2)
                    self.planted_west_version(image, 3)
                    expected = "label is ambiguous"
                with self.assertRaisesRegex(MODULE.Refused, expected):
                    self.publisher().follow_copies(record)
                self.assertEqual((self.west_default()["VersionNumber"], self.west.selected, self.west.created), (1, [], []))
        # The control: one labelled version that changes only the image is the one selected, with nothing created.
        self.west_host_template(self.old["host"])
        self.planted_west_version(image, 2)
        self.publisher().follow_copies(record)
        self.assertEqual((self.west_default()["VersionNumber"], self.west.created), (2, []))

    def test_copy_region_version_discovery_reads_only_the_images_versions_within_its_bound(self):
        image = "ami-" + "9" * 17
        self.west.images[image] = dict(copy.deepcopy(self.ec2.images[self.new["host"]]), ImageId=image)
        self.west.images[image]["Tags"].append({"Key": "FleetImageValidated", "Value": "true"})
        self.west_host_template(self.old["host"])
        original = self.west.describe_launch_template_versions
        asked = []

        def endless(**arguments):
            asked.append(arguments)
            if "Versions" in arguments:
                return original(**arguments)
            return dict(original(**arguments), NextToken="more")
        with mock.patch.object(self.west, "describe_launch_template_versions", side_effect=endless):
            with self.assertRaisesRegex(MODULE.Refused, "discovery exceeds its bound"):
                self.publisher().follow_copies({"images": {"us-west-2": {"host": image}}})
        listed = [arguments for arguments in asked if "Versions" not in arguments]
        self.assertEqual(len(listed), 20)
        self.assertTrue(all(item.get("Filters") == [{"Name": "image-id", "Values": [image]}] for item in listed))
        self.assertEqual((self.west.created, self.west.selected), ([], []))

    def test_a_drill_leaves_the_copy_region_host_on_the_last_ordinary_release(self):
        self.active_new_pair()
        self.west_host_template(self.old["host"])
        self.publisher().run({"action": "replicate-active-release"})
        healthy = self.fleet_ssm.values["/release-copies"]["images"]["us-west-2"]["host"]
        self.assertEqual(self.west_default()["LaunchTemplateData"]["ImageId"], healthy)
        safe = copy.deepcopy(self.fleet_ssm.values["/release"])
        drill = next(iter(MODULE.Publisher.DRILLS.values()))
        release = copy.deepcopy(safe)
        release.update(generation=safe["generation"] + 1, build_id=drill["identity"] + ":example",
                       source_sha=drill["source"], previous={k: v for k, v in safe.items() if k != "previous"})
        release["host_amis"]["us-east-1"]["x86_64"] = drill["image"]
        self.fleet_ssm.values["/release"] = release
        created = list(self.west.created)
        self.assertEqual(self.publisher().run({"action": "replicate-active-release"}),
                         {"status": "replicated", "generation": safe["generation"]})
        self.assertEqual(self.west_default()["LaunchTemplateData"]["ImageId"], healthy)
        self.assertEqual(self.west.created, created)

    def test_retention_keeps_each_copy_region_host_templates_default(self):
        stale = "ami-" + "e6" * 8 + "e"
        self.publisher_copy(self.west, stale, "ami-" + "f6" * 8 + "f", "us-east-1")
        self.west_host_template(stale)
        self.publisher().retain(self.fleet_ssm.values["/release"], {})
        self.assertEqual(self.west.deregistered, [])
        self.env["TEMPLATES_JSON"] = json.dumps(self.templates)
        self.publisher().retain(self.fleet_ssm.values["/release"], {})
        self.assertEqual(self.west.deregistered, [stale])

    def test_the_prod_release_refuses_copy_regions_it_cannot_follow(self):
        for patch in ({"COPY_REGIONS": "us-west-2"},
                      {"COPY_REGIONS": "us-west-2", "TEMPLATES_JSON": json.dumps(self.templates + [
                          {"region": "us-west-2", "id": self.WEST_HOST, "kind": "host", "arch": "x86_64"}])}):
            with self.subTest(patch=sorted(patch)):
                with self.assertRaisesRegex(MODULE.Refused, "does not copy into other host regions"):
                    MODULE.ProdPublisher({**self.env, **patch}, {})
        self.assertEqual(MODULE.ProdPublisher({**self.env, "COPY_REGIONS": ""}, {}).copy_templates, [])

    def build_in_west(self):
        """The factory builds in us-west-2: builders, candidates and their snapshots live there."""
        self.env["BUILD_REGION"] = "us-west-2"
        for name in ("instances", "snapshots"):
            getattr(self.west, name).update(getattr(self.ec2, name))
            getattr(self.ec2, name).clear()
        for kind, image in self.new.items():
            self.west.images[image] = self.ec2.images.pop(image)
            # The name dispatch.py gives a sealed candidate.
            self.west.images[image]["Name"] = "fcvm-factory-" + MODULE.digest(self.build)[:24] + "-" + kind

    def test_a_pair_built_in_us_west_2_is_released_from_its_us_east_1_copies(self):
        self.build_in_west()
        with self.assertRaises(MODULE.Refused) as pending:
            self.publisher().run(self.event)
        self.assertIn("pending", str(pending.exception))
        self.assertEqual((self.ec2.created, self.fleet_ssm.values["/release"]["generation"]), ([], 0))
        self.assertIsNone(self.ddb.item)
        copies = {source: copied for source, copied in self.ec2.copies}
        self.assertEqual(set(copies), set(self.new.values()))
        with self.assertRaises(MODULE.Refused): self.publisher().run(self.event)
        self.assertEqual(len(self.ec2.copies), 2, "a redrive must find its copies, not start new ones")
        self.ec2.available()
        self.assertEqual(self.publisher().run(self.event), {"status": "promoted", "generation": 1})
        released = {kind: copies[image] for kind, image in self.new.items()}
        release = self.fleet_ssm.values["/release"]
        self.assertEqual((release["host_amis"], release["tile_amis"]),
                         ({"us-east-1": {"x86_64": released["host"]}}, {"us-east-1": {"x86_64": released["tile"]}}))
        for item in self.templates:
            template = self.ec2.templates[item["id"]]
            self.assertEqual(template["versions"][template["default"]]["LaunchTemplateData"]["ImageId"], released[item["kind"]])
        for fake, image in [(self.ec2, image) for image in released.values()] + [(self.west, image) for image in self.new.values()]:
            tags = {tag["Key"]: tag["Value"] for tag in fake.images[image]["Tags"]}
            self.assertEqual(tags.get("FleetImageValidated"), "true", (fake.region, image))
        self.assertEqual(self.fleet_ssm.values["/release-copies"]["images"], {"us-east-1": released, "us-west-2": self.new})
        self.assertEqual(self.west.copies, [], "the originals are the us-west-2 images")
        self.publisher().run(self.event)
        self.assertEqual((len(self.ec2.copies), len(self.ec2.created)), (2, 4))

    def test_an_image_holding_a_candidate_name_in_the_release_region_refuses(self):
        for field in ("Description", "PipelineBuildId", "FleetImageKind", "SourceImageId", "SourceImageRegion"):
            with self.subTest(field=field):
                self.setUp()
                self.build_in_west()
                original = self.west.images[self.new["host"]]
                tags = copy.deepcopy(original["Tags"])
                image = {"ImageId": "ami-" + "8" * 17, "Name": original["Name"], "OwnerId": "222222222222", "Public": False,
                         "State": "available", "Architecture": "x86_64", "RootDeviceType": "ebs",
                         "Description": "copy of " + self.new["host"] + " from us-west-2", "Tags": tags,
                         "SourceImageId": self.new["host"], "SourceImageRegion": "us-west-2"}
                if field == "Description": image["Description"] = "something else"
                elif field == "SourceImageId": image["SourceImageId"] = "ami-" + "9" * 17
                elif field == "SourceImageRegion": image["SourceImageRegion"] = "us-east-2"
                else: next(tag for tag in tags if tag["Key"] == field)["Value"] = "foreign"
                self.ec2.images[image["ImageId"]] = image
                with self.assertRaises(MODULE.Refused) as refused: self.publisher().run(self.event)
                self.assertIn("lineage", str(refused.exception))
                self.assertEqual((self.ec2.created, self.fleet_ssm.values["/release"]["generation"]), ([], 0))

    def test_retried_east_release_copy_keeps_the_canonical_west_original(self):
        self.build_in_west()
        with self.assertRaisesRegex(MODULE.Refused, "still pending"):
            self.publisher().run(self.event)
        first = dict(self.ec2.copies)[self.new["host"]]
        self.ec2.images[first]["State"] = "failed"
        with self.assertRaisesRegex(MODULE.Refused, "still pending"):
            self.publisher().run(self.event)
        retry = dict(self.ec2.copies)[self.new["host"]]
        self.assertEqual(self.ec2.images[retry]["Name"], self.west.images[self.new["host"]]["Name"] + "-copy-2")
        self.ec2.available()
        self.assertEqual(self.publisher().run(self.event), {"status": "promoted", "generation": 1})
        record = self.fleet_ssm.values["/release-copies"]["images"]
        self.assertEqual(record["us-east-1"]["host"], retry)
        self.assertEqual(record["us-west-2"], self.new)
        self.assertEqual((self.west.copies, self.ec2.deregistered), ([], []))
        self.publisher().run({"action": "replicate-active-release"})
        self.assertEqual(len(self.ec2.copies), 3)

    def test_builders_are_proven_terminated_in_the_build_region(self):
        # A builder still running in us-west-2 contradicts its recorded termination.
        self.build_in_west()
        next(iter(self.west.instances.values()))["State"]["Name"] = "running"
        with self.assertRaises(MODULE.Refused): self.publisher().run(self.event)
        self.assertEqual((self.ec2.copies, self.ec2.created), ([], []))

    def publisher_copy(self, fake, image_id, source, source_region, kind="host", snapshot=None, description=None, created=None):
        """An image the publisher made with CopyImage, in `fake`'s region."""
        if snapshot:
            fake.snapshots[snapshot] = {"SnapshotId": snapshot, "OwnerId": "222222222222",
                "Tags": [{"Key": "FleetPublisherCopy", "Value": "true"}]}
        fake.images[image_id] = {"ImageId": image_id, "Name": "fcvm-factory-" + image_id[4:16] * 2 + "-" + kind,
            "Description": description or "copy of " + source + " from " + source_region, "OwnerId": "222222222222",
            "Public": False, "State": "available", "Architecture": "x86_64", "RootDeviceType": "ebs",
            "SourceImageId": source, "SourceImageRegion": source_region, "CreationDate": created or "2026-10-01T00:00:00.000Z",
            "Tags": [{"Key": "Purpose", "Value": "fcvm-fleet"}, {"Key": "FleetImageKind", "Value": kind}],
            "BlockDeviceMappings": [{"Ebs": {"SnapshotId": snapshot}}] if snapshot else []}

    def test_standalone_replication_cannot_read_or_retire_during_a_terraform_apply(self):
        publisher = self.publisher()
        publisher.acquire()
        try:
            other = self.publisher()
            with mock.patch.object(other, "load") as read:
                with self.assertRaisesRegex(RuntimeError, "backend lock is held"):
                    other.run({"action": "replicate-active-release"})
                read.assert_not_called()
        finally:
            publisher.release()

    def test_retention_keeps_prod_release_images_and_their_previous(self):
        # Prod launches from its own pointer while staging moves on: staging's retention keeps both prod releases.
        self.build_in_west()
        current, earlier = "ami-" + "e1" * 8 + "e", "ami-" + "e3" * 8 + "e"
        self.publisher_copy(self.ec2, current, "ami-" + "f1" * 8 + "f", "us-west-2")
        self.publisher_copy(self.ec2, earlier, "ami-" + "f3" * 8 + "f", "us-west-2", kind="tile")
        self.env["PROD_RELEASE_PARAMETER"] = "/prod/release"
        self.fleet_ssm.values["/prod/release"] = {
            "version": 1, "generation": 2,
            "host_amis": {"us-east-1": {"x86_64": current}}, "tile_amis": {"us-east-1": {"x86_64": self.old["tile"]}},
            "previous": {"host_amis": {"us-east-1": {"x86_64": self.old["host"]}}, "tile_amis": {"us-east-1": {"x86_64": earlier}}}}
        with self.assertRaises(MODULE.Refused): self.publisher().run(self.event)
        self.ec2.available()
        self.assertEqual(self.publisher().run(self.event), {"status": "promoted", "generation": 1})
        self.assertEqual(self.ec2.deregistered, [])
        for image in (current, earlier):
            self.assertIn(image, self.ec2.images)

    def test_malformed_present_prod_pointer_refuses_all_image_and_snapshot_deletion(self):
        stale = "ami-" + "e" * 17
        self.publisher_copy(self.ec2, stale, "ami-" + "f" * 17, "us-west-2")
        for pointer in ({}, {"version": 1, "generation": 23, "previous": None},
                        {"version": 1, "generation": 0, "previous": None, "host_amis": {}, "tile_amis": {}}):
            with self.subTest(pointer=pointer):
                self.fleet_ssm.values["/prod/release"] = pointer
                with self.assertRaisesRegex(MODULE.Refused, "production"):
                    self.publisher().retain({}, {})
                self.assertEqual((self.ec2.deregistered, self.ec2.deleted_snapshots), ([], []))

    def test_retention_without_a_prod_pointer_yet_is_unchanged(self):
        self.build_in_west()
        stale = "ami-" + "e1" * 8 + "e"
        self.publisher_copy(self.ec2, stale, "ami-" + "f1" * 8 + "f", "us-west-2")
        self.env["PROD_RELEASE_PARAMETER"] = "/prod/release"
        with self.assertRaises(MODULE.Refused): self.publisher().run(self.event)
        self.ec2.available()
        self.assertEqual(self.publisher().run(self.event), {"status": "promoted", "generation": 1})
        self.assertEqual(self.ec2.deregistered, [stale])

    def test_retention_removes_only_copies_nothing_needs(self):
        self.build_in_west()
        stale, in_use, previous = "ami-" + "e1" * 8 + "e", "ami-" + "e2" * 8 + "e", "ami-" + "e3" * 8 + "e"
        handmade, stale_west = "ami-" + "e4" * 8 + "e", "ami-" + "e5" * 8 + "e"
        self.publisher_copy(self.ec2, stale, "ami-" + "f1" * 8 + "f", "us-west-2", snapshot="snap-" + "e1" * 8 + "e")
        self.publisher_copy(self.ec2, in_use, "ami-" + "f2" * 8 + "f", "us-west-2")
        self.publisher_copy(self.ec2, previous, "ami-" + "f3" * 8 + "f", "us-west-2")
        self.publisher_copy(self.ec2, handmade, "ami-" + "f4" * 8 + "f", "us-west-2", description="built by hand")
        self.publisher_copy(self.west, stale_west, "ami-" + "f5" * 8 + "f", "us-east-1", kind="tile", snapshot="snap-" + "e5" * 8 + "e")
        self.ec2.instances["i-" + "e" * 17] = {"InstanceId": "i-" + "e" * 17, "ImageId": in_use, "State": {"Name": "stopped"}, "Tags": []}
        # The record of the release before this one names `previous` in us-east-1.
        self.fleet_ssm.values["/release-copies"] = {"version": 1, "generation": 0, "build_id": "older", "source_sha": "",
            "images": {"us-east-1": {"host": previous}}, "previous_images": {}}
        with self.assertRaises(MODULE.Refused): self.publisher().run(self.event)
        self.ec2.available()
        self.assertEqual(self.publisher().run(self.event), {"status": "promoted", "generation": 1})
        self.assertEqual((self.ec2.deregistered, self.ec2.deleted_snapshots), ([stale], ["snap-" + "e1" * 8 + "e"]))
        self.assertEqual((self.west.deregistered, self.west.deleted_snapshots), ([stale_west], ["snap-" + "e5" * 8 + "e"]))
        for image in (in_use, previous, handmade):
            self.assertIn(image, self.ec2.images)
        record = self.fleet_ssm.values["/release-copies"]
        for image in [*record["images"]["us-east-1"].values()]:
            self.assertIn(image, self.ec2.images)
        for image in self.new.values():
            self.assertIn(image, self.west.images)
        self.assertEqual(record["previous_images"], {"us-east-1": {"host": previous}})

    def test_retention_takes_old_factory_and_unvalidated_handmade_images_only(self):
        import time as clock
        self.active_new_pair()
        def image(fake, image_id, name, days, **tags):
            created = datetime.datetime.fromtimestamp(clock.time() - days * 86400, datetime.timezone.utc)
            snapshot = "snap-" + image_id[4:]
            fake.snapshots[snapshot] = {"SnapshotId": snapshot, "OwnerId": "222222222222", "Tags": []}
            fake.images[image_id] = {"ImageId": image_id, "Name": name, "OwnerId": "222222222222", "Public": False,
                "State": "available", "CreationDate": created.strftime("%Y-%m-%dT%H:%M:%S.000Z"),
                "Tags": [{"Key": k, "Value": v} for k, v in {"Purpose": "fcvm-fleet", **tags}.items()],
                "BlockDeviceMappings": [{"Ebs": {"SnapshotId": snapshot}}]}
        factory = {"PipelineSanitized": "true", "PipelineBuildId": "factory:00000000-0000-0000-0000-00000000000f"}
        ids = {name: "ami-" + format(0xb000 + i, "017x") for i, name in enumerate(
            ["old-handmade", "new-handmade", "validated-handmade", "east-factory", "west-factory", "foreign-factory", "other-name",
             "recent-factory"])}
        image(self.ec2, ids["old-handmade"], "fcvm-fleet-host-x86_64-1234abcd-202610230135", 15)
        image(self.ec2, ids["new-handmade"], "fcvm-fleet-host-x86_64-1234abce-202611060135", 13)
        image(self.ec2, ids["validated-handmade"], "fcvm-fleet-tile-x86_64-1234abcf-202610230135", 30, FleetImageValidated="true")
        image(self.ec2, ids["east-factory"], "fcvm-factory-" + "1" * 24 + "-host", 3, **factory)
        # Younger than a publication lease: possibly a publication still in progress.
        image(self.ec2, ids["recent-factory"], "fcvm-factory-" + "4" * 24 + "-host", 1, **factory)
        # In the build region the factory's own retention (dispatch.py) owns candidates.
        self.env["BUILD_REGION"] = "us-west-2"
        image(self.west, ids["west-factory"], "fcvm-factory-" + "2" * 24 + "-host", 30, **factory)
        image(self.ec2, ids["foreign-factory"], "fcvm-factory-" + "3" * 24 + "-host", 30, PipelineSanitized="true", PipelineBuildId="other:1")
        image(self.ec2, ids["other-name"], "something-else", 30)
        self.publisher().run({"action": "replicate-active-release"})
        self.assertEqual(sorted(self.ec2.deregistered), sorted([ids["old-handmade"], ids["east-factory"]]))
        self.assertEqual(self.ec2.deleted_snapshots, [])
        self.assertTrue(all("snap-" + ids[name][4:] in self.ec2.snapshots for name in ("old-handmade", "east-factory")))
        self.assertEqual(self.west.deregistered, [])

    def test_retention_keeps_fresh_copies_spot_images_and_copies_of_kept_images(self):
        self.active_new_pair()
        fresh, spot, linked = "ami-" + "c1" * 8 + "c", "ami-" + "c2" * 8 + "c", "ami-" + "c3" * 8 + "c"
        recent = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")
        self.publisher_copy(self.west, fresh, "ami-" + "d1" * 8 + "d", "us-east-1", created=recent)
        self.publisher_copy(self.west, spot, "ami-" + "d2" * 8 + "d", "us-east-1")
        self.west.spot_requests["sir-00000001"] = {"SpotInstanceRequestId": "sir-00000001", "State": "open", "Type": "persistent",
                                                   "LaunchSpecification": {"ImageId": spot}}
        # A copy of the previous release's image, named by no record (one written before previous_images).
        previous = self.fleet_ssm.values["/release"]["previous"] = {"host_amis": {"us-east-1": {"x86_64": self.old["host"]}},
                                                                    "tile_amis": {}}
        self.publisher_copy(self.west, linked, previous["host_amis"]["us-east-1"]["x86_64"], "us-east-1")
        self.publisher().run({"action": "replicate-active-release"})
        self.assertEqual(self.west.deregistered, [])

    def test_a_failed_snapshot_deletion_is_retried_by_the_next_run(self):
        self.active_new_pair()
        stale, snapshot = "ami-" + "c4" * 8 + "c", "snap-" + "c4" * 8 + "c"
        self.publisher_copy(self.west, stale, "ami-" + "d4" * 8 + "d", "us-east-1", snapshot=snapshot)
        self.west.fail_snapshot_delete = True
        with self.assertRaises(RuntimeError): self.publisher().run({"action": "replicate-active-release"})
        self.assertEqual((self.west.deregistered, self.west.deleted_snapshots), ([stale], []))
        self.publisher().run({"action": "replicate-active-release"})
        self.assertEqual(self.west.deleted_snapshots, [snapshot])

    def test_retention_never_claims_an_unproven_snapshot(self):
        self.active_new_pair()
        stale = "ami-" + "c5" * 8 + "c"
        legacy, retired_only, wrong_owner = ["snap-" + format(0xc500 + i, "017x") for i in range(3)]
        self.publisher_copy(self.west, stale, "ami-" + "d5" * 8 + "d", "us-east-1", snapshot=legacy)
        for snapshot, owner, tags in ((legacy, "222222222222", []),
            (retired_only, "222222222222", [{"Key": "FleetRetired", "Value": "true"}]),
            (wrong_owner, "333333333333", [{"Key": "FleetRetired", "Value": "true"},
                                         {"Key": "FleetPublisherCopy", "Value": "true"}])):
            self.west.snapshots[snapshot] = {"SnapshotId": snapshot, "OwnerId": owner, "Tags": tags}
        self.publisher().run({"action": "replicate-active-release"})
        self.assertEqual(self.west.deregistered, [stale])
        self.assertEqual(self.west.deleted_snapshots, [])
        self.assertEqual(self.west.snapshots[legacy]["Tags"], [])

    def test_retention_removes_a_bounded_number_per_run(self):
        self.active_new_pair()
        for index in range(MODULE.RETAIN_LIMIT + 3):
            self.publisher_copy(self.west, "ami-" + format(0xd000 + index, "017x"), "ami-" + format(0xa000 + index, "017x"), "us-east-1")
        self.publisher().run({"action": "replicate-active-release"})
        self.assertEqual(len(self.west.deregistered), MODULE.RETAIN_LIMIT)
        self.publisher().run({"action": "replicate-active-release"})
        self.assertEqual(len(self.west.deregistered), MODULE.RETAIN_LIMIT + 3)
        self.assertEqual(set(self.copies()), set(self.new.values()))

    def test_bulky_configuration_comes_from_the_bundle_not_the_environment(self):
        import tempfile
        bundled = {key: self.env.pop(key) for key in ("TEMPLATES_JSON", "SEED_RELEASE_JSON")}
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "publisher-config.json")
            with open(path, "w") as handle:
                json.dump(bundled, handle)
            publisher = MODULE.Publisher(self.env, {}, config=path)
            self.assertEqual(publisher.templates, self.templates)
            self.assertEqual(publisher.reviewed_seed()["images"], self.new)
            with self.assertRaises(MODULE.Refused):
                MODULE.Publisher({**self.env, "TEMPLATES_JSON": bundled["TEMPLATES_JSON"]}, {}, config=path)
            with open(path, "w") as handle:
                json.dump({**bundled, "FLEET_ROLE": "arn:aws:iam::333333333333:role/other"}, handle)
            with self.assertRaises(MODULE.Refused):
                MODULE.Publisher(self.env, {}, config=path)


    def test_an_acknowledged_pointer_write_is_the_commit_whatever_a_later_read_does(self):
        ProdPublisherTests.lose_the_reads_after(self, "/release")
        with contextlib.suppress(RuntimeError):  # a later step's read may be the one that gets no answer
            self.publisher().run(self.event)
        self.assertEqual(self.fleet_ssm.values["/release"]["build_id"], self.build)
        images = {i["ImageId"] for i in self.ec2.images.values()}
        live = self.fleet_ssm.values["/release"]
        for name, kind in zip(self.ids, ("host", "tile", "tile", "tile")):
            template = self.ec2.templates[name]
            image = template["versions"][template["default"]]["LaunchTemplateData"]["ImageId"]
            self.assertEqual(image, live[kind + "_amis"]["us-east-1"]["x86_64"])
            self.assertIn(image, images)
        self.assertIsNone(self.ddb.item)

    def test_a_paused_factory_build_is_not_promoted_but_reviewed_actions_are(self):
        # A build already running when the factory was paused (fcvm_ami_factory_paused) still
        # finishes and asks to publish; it must not promote. A reviewed action still can.
        source = (Path(MODULE.__file__).parents[1] / "fcvm-fleet-ami-pipeline.tf").read_text()
        publisher_tf = re.search(r'^resource "aws_lambda_function" "fcvm_ami_publish" \{\n.*?^\}', source, re.S | re.M).group()
        self.assertRegex(publisher_tf, r"FACTORY_PAUSED\s*=\s*tostring\(var\.fcvm_ami_factory_paused\)")
        self.env["FACTORY_PAUSED"] = "true"
        before = copy.deepcopy(self.fleet_ssm.values["/release"])
        with self.assertRaises(MODULE.Refused) as caught:
            self.publisher().run(self.event)
        self.assertIn("paused", str(caught.exception))
        self.assertEqual(self.fleet_ssm.values["/release"], before)
        self.assertEqual((self.ec2.created, self.ec2.tagged, self.assets.copies), ([], [], []))
        self.assertEqual(self.seed_success(self.publisher(), self.legacy_seed()), {"status": "promoted", "generation": 1})
        self.setUp()
        self.env["FACTORY_PAUSED"] = "false"
        self.assertEqual(self.publisher().run(self.event), {"status": "promoted", "generation": 1})

RENDERS_PROJECT = "factory-renders"
RENDERS_TEMPLATE = "lt-" + "9" * 17
RENDERS_PROFILE = "arn:aws:iam::222222222222:instance-profile/factory-renders-builder"


def renders_json(templates=True, **changes):
    return json.dumps({"enabled": True, "project": RENDERS_PROJECT, "builder_profile": RENDERS_PROFILE,
                       "release_parameter": "/release-renders",
                       "templates": [{"region": "us-east-1", "id": RENDERS_TEMPLATE, "kind": "renders", "arch": "arm64"}] if templates else [],
                       **changes})


class PublisherTestsWithRendersConfigured(PublisherTests):
    """Every pair publisher test again, with the renders track configured and on: no pair event may reach the
    renders publication, and nothing of the pair's may change."""

    def setUp(self):
        super().setUp()
        self.env["RENDERS_JSON"] = renders_json()
        self.assertIsNotNone(self.publisher().renders)


class RendersPublisherTests(unittest.TestCase):
    """The renders track's publication (publish.py run_renders): its own proof, store, copy, pointer, template,
    retirement and retention, and the pair's release untouched by it."""

    def setUp(self, templates=True):
        PublisherTests.setUp(self)
        self.env["BUILD_REGION"] = "us-west-2"
        self.env["RENDERS_JSON"] = renders_json(templates)
        self.build = RENDERS_PROJECT + ":00000000-0000-0000-0000-000000000009"
        self.pair_release = copy.deepcopy(self.fleet_ssm.values["/release"])
        start = datetime.datetime(2026, 10, 31, tzinfo=datetime.timezone.utc)
        build = {"id": self.build, "projectName": RENDERS_PROJECT, "buildStatus": "SUCCEEDED", "buildComplete": True,
            "resolvedSourceVersion": self.source, "startTime": start, "endTime": start + datetime.timedelta(hours=4),
            "timeoutInMinutes": 360,
            "environment": {"environmentVariables": [{"name": "SOURCE_SHA", "value": self.source}, {"name": "INPUT_SHA256", "value": self.input},
                                                     {"name": "FLEET_AMI_TRACK", "value": "renders"}]}}
        self.codebuild = CodeBuild(build)
        self.event = {"source": "aws.codebuild", "detail-type": "CodeBuild Build State Change", "account": self.env["CONTROL_ACCOUNT"],
            "region": "us-west-1", "detail": {"build-status": "SUCCEEDED", "project-name": RENDERS_PROJECT, "build-id": self.build}}
        # The live renders release: the build region's original and the release region's copy.
        self.old_original, self.old_copy = "ami-" + "a" * 17, "ami-" + "b" * 17
        self.renders_release = {"version": 1, "track": "renders", "generation": 1, "source_sha": "9" * 40,
            "build_id": RENDERS_PROJECT + ":00000000-0000-0000-0000-000000000008", "guard_sha256": self.env["GUARD_SHA256"],
            "renders_amis": {"us-west-2": {"arm64": self.old_original}, "us-east-1": {"arm64": self.old_copy}},
            "versions": {"us-east-1/" + RENDERS_TEMPLATE: 1}, "build": {"fcvm_commit": "9" * 40}, "previous": None}
        self.fleet_ssm.values["/release-renders"] = copy.deepcopy(self.renders_release)
        self.ec2.templates[RENDERS_TEMPLATE] = {"default": 1, "versions": {1: {"LaunchTemplateId": RENDERS_TEMPLATE, "VersionNumber": 1,
            "VersionDescription": "terraform", "LaunchTemplateData": {"ImageId": self.old_copy, "UserData": "renders-userdata",
                "InstanceType": "m8gd.metal-24xl", "SecurityGroupIds": ["renders-group"]}}}}
        # The candidate, built and validated in us-west-2.
        self.candidate = "ami-" + "c" * 17
        tags = {"Purpose": "fcvm-fleet", "FleetImageKind": "renders", "GuardHelperSHA256": self.env["GUARD_SHA256"],
                "SourceCommit": self.source, "InputSHA256": self.input, "PipelineBuildId": self.build, "PipelineSanitized": "true"}
        self.west.images[self.candidate] = {"ImageId": self.candidate, "Name": "fcvm-factory-" + MODULE.digest(self.build)[:24] + "-renders",
            "OwnerId": "222222222222", "Public": False, "State": "available", "Architecture": "arm64", "RootDeviceType": "ebs",
            "Tags": [{"Key": k, "Value": v} for k, v in tags.items()], "BlockDeviceMappings": [{"Ebs": {"SnapshotId": "snap-" + "c" * 17}}]}
        self.west.snapshots["snap-" + "c" * 17] = {"SnapshotId": "snap-" + "c" * 17, "OwnerId": "222222222222", "State": "completed",
            "Encrypted": True, "Tags": [{"Key": k, "Value": v} for k, v in tags.items()]}
        original_copy = self.ec2.copy_image
        def copy_image(**arguments):
            result = original_copy(**arguments)
            self.ec2.images[result["ImageId"]]["Architecture"] = self.west.images[arguments["SourceImageId"]]["Architecture"]
            return result
        self.ec2.copy_image = copy_image
        journal = {"build_id": self.build, "source_sha": self.source, "input_sha256": self.input, "request_id": self.input,
                   "deadline_unix": int(start.timestamp()) + 21600, "slots": {}, "candidates": {"renders": self.candidate}}
        for i, slot in enumerate(sorted(MODULE.RENDERS_SLOTS), 40):
            instance = "i-" + format(i, "017x")
            journal["slots"][slot] = {"instance_id": instance, "attempted": True, "terminated_seen": True}
            self.west.instances[instance] = {"InstanceId": instance, "State": {"Name": "terminated"}, "InstanceType": "m8gd.metal-24xl",
                "IamInstanceProfile": {"Arn": RENDERS_PROFILE},
                "Tags": [{"Key": "Purpose", "Value": "fcvm-fleet-ami-builder"}, {"Key": "FactoryBuild", "Value": MODULE.digest(self.build)},
                         {"Key": "FactorySlot", "Value": slot}]}
        self.main_ssm.values["/factory/renders/control"] = {"active": self.build}
        self.main_ssm.values["/factory/builds/" + MODULE.digest(self.build)] = journal
        self.main_ssm.values["/factory/renders/requests/" + self.input] = {"request_id": self.input, "input_sha256": self.input,
            "source_sha": self.source, "build_id": self.build, "priority": "normal", "status": "awaiting-publish", "track": "renders"}
        self.pair_state = self.pair_keys()
        record = {"fcvm_commit": self.source, "kitesurf_commit": "e" * 40, "bundle_sha256": "f" * 64,
                  "kernel_release": "6.18.60-fcvm-0123456789ab", "boot_params": "kvm-arm.mode=nested numa=off arm64.nv2", "hugepages": 34000}
        self.record = record
        self.stage_prefix = "runs/" + MODULE.digest(self.build) + "/store/"
        self.target_prefix = "factory/" + self.input + "/renders/store/"
        data = {name: ("renders-" + name).encode() for name in MODULE.ARCHIVES}
        hashes = {name: hashlib.sha256(value).hexdigest() for name, value in data.items()}
        data["parts"] = ("\n".join(f"part-{i:02d}" for i in range(16)) + "\n").encode()
        data["sha256.json"] = json.dumps(hashes).encode()
        objects = {}
        for i, (name, value) in enumerate(sorted(data.items())):
            sha, version = hashlib.sha256(value).hexdigest(), "renders-version-" + str(i)
            self.s3.objects[self.stage_prefix + name] = (value, {"sha256": sha}, version)
            objects[name] = {"sha256": sha, "version_id": version, "size": len(value)}
        self.manifest = {"version": 1, "track": "renders", "build_id": self.build, "source_commit": self.source, "input_sha256": self.input,
            "source_tree_sha256": "f" * 64, "guard_sha256": self.env["GUARD_SHA256"], "deadline_unix": journal["deadline_unix"],
            "store": {"bucket": "private-stage", "region": "us-east-2", "prefix": self.stage_prefix,
                      "destination": {"bucket": "runtime-assets", "region": "us-east-2", "prefix": self.target_prefix}, "objects": objects},
            "images": {"renders": {"image_id": self.candidate, "architecture": "arm64", "build": record,
                "validation": {"guard": True, "sanitized": True, "launch_path": True, "renders_host": True, "renders_host_problem_count": 0,
                               "renders_agent": True, "renders_unit": True, "kernel_release": record["kernel_release"],
                               "boot_ids": [f"00000000-0000-0000-0000-{i:012d}" for i in range(3)]}}}}
        self.update_manifest()
        # GitHub's answer for the renders source fence (the active renders source precedes this one).
        self.compare = mock.patch.object(MODULE.Publisher, "compare_sources", side_effect=lambda base, head: {
            "status": "ahead", "behind_by": 0, "base_commit": {"sha": base}, "merge_base_commit": {"sha": base}})
        self.compare.start()
        self.addCleanup(self.compare.stop)

    def pair_keys(self):
        """The factory state that is not the renders track's: its queue, its journal and its publication receipt."""
        ours = ("/renders/", "/builds/" + MODULE.digest(self.build), "/publications/" + MODULE.digest(self.build))
        return copy.deepcopy({k: v for k, v in self.main_ssm.values.items() if not any(part in k for part in ours)})

    update_manifest = PublisherTests.update_manifest
    publisher = PublisherTests.publisher

    def publish(self):
        """Run until the release-region copy is available: the first event finds it pending."""
        with self.assertRaisesRegex(MODULE.Refused, "copies are still pending: renders"):
            self.publisher().run(copy.deepcopy(self.event))
        self.ec2.available()
        return self.publisher().run(copy.deepcopy(self.event))

    def test_a_renders_build_publishes_its_own_pointer_and_template_only(self):
        pair_templates = copy.deepcopy({k: v for k, v in self.ec2.templates.items() if k != RENDERS_TEMPLATE})
        self.assertEqual(self.publish(), {"status": "promoted", "generation": 2})
        release = self.fleet_ssm.values["/release-renders"]
        copied = release["renders_amis"]["us-east-1"]["arm64"]
        self.assertEqual(self.ec2.images[copied]["SourceImageId"], self.candidate)
        self.assertEqual(release["renders_amis"], {"us-west-2": {"arm64": self.candidate}, "us-east-1": {"arm64": copied}})
        self.assertEqual((release["track"], release["generation"], release["source_sha"], release["build_id"], release["build"]),
                         ("renders", 2, self.source, self.build, self.record))
        self.assertEqual(release["previous"], {k: v for k, v in self.renders_release.items() if k not in ("previous", "build")})
        template = self.ec2.templates[RENDERS_TEMPLATE]
        self.assertEqual(release["versions"], {"us-east-1/" + RENDERS_TEMPLATE: template["default"]})
        self.assertEqual(template["versions"][template["default"]]["LaunchTemplateData"],
                         {**template["versions"][1]["LaunchTemplateData"], "ImageId": copied})
        # Nothing of the pair's: its pointer, templates and queue are as they were.
        self.assertEqual(self.fleet_ssm.values["/release"], self.pair_release)
        self.assertEqual({k: v for k, v in self.ec2.templates.items() if k != RENDERS_TEMPLATE}, pair_templates)
        self.assertEqual(self.pair_keys(), self.pair_state)
        self.assertEqual(self.main_ssm.values["/factory/renders/requests/" + self.input]["status"], "promoted")
        self.assertEqual(sorted(self.assets.copies), sorted(self.target_prefix + name for name in MODULE.STORE_FILES))
        self.assertEqual(set(self.west.tagged), {self.candidate, "snap-" + "c" * 17})
        self.assertEqual(self.ec2.tagged, [copied])
        self.assertIsNone(self.ddb.item)
        # A replay of the same event finishes idempotently.
        self.assertEqual(self.publisher().run(copy.deepcopy(self.event)), {"status": "promoted", "generation": 2})
        self.assertEqual(self.fleet_ssm.values["/release-renders"], release)

    def test_without_a_renders_template_only_the_pointer_moves(self):
        self.setUp(templates=False)
        self.assertEqual(self.publish(), {"status": "promoted", "generation": 2})
        self.assertEqual(self.fleet_ssm.values["/release-renders"]["versions"], {})
        self.assertEqual((self.ec2.created, self.ec2.selected), ([], []))

    def test_the_renders_publication_refuses_anything_but_its_own_proof(self):
        variants = ("pair-project", "pair-slots", "pair-candidates", "manifest-track", "manifest-host", "x86_64",
                    "builder-type", "agent-check", "host-problem", "kernel", "record-commit", "unvalidated-boot",
                    "control", "request-track", "image-kind", "template-default", "builder-profile")
        for variant in variants:
            with self.subTest(variant=variant):
                self.setUp()
                journal = self.main_ssm.values["/factory/builds/" + MODULE.digest(self.build)]
                image = self.manifest["images"]["renders"]
                if variant == "pair-project":
                    self.event["detail"]["build-id"] = "factory:00000000-0000-0000-0000-000000000009"
                elif variant == "pair-slots":
                    journal["slots"] = {slot: journal["slots"]["renders-build"] for slot in MODULE.SLOTS}
                elif variant == "pair-candidates":
                    journal["candidates"] = {"host": self.candidate, "tile": self.candidate}
                elif variant == "manifest-track":
                    del self.manifest["track"]
                elif variant == "manifest-host":
                    self.manifest["images"] = {"host": image}
                elif variant == "x86_64":
                    self.west.images[self.candidate]["Architecture"] = "x86_64"
                elif variant == "builder-type":
                    next(iter(i for i in self.west.instances.values() if i["InstanceType"] == "m8gd.metal-24xl"))["InstanceType"] = "g4dn.metal"
                elif variant == "agent-check":
                    image["validation"]["renders_agent"] = False
                elif variant == "host-problem":
                    image["validation"]["renders_host_problem_count"] = 1
                elif variant == "kernel":
                    image["validation"]["kernel_release"] = "6.18.60-fcvm-ba9876543210"
                elif variant == "record-commit":
                    image["build"]["fcvm_commit"] = "1" * 40
                elif variant == "unvalidated-boot":
                    image["validation"]["boot_ids"] = image["validation"]["boot_ids"][:2] * 2
                elif variant == "control":
                    self.main_ssm.values["/factory/renders/control"]["active"] = "factory-renders:00000000-0000-0000-0000-000000000007"
                elif variant == "request-track":
                    del self.main_ssm.values["/factory/renders/requests/" + self.input]["track"]
                elif variant == "image-kind":
                    next(t for t in self.west.images[self.candidate]["Tags"] if t["Key"] == "FleetImageKind")["Value"] = "host"
                elif variant == "builder-profile":
                    next(iter(self.west.instances.values()))["IamInstanceProfile"] = {"Arn": self.env["BUILDER_PROFILE"]}
                elif variant == "template-default":
                    self.ec2.templates[RENDERS_TEMPLATE]["versions"][1]["LaunchTemplateData"]["ImageId"] = "ami-" + "5" * 17
                    self.ec2.copy_state = "available"
                self.update_manifest()
                with self.assertRaises(MODULE.Refused):
                    self.publisher().run(copy.deepcopy(self.event))
                if variant == "template-default":
                    self.assertEqual(self.ec2.selected, [])
                    continue
                self.assertEqual(self.fleet_ssm.values["/release-renders"], self.renders_release)
                self.assertEqual(self.fleet_ssm.values["/release"], self.pair_release)
                self.assertEqual((self.ec2.created, self.ec2.tagged, self.west.tagged, self.assets.copies), ([], [], [], []))

    def test_an_acknowledged_pointer_write_is_the_commit_whatever_a_later_read_does(self):
        self.ec2.copy_state = "available"
        ProdPublisherTests.lose_the_reads_after(self, "/release-renders")
        with contextlib.suppress(RuntimeError):
            self.publisher().run(copy.deepcopy(self.event))
        live = self.fleet_ssm.values["/release-renders"]
        self.assertEqual(live["build_id"], self.build)
        template = self.ec2.templates[RENDERS_TEMPLATE]
        self.assertEqual(template["versions"][template["default"]]["LaunchTemplateData"]["ImageId"], live["renders_amis"]["us-east-1"]["arm64"])
        self.assertIsNone(self.ddb.item)

    def test_a_failed_renders_promotion_rolls_back_and_is_never_replayed(self):
        self.ec2.fail_select = RENDERS_TEMPLATE
        with self.assertRaisesRegex(MODULE.Refused, "copies are still pending"):
            self.publisher().run(copy.deepcopy(self.event))
        self.ec2.available()
        with self.assertRaises(MODULE.Refused):
            self.publisher().run(copy.deepcopy(self.event))
        template = self.ec2.templates[RENDERS_TEMPLATE]
        self.assertEqual(template["versions"][template["default"]]["LaunchTemplateData"]["ImageId"], self.old_copy)
        self.assertEqual(self.fleet_ssm.values["/release-renders"], self.renders_release)
        created = list(self.ec2.created)
        self.assertEqual(self.publisher().run(copy.deepcopy(self.event)), {"status": "failed", "reason": "rolled_back"})
        self.assertEqual(self.ec2.created, created)
        self.assertEqual(self.main_ssm.values["/factory/renders/requests/" + self.input]["status"], "failed")
        self.assertEqual(self.fleet_ssm.values["/release"], self.pair_release)
        self.assertIsNone(self.ddb.item)

    def host(self, instance, image, kind, template, instance_type):
        self.ec2.instances[instance] = {"InstanceId": instance, "State": {"Name": "running"}, "InstanceType": instance_type,
            "ImageId": image, "Tags": [{"Key": "Purpose", "Value": "fcvm-fleet-" + kind},
                                       {"Key": "aws:ec2launchtemplate:id", "Value": template},
                                       {"Key": "aws:ec2launchtemplate:version", "Value": "1"}]}

    def test_a_critical_renders_release_retires_old_renders_hosts_only(self):
        self.main_ssm.values["/factory/renders/requests/" + self.input]["priority"] = "critical"
        self.host("i-" + "1" * 17, self.old_copy, "renders", RENDERS_TEMPLATE, "m8gd.metal-24xl")
        self.host("i-" + "2" * 17, self.old["host"], "host", self.ids[0], "g4dn.metal")
        self.host("i-" + "3" * 17, self.old_copy, "renders", "lt-" + "8" * 17, "m8gd.metal-24xl")
        self.assertEqual(self.publish(), {"status": "promoted", "generation": 2})
        self.assertEqual(self.ec2.terminated, ["i-" + "1" * 17])
        self.assertEqual(self.ec2.instances["i-" + "2" * 17]["State"]["Name"], "running")

    def old_copy_image(self, region, image_id, kind, name, source="ami-" + "d" * 17):
        ec2 = self.ec2.peers[region]
        ec2.images[image_id] = {"ImageId": image_id, "Name": name, "OwnerId": "222222222222", "Public": False, "State": "available",
            "Architecture": "arm64" if kind == "renders" else "x86_64", "RootDeviceType": "ebs", "CreationDate": "2026-10-01T00:00:00.000Z",
            "Description": "copy of " + source + " from us-west-2", "SourceImageId": source, "SourceImageRegion": "us-west-2",
            "Tags": [{"Key": "Purpose", "Value": "fcvm-fleet"}, {"Key": "FleetImageKind", "Value": kind}]}

    def test_each_publication_retires_only_its_own_tracks_images(self):
        renders_name, pair_name = "fcvm-factory-" + "1" * 24 + "-renders", "fcvm-factory-" + "1" * 24 + "-host"
        self.old_copy_image("us-east-1", "ami-" + "e" * 17, "renders", renders_name)
        self.old_copy_image("us-east-1", "ami-" + "f" * 17, "host", pair_name, source="ami-" + "0" * 17)
        # The live renders release's copy (the template's image) is kept.
        self.old_copy_image("us-east-1", self.old_copy, "renders", "fcvm-factory-" + "2" * 24 + "-renders", source=self.old_original)
        publisher = self.publisher()
        publisher.clock = lambda: datetime.datetime(2026, 11, 20, tzinfo=datetime.timezone.utc).timestamp()
        publisher.retain_renders(self.renders_release)
        self.assertEqual(self.ec2.deregistered, ["ami-" + "e" * 17])
        self.assertIn(self.old_copy, self.ec2.images)
        # The pair's retention never takes a renders image.
        self.old_copy_image("us-east-1", "ami-" + "e" * 17, "renders", renders_name)
        self.assertFalse(publisher.retirable(self.ec2.images["ami-" + "e" * 17], "us-east-1"))
        self.assertTrue(publisher.retirable(self.ec2.images["ami-" + "f" * 17], "us-east-1"))
        self.assertFalse(publisher.retirable_renders(self.ec2.images["ami-" + "f" * 17], "us-east-1"))

    def test_the_renders_track_is_configured_apart_from_the_pairs(self):
        for variant, value in (("pair-project", {"project": "factory"}), ("pair-pointer", {"release_parameter": "/release"}),
                               ("pair-profile", {"builder_profile": self.env["BUILDER_PROFILE"]}), ("flag", {"enabled": "yes"}),
                               ("pair-template", {"templates": [{"region": "us-east-1", "id": self.ids[0], "kind": "renders", "arch": "arm64"}]}),
                               ("other-region", {"templates": [{"region": "us-west-2", "id": RENDERS_TEMPLATE, "kind": "renders", "arch": "arm64"}]}),
                               ("x86_64", {"templates": [{"region": "us-east-1", "id": RENDERS_TEMPLATE, "kind": "renders", "arch": "x86_64"}]})):
            with self.subTest(variant=variant):
                configured = json.loads(self.env["RENDERS_JSON"])
                env = {**self.env, "RENDERS_JSON": json.dumps({**configured, **value})}
                # A bad value turns the renders publication off and leaves the pair's to run.
                with mock.patch("builtins.print") as said:
                    self.assertIsNone(MODULE.Publisher(env, {}).renders)
                self.assertIn("renders track configuration is outside its fixed scope", said.call_args[0][0])

    def test_a_bad_renders_configuration_leaves_the_pair_publication_running(self):
        pair = PublisherTests()
        pair.setUp()
        self.addCleanup(pair.doCleanups)
        pair.env["RENDERS_JSON"] = "{"
        with mock.patch("builtins.print"):
            self.assertIsNone(pair.publisher().renders)
            self.assertEqual(pair.publisher().run(copy.deepcopy(pair.event)), {"status": "promoted", "generation": 1})
        self.assertEqual(pair.fleet_ssm.values["/release"]["build_id"], pair.build)

    def test_the_flag_off_refuses_a_renders_build(self):
        self.env["RENDERS_JSON"] = renders_json(enabled=False)
        self.ec2.copy_state = "available"
        with self.assertRaisesRegex(MODULE.Refused, "renders track is off"):
            self.publisher().run(copy.deepcopy(self.event))
        self.assertEqual(self.fleet_ssm.values["/release-renders"], self.renders_release)
        self.assertEqual((self.ec2.created, self.ec2.copies, self.assets.copies), ([], [], []))

    def test_the_renders_retention_keeps_what_prod_runs_and_its_previous(self):
        ids = ["ami-" + "e" * 16 + c for c in "123"]
        for i, image in enumerate(ids):
            self.old_copy_image("us-east-1", image, "renders", "fcvm-factory-" + str(i) * 24 + "-renders", source="ami-" + "d" * 16 + str(i))
        def release(n, image):
            return {"version": 1, "track": "renders", "generation": n, "renders_amis": {"us-east-1": {"arm64": image}}}
        pointer = self.env["PROD_RELEASE_PARAMETER"] + "-renders"
        good = {**release(2, ids[1]), "previous": release(1, ids[0])}
        def retain():
            publisher = self.publisher()
            publisher.clock = lambda: datetime.datetime(2026, 11, 20, tzinfo=datetime.timezone.utc).timestamp()
            publisher.retain_renders(self.renders_release)
        # A pointer that does not say what prod runs keeps every image and fails the run.
        for broken in ({**good, "previous": None}, {**good, "track": "pair"}, {**good, "renders_amis": {}}, {**good, "previous": release(1, None)},
                       {**good, "renders_amis": {"us-east-1": {"arm64": "none"}}}, {**good, "previous": {**release(1, None), "renders_amis": {}}}):
            with self.subTest(broken=broken):
                self.fleet_ssm.values[pointer] = broken
                with self.assertRaisesRegex(MODULE.Refused, "production renders"):
                    retain()
                self.assertEqual(self.ec2.deregistered, [])
        self.fleet_ssm.values[pointer] = good
        retain()
        self.assertEqual(self.ec2.deregistered, [ids[2]])
        # The first release's predecessor is the empty pointer, and the empty pointer pins nothing.
        empty = {"version": 1, "track": "renders", "generation": 0, "renders_amis": {}, "previous": None}
        self.fleet_ssm.values[pointer] = {**release(1, ids[0]), "previous": empty}
        retain()
        self.assertEqual(self.ec2.deregistered, [ids[2], ids[1]])
        self.fleet_ssm.values[pointer] = empty
        retain()
        self.assertEqual(self.ec2.deregistered, [ids[2], ids[1], ids[0]])

    def test_the_renders_retention_never_deletes_a_snapshot_another_run_marked(self):
        self.ec2.snapshots["snap-" + "4" * 17] = {"SnapshotId": "snap-" + "4" * 17, "OwnerId": "222222222222",
            "Tags": [{"Key": "FleetPublisherCopy", "Value": "true"}, {"Key": "FleetRetired", "Value": "true"}]}
        publisher = self.publisher()
        publisher.retain_renders(self.renders_release)
        self.assertEqual(self.ec2.deleted_snapshots, [])
        # The pair's run sweeps it, as it did before the renders track.
        publisher.remove_unneeded(set(), ["us-east-1"], lambda image, region: False)
        self.assertEqual(self.ec2.deleted_snapshots, ["snap-" + "4" * 17])

    def test_terraform_gives_the_renders_publication_exactly_its_resources(self):
        pipeline = (SOURCE.parents[1] / "fcvm-fleet-ami-pipeline.tf").read_text()
        def block(kind, name):
            return re.search(r'^' + kind + r' "' + name + r'" \{\n.*?^\}', pipeline, re.S | re.M).group()
        bundle = block("data", "archive_file\" \"fcvm_ami_publish")
        for line in ("RENDERS_JSON = jsonencode({", "project           = local.fcvm_ami_renders_project",
                     "enabled           = var.fcvm_ami_renders_track_enabled",
                     "builder_profile   = aws_iam_instance_profile.fcvm_ami_renders_builder.arn",
                     "release_parameter = aws_ssm_parameter.fcvm_ami_renders_release.name",
                     "templates         = local.fcvm_ami_renders_templates"):
            self.assertIn(line, bundle)
        fleet = block("resource", "aws_iam_role_policy\" \"fcvm_ami_publish_fleet")
        self.assertIn('{ Sid = "RendersRelease", Effect = "Allow", Action = ["ssm:GetParameter", "ssm:PutParameter"], '
                      'Resource = aws_ssm_parameter.fcvm_ami_renders_release.arn }', fleet)
        templates = re.split(r'Sid\s*= "RendersTemplates"', fleet, maxsplit=1)[1].split("},\n", 1)[0]
        self.assertIn("local.fcvm_ami_renders_templates", templates)
        self.assertIn('launch-template/none"]', templates)
        retire = re.split(r'Sid\s*= "RetireOldRendersHosts"', fleet, maxsplit=1)[1].split("} },\n", 1)[0]
        # Staging's hosts only. The tag is the one its templates and its coordinator put on every launch (modules/fcvm-fleet-region,
        # Fleet = var.fleet; --fleet-name), and which the stack's scope policy requires of a launch.
        self.assertIn('"ec2:ResourceTag/Fleet" = local.fcvm_fleet_stage.fleet', retire)
        fleet_tf = (Path(MODULE.__file__).parents[1] / "fcvm-fleet.tf").read_text()
        self.assertRegex(fleet_tf, r'stage = \{\n\s+fleet\s+= "stage"')
        self.assertIn('["--fleet-name", local.fcvm_fleet_stage.fleet]', fleet_tf)
        self.assertRegex(fleet_tf.split('module "fcvm_fleet_east1" {', 1)[1], r"^\s+fleet\s+= local\.fcvm_fleet_stage\.fleet\n")
        module_tf = (Path(MODULE.__file__).parents[1] / "modules/fcvm-fleet-region/main.tf").read_text()
        for purpose in ("renders", "starts"):
            self.assertIn('Purpose = "fcvm-fleet-%s", Fleet = var.fleet }' % purpose, module_tf)
        for condition in ('"ec2:ResourceTag/Purpose" = ["fcvm-fleet-renders", "fcvm-fleet-starts"]',
                          '"ec2:InstanceType" = [local.fcvm_ami_renders_type, local.fcvm_fleet_starts_type]',
                          '"aws:RequestedRegion" = local.fcvm_ami_region'):
            self.assertIn(condition, retire)
        # The pair's retirement statement is the pair's alone.
        self.assertIn('"ec2:ResourceTag/Purpose" = ["fcvm-fleet-host", "fcvm-fleet-tile"], "ec2:InstanceType" = ["g4dn.metal", "g4dn.xlarge"]', fleet)
        control = block("resource", "aws_iam_role_policy\" \"fcvm_ami_publish")
        self.assertIn('{ Sid = "RendersProjectBuilds", Effect = "Allow", Action = "codebuild:BatchGetBuilds", '
                      'Resource = aws_codebuild_project.fcvm_ami_renders.arn }', control)
        self.assertIn('parameter${local.fcvm_ami_state_prefix}/renders/requests/*" }', control)
        rule = block("resource", "aws_cloudwatch_event_rule\" \"fcvm_ami_renders_success")
        self.assertIn('"project-name" = [local.fcvm_ami_renders_project]', rule)
        self.assertIn('"build-status" = ["SUCCEEDED"]', rule)
        self.assertIn("arn  = aws_lambda_function.fcvm_ami_publish.arn", block("resource", "aws_cloudwatch_event_target\" \"fcvm_ami_renders_success"))
        self.assertIn("source_arn    = aws_cloudwatch_event_rule.fcvm_ami_renders_success.arn",
                      block("resource", "aws_lambda_permission\" \"fcvm_ami_renders_success"))
        # The pair's rule still matches the pair's project only.
        self.assertIn('"project-name" = [local.fcvm_ami_project]', block("resource", "aws_cloudwatch_event_rule\" \"fcvm_ami_success"))


STARTS_TEMPLATE = "lt-" + "7" * 17


class StartsPublisherTests(unittest.TestCase):
    """The renders image's second template, the Starts host's: the renders publication moves both in one transaction,
    only for an image whose Starts role passed its proof, and a critical release retires both classes' old hosts."""

    def setUp(self):
        RendersPublisherTests.setUp(self)
        configured = json.loads(self.env["RENDERS_JSON"])
        configured["templates"].append({"region": "us-east-1", "id": STARTS_TEMPLATE, "kind": "starts", "arch": "arm64"})
        self.env["RENDERS_JSON"] = json.dumps(configured)
        self.ec2.templates[STARTS_TEMPLATE] = {"default": 1, "versions": {1: {"LaunchTemplateId": STARTS_TEMPLATE, "VersionNumber": 1,
            "VersionDescription": "terraform", "LaunchTemplateData": {"ImageId": self.old_copy, "UserData": "starts-userdata",
                "InstanceType": "c9gd.metal-48xl", "SecurityGroupIds": ["starts-group"]}}}}
        self.manifest["images"]["renders"]["validation"]["starts_unit"] = True
        self.update_manifest()

    pair_keys, publish, host = RendersPublisherTests.pair_keys, RendersPublisherTests.publish, RendersPublisherTests.host
    update_manifest, publisher = PublisherTests.update_manifest, PublisherTests.publisher

    def image_of(self, template):
        template = self.ec2.templates[template]
        return template["versions"][template["default"]]["LaunchTemplateData"]["ImageId"]

    def test_a_renders_release_moves_both_templates_together(self):
        self.assertEqual(self.publish(), {"status": "promoted", "generation": 2})
        release = self.fleet_ssm.values["/release-renders"]
        copied = release["renders_amis"]["us-east-1"]["arm64"]
        self.assertNotEqual(copied, self.old_copy)
        for template in (RENDERS_TEMPLATE, STARTS_TEMPLATE):
            entry = self.ec2.templates[template]
            self.assertEqual(entry["versions"][entry["default"]]["LaunchTemplateData"],
                             {**entry["versions"][1]["LaunchTemplateData"], "ImageId": copied})
            self.assertEqual(release["versions"]["us-east-1/" + template], entry["default"])
        self.assertEqual(self.fleet_ssm.values["/release"], self.pair_release)

    def test_either_template_failing_puts_both_back(self):
        for failing in (RENDERS_TEMPLATE, STARTS_TEMPLATE):
            with self.subTest(failing=failing):
                self.setUp()
                self.ec2.fail_select = failing
                with self.assertRaisesRegex(MODULE.Refused, "copies are still pending"):
                    self.publisher().run(copy.deepcopy(self.event))
                self.ec2.available()
                with self.assertRaises(MODULE.Refused):
                    self.publisher().run(copy.deepcopy(self.event))
                self.assertEqual([self.image_of(t) for t in (RENDERS_TEMPLATE, STARTS_TEMPLATE)], [self.old_copy] * 2)
                self.assertEqual(self.fleet_ssm.values["/release-renders"], self.renders_release)

    def test_an_image_without_the_starts_proof_moves_neither_template(self):
        for value in (None, False):
            with self.subTest(value=value):
                self.setUp()
                self.manifest["images"]["renders"]["validation"]["starts_unit"] = value
                self.update_manifest()
                with self.assertRaisesRegex(MODULE.Refused, "Starts"):
                    self.publisher().run(copy.deepcopy(self.event))
                self.assertEqual((self.ec2.created, self.ec2.copies), ([], []))
                self.assertEqual(self.fleet_ssm.values["/release-renders"], self.renders_release)

    def test_a_critical_release_retires_both_classes_old_hosts_and_no_mismatch(self):
        self.main_ssm.values["/factory/renders/requests/" + self.input]["priority"] = "critical"
        old = [("1", "renders", RENDERS_TEMPLATE, "m8gd.metal-24xl"), ("2", "starts", STARTS_TEMPLATE, "c9gd.metal-48xl")]
        # A template's instance of the other class's type or Purpose is neither class's host.
        others = [("3", "starts", RENDERS_TEMPLATE, "c9gd.metal-48xl"), ("4", "starts", STARTS_TEMPLATE, "m8gd.metal-24xl"),
                  ("5", "renders", STARTS_TEMPLATE, "c9gd.metal-48xl"), ("6", "starts", "lt-" + "8" * 17, "c9gd.metal-48xl")]
        for digit, kind, template, instance_type in old + others:
            self.host("i-" + digit * 17, self.old_copy, kind, template, instance_type)
        self.assertEqual(self.publish(), {"status": "promoted", "generation": 2})
        self.assertEqual(sorted(self.ec2.terminated), ["i-" + "1" * 17, "i-" + "2" * 17])

    def test_each_class_is_the_one_terraform_launches(self):
        fleet = (SOURCE.parents[1] / "fcvm-fleet.tf").read_text()
        for kind, (purpose, instance_type) in MODULE.RENDERS_CLASSES.items():
            self.assertRegex(fleet, r'\n  fcvm_fleet_%s_type\s+= "%s"\n' % (kind, re.escape(instance_type)))
            self.assertRegex(fleet, r'\n  fcvm_fleet_%s_purposes\s+= [^\n]*\["%s"\]' % (kind, purpose))

    def test_only_one_template_of_each_kind_is_accepted(self):
        renders, starts = json.loads(self.env["RENDERS_JSON"])["templates"]
        for variant, templates in (("two-starts", [renders, starts, {**starts, "id": "lt-" + "6" * 17}]),
                                   ("same-id", [renders, {**starts, "id": renders["id"]}]), ("starts-alone", [starts]),
                                   ("other-region", [renders, {**starts, "region": "us-west-2"}]),
                                   ("pair-kind", [renders, {**starts, "kind": "host"}])):
            with self.subTest(variant=variant), mock.patch("builtins.print"):
                env = {**self.env, "RENDERS_JSON": json.dumps({**json.loads(self.env["RENDERS_JSON"]), "templates": templates})}
                self.assertIsNone(MODULE.Publisher(env, {}).renders)


class CloudWatch:
    def __init__(self):
        self.power = [0.0] * 5
        self.status = "Complete"

    def get_metric_data(self, MetricDataQueries, StartTime, EndTime, ScanBy):
        stat = MetricDataQueries[0]["MetricStat"]
        assert stat["Metric"] == {"Namespace": "FCVM/Fleet", "MetricName": "Power",
                                  "Dimensions": [{"Name": "Fleet", "Value": "prod"}]}
        assert stat["Stat"] == "Maximum" and 300 <= (EndTime - StartTime).total_seconds() < 360
        stamps = [StartTime + datetime.timedelta(minutes=i) for i in range(len(self.power))]
        return {"MetricDataResults": [{"Id": "power", "StatusCode": self.status,
                                       "Values": list(self.power), "Timestamps": stamps}]}


class ProdPublisherTests(unittest.TestCase):
    """promote-prod and rollback-prod: gate-verified receipts only, prod's templates only, asleep only."""

    GUARD = "c" * 64

    def setUp(self):
        network = mock.patch.object(http.client, "HTTPSConnection", side_effect=AssertionError("offline fixture forbids network"))
        network.start()
        self.addCleanup(network.stop)
        self.stage_ids = ["lt-" + format(i, "017x") for i in range(1, 5)]
        self.prod_ids = ["lt-" + format(i, "017x") for i in range(0xa1, 0xa5)]
        self.templates = [{"region": "us-east-1", "id": name, "kind": "host" if i == 0 else "tile", "arch": "x86_64"}
                          for i, name in enumerate(self.prod_ids)]
        self.env = {"TEMPLATES_JSON": json.dumps(self.templates), "CONTROL_REGION": "us-west-1",
                    "COMPUTE_REGION": "us-east-1", "FLEET_ACCOUNT": "222222222222", "STATE_PREFIX": "/prod-journal",
                    "RELEASE_PARAMETER": "/prod/release", "STAGE_RELEASE_PARAMETER": "/release",
                    "GATE_PARAMETER": "/factory/gate", "GUARD_SHA256": self.GUARD, "LOCK_ID": "exact-backend/key",
                    "LOCK_TABLE": "locks", "COPY_REGIONS": "", "BUILD_REGION": "us-west-2",
                    "METRICS_REGION": "us-east-2", "METRIC_FLEET": "prod"}
        self.main_ssm, self.fleet_ssm, self.ddb, self.ec2, self.cloudwatch = SSM(), SSM(), DDB(), EC2(), CloudWatch()
        self.old = {"host": "ami-" + "1" * 17, "tile": "ami-" + "2" * 17}
        self.new = {"host": "ami-" + "3" * 17, "tile": "ami-" + "4" * 17}
        for kind in ("host", "tile"):
            for image in (self.old[kind], self.new[kind]):
                self.ec2.images[image] = {"ImageId": image, "OwnerId": "222222222222", "Public": False, "State": "available",
                    "Architecture": "x86_64", "RootDeviceType": "ebs", "Tags": [{"Key": k, "Value": v} for k, v in {
                        "Purpose": "fcvm-fleet", "FleetImageKind": kind, "FleetImageValidated": "true",
                        "GuardHelperSHA256": self.GUARD}.items()]}
        for ids in (self.stage_ids, self.prod_ids):
            for i, name in enumerate(ids):
                kind = "host" if i == 0 else "tile"
                self.ec2.templates[name] = {"default": 1, "versions": {1: {"LaunchTemplateId": name, "VersionNumber": 1,
                    "VersionDescription": "terraform", "LaunchTemplateData": {"ImageId": self.old[kind],
                        "UserData": "prod" if ids is self.prod_ids else "stage", "SecurityGroupIds": ["known-group"]}}}}
        def release(generation, build_id, images, previous=None):
            return {"version": 1, "generation": generation, "source_sha": "9" * 40, "build_id": build_id,
                    "guard_sha256": self.GUARD, "host_amis": {"us-east-1": {"x86_64": images["host"]}},
                    "tile_amis": {"us-east-1": {"x86_64": images["tile"]}}, "versions": {}, "previous": previous}
        self.prod_before = release(11, "factory:old", self.old)
        self.fleet_ssm.values["/prod/release"] = copy.deepcopy(self.prod_before)
        self.fleet_ssm.values["/release"] = release(12, "factory:new", self.new,
                                                    {k: v for k, v in self.prod_before.items() if k != "previous"})
        self.receipt = {"generation": 12, "build_id": "factory:new"}
        self.main_ssm.values["/factory/gate"] = dict(self.receipt)

    def publisher(self):
        clients = {("ssm", False, "us-west-1"): self.main_ssm, ("ssm", True, "us-east-1"): self.fleet_ssm,
                   ("dynamodb", False, "us-west-1"): self.ddb, ("ec2", True, "us-east-1"): self.ec2,
                   ("cloudwatch", True, "us-east-2"): self.cloudwatch}
        publisher = MODULE.ProdPublisher(self.env, sleep=lambda _: None)
        regions = {("ec2", True): "us-east-1", ("ssm", True): "us-east-1", ("ssm", False): "us-west-1",
                   ("dynamodb", False): "us-west-1"}
        publisher.client = lambda service, fleet=False, region=None: clients[(service, fleet, region or regions[(service, fleet)])]
        return publisher

    def promote(self, receipt=None):
        return self.publisher().prod_event({"action": "promote-prod", "receipt": receipt or self.receipt})

    def defaults(self, ids):
        return [self.ec2.templates[name]["versions"][self.ec2.templates[name]["default"]]["LaunchTemplateData"]["ImageId"]
                for name in ids]

    def test_a_verified_receipt_moves_only_prods_templates_and_pointer(self):
        self.assertEqual(self.promote(), {"status": "promoted", **self.receipt})
        self.assertEqual(self.defaults(self.prod_ids), [self.new["host"]] + [self.new["tile"]] * 3)
        self.assertEqual(self.defaults(self.stage_ids), [self.old["host"]] + [self.old["tile"]] * 3)
        self.assertEqual({name for name, _, _ in self.ec2.created}, set(self.prod_ids))
        prod = self.fleet_ssm.values["/prod/release"]
        stage = self.fleet_ssm.values["/release"]
        self.assertEqual({k: v for k, v in prod.items() if k not in ("versions", "previous")},
                         {k: v for k, v in stage.items() if k not in ("versions", "previous")})
        self.assertEqual(prod["previous"], {k: v for k, v in self.prod_before.items() if k != "previous"})
        self.assertEqual(prod["versions"], {"us-east-1/" + name: 2 for name in self.prod_ids})
        for name in self.prod_ids:
            versions = self.ec2.templates[name]["versions"]
            self.assertEqual({k: v for k, v in versions[2]["LaunchTemplateData"].items() if k != "ImageId"},
                             {k: v for k, v in versions[1]["LaunchTemplateData"].items() if k != "ImageId"})
        self.assertIsNone(self.ddb.item)
        self.assertEqual(self.promote(), {"status": "unchanged", **self.receipt})
        self.assertEqual(len(self.ec2.created), 4)

    def test_a_held_terraform_lock_answers_busy_and_changes_nothing(self):
        # 2026-11-23 09:46:47 UTC: promote-prod failed in 219 ms while the backend lock was held, and the promotion
        # rolled back. A held lock is busy (ejc3/fcvm prod_release.py asks again), not a failed release.
        self.ddb.item = {"LockID": {"S": "exact-backend/key"}, "Info": {"S": "terraform-owner"}}
        for action in ("promote-prod", "rollback-prod"):
            with self.subTest(action=action):
                with self.assertRaises(MODULE.Busy):
                    self.publisher().prod_event({"action": action, "receipt": self.receipt})
                self.assertEqual(self.ddb.item["Info"]["S"], "terraform-owner")
                self.assertEqual((self.ec2.created, self.fleet_ssm.values["/prod/release"]), ([], self.prod_before))
        class Held:
            def prod_event(self, event):
                raise MODULE.Busy("held")
        with mock.patch.object(MODULE, "ProdPublisher", Held):
            self.assertEqual(MODULE.prod_handler({"action": "promote-prod", "receipt": self.receipt}, None), {"status": "busy"})
        # Any other failure is still a failed release, naming the exception class (and AWS operation/code) without details.
        class Broken:
            def prod_event(self, event):
                raise KeyError("secret-request-detail")
        with mock.patch.object(MODULE, "ProdPublisher", Broken), self.assertRaises(RuntimeError) as raised:
            MODULE.prod_handler({"action": "promote-prod", "receipt": self.receipt}, None)
        self.assertEqual(str(raised.exception),
                         "prod image release failed (KeyError); inspect the bounded publication journal")
        self.assertNotIn("secret-request-detail", str(raised.exception))

        class FakeClientError(Exception):
            def __init__(self, code, message, operation_name):
                super().__init__(message)
                self.response = {"Error": {"Code": code, "Message": message}}
                self.operation_name = operation_name

        class AwsBroken:
            def prod_event(self, event):
                raise FakeClientError("Throttling", "account 123456789012 rate exceeded", "GetMetricData")
            def gate(self, event):
                raise FakeClientError("AccessDeniedException", "arn:aws:iam::123456789012:role/secret", "PutParameter")
            def run(self, event):
                raise FakeClientError("InternalError", "internal secret", "ModifyLaunchTemplate")

        with mock.patch.object(MODULE, "ProdPublisher", AwsBroken), self.assertRaises(RuntimeError) as raised:
            MODULE.prod_handler({"action": "promote-prod", "receipt": self.receipt}, None)
        self.assertEqual(
            str(raised.exception),
            "prod image release failed (FakeClientError: GetMetricData: Throttling); inspect the bounded publication journal",
        )
        self.assertNotIn("123456789012", str(raised.exception))
        self.assertNotIn("rate exceeded", str(raised.exception))

        with mock.patch.object(MODULE, "Publisher", AwsBroken), self.assertRaises(RuntimeError) as raised:
            MODULE.gate_handler({"action": "status"}, None)
        self.assertEqual(
            str(raised.exception),
            "release gate failed (FakeClientError: PutParameter: AccessDeniedException); inspect the bounded publication journal",
        )
        self.assertNotIn("123456789012", str(raised.exception))

        with mock.patch.object(MODULE, "Publisher", AwsBroken), self.assertRaises(RuntimeError) as raised:
            MODULE.lambda_handler({"action": "publish"}, None)
        self.assertEqual(
            str(raised.exception),
            "validated image publication failed (FakeClientError: ModifyLaunchTemplate: InternalError); inspect the bounded publication journal",
        )
        self.assertNotIn("internal secret", str(raised.exception))

        # Unsafe/non-token characters in code or operation are dropped rather than echoed.
        bad = FakeClientError("Bad Code With Spaces", "secret", "Op/With/Slash")
        self.assertEqual(MODULE.safe_failure_detail(bad), "FakeClientError")

    def test_an_orphaned_publisher_lock_is_refused_for_an_administrator_not_busy(self):
        # publication_lock keeps its lock when recovery fails, and a timeout or a lost put_item response leaves one too.
        # No running function can hold a publisher's lock past Lambda's 900 s limit, so asking again would never clear
        # it: refuse, naming the reconciliation. A younger one may be a running publication: busy.
        def held(who, age, created=None):
            stamp = datetime.datetime.fromtimestamp(time.time() - age, datetime.timezone.utc).isoformat()
            info = json.dumps({"ID": "x", "Who": who, "Created": stamp if created is None else created})
            self.ddb.item = {"LockID": {"S": "exact-backend/key"}, "Info": {"S": info}}
            return info
        cases = [("orphaned publication", "fcvm-image-publisher", 961, None, MODULE.Refused),
                 ("running publication", "fcvm-image-publisher", 300, None, MODULE.Busy),
                 ("unreadable publisher time", "fcvm-image-publisher", 0, "yesterday", MODULE.Refused),
                 ("publisher time without a zone", "fcvm-image-publisher", 0, "2026-11-24T07:00:00", MODULE.Refused),
                 ("a long Terraform apply", "ubuntu@ip-10-0-1-72", 7200, None, MODULE.Busy),
                 ("the coordinator release", "fleet-prod-ci", 7200, None, MODULE.Busy)]
        for name, who, age, created, expected in cases:
            for action in ("promote-prod", "rollback-prod"):
                with self.subTest(name=name, action=action):
                    info = held(who, age, created)
                    with self.assertRaises(expected) as raised:
                        self.publisher().prod_event({"action": action, "receipt": self.receipt})
                    self.assertIs(type(raised.exception), expected)
                    if expected is MODULE.Refused:
                        self.assertIn("administrator reconciliation", str(raised.exception))
                    self.assertEqual(self.ddb.item["Info"]["S"], info)
                    self.assertEqual((self.ec2.created, self.fleet_ssm.values["/prod/release"]), ([], self.prod_before))
        self.assertEqual(MODULE.ORPHANED_PUBLISHER_LOCK_SECONDS, 960)
        # The handler answers an orphaned lock as refused, with the reason.
        held("fcvm-image-publisher", 3600)
        publisher = self.publisher()
        with mock.patch.object(MODULE, "ProdPublisher", lambda: publisher):
            answer = MODULE.prod_handler({"action": "promote-prod", "receipt": self.receipt}, None)
        self.assertEqual(answer["status"], "refused")
        self.assertIn("administrator reconciliation", answer["reason"])

    def test_a_lock_released_before_its_holder_is_read_is_busy_and_a_failed_read_is_a_failure(self):
        class Vanishing(DDB):
            def put_item(self, **kwargs):
                self.item = None  # the holder released it between the put and the read
                raise ConditionalCheckFailed("locked")
        self.ddb = Vanishing()
        with self.assertRaises(MODULE.Busy):
            self.publisher().prod_event({"action": "promote-prod", "receipt": self.receipt})
        self.ddb = DDB()
        self.ddb.item = {"LockID": {"S": "exact-backend/key"}, "Info": {"S": "terraform-owner"}}
        self.ddb.get_error = RuntimeError("throttled")
        publisher = self.publisher()
        with mock.patch.object(MODULE, "ProdPublisher", lambda: publisher), \
                self.assertRaisesRegex(RuntimeError, "prod image release failed"):
            MODULE.prod_handler({"action": "promote-prod", "receipt": self.receipt}, None)
        self.assertEqual(self.ec2.created, [])

    def test_only_the_gate_verified_receipt_that_staging_runs_is_promoted(self):
        cases = {"unverified": lambda: self.main_ssm.values.__setitem__("/factory/gate", {"generation": 11, "build_id": "factory:old"}),
                 "staging moved on": lambda: self.fleet_ssm.values["/release"].update(generation=13, build_id="factory:newer"),
                 "another receipt": lambda: None}
        for name, change in cases.items():
            with self.subTest(case=name):
                self.setUp()
                change()
                receipt = {"generation": 12, "build_id": "factory:other"} if name == "another receipt" else None
                self.assertEqual(self.promote(receipt)["status"], "refused")
                self.assertEqual((self.ec2.created, self.fleet_ssm.values["/prod/release"]), ([], self.prod_before))
                self.assertIsNone(self.ddb.item)

    def test_prod_awake_or_unobserved_holds_without_any_change(self):
        def running():
            self.ec2.instances["i-" + "a" * 17] = {"InstanceId": "i-" + "a" * 17, "ImageId": self.old["tile"],
                "State": {"Name": "running"}, "Tags": [{"Key": "aws:ec2launchtemplate:id", "Value": self.prod_ids[1]}]}
        cases = {"awake": (lambda: setattr(self.cloudwatch, "power", [0.0, 2.0]), "awake"),
                 "waking": (lambda: setattr(self.cloudwatch, "power", [1.0]), "awake"),
                 "no data": (lambda: setattr(self.cloudwatch, "power", []), "no-power-data"),
                 "partial": (lambda: setattr(self.cloudwatch, "status", "PartialData"), "no-power-data"),
                 "a prod instance runs": (running, "instances-running")}
        for name, (change, reason) in cases.items():
            with self.subTest(case=name):
                self.setUp()
                change()
                self.assertEqual(self.promote(), {"status": "held", "reason": reason})
                self.assertEqual((self.ec2.created, self.fleet_ssm.values["/prod/release"]), ([], self.prod_before))
                self.assertNotIn("/prod-journal", "".join(self.main_ssm.values))

    def test_a_staging_instance_does_not_hold_prod(self):
        self.ec2.instances["i-" + "b" * 17] = {"InstanceId": "i-" + "b" * 17, "ImageId": self.old["host"],
            "State": {"Name": "running"}, "Tags": [{"Key": "aws:ec2launchtemplate:id", "Value": self.stage_ids[0]}]}
        self.assertEqual(self.promote()["status"], "promoted")

    def test_prod_waking_during_the_publication_rolls_it_back_and_a_retry_is_a_new_attempt(self):
        real = self.ec2.modify_launch_template
        def wakes(**kwargs):
            real(**kwargs)
            self.cloudwatch.power = [1.0]
        self.ec2.modify_launch_template = wakes
        with self.assertRaisesRegex(MODULE.Refused, "woke"):
            self.promote()
        self.assertEqual(self.defaults(self.prod_ids), [self.old["host"]] + [self.old["tile"]] * 3)
        self.assertEqual(self.fleet_ssm.values["/prod/release"], self.prod_before)
        self.assertIsNone(self.ddb.item)
        self.ec2.modify_launch_template = real
        self.cloudwatch.power = [0.0] * 5
        self.assertEqual(self.promote()["status"], "promoted")
        self.assertEqual(self.defaults(self.prod_ids), [self.new["host"]] + [self.new["tile"]] * 3)

    def test_an_image_that_is_not_validated_is_refused(self):
        tags = self.ec2.images[self.new["host"]]["Tags"]
        next(t for t in tags if t["Key"] == "FleetImageValidated")["Value"] = "false"
        with self.assertRaisesRegex(MODULE.Refused, "validated"):
            self.promote()
        self.assertEqual((self.ec2.created, self.fleet_ssm.values["/prod/release"]), ([], self.prod_before))

    def test_rollback_returns_prod_to_its_previous_release_once(self):
        self.assertEqual(self.promote()["status"], "promoted")
        rollback = {"action": "rollback-prod", "receipt": self.receipt}
        self.cloudwatch.power = [2.0]
        self.assertEqual(self.publisher().prod_event(rollback), {"status": "held", "reason": "awake"})
        self.cloudwatch.power = [0.0] * 5
        self.assertEqual(self.publisher().prod_event(rollback),
                         {"status": "rolled_back", "generation": 11, "build_id": "factory:old"})
        self.assertEqual(self.defaults(self.prod_ids), [self.old["host"]] + [self.old["tile"]] * 3)
        prod = self.fleet_ssm.values["/prod/release"]
        self.assertEqual(self.publisher().gate_receipt(prod["previous"]), self.receipt)
        created = list(self.ec2.created)
        self.assertEqual(self.publisher().prod_event(rollback), {"status": "unchanged", "generation": 11, "build_id": "factory:old"})
        self.assertEqual(self.ec2.created, created)
        with self.assertRaises(MODULE.Refused):
            self.publisher().prod_event({"action": "rollback-prod", "receipt": {"generation": 5, "build_id": "x"}})

    def test_status_reports_both_receipts_and_whether_prod_sleeps(self):
        self.assertEqual(self.publisher().prod_event({"action": "prod-status"}), {
            "status": "ok", "stage": self.receipt, "verified": self.receipt, "stage_verified": True,
            "verified_at": int(datetime.datetime(2026, 11, 19, tzinfo=datetime.timezone.utc).timestamp()),
            "prod": {"generation": 11, "build_id": "factory:old"}, "asleep": True, "reason": None})

    def lose_the_reads_after(self, pointer):
        """The pointer's write is acknowledged, and the read after it gets no answer."""
        put, get, lost = self.fleet_ssm.put_parameter, self.fleet_ssm.get_parameter, []
        def written(**kwargs):
            answer = put(**kwargs)
            if kwargs["Name"] == pointer:
                lost.append(True)
            return answer
        def read(**kwargs):
            if lost and kwargs["Name"] == pointer:
                lost.clear()
                raise RuntimeError("no answer")
            return get(**kwargs)
        self.fleet_ssm.put_parameter, self.fleet_ssm.get_parameter = written, read

    def test_an_acknowledged_pointer_write_is_the_commit_whatever_a_later_read_does(self):
        # The templates went back to the old images while the pointer kept the new release, and the next promotion
        # answered "unchanged".
        self.lose_the_reads_after("/prod/release")
        self.assertEqual(self.promote(), {"status": "promoted", **self.receipt})
        self.assertEqual(self.defaults(self.prod_ids), [self.new["host"]] + [self.new["tile"]] * 3)
        self.assertEqual(self.fleet_ssm.values["/prod/release"]["generation"], 12)
        self.assertIsNone(self.ddb.item)

    def test_unchanged_means_that_every_template_is_on_the_release_too(self):
        rollback = {"action": "rollback-prod", "receipt": self.receipt}
        self.assertEqual(self.promote()["status"], "promoted")
        for action in (lambda: self.promote(), lambda: self.publisher().prod_event(rollback)):
            self.assertIn(action()["status"], ("unchanged", "rolled_back"))
            drifted = self.ec2.templates[self.prod_ids[2]]
            data = drifted["versions"][drifted["default"]]["LaunchTemplateData"]
            image, data["ImageId"] = data["ImageId"], "ami-" + "9" * 17
            with self.assertRaisesRegex(MODULE.Refused, "disagree"):
                action()
            data["ImageId"] = image
            self.assertEqual(action()["status"], "unchanged")

    def test_repeated_promotions_and_rollbacks_get_fresh_journals(self):
        rollback = {"action": "rollback-prod", "receipt": self.receipt}
        for _ in range(3):
            self.assertEqual(self.promote()["status"], "promoted")
            self.assertEqual(self.promote()["status"], "unchanged")
            self.assertEqual(self.publisher().prod_event(rollback)["status"], "rolled_back")
            self.assertEqual(self.publisher().prod_event(rollback)["status"], "unchanged")
        self.assertEqual(len(self.ec2.created), 6 * len(self.prod_ids))

    def test_one_zero_power_sample_is_insufficient_for_asleep(self):
        self.cloudwatch.power = [0.0]
        self.assertEqual(self.promote(), {"status": "held", "reason": "no-power-data"})
        self.assertFalse(self.ec2.created)

    def test_the_prod_function_never_reads_the_staging_bundle(self):
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            bundle = Path(tmp) / "publisher-config.json"
            staging = [{**t, "id": name} for t, name in zip(self.templates, self.stage_ids)]
            bundle.write_text(json.dumps({"TEMPLATES_JSON": json.dumps(staging)}))
            with mock.patch.object(MODULE, "BUNDLED_CONFIG", str(bundle)):
                with self.assertRaises(MODULE.Refused):
                    MODULE.Publisher(self.env)  # the staging class would read it and refuse the overlap
                publisher = MODULE.ProdPublisher(self.env)
        self.assertEqual([t["id"] for t in publisher.templates], self.prod_ids)
        with self.assertRaises(MODULE.Refused):
            self.publisher().prod_event({"action": "promote-prod", "receipt": self.receipt, "images": self.old})


class ProdRendersPublisherTests(unittest.TestCase):
    """renders-status, promote-renders and rollback-renders: the release staging runs on every host, prod's renders
    templates only, asleep only, and an empty pointer until the first promotion."""

    GUARD = ProdPublisherTests.GUARD
    KINDS = ("renders", "starts")

    def setUp(self):
        ProdPublisherTests.setUp(self)
        self.stage_ids = ["lt-" + format(i, "017x") for i in (0x11, 0x12)]
        self.pair_ids, self.prod_ids = self.prod_ids, ["lt-" + format(i, "017x") for i in (0xb1, 0xb2)]
        self.images = {n: "ami-" + format(n, "017x") for n in (5, 6, 7)}
        for n, image in self.images.items():
            self.ec2.images[image] = {"ImageId": image, "OwnerId": "222222222222", "Public": False, "State": "available",
                "Architecture": "arm64", "RootDeviceType": "ebs", "Tags": [{"Key": k, "Value": v} for k, v in {
                    "Purpose": "fcvm-fleet", "FleetImageKind": "renders", "FleetImageValidated": "true",
                    "GuardHelperSHA256": self.GUARD}.items()]}
        self.stage(6, 5)
        self.empty = {"version": 1, "track": "renders", "generation": 0, "source_sha": "", "build_id": "", "guard_sha256": self.GUARD,
                      "renders_amis": {}, "versions": {}, "build": None, "previous": None}
        self.with_classes(5, self.empty)
        self.pair_before = copy.deepcopy(self.fleet_ssm.values["/prod/release"])

    def release(self, n, previous=None):
        return {"version": 1, "track": "renders", "generation": n, "source_sha": format(n, "040x"), "build_id": f"renders:{n}",
                "guard_sha256": self.GUARD, "renders_amis": {"us-west-2": {"arm64": "ami-" + "e" * 16 + str(n)}, "us-east-1": {"arm64": self.images[n]}},
                "versions": {}, "build": {"fcvm_commit": format(n, "040x"), "boot_params": "kvm-arm.mode=nested arm64.nv2"}, "previous": previous}

    def stage(self, n, before):
        """Staging released n, and its templates and hosts are on it."""
        self.fleet_ssm.values["/release-renders"] = self.release(n, {k: v for k, v in self.release(before).items() if k not in ("previous", "build")})
        for name in self.stage_ids:
            self.template(name, self.images[n], "stage")

    def template(self, name, image, owner):
        self.ec2.templates[name] = {"default": 1, "versions": {1: {"LaunchTemplateId": name, "VersionNumber": 1,
            "VersionDescription": "terraform", "LaunchTemplateData": {"ImageId": image, "UserData": owner, "SecurityGroupIds": ["known-group"]}}}}

    def with_classes(self, n, previous):
        """Prod runs n, with a template of each class."""
        self.prod_before = self.release(n, previous)
        self.fleet_ssm.values["/prod/release-renders"] = copy.deepcopy(self.prod_before)
        for name in self.prod_ids:
            self.template(name, self.images[n], "prod")
        self.env["RENDERS_TEMPLATES_JSON"] = json.dumps([{"region": "us-east-1", "id": name, "kind": kind, "arch": "arm64"}
                                                         for name, kind in zip(self.prod_ids, self.KINDS)])

    def without_classes(self):
        self.prod_before = self.empty
        self.fleet_ssm.values["/prod/release-renders"] = copy.deepcopy(self.empty)
        self.env["RENDERS_TEMPLATES_JSON"] = "[]"

    def host(self, image, purpose="fcvm-fleet-renders", fleet="stage", state="running", template=None):
        name = "i-" + format(len(self.ec2.instances) + 1, "017x")
        self.ec2.instances[name] = {"InstanceId": name, "ImageId": image, "State": {"Name": state}, "Tags": [
            {"Key": "Purpose", "Value": purpose}, {"Key": "Fleet", "Value": fleet},
            {"Key": "aws:ec2launchtemplate:id", "Value": template or self.stage_ids[0]}]}

    def ask(self, action, n=None, **more):
        """The function's answer, through its handler."""
        clients = {("ssm", False, "us-west-1"): self.main_ssm, ("ssm", True, "us-east-1"): self.fleet_ssm,
                   ("dynamodb", False, "us-west-1"): self.ddb, ("ec2", True, "us-east-1"): self.ec2,
                   ("cloudwatch", True, "us-east-2"): self.cloudwatch}
        regions = {("ec2", True): "us-east-1", ("ssm", True): "us-east-1", ("ssm", False): "us-west-1", ("dynamodb", False): "us-west-1"}
        def client(_self, service, fleet=False, region=None):
            return clients[(service, fleet, region or regions[(service, fleet)])]
        event = {"action": action, **({} if n is None else {"receipt": {"generation": n, "build_id": f"renders:{n}" if n else ""}}), **more}
        with mock.patch.object(MODULE.Publisher, "client", client), mock.patch.dict(MODULE.os.environ, self.env, clear=True):
            return MODULE.prod_handler(event, None)

    def unchanged(self):
        self.assertEqual(self.ec2.created, [])
        self.assertEqual(self.fleet_ssm.values["/prod/release-renders"], self.prod_before)
        self.assertEqual(self.fleet_ssm.values["/prod/release"], self.pair_before)
        self.assertIsNone(self.ddb.item)

    def defaults(self, ids):
        return ProdPublisherTests.defaults(self, ids)

    def test_the_release_staging_runs_moves_both_prod_templates_and_the_renders_pointer_only(self):
        self.host(self.images[6])
        self.host(self.images[6], "fcvm-fleet-starts")
        self.assertEqual(self.ask("promote-renders", 6), {"status": "promoted", "generation": 6, "build_id": "renders:6"})
        self.assertEqual(self.defaults(self.prod_ids), [self.images[6]] * 2)
        self.assertEqual({name for name, _, _ in self.ec2.created}, set(self.prod_ids))
        prod, stage = self.fleet_ssm.values["/prod/release-renders"], self.fleet_ssm.values["/release-renders"]
        self.assertEqual({k: v for k, v in prod.items() if k not in ("versions", "previous")},
                         {k: v for k, v in stage.items() if k not in ("versions", "previous")})
        # The previous release keeps its build record: Terraform reads the Starts role from it after a rollback.
        self.assertEqual(prod["previous"], {k: v for k, v in self.prod_before.items() if k != "previous"})
        self.assertEqual(prod["previous"]["build"]["boot_params"], "kvm-arm.mode=nested arm64.nv2")
        self.assertEqual(self.fleet_ssm.values["/prod/release"], self.pair_before)
        self.assertIsNone(self.ddb.item)
        self.assertEqual(self.ask("promote-renders", 6)["status"], "unchanged")
        self.assertEqual(len(self.ec2.created), 2)

    def test_the_first_promotion_writes_the_pointer_before_any_class_exists(self):
        self.without_classes()
        self.assertEqual(self.ask("promote-renders", 6)["status"], "promoted")
        self.assertEqual(self.ec2.created, [])
        self.assertEqual(self.fleet_ssm.values["/prod/release-renders"]["renders_amis"]["us-east-1"], {"arm64": self.images[6]})

    def test_nothing_moves_while_a_staging_host_runs_another_image(self):
        # A normal renders release leaves the running hosts on the image before it, so a smoke then proves that one.
        for purpose in ("fcvm-fleet-renders", "fcvm-fleet-starts"):
            for state in ("pending", "running", "stopping", "stopped", "shutting-down"):
                with self.subTest(purpose=purpose, state=state):
                    self.setUp()
                    self.host(self.images[6])
                    self.host(self.images[5], purpose, state=state)
                    self.assertIs(self.ask("renders-status")["stage_on_release"], False)
                    self.assertEqual(self.ask("promote-renders", 6), {"status": "held", "reason": "staging-runs-another-image"})
                    self.unchanged()
        for name, change in (("gone", lambda: self.host(self.images[5], state="terminated")),
                             ("prod's own", lambda: self.host(self.images[5], fleet="prod", state="stopped")),
                             ("a GPU host", lambda: self.host(self.old["host"], "fcvm-fleet-host"))):
            with self.subTest(name):
                self.setUp()
                change()
                self.assertIs(self.ask("renders-status")["stage_on_release"], True)
                self.assertEqual(self.ask("promote-renders", 6)["status"], "promoted")

    def test_only_the_release_staging_runs_now_is_promoted(self):
        self.stage(7, 6)
        self.assertEqual(self.ask("promote-renders", 6), {"status": "held", "reason": "staging-runs-another-release"})
        self.unchanged()

    def test_a_release_or_an_old_host_on_staging_during_the_move_puts_prod_back(self):
        for name, change in (("another release", lambda: self.stage(7, 6)), ("an old host", lambda: self.host(self.images[5])),
                             ("prod woke", lambda: setattr(self.cloudwatch, "power", [1.0]))):
            with self.subTest(name):
                self.setUp()
                real = self.ec2.modify_launch_template
                def moved(**kwargs):
                    real(**kwargs)
                    change()
                self.ec2.modify_launch_template = moved
                self.assertEqual(self.ask("promote-renders", 6)["status"], "refused")
                self.assertEqual(self.defaults(self.prod_ids), [self.images[5]] * 2)
                self.assertEqual(self.fleet_ssm.values["/prod/release-renders"], self.prod_before)
                self.assertIsNone(self.ddb.item)

    def test_prod_awake_or_with_a_host_of_either_class_holds(self):
        cases = {"awake": (lambda: setattr(self.cloudwatch, "power", [2.0]), "awake"), "no data": (lambda: setattr(self.cloudwatch, "power", []), "no-power-data"),
                 **{kind: (lambda i=i: self.host(self.images[5], fleet="prod", template=self.prod_ids[i]), "instances-running") for i, kind in enumerate(self.KINDS)}}
        for name, (change, reason) in cases.items():
            for action, n in (("promote-renders", 6), ("rollback-renders", 5)):
                with self.subTest(case=name, action=action):
                    self.setUp()
                    self.with_classes(5, {k: v for k, v in self.release(7).items() if k != "previous"})
                    change()
                    self.assertEqual(self.ask(action, n), {"status": "held", "reason": reason})
                    self.unchanged()

    def test_an_image_that_is_not_a_validated_renders_image_is_refused(self):
        for key, value in (("FleetImageValidated", "false"), ("FleetImageKind", "host"), ("GuardHelperSHA256", "d" * 64)):
            with self.subTest(key):
                self.setUp()
                next(t for t in self.ec2.images[self.images[6]]["Tags"] if t["Key"] == key)["Value"] = value
                self.assertEqual(self.ask("promote-renders", 6)["status"], "refused")
                self.unchanged()

    def test_rollback_returns_to_the_release_before_and_never_to_none(self):
        self.assertEqual(self.ask("promote-renders", 6)["status"], "promoted")
        self.assertEqual(self.ask("rollback-renders", 6), {"status": "rolled_back", "generation": 5, "build_id": "renders:5"})
        self.assertEqual(self.defaults(self.prod_ids), [self.images[5]] * 2)
        prod = self.fleet_ssm.values["/prod/release-renders"]
        self.assertEqual((prod["generation"], prod["build"]["boot_params"], prod["previous"]["generation"]), (5, "kvm-arm.mode=nested arm64.nv2", 6))
        self.assertEqual(self.ask("rollback-renders", 6)["status"], "unchanged")
        # The release before the first one is the empty pointer: there is no image to return the templates to.
        self.setUp()
        self.assertEqual(self.ask("rollback-renders", 5)["status"], "refused")
        self.unchanged()

    def test_status_names_the_releases_and_whether_prod_sleeps(self):
        self.assertEqual(self.ask("renders-status"), {
            "status": "ok", "stage": {"generation": 6, "build_id": "renders:6"}, "stage_on_release": True,
            "prod": {"generation": 5, "build_id": "renders:5"}, "previous": {"generation": 0, "build_id": ""},
            "smoked": [], "asleep": True, "reason": None})

    def test_an_acknowledged_pointer_write_is_the_commit_whatever_a_later_read_does(self):
        ProdPublisherTests.lose_the_reads_after(self, "/prod/release-renders")
        self.assertEqual(self.ask("promote-renders", 6)["status"], "promoted")
        self.assertEqual(self.defaults(self.prod_ids), [self.images[6]] * 2)
        self.assertEqual(self.fleet_ssm.values["/prod/release-renders"]["generation"], 6)

    def test_unchanged_means_that_every_template_is_on_the_release_too(self):
        self.assertEqual(self.ask("promote-renders", 6)["status"], "promoted")
        self.template(self.prod_ids[1], self.images[5], "prod")
        for action in ("promote-renders", "rollback-renders"):
            self.assertEqual(self.ask(action, 6)["status"], "refused")

    def test_a_guard_changed_before_the_first_promotion_does_not_strand_it(self):
        def guard(value):
            self.setUp()
            self.env["GUARD_SHA256"] = value
            for image in self.ec2.images.values():
                next(t for t in image["Tags"] if t["Key"] == "GuardHelperSHA256")["Value"] = value
            self.fleet_ssm.values["/release-renders"]["guard_sha256"] = value
        guard("d" * 64)
        self.without_classes()
        self.assertEqual(self.ask("promote-renders", 6)["status"], "promoted")
        # Only the empty pointer: one that names an image must carry the guard its image was reviewed with.
        guard("d" * 64)
        self.assertEqual(self.ask("promote-renders", 6)["status"], "refused")
        for changes in ({"generation": 1}, {"renders_amis": {"us-east-1": {"arm64": self.images[5]}}}, {"track": "pair"}, {"version": 2}):
            with self.subTest(changes=changes):
                guard("d" * 64)
                self.without_classes()
                self.fleet_ssm.values["/prod/release-renders"].update(changes)
                self.assertEqual(self.ask("promote-renders", 6)["status"], "refused")

    def record(self, n, *classes):
        return self.ask("record-renders", n, classes=list(classes))

    def test_a_record_says_which_classes_prods_smoke_passed_on_which_release(self):
        self.assertEqual(self.record(5, "renders", "starts"), {"status": "recorded"})
        self.assertEqual(self.ask("renders-status")["smoked"], ["renders", "starts"])
        self.unchanged()
        # A later smoke that checked one of them takes nothing away.
        self.assertEqual(self.record(5, "renders"), {"status": "recorded"})
        self.assertEqual(self.ask("renders-status")["smoked"], ["renders", "starts"])
        # Another release has none, and the first keeps its own.
        self.assertEqual(self.ask("promote-renders", 6)["status"], "promoted")
        self.assertEqual(self.ask("renders-status")["smoked"], [])
        self.assertEqual(self.record(6, "renders"), {"status": "recorded"})
        self.assertEqual(self.ask("renders-status")["smoked"], ["renders"])
        self.assertEqual(self.ask("rollback-renders", 6)["status"], "rolled_back")
        self.assertEqual(self.ask("renders-status")["smoked"], ["renders", "starts"])

    def test_only_the_release_prod_runs_on_a_class_it_has_can_be_recorded(self):
        for n, classes in ((6, ["renders"]), (5, []), (5, ["renders", "renders"]), (5, ["wall"]), (5, "renders"), (5, None)):
            with self.subTest(n=n, classes=classes):
                self.assertEqual(self.ask("record-renders", n, classes=classes)["status"], "refused")
        self.assertEqual(self.ask("record-renders", 5)["status"], "refused")
        templates = self.env["RENDERS_TEMPLATES_JSON"]
        self.without_classes()
        self.env["RENDERS_TEMPLATES_JSON"] = templates
        self.assertEqual(self.record(0, "renders")["status"], "refused")
        self.with_classes(5, self.empty)
        self.env["RENDERS_TEMPLATES_JSON"] = "[]"
        self.assertEqual(self.record(5, "renders")["status"], "refused")
        self.assertEqual(self.ask("renders-status")["smoked"], [])

    def test_the_two_tracks_take_their_own_actions_and_a_held_lock_is_busy(self):
        self.assertEqual(self.ask("prod-status")["prod"], {"generation": 11, "build_id": "factory:old"})
        self.assertEqual(self.ask("promote-renders")["status"], "refused")
        self.ddb.item = {"LockID": {"S": "exact-backend/key"}, "Info": {"S": "terraform-owner"}}
        self.assertEqual(self.ask("promote-renders", 6), {"status": "busy"})
        self.assertEqual(self.ec2.created, [])

    def test_templates_outside_the_renders_classes_are_refused(self):
        good = json.loads(self.env["RENDERS_TEMPLATES_JSON"])
        for name, bad in (("a pair template", [{**good[0], "id": self.pair_ids[0]}]), ("starts alone", good[1:]), ("one id twice", [good[0], {**good[1], "id": good[0]["id"]}]),
                          ("another region", [{**good[0], "region": "us-west-2"}]), ("x86_64", [{**good[0], "arch": "x86_64"}])):
            with self.subTest(name):
                self.env["RENDERS_TEMPLATES_JSON"] = json.dumps(bad)
                self.assertEqual(self.ask("renders-status")["status"], "refused")


if __name__ == "__main__":
    unittest.main(buffer=True)
