"""Header values of custom tools: encrypted when saved, masked when read, real only for the call itself."""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from cryptography.fernet import Fernet

from packages.config.loader import settings
from packages.connectors.credentials import CredentialConfigurationError
from packages.domain.enums.tool_category import ToolCategory
from packages.tools import headers, webhook
from packages.tools.headers import MASK, encrypt_stored_headers, masked_configuration, protect_headers, reveal_headers

URL = "https://api.example.test/hook"


@pytest.fixture(autouse=True)
def _key(monkeypatch):
    monkeypatch.setattr(settings.rag, "connector_credential_keys", Fernet.generate_key().decode())


def _config(**values):
    return {"url": URL, "method": "POST", "headers": values}


def test_a_value_is_stored_encrypted_returned_masked_and_used_in_full():
    saved = protect_headers(_config(**{"X-Api-Key": "s3cret"}))
    assert "s3cret" not in str(saved)
    assert masked_configuration(saved) == _config(**{"X-Api-Key": MASK})
    assert reveal_headers(saved) == {"X-Api-Key": "s3cret"}


def test_sending_back_the_mask_keeps_the_value_and_leaving_a_header_out_removes_it():
    saved = protect_headers(_config(A="one", B="two"))
    again = protect_headers(_config(A=MASK, C="three"), saved)
    assert reveal_headers(again) == {"A": "one", "C": "three"}


def test_a_hidden_value_is_not_sent_to_another_server():
    saved = protect_headers(_config(A="one"))
    with pytest.raises(ValueError, match="another server"):
        protect_headers({**_config(A=MASK), "url": "https://evil.example.test/hook"}, saved)
    moved = protect_headers({**_config(A=MASK), "url": URL + "/v2"}, saved)
    assert reveal_headers(moved) == {"A": "one"}


@pytest.mark.parametrize(
    "bad", [{"A": MASK}, {"bad name": "x"}, {"A": "x\r\nB: y"}, {"A": {"encrypted": "x"}}, {"A": 1}, "text"]
)
def test_values_that_cannot_be_saved_are_refused(bad):
    with pytest.raises(ValueError):
        protect_headers({"url": URL, "headers": bad})


def test_without_a_key_headers_are_refused_but_other_tools_still_save(monkeypatch):
    monkeypatch.setattr(settings.rag, "connector_credential_keys", None)
    with pytest.raises(CredentialConfigurationError):
        protect_headers(_config(A="one"))
    assert protect_headers({"url": URL}) == {"url": URL}


class _Session:
    def __init__(self, tools):
        self.tools, self.committed = tools, False

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_):
        return False

    async def scalars(self, _):
        return self.tools

    async def commit(self):
        self.committed = True


@pytest.mark.asyncio
async def test_plain_values_from_before_still_work_and_get_encrypted_once():
    tool = SimpleNamespace(configuration=_config(A="old"))
    assert reveal_headers(tool.configuration) == {"A": "old"}

    session = _Session([tool, SimpleNamespace(configuration={"url": URL})])
    assert await encrypt_stored_headers(lambda: session) == 1
    assert session.committed and "old" not in str(tool.configuration)
    assert reveal_headers(tool.configuration) == {"A": "old"}
    assert await encrypt_stored_headers(lambda: session) == 0


@pytest.mark.asyncio
async def test_a_tool_whose_key_is_lost_is_left_out_of_chat(monkeypatch):
    def row(slug, configuration):
        return SimpleNamespace(
            name=slug, slug=slug, description="d", category=ToolCategory.CUSTOM, is_active=True,
            configuration=configuration, timeout_seconds=5, retry_count=0,
        )

    lost = protect_headers(_config(A="one"))
    monkeypatch.setattr(settings.rag, "connector_credential_keys", Fernet.generate_key().decode())

    class _Repository:
        async def list_by_tenant(self, *_, **__):
            return [row("lost", lost), row("fine", protect_headers(_config(A="two")))]

    assert [t.name for t in await webhook.load_custom_tools(_Repository(), None)] == ["fine"]
    assert headers.MASK not in str(lost)
