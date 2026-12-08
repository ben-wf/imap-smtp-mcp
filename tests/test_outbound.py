"""Exercise the controller and SMTP serialization without network access."""

import json
import os
import smtplib
from contextlib import nullcontext
from email import policy
from email.parser import BytesParser
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from imap_smtp_mcp.config import load_config
from imap_smtp_mcp.errors import BackendUnavailableError, InvalidInputError, PermissionDisabledError
from imap_smtp_mcp.oauth import MailCredentials
from imap_smtp_mcp.tool_controller import MailToolController


class SMTP(smtplib.SMTP):
    """Use real send_message and sendmail, replacing network operations."""

    def __init__(self):
        super().__init__()
        self.rejected = set()
        self.recipients = []
        self.messages = []

    def ehlo_or_helo_if_needed(self):
        pass

    def rset(self):
        return 250, b"OK"

    def mail(self, sender, options=()):
        return 250, b"OK"

    def rcpt(self, recipient, options=()):
        if recipient in self.rejected:
            return 550, b"refused"
        self.recipients.append(recipient)
        return 250, b"OK"

    def data(self, msg):
        self.messages.append(msg)
        return 250, b"accepted"


class IMAP:
    def __init__(self):
        self.calls = []
        self.status = "OK"

    def append(self, folder, flags, date, message):
        self.calls.append((folder, flags, message))
        if self.status == "NO":
            return "NO", [b"[TRYCREATE] mailbox missing"]
        return "OK", [b"saved"]


class Adapter:
    def __init__(self, client):
        self.client = client
        self.sessions = 0

    def session(self, user, password):
        self.sessions += 1
        return nullcontext(self.client)


@pytest.fixture
def box(tmp_path):
    env = dict(
        IMAP_HOST="imap.example.org",
        IMAP_PORT="993",
        IMAP_MODE="ssl",
        SMTP_HOST="smtp.example.org",
        SMTP_PORT="465",
        SMTP_MODE="ssl",
        IMAP_SENT_FOLDER="Sent",
        IMAP_TRASH_FOLDER="Trash",
        IMAP_DRAFTS_FOLDER="My Drafts",
        ACTION_CREATE_DRAFT="true",
        AUDIT_LOG_DIR=str(tmp_path),
        OAUTH_DEV_INSECURE_SECRETS="true",
    )
    with patch.dict(os.environ, env, clear=True):
        cfg = load_config()
    smtp, imap = Adapter(SMTP()), Adapter(IMAP())
    controller = MailToolController(cfg, smtp_adapter=smtp, imap_adapter=imap)
    credentials = MailCredentials(
        imap_username="i",
        imap_password="ip",
        smtp_username="s",
        smtp_password="sp",
        sender_email="sender@example.org",
        sender_display_name="Test",
    )

    def call(tool, **fields):
        args = dict(subject="Test", body_text="Grüße", **fields)
        return controller.call_tool(tool, args, credentials, request_id="1", subject="test")

    def audit():
        return [
            json.loads(line) for f in tmp_path.glob("*.log") for line in f.read_text().splitlines()
        ]

    return SimpleNamespace(
        call=call, audit=audit, cfg=cfg, smtp=smtp.client, imap=imap.client, adapters=(smtp, imap)
    )


def parse(raw):
    return BytesParser(policy=policy.default).parsebytes(raw)


TO = ["to@example.org"]
CC = ["cc@example.org"]
BCC = ["hidden@example.org"]
PARENT = "<parent@example.org>"
ROOT = "<root@example.org>"


def test_draft_only(box):
    box.cfg.action_flags["send_email"] = False
    result = box.call(
        "create_draft",
        attachments=[dict(filename="hello.txt", content_type="text/plain", content_base64="SGk=")],
    )
    assert result["created"] and result["folder"] == "My Drafts"
    assert box.adapters[0].sessions == 0
    [(folder, flags, raw)] = box.imap.calls
    assert folder == '"My Drafts"' and r"\Draft" in flags
    assert next(parse(raw).iter_attachments()).get_payload(decode=True) == b"Hi"


def test_disabled_before_network(box):
    box.cfg.action_flags["create_draft"] = False
    with pytest.raises(PermissionDisabledError):
        box.call("create_draft")
    assert not any(a.sessions for a in box.adapters)


@pytest.mark.parametrize("tool", ["send_email", "send_mail", "create_draft"])
def test_headers_and_bcc_privacy(box, tool):
    box.call(
        tool,
        to_addresses=TO,
        cc_addresses=CC,
        bcc_addresses=BCC,
        in_reply_to=PARENT,
        references=[ROOT, PARENT],
    )
    saved = parse(box.imap.calls[0][2])
    assert saved["Bcc"] == BCC[0]
    messages = [saved]
    if tool != "create_draft":
        assert sorted(box.smtp.recipients) == sorted(TO + CC + BCC)
        assert BCC[0].encode() not in box.smtp.messages[0]
        wire = parse(box.smtp.messages[0])
        assert wire["Bcc"] is None
        messages.append(wire)
    for msg in messages:
        assert msg["Cc"] == CC[0]
        assert msg["In-Reply-To"] == PARENT
        assert msg["References"].split() == [ROOT, PARENT]


