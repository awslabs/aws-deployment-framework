# Copyright Amazon.com Inc. or its affiliates.
# SPDX-License-Identifier: MIT-0

# pylint: skip-file

import json
import os
from unittest.mock import MagicMock

import boto3
from botocore.exceptions import ClientError
import pytest

from organization_policy import OrganizationPolicy
from organizations import Organizations
from parameter_store import ParameterStore


SCP_DENY_S3 = {
    "Version": "2012-10-17",
    "Statement": [{"Sid": "DenyS3", "Effect": "Deny", "Action": "s3:*", "Resource": "*"}],
}
SCP_DENY_EC2 = {
    "Version": "2012-10-17",
    "Statement": [{"Sid": "DenyEC2", "Effect": "Deny", "Action": "ec2:*", "Resource": "*"}],
}
SCP_DENY_IAM = {
    "Version": "2012-10-17",
    "Statement": [{"Sid": "DenyIAM", "Effect": "Deny", "Action": "iam:*", "Resource": "*"}],
}
TAG_POLICY = {"tags": {"env": {"tag_key": {"@@assign": "env"}}}}


class FakeAWSState:
    """Stateful mock of AWS Organizations and SSM Parameter Store using boto3 exceptions."""

    def __init__(self, region="us-east-1"):
        real_org = boto3.client("organizations", region_name=region)
        real_ssm = boto3.client("ssm", region_name=region)
        self.org_exceptions = real_org.exceptions
        self.ssm_exceptions = real_ssm.exceptions

        self.feature_set = "ALL"
        self.enabled_policy_types = set()
        self.root_id = "r-abcd"
        self.ous = {
            "r-abcd": {
                "Id": "r-abcd",
                "Name": "Root",
                "ChildrenOUs": ["ou-abcd-11111111", "ou-abcd-22222222"],
                "ChildrenAccounts": [],
            },
            "ou-abcd-11111111": {
                "Id": "ou-abcd-11111111",
                "Name": "deployment",
                "ChildrenOUs": [],
                "ChildrenAccounts": ["111111111111"],
            },
            "ou-abcd-22222222": {
                "Id": "ou-abcd-22222222",
                "Name": "banking",
                "ChildrenOUs": ["ou-abcd-33333333"],
                "ChildrenAccounts": [],
            },
            "ou-abcd-33333333": {
                "Id": "ou-abcd-33333333",
                "Name": "dev",
                "ChildrenOUs": [],
                "ChildrenAccounts": ["222222222222"],
            },
        }
        self.accounts = {
            "111111111111": {"Id": "111111111111", "Name": "deployment-account", "State": "ACTIVE"},
            "222222222222": {"Id": "222222222222", "Name": "my_banking_account", "State": "ACTIVE"},
        }
        self.policies = {
            "p-FullAWSAccess": {
                "PolicySummary": {
                    "Id": "p-FullAWSAccess",
                    "Name": "FullAWSAccess",
                    "Description": "Allows access to every operation",
                    "Type": "SERVICE_CONTROL_POLICY",
                    "AwsManaged": True,
                },
                "Content": json.dumps(
                    {
                        "Version": "2012-10-17",
                        "Statement": [{"Effect": "Allow", "Action": "*", "Resource": "*"}],
                    }
                ),
            }
        }
        self.attachments = {
            "r-abcd": {"p-FullAWSAccess"},
            "ou-abcd-11111111": {"p-FullAWSAccess"},
            "ou-abcd-22222222": {"p-FullAWSAccess"},
            "ou-abcd-33333333": {"p-FullAWSAccess"},
            "111111111111": {"p-FullAWSAccess"},
            "222222222222": {"p-FullAWSAccess"},
        }
        self._policy_counter = 10000000
        self.ssm_params = {}

    def _org_error(self, code, message, op_name):
        exc_cls = getattr(self.org_exceptions, code, ClientError)
        return exc_cls({"Error": {"Code": code, "Message": message}}, op_name)

    def _ssm_error(self, code, message, op_name):
        exc_cls = getattr(self.ssm_exceptions, code, ClientError)
        return exc_cls({"Error": {"Code": code, "Message": message}}, op_name)

    def attached_names(self, target_id):
        return sorted(
            self.policies[pid]["PolicySummary"]["Name"]
            for pid in self.attachments.get(target_id, set())
        )

    def build_org_client(self):
        state = self

        class FakeOrgClient:
            exceptions = state.org_exceptions

            def describe_organization(self):
                return {
                    "Organization": {
                        "Id": "o-123456789",
                        "FeatureSet": state.feature_set,
                        "MasterAccountId": "000000000000",
                    }
                }

            def list_roots(self, **kwargs):
                return {"Roots": [{"Id": state.root_id, "Name": "Root"}]}

            def enable_policy_type(self, RootId, PolicyType):
                if PolicyType in state.enabled_policy_types:
                    raise state._org_error(
                        "PolicyTypeAlreadyEnabledException", "Already enabled", "EnablePolicyType"
                    )
                state.enabled_policy_types.add(PolicyType)
                return {"Root": {"Id": RootId}}

            def list_children(self, ParentId, ChildType, **kwargs):
                ou = state.ous.get(ParentId, {})
                if ChildType == "ORGANIZATIONAL_UNIT":
                    return {
                        "Children": [
                            {"Id": cid, "Type": "ORGANIZATIONAL_UNIT"}
                            for cid in ou.get("ChildrenOUs", [])
                        ]
                    }
                return {
                    "Children": [
                        {"Id": cid, "Type": "ACCOUNT"}
                        for cid in ou.get("ChildrenAccounts", [])
                    ]
                }

            def describe_organizational_unit(self, OrganizationalUnitId):
                return {
                    "OrganizationalUnit": {
                        "Id": OrganizationalUnitId,
                        "Name": state.ous[OrganizationalUnitId]["Name"],
                    }
                }

            def describe_account(self, AccountId):
                return {"Account": state.accounts[AccountId]}

            def _validate_policy_filter(self, policy_filter):
                valid_filters = ("SERVICE_CONTROL_POLICY", "TAG_POLICY")
                if policy_filter not in valid_filters:
                    raise ValueError(f"Invalid Filter '{policy_filter}'")

            def list_policies(self, Filter, **kwargs):
                self._validate_policy_filter(Filter)
                return {
                    "Policies": [
                        p["PolicySummary"]
                        for p in state.policies.values()
                        if p["PolicySummary"]["Type"] == Filter
                    ]
                }

            def list_policies_for_target(self, TargetId, Filter, **kwargs):
                self._validate_policy_filter(Filter)
                attached = state.attachments.get(TargetId, set())
                return {
                    "Policies": [
                        state.policies[pid]["PolicySummary"]
                        for pid in attached
                        if pid in state.policies
                        and state.policies[pid]["PolicySummary"]["Type"] == Filter
                    ]
                }

            def describe_policy(self, PolicyId):
                return {"Policy": state.policies[PolicyId]}

            def create_policy(self, Content, Description, Name, Type, **kwargs):
                parsed = json.loads(Content)
                if not isinstance(parsed, dict) or (
                    Type == "SERVICE_CONTROL_POLICY" and "Statement" not in parsed
                ):
                    raise state._org_error(
                        "MalformedPolicyDocumentException", "Invalid content", "CreatePolicy"
                    )
                for p in state.policies.values():
                    if p["PolicySummary"]["Name"] == Name:
                        raise state._org_error(
                            "DuplicatePolicyException", f"{Name} exists", "CreatePolicy"
                        )
                state._policy_counter += 1
                pid = f"p-{state._policy_counter}"
                summary = {
                    "Id": pid,
                    "Name": Name,
                    "Description": Description,
                    "Type": Type,
                    "AwsManaged": False,
                }
                state.policies[pid] = {"PolicySummary": summary, "Content": Content}
                return {"Policy": {"PolicySummary": summary, "Content": Content}}

            def update_policy(self, PolicyId, Content=None, **kwargs):
                if Content is not None:
                    state.policies[PolicyId]["Content"] = Content
                return {"Policy": state.policies[PolicyId]}

            def attach_policy(self, PolicyId, TargetId):
                state.attachments.setdefault(TargetId, set())
                if PolicyId in state.attachments[TargetId]:
                    raise state._org_error(
                        "DuplicatePolicyAttachmentException",
                        f"{PolicyId} already attached",
                        "AttachPolicy",
                    )
                ptype = state.policies[PolicyId]["PolicySummary"]["Type"]
                count = sum(
                    1
                    for pid in state.attachments[TargetId]
                    if state.policies[pid]["PolicySummary"]["Type"] == ptype
                )
                if ptype == "SERVICE_CONTROL_POLICY" and count >= 10:
                    raise state._org_error(
                        "ConstraintViolationException", "Max 10 SCPs per target", "AttachPolicy"
                    )
                state.attachments[TargetId].add(PolicyId)

            def detach_policy(self, PolicyId, TargetId):
                if PolicyId not in state.attachments.get(TargetId, set()):
                    raise state._org_error(
                        "PolicyNotAttachedException", "Not attached", "DetachPolicy"
                    )
                ptype = state.policies[PolicyId]["PolicySummary"]["Type"]
                count = sum(
                    1
                    for pid in state.attachments[TargetId]
                    if state.policies[pid]["PolicySummary"]["Type"] == ptype
                )
                if ptype == "SERVICE_CONTROL_POLICY" and count <= 1:
                    raise state._org_error(
                        "ConstraintViolationException",
                        "Cannot detach the last SCP from target",
                        "DetachPolicy",
                    )
                state.attachments[TargetId].remove(PolicyId)

            def delete_policy(self, PolicyId):
                for policy_ids in state.attachments.values():
                    if PolicyId in policy_ids:
                        raise state._org_error("PolicyInUseException", "In use", "DeletePolicy")
                del state.policies[PolicyId]

            def get_paginator(self, op_name):
                client = self

                class FakePageIterator:
                    def __init__(self, items):
                        self._items = items

                    def result_key_iters(self):
                        return [iter(self._items)]

                class FakePaginator:
                    def paginate(self, **kwargs):
                        res = getattr(client, op_name)(**kwargs)
                        for key in ("Children", "Policies", "Roots", "Accounts"):
                            if key in res:
                                return FakePageIterator(res[key])
                        return FakePageIterator([])

                return FakePaginator()

        return FakeOrgClient()

    def build_ssm_client(self):
        state = self

        class FakeSSMClient:
            exceptions = state.ssm_exceptions

            def get_parameter(self, Name, WithDecryption=False):
                if Name not in state.ssm_params:
                    raise state._ssm_error("ParameterNotFound", f"{Name} not found", "GetParameter")
                return {"Parameter": {"Name": Name, "Value": state.ssm_params[Name]}}

            def put_parameter(self, Name, Value, **kwargs):
                state.ssm_params[Name] = Value
                return {"Version": 1}

            def delete_parameter(self, Name):
                if Name not in state.ssm_params:
                    raise state._ssm_error(
                        "ParameterNotFound", f"{Name} not found", "DeleteParameter"
                    )
                del state.ssm_params[Name]

        return FakeSSMClient()

    def build_role(self):
        state = self

        class FakeRole:
            def client(self, service_name, **kwargs):
                if service_name == "organizations":
                    return state.build_org_client()
                if service_name == "ssm":
                    return state.build_ssm_client()
                return MagicMock()

        return FakeRole()


