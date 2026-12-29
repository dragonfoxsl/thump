from __future__ import annotations

import json
import re
from importlib.metadata import version as installed_version
from pathlib import Path
from types import SimpleNamespace

import pytest

from thump.connector import version
from thump.connector.link import CloudLink, enroll

from .fake_cloud import FakeCloud

COMMIT = "e79731f87696ec02f1d46803da5aee82329e28a2"


def installed(monkeypatch: pytest.MonkeyPatch, direct_url: str | None) -> None:
    dist = SimpleNamespace(version="0.2.0", read_text=lambda _name: direct_url)
    monkeypatch.setattr(version, "distribution", lambda _name: dist)
    monkeypatch.delenv("THUMP_COMMIT", raising=False)


def test_an_install_from_git_names_its_commit(monkeypatch: pytest.MonkeyPatch) -> None:
    installed(monkeypatch, json.dumps({"url": "https://x", "vcs_info": {"vcs": "git", "commit_id": COMMIT}}))
    assert version.build_version() == "0.2.0+e79731f87696"


@pytest.mark.parametrize("direct_url", [None, "not json", json.dumps({"url": "file:///src", "dir_info": {}})])
def test_an_image_names_the_commit_it_was_built_from(monkeypatch: pytest.MonkeyPatch, direct_url: str | None) -> None:
    installed(monkeypatch, direct_url)
    assert version.build_version() == "0.2.0"
    monkeypatch.setenv("THUMP_COMMIT", COMMIT)
    assert version.build_version() == "0.2.0+e79731f87696"
    monkeypatch.setenv("THUMP_COMMIT", "main\r\nX-Evil: 1")
    assert version.build_version() == "0.2.0"


async def test_every_config_pull_names_the_build() -> None:
    cloud = FakeCloud()
    client = cloud.client()
    link = CloudLink(client, await enroll(client, "boot"), clock=lambda: cloud.now)
    await link.pull_config()
    assert cloud.version == version.build_version() != ""


def test_the_docs_run_this_release() -> None:
    docs = (Path(__file__).parents[2] / "docs" / "connector.md").read_text()
    assert set(re.findall(r"ghcr\.io/dragonfoxsl/thump:(\d[\d.]*\d)", docs)) == {installed_version("thump")}
