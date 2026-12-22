"""Isolate individual FCM deliveries from the long-lived push connection."""

import json
import logging
import re
from collections.abc import Callable

from firebase_messaging import FcmPushClient, FcmRegisterConfig
from firebase_messaging.proto.mcs_pb2 import DataMessageStanza

_LOGGER = logging.getLogger(__name__)


def _padded_parameter(header: str, key: str) -> str:
    """Read a single base64url parameter, restoring only omitted padding."""
    values = []
    for part in header.split(";"):
        name, sep, value = part.partition("=")
        if sep and name.strip().lower() == key:
            values.append(value.strip())
    if len(values) != 1 or not re.fullmatch(r"[A-Za-z0-9_-]+={0,2}", values[0]):
        raise ValueError("Missing or invalid FCM parameter")
    value = values[0]
    raw = value.rstrip("=")
    padding = -len(raw) % 4
    if padding == 3 or len(value) - len(raw) > padding:
        raise ValueError("Invalid FCM parameter length")
    return raw + "=" * padding


class ChevroletPushClient(FcmPushClient):
    """Adapt the data-message hook in firebase-messaging 0.4.5 for this receiver."""

    def __init__(
        self, callback: Callable, config: FcmRegisterConfig, credentials: dict,
        *, on_discard: Callable[[str], None],
    ) -> None:
        super().__init__(callback, config, credentials)
        self._on_discard = on_discard

    def _handle_data_message(self, msg: DataMessageStanza) -> None:
        """Handle one delivery and return to the library for acknowledgement.

        The parent dispatcher records the message ID and sends its normal ACK
        after this hook returns. A bad payload must not escape into the socket
        loop or the server can redeliver it on every reconnect. Transport and
        login failures still follow the library's normal recovery path.
        """
        stage = "metadata"
        try:
            fields = {item.key.lower(): item.value for item in msg.app_data}
            if fields.get("message_type") == "deleted_messages":
                return
            key = _padded_parameter(fields["crypto-key"], "dh")
            salt = _padded_parameter(fields["encryption"], "salt")
            stage = "decryption"
            # Keep authenticated decryption in the pinned library. Never fall
            # back to treating an unreadable encrypted message as plaintext.
            body = self._decrypt_raw_data(self.credentials, key, salt, msg.raw_data)
            stage = "payload"
            payload = json.loads(body.decode("utf-8"))
            if not isinstance(payload, dict) or not payload:
                raise ValueError("Expected a notification object")
            stage = "delivery"
            self.callback(payload, msg.persistent_id, self.callback_context)
        except Exception:
            # The decoder and callbacks can raise several exception types.
            # Report fixed labels only, never headers, body, ID or exception text.
            try:
                self._on_discard(stage)
            except Exception:
                _LOGGER.warning("Could not record a discarded Chevrolet notification")
