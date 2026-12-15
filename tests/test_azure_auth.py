import json
import os
import shutil
import subprocess
from pathlib import Path
from urllib.parse import urlparse
from uuid import UUID

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
AZ_STUB = """#!/bin/sh
echo "$*" >> "$AZ_LOG"
if [ "$1 $2" = "containerapp show" ]; then
  echo /subscriptions/sub/resourceGroups/test-rg/providers/Microsoft.App/containerApps/test-app
fi
if [ "$1" = "rest" ] && [ -n "$AZ_FAIL_AUTH" ]; then
  exit 1
fi
exit 0
"""
requires_make = pytest.mark.skipif(
    shutil.which("make") is None or os.name == "nt", reason="requires make and a POSIX shell"
)


def _run_azure_deploy(tmp_path: Path, *, fail_auth: bool) -> tuple[int, list[str]]:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    stub = bin_dir / "az"
    stub.write_text(AZ_STUB, encoding="utf-8")
    stub.chmod(0o755)
    log = tmp_path / "az.log"
    env = {**os.environ, "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}", "AZ_LOG": str(log)}
    if fail_auth:
        env["AZ_FAIL_AUTH"] = "1"

    result = subprocess.run(
        ["make", "azure-deploy", "AZURE_APP=test-app", "AZURE_RESOURCE_GROUP=test-rg"],
        cwd=REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    calls = log.read_text(encoding="utf-8").splitlines() if log.exists() else []
    return result.returncode, calls


@requires_make
def test_azure_deploy_exposes_the_app_only_after_auth_is_applied(tmp_path: Path) -> None:
    returncode, calls = _run_azure_deploy(tmp_path, fail_auth=False)

    assert returncode == 0
    deploy = next(i for i, call in enumerate(calls) if call.startswith("containerapp up "))
    auth = next(
        i
        for i, call in enumerate(calls)
        if call.startswith("rest --method PUT") and "/authConfigs/current" in call
    )
    expose = next(
        i for i, call in enumerate(calls) if call.startswith("containerapp ingress enable ")
    )
    assert deploy < auth < expose
    assert "--ingress internal" in calls[deploy]
    assert "--ingress external" not in calls[deploy]
    assert "--name test-app" in calls[expose]
    assert "--type external" in calls[expose]


@requires_make
def test_azure_deploy_stays_internal_when_auth_fails(tmp_path: Path) -> None:
    returncode, calls = _run_azure_deploy(tmp_path, fail_auth=True)

    assert returncode != 0
    assert any("--ingress internal" in call for call in calls if call.startswith("containerapp up"))
    assert not any(call.startswith("containerapp ingress") for call in calls)


def test_azure_auth_requires_sign_in_and_explicit_user_allowlist() -> None:
    config_path = Path(__file__).resolve().parents[1] / "deploy" / "azure-auth.json"
    config = json.loads(config_path.read_text(encoding="utf-8"))["properties"]

    assert config["platform"]["enabled"] is True
    assert config["httpSettings"]["requireHttps"] is True
    assert config["globalValidation"] == {
        "unauthenticatedClientAction": "RedirectToLoginPage",
        "redirectToProvider": "aad",
        "excludedPaths": [],
    }
    assert set(config["identityProviders"]) == {"azureActiveDirectory"}
    provider = config["identityProviders"]["azureActiveDirectory"]
    assert provider["enabled"] is True
    registration = provider["registration"]
    assert registration["clientSecretSettingName"] == "entra-client-secret"
    assert str(UUID(registration["clientId"])) == registration["clientId"]
    issuer = urlparse(registration["openIdIssuer"])
    assert issuer.scheme == "https"
    assert issuer.netloc == "login.microsoftonline.com"
    tenant_id, version = issuer.path.strip("/").split("/")
    assert str(UUID(tenant_id)) == tenant_id
    assert version == "v2.0"

    validation = provider["validation"]
    assert validation["allowedAudiences"] == [registration["clientId"]]
    policy = validation["defaultAuthorizationPolicy"]
    assert set(policy) == {"allowedPrincipals"}
    assert set(policy["allowedPrincipals"]) == {"identities"}
    identities = policy["allowedPrincipals"]["identities"]
    assert identities
    assert len(identities) == len(set(identities))
    for identity in identities:
        assert str(UUID(identity)) == identity
