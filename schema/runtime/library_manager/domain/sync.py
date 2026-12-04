"""S05 remote contract. Credentials are registered references, never token values."""

import re
from typing import Literal
from urllib.parse import urlsplit

from pydantic import Field, field_validator

from library_manager.domain.inventory import Strict

TEST_REPOSITORY = "WawooGithub/LibraryManagerTest"
TEST_REMOTE = "https://github.com/" + TEST_REPOSITORY + ".git"


def normalize_repository_url(value: str) -> str:
    parts = urlsplit(value)
    if parts.scheme != "https" or parts.netloc != "github.com" or parts.query or parts.fragment:
        raise ValueError("Use a credential-free https://github.com/owner/repository URL")
    match = re.fullmatch(r"/([A-Za-z0-9][A-Za-z0-9-]{0,38})/([A-Za-z0-9_.-]{1,100})/?", parts.path)
    if not match:
        raise ValueError("A concrete GitHub repository is required")
    owner, name = match.groups()
    name = name.removesuffix(".git")
    if not name or name in {".", ".."}:
        raise ValueError("Invalid repository name")
    return f"https://github.com/{owner}/{name}.git"


def branch_name(value: str) -> str:
    if (
        not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_./-]{0,199}", value)
        or any(x in value for x in ("..", "//", "@{", "\\"))
        or any(p in {"", "."} or p.endswith((".lock", ".")) for p in value.split("/"))
    ):
        raise ValueError("Use a complete, safe branch name")
    return value


class RemoteCommand(Strict):
    repository_url: str = Field(max_length=250)
    target_branch: str = Field(default="main", max_length=200)
    credential_ref: str | None = Field(default=None, pattern=r"^github/[A-Za-z0-9_-]{1,100}$")
    mode: Literal["initialize", "clone"] = "clone"
    scope: Literal["catalog"] = "catalog"
    lfs: Literal["verify", "required"] = "verify"

    _url = field_validator("repository_url")(normalize_repository_url)
    _branch = field_validator("target_branch")(branch_name)


class FetchCommand(Strict):
    expected_remote_version: int = Field(ge=1)


class RepositoryManifest(Strict):
    schema_version: Literal[1]
    kind: Literal["library-manager"]
    snapshot_id: str | None = Field(pattern=r"^snp_[0-9a-f]{64}$")


def remote_etag(workspace_id, version):
    return f'"sync:{workspace_id}:{version}"'