def _write_json(path, data):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as handle:
        json.dump(data, handle)


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    state = FakeAWSState()
    role = state.build_role()
    orgs = Organizations(role=role, account_id="111111111111")
    ps = ParameterStore("us-east-1", role)
    return tmp_path, state, orgs, ps


def test_multiple_scps_per_ou_create_update_and_delete(env):
    tmp_path, state, orgs, ps = env
    _write_json(tmp_path / "adf-bootstrap/banking/dev/scp.json", SCP_DENY_S3)
    _write_json(tmp_path / "adf-bootstrap/banking/dev/scp-z.json", SCP_DENY_EC2)
    cfg = {"scp": {"keep-default-scp": "disabled"}}

    op = OrganizationPolicy()
    op.apply(orgs, ps, cfg)

    assert state.attached_names("ou-abcd-33333333") == [
        "adf-scp-banking/dev",
        "adf-scp-banking/dev-scp-z",
    ]
    assert set(state.ssm_params.keys()) == {"/adf/scp", "/adf/tagging_policy"}

    # Update one SCP while leaving the other untouched
    _write_json(tmp_path / "adf-bootstrap/banking/dev/scp-z.json", SCP_DENY_IAM)
    op.apply(orgs, ps, cfg)
    updated = next(
        p["Content"]
        for p in state.policies.values()
        if p["PolicySummary"]["Name"] == "adf-scp-banking/dev-scp-z"
    )
    assert json.loads(updated)["Statement"][0]["Sid"] == "DenyIAM"

    # Delete scp-z.json (alphabetically after scp.json); FullAWSAccess must stay detached
    os.remove(tmp_path / "adf-bootstrap/banking/dev/scp-z.json")
    op.apply(orgs, ps, cfg)
    assert state.attached_names("ou-abcd-33333333") == ["adf-scp-banking/dev"]

    # Delete remaining scp.json; FullAWSAccess must be re-attached before detaching last SCP
    os.remove(tmp_path / "adf-bootstrap/banking/dev/scp.json")
    op.apply(orgs, ps, cfg)
    assert state.attached_names("ou-abcd-33333333") == ["FullAWSAccess"]