def test_bcc_only_with_empty_to(box):
    box.call("send_mail", to_addresses=[], bcc_addresses=BCC)
    assert box.smtp.recipients == BCC
    assert BCC[0].encode() not in box.smtp.messages[0]


def test_no_recipient(box):
    with pytest.raises(InvalidInputError):
        box.call("send_email", to_addresses=[])
    assert not any(a.sessions for a in box.adapters)


@pytest.mark.parametrize(
    "field,value",
    [
        ("references", ["<a@example.org>\r\nX-Test: value"]),
        ("in_reply_to", "<a@example.org>\nX-Test: value"),
    ],
)
def test_multiline_rejected(box, field, value):
    with pytest.raises(InvalidInputError):
        box.call("create_draft", **{field: value})
    assert not any(a.sessions for a in box.adapters)


def test_refused_draft(box):
    box.imap.status = "NO"
    with pytest.raises(BackendUnavailableError, match="IMAP rejected"):
        box.call("create_draft")
    assert not box.audit()[-1]["success"]
    assert box.adapters[0].sessions == 0


@pytest.mark.parametrize("tool", ["send_email", "send_mail"])
@pytest.mark.parametrize("copy", ["saved", "failed", "not_requested"])
def test_partial_refusal(box, tool, copy):
    box.smtp.rejected.update(BCC)
    if copy == "failed":
        box.imap.status = "NO"
    result = box.call(
        tool, to_addresses=TO, bcc_addresses=BCC, append_to_sent=copy != "not_requested"
    )
    assert result == {"sent": True, "refused_recipients": BCC, "sent_copy": copy}
    assert box.smtp.recipients == TO and len(box.smtp.messages) == 1
    assert len(box.imap.calls) == int(copy != "not_requested")
    assert box.audit()[-1]["metadata"] == {"refused_count": 1, "sent_copy": copy}
    assert BCC[0] not in json.dumps(box.audit())


def test_all_refused(box):
    box.smtp.rejected.update(BCC)
    with pytest.raises(BackendUnavailableError, match="rejected all"):
        box.call("send_mail", bcc_addresses=BCC)
    assert not box.imap.calls and not box.smtp.messages
    assert not box.audit()[-1]["success"]
    assert BCC[0] not in json.dumps(box.audit())


@pytest.mark.parametrize("field", ["cc_addresses", "bcc_addresses"])
def test_no_to_needed(box, field):
    result = box.call("send_mail", **{field: CC})
    assert result == {"sent": True, "refused_recipients": [], "sent_copy": "saved"}
    assert box.smtp.recipients == CC
    assert parse(box.smtp.messages[0])["To"] is None


def test_invalid_bcc_stays_out_of_normal_log(box):
    with pytest.raises(InvalidInputError):
        box.call("create_draft", bcc_addresses=["private@example.org extra"])
    assert "private@example.org" not in json.dumps(box.audit())


@pytest.mark.parametrize("tool", ["send_email", "send_mail", "create_draft"])
def test_reply_ids_survive_serialization(box, tool):
    mid = "<" + "a" * 64 + "@mail.example.org>"
    chain = [ROOT, "<part.2+tag@[IPv6:2001:db8::1]>", mid] * 12
    box.call(tool, to_addresses=TO, in_reply_to=mid, references=chain)
    for raw in [box.imap.calls[0][2], *box.smtp.messages]:
        # A decoded header could hide invalid MIME encoded words in the wire format.
        headers = dict(parse(raw).raw_items())
        assert headers["In-Reply-To"].split() == [mid]
        assert headers["References"].split() == chain
        assert max(map(len, raw.splitlines())) <= 998


@pytest.mark.parametrize(
    "bad",
    [
        "",
        "not an id",
        "missing@example.org",
        "<a..b@example.org>",
        "<a@>",
        "<ä@example.org>",
        "<a@b> <c@d>",
        "<a@b>\r\n",
        "<" + "x" * 994 + "@b>",
    ],
)
@pytest.mark.parametrize("field", ["in_reply_to", "references"])
def test_invalid_id_before_network(box, field, bad):
    value = bad if field == "in_reply_to" else [ROOT, bad]
    with pytest.raises(InvalidInputError, match=field):
        box.call("send_mail", to_addresses=TO, **{field: value})
    assert not any(a.sessions for a in box.adapters)


def test_largest_id_fits_on_continuation_line(box):
    mid = "<" + "x" * 993 + "@b>"
    box.call("create_draft", in_reply_to=mid)
    raw = box.imap.calls[0][2]
    assert max(map(len, raw.splitlines())) == 998
    assert dict(parse(raw).raw_items())["In-Reply-To"].split() == [mid]


def test_sent_copy_shares_date_and_unique_message_id(box):
    ids = set()
    for _ in range(2):
        box.call("send_email", to_addresses=TO)
        sent = parse(box.smtp.messages[-1])
        saved = parse(box.imap.calls[-1][2])
        assert sent["Date"].datetime.tzinfo is not None
        assert saved["Date"] == sent["Date"]
        assert sent["Message-ID"].endswith("@example.org>")
        assert saved["Message-ID"] == sent["Message-ID"]
        ids.add(sent["Message-ID"])
    assert len(ids) == 2
