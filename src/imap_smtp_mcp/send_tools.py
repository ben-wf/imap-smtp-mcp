from __future__ import annotations

import re
from email.headerregistry import Address
from email.message import EmailMessage
from typing import Any

from .attachments import (
    AttachmentData,
    decode_attachment_base64,
    normalize_content_type,
    validate_attachment_allowed,
    validate_attachment_filename,
)
from .capabilities import CapabilityError, ensure_action_enabled
from .config import AppConfig
from .errors import BackendUnavailableError, InvalidInputError, PermissionDisabledError
from .imap_adapter import ImapAdapter, encode_mailbox_name
from .smtp_adapter import SmtpAdapter, SmtpAdapterError

EMAIL_PATTERN = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


class SendEmailService:
    def __init__(self, smtp_adapter: SmtpAdapter, imap_adapter: ImapAdapter, config: AppConfig) -> None:
        self._smtp_adapter = smtp_adapter
        self._imap_adapter = imap_adapter
        self._config = config

    def _enforce_action(self, action: str) -> None:
        try:
            ensure_action_enabled(action, self._config)
        except CapabilityError as exc:
            raise PermissionDisabledError(str(exc)) from exc

    def _build_email_message(
        self,
        *,
        from_address: str,
        to_addresses: tuple[str, ...],
        cc_addresses: tuple[str, ...] = (),
        bcc_addresses: tuple[str, ...] = (),
        subject: str,
        body_text: str,
        from_display_name: str | None = None,
        reply_to_address: str | None = None,
        in_reply_to: str | None = None,
        references: tuple[str, ...] = (),
        attachments: tuple[AttachmentData, ...] = (),
        require_recipient: bool = True,
    ) -> EmailMessage:
        """Validate email fields and build a MIME message."""
        if not EMAIL_PATTERN.match(from_address):
            raise InvalidInputError("invalid from address")
        if reply_to_address and not EMAIL_PATTERN.match(reply_to_address):
            raise InvalidInputError("invalid reply-to address")
        if require_recipient and not (to_addresses or cc_addresses or bcc_addresses):
            raise InvalidInputError("at least one recipient is required")
        for addr in (*to_addresses, *cc_addresses, *bcc_addresses):
            if not EMAIL_PATTERN.match(addr):
                raise InvalidInputError(f"invalid recipient address: {addr}")
        if len(attachments) > self._config.attachment_policy.max_count:
            raise InvalidInputError(f"at most {self._config.attachment_policy.max_count} attachments are allowed")
        for attachment in attachments:
            validate_attachment_allowed(attachment.filename, attachment.content_type, len(attachment.content), self._config.attachment_policy)

        msg = EmailMessage()
        if from_display_name:
            msg["From"] = str(Address(display_name=from_display_name, addr_spec=from_address))
        else:
            msg["From"] = from_address
        if reply_to_address:
            msg["Reply-To"] = reply_to_address
        if to_addresses:
            msg["To"] = ", ".join(to_addresses)
        if cc_addresses:
            msg["Cc"] = ", ".join(cc_addresses)
        if bcc_addresses:
            msg["Bcc"] = ", ".join(bcc_addresses)
        if in_reply_to is not None:
            cleaned_reply_to = in_reply_to.strip()
            if cleaned_reply_to:
                if "\r" in cleaned_reply_to or "\n" in cleaned_reply_to:
                    raise InvalidInputError("in_reply_to must be a single line")
                msg["In-Reply-To"] = cleaned_reply_to
        if references:
            cleaned_refs: list[str] = []
            for ref in references:
                cleaned = ref.strip()
                if not cleaned:
                    continue
                if "\r" in cleaned or "\n" in cleaned:
                    raise InvalidInputError("references entries must be single lines")
                cleaned_refs.append(cleaned)
            if cleaned_refs:
                msg["References"] = " ".join(cleaned_refs)
        msg["Subject"] = subject
        msg.set_content(body_text)
        for attachment in attachments:
            maintype, subtype = attachment.content_type.split("/", 1)
            msg.add_attachment(attachment.content, maintype=maintype, subtype=subtype, filename=attachment.filename)
        return msg

    def send_email(
        self,
        smtp_username: str,
        smtp_password: str,
        imap_username: str,
        imap_password: str,
        from_address: str,
        to_addresses: tuple[str, ...],
        subject: str,
        body_text: str,
        from_display_name: str | None = None,
        reply_to_address: str | None = None,
        append_to_sent: bool = True,
        attachments: tuple[AttachmentData, ...] = (),
        cc_addresses: tuple[str, ...] = (),
        bcc_addresses: tuple[str, ...] = (),
        in_reply_to: str | None = None,
        references: tuple[str, ...] = (),
    ) -> None:
        self._enforce_action("send_email")
        msg = self._build_email_message(
            from_address=from_address,
            to_addresses=to_addresses,
            cc_addresses=cc_addresses,
            bcc_addresses=bcc_addresses,
            subject=subject,
            body_text=body_text,
            from_display_name=from_display_name,
            reply_to_address=reply_to_address,
            in_reply_to=in_reply_to,
            references=references,
            attachments=attachments,
            require_recipient=True,
        )

        try:
            with self._smtp_adapter.session(smtp_username, smtp_password) as smtp_client:
                smtp_client.send_message(msg)
        except SmtpAdapterError as exc:
            raise BackendUnavailableError("SMTP backend unavailable") from exc

        if append_to_sent:
            try:
                with self._imap_adapter.session(imap_username, imap_password) as imap_client:
                    imap_client.append(encode_mailbox_name(self._config.sent_folder), None, None, msg.as_bytes())
            except Exception as exc:
                raise BackendUnavailableError("Email sent but failed to append to sent folder") from exc

    def create_draft(
        self,
        imap_username: str,
        imap_password: str,
        from_address: str,
        to_addresses: tuple[str, ...],
        subject: str,
        body_text: str,
        from_display_name: str | None = None,
        reply_to_address: str | None = None,
        attachments: tuple[AttachmentData, ...] = (),
        cc_addresses: tuple[str, ...] = (),
        bcc_addresses: tuple[str, ...] = (),
        in_reply_to: str | None = None,
        references: tuple[str, ...] = (),
    ) -> str:
        """Append an unsent draft message with the \\Draft flag to the configured drafts folder."""
        self._enforce_action("create_draft")
        msg = self._build_email_message(
            from_address=from_address,
            to_addresses=to_addresses,
            cc_addresses=cc_addresses,
            bcc_addresses=bcc_addresses,
            subject=subject,
            body_text=body_text,
            from_display_name=from_display_name,
            reply_to_address=reply_to_address,
            in_reply_to=in_reply_to,
            references=references,
            attachments=attachments,
            require_recipient=False,
        )
        try:
            with self._imap_adapter.session(imap_username, imap_password) as imap_client:
                imap_client.append(encode_mailbox_name(self._config.drafts_folder), r"(\Draft)", None, msg.as_bytes())
        except Exception as exc:
            raise BackendUnavailableError("Failed to append draft to drafts folder") from exc
        return self._config.drafts_folder


def parse_outbound_attachments(raw_attachments: Any, config: AppConfig) -> tuple[AttachmentData, ...]:
    if raw_attachments is None:
        return ()
    if not isinstance(raw_attachments, list):
        raise InvalidInputError("attachments must be an array")
    policy = config.attachment_policy
    if len(raw_attachments) > policy.max_count:
        raise InvalidInputError(f"at most {policy.max_count} attachments are allowed")
    out: list[AttachmentData] = []
    for index, raw in enumerate(raw_attachments):
        if not isinstance(raw, dict):
            raise InvalidInputError(f"attachment {index} must be an object")
        filename_raw = raw.get("filename")
        if not isinstance(filename_raw, str):
            raise InvalidInputError("attachment filename must be a string")
        content_type_raw = raw.get("content_type")
        if not isinstance(content_type_raw, str):
            raise InvalidInputError("attachment content_type is invalid")
        filename = validate_attachment_filename(filename_raw)
        content_type = normalize_content_type(content_type_raw)
        content = decode_attachment_base64(raw.get("content_base64"))
        validate_attachment_allowed(filename, content_type, len(content), policy)
        out.append(AttachmentData(filename=filename, content_type=content_type, content=content))
    return tuple(out)