def test_ten_scps_first_run_and_delete_all_at_once(env):
    tmp_path, state, orgs, ps = env
    for idx in range(1, 11):
        _write_json(tmp_path / f"adf-bootstrap/deployment/scp-{idx:02d}.json", SCP_DENY_S3)
    cfg = {"scp": {"keep-default-scp": "disabled"}}

    op = OrganizationPolicy()
    op.apply(orgs, ps, cfg)

    assert state.attached_names("ou-abcd-11111111") == [
        f"adf-scp-deployment-scp-{idx:02d}" for idx in range(1, 11)
    ]

    # Delete all 10 SCPs at once; should not exceed 10-policy limit or leave 0 SCPs
    for idx in range(1, 11):
        os.remove(tmp_path / f"adf-bootstrap/deployment/scp-{idx:02d}.json")
    op.apply(orgs, ps, cfg)
    assert state.attached_names("ou-abcd-11111111") == ["FullAWSAccess"]
    assert list(state.policies.keys()) == ["p-FullAWSAccess"]


def test_keep_default_scp_toggle_without_file_changes(env):
    tmp_path, state, orgs, ps = env
    _write_json(tmp_path / "adf-bootstrap/deployment/scp.json", SCP_DENY_S3)

    op = OrganizationPolicy()
    op.apply(orgs, ps, {"scp": {"keep-default-scp": "enabled"}})
    assert state.attached_names("ou-abcd-11111111") == [
        "FullAWSAccess",
        "adf-scp-deployment",
    ]

    op.apply(orgs, ps, {"scp": {"keep-default-scp": "disabled"}})
    assert state.attached_names("ou-abcd-11111111") == ["adf-scp-deployment"]


def test_duplicate_policy_exception_attaches_existing_policy(env):
    tmp_path, state, orgs, ps = env
    _write_json(tmp_path / "adf-bootstrap/deployment/scp-extra.json", SCP_DENY_IAM)
    state.build_org_client().create_policy(
        Content=json.dumps(SCP_DENY_IAM),
        Description="ADF Managed SERVICE_CONTROL_POLICY",
        Name="adf-scp-deployment-scp-extra",
        Type="SERVICE_CONTROL_POLICY",
    )

    OrganizationPolicy().apply(orgs, ps, {"scp": {"keep-default-scp": "disabled"}})
    assert state.attached_names("ou-abcd-11111111") == ["adf-scp-deployment-scp-extra"]


def test_tagging_policy_lifecycle_does_not_touch_full_aws_access(env):
    tmp_path, state, orgs, ps = env
    _write_json(tmp_path / "adf-bootstrap/deployment/tagging-policy.json", TAG_POLICY)
    _write_json(tmp_path / "adf-bootstrap/deployment/tagging-policy-extra.json", TAG_POLICY)
    cfg = {"scp": {"keep-default-scp": "disabled"}}

    op = OrganizationPolicy()
    op.apply(orgs, ps, cfg)
    assert state.attached_names("ou-abcd-11111111") == [
        "FullAWSAccess",
        "adf-tagging-policy-deployment",
        "adf-tagging-policy-deployment-tagging-policy-extra",
    ]

    os.remove(tmp_path / "adf-bootstrap/deployment/tagging-policy-extra.json")
    op.apply(orgs, ps, cfg)
    assert state.attached_names("ou-abcd-11111111") == [
        "FullAWSAccess",
        "adf-tagging-policy-deployment",
    ]

    os.remove(tmp_path / "adf-bootstrap/deployment/tagging-policy.json")
    op.apply(orgs, ps, cfg)
    assert state.attached_names("ou-abcd-11111111") == ["FullAWSAccess"]


def test_root_and_account_multiple_scps(env):
    tmp_path, state, orgs, ps = env
    _write_json(tmp_path / "adf-bootstrap/scp.json", SCP_DENY_S3)
    _write_json(tmp_path / "adf-bootstrap/scp-root2.json", SCP_DENY_EC2)
    _write_json(
        tmp_path / "adf-bootstrap/banking/dev/my_banking_account/scp-acc1.json",
        SCP_DENY_IAM,
    )
    cfg = {"scp": {"keep-default-scp": "disabled"}}

    OrganizationPolicy().apply(orgs, ps, cfg)
    assert state.attached_names("r-abcd") == ["adf-scp-/", "adf-scp-/-scp-root2"]
    assert state.attached_names("222222222222") == [
        "adf-scp-banking/dev/my_banking_account-scp-acc1"
    ]


def test_control_tower_unmanaged_scp_coexistence(env):
    tmp_path, state, orgs, ps = env
    ct_pid = state.build_org_client().create_policy(
        Content=json.dumps(SCP_DENY_IAM),
        Description="AWS Control Tower Guardrail",
        Name="aws-guardrails-123",
        Type="SERVICE_CONTROL_POLICY",
    )["Policy"]["PolicySummary"]["Id"]
    state.build_org_client().attach_policy(ct_pid, "ou-abcd-11111111")

    _write_json(tmp_path / "adf-bootstrap/deployment/scp.json", SCP_DENY_S3)
    _write_json(tmp_path / "adf-bootstrap/deployment/scp-2.json", SCP_DENY_EC2)
    cfg = {"scp": {"keep-default-scp": "disabled"}}

    op = OrganizationPolicy()
    op.apply(orgs, ps, cfg)
    assert state.attached_names("ou-abcd-11111111") == [
        "adf-scp-deployment",
        "adf-scp-deployment-scp-2",
        "aws-guardrails-123",
    ]

    os.remove(tmp_path / "adf-bootstrap/deployment/scp.json")
    os.remove(tmp_path / "adf-bootstrap/deployment/scp-2.json")
    op.apply(orgs, ps, cfg)
    assert state.attached_names("ou-abcd-11111111") == [
        "FullAWSAccess",
        "aws-guardrails-123",
    ]


def test_govcloud_skips_tagging_policy_with_multi_scp(env, monkeypatch):
    tmp_path, state, orgs, ps = env
    import organization_policy as op_mod

    monkeypatch.setattr(op_mod, "REGION_DEFAULT", "us-gov-west-1")
    _write_json(tmp_path / "adf-bootstrap/deployment/scp.json", SCP_DENY_S3)
    _write_json(tmp_path / "adf-bootstrap/deployment/scp-2.json", SCP_DENY_EC2)
    _write_json(tmp_path / "adf-bootstrap/deployment/tagging-policy.json", TAG_POLICY)

    OrganizationPolicy().apply(orgs, ps, {"scp": {"keep-default-scp": "disabled"}})
    assert state.attached_names("ou-abcd-11111111") == [
        "adf-scp-deployment",
        "adf-scp-deployment-scp-2",
    ]
    assert "/adf/tagging_policy" not in state.ssm_params


def test_upgrade_from_upstream_state_preserves_existing_policies(env):
    tmp_path, state, orgs, ps = env
    # Simulate pre-existing upstream master deployment in AWS + SSM
    org_client = state.build_org_client()
    existing_scp_id = org_client.create_policy(
        Content=json.dumps(SCP_DENY_S3, separators=(",", ":")),
        Description="ADF Managed SERVICE_CONTROL_POLICY",
        Name="adf-scp-deployment",
        Type="SERVICE_CONTROL_POLICY",
    )["Policy"]["PolicySummary"]["Id"]
    org_client.attach_policy(existing_scp_id, "ou-abcd-11111111")
    org_client.detach_policy("p-FullAWSAccess", "ou-abcd-11111111")

    existing_tag_id = org_client.create_policy(
        Content=json.dumps(TAG_POLICY, separators=(",", ":")),
        Description="ADF Managed TAG_POLICY",
        Name="adf-tagging-policy-deployment",
        Type="TAG_POLICY",
    )["Policy"]["PolicySummary"]["Id"]
    org_client.attach_policy(existing_tag_id, "ou-abcd-11111111")

    ps.put_parameter("scp", "['./deployment/scp.json']")
    ps.put_parameter("tagging_policy", "['./deployment/tagging-policy.json']")

    _write_json(tmp_path / "adf-bootstrap/deployment/scp.json", SCP_DENY_S3)
    _write_json(tmp_path / "adf-bootstrap/deployment/tagging-policy.json", TAG_POLICY)
    cfg = {"scp": {"keep-default-scp": "disabled"}}

    op = OrganizationPolicy()
    op.apply(orgs, ps, cfg)
    assert state.attachments["ou-abcd-11111111"] == {existing_scp_id, existing_tag_id}

    # Add a 2nd SCP after upgrading
    _write_json(tmp_path / "adf-bootstrap/deployment/scp-extra.json", SCP_DENY_EC2)
    op.apply(orgs, ps, cfg)
    assert state.attached_names("ou-abcd-11111111") == [
        "adf-scp-deployment",
        "adf-scp-deployment-scp-extra",
        "adf-tagging-policy-deployment",
    ]
