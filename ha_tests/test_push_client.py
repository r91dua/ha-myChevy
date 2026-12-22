"""Real Firebase message decoding with ephemeral credentials and no network."""

from base64 import urlsafe_b64decode, urlsafe_b64encode
import binascii
import os
from unittest.mock import AsyncMock, Mock

from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
from firebase_messaging import FcmPushClient
from firebase_messaging.fcmregister import FcmRegister
from firebase_messaging.proto.mcs_pb2 import DataMessageStanza, LoginResponse, SelectiveAck
import http_ece
import pytest

from custom_components.chevy_on_demand.google_receiver import firebase_settings
from custom_components.chevy_on_demand.push_client import ChevroletPushClient

pytestmark = pytest.mark.asyncio


@pytest.fixture(scope="session", autouse=True)
def mock_bluetooth_adapters():
    """This suite needs no Bluetooth fixtures."""


@pytest.fixture
def receiver():
    return {"keys": FcmRegister(firebase_settings()).generate_keys(), "gcm": {"app_id": "fixture"}}


def delivery(receiver, identifier, body=b'{"notificationType":"completed"}', *, padded=False):
    """Build an authenticated test delivery using the standard Web Push library."""
    def encode(value):
        text = urlsafe_b64encode(value).decode("ascii")
        return text if padded else text.rstrip("=")

    sender = ec.generate_private_key(ec.SECP256R1())
    public = sender.public_key().public_bytes(Encoding.X962, PublicFormat.UncompressedPoint)
    salt = os.urandom(16)
    encrypted = http_ece.encrypt(
        body, salt=salt, private_key=sender, version="aesgcm",
        dh=urlsafe_b64decode(receiver["keys"]["public"]),
        auth_secret=urlsafe_b64decode(receiver["keys"]["secret"]),
    )
    msg = DataMessageStanza(category="fixture", persistent_id=identifier, raw_data=encrypted)
    setattr(msg, "from", "fixture")
    msg.app_data.add(key="crypto-key", value="dh=" + encode(public))
    msg.app_data.add(key="encryption", value="salt=" + encode(salt))
    msg.app_data.add(key="subtype", value="fixture")
    return msg


async def test_original_padding_error_and_recovery(receiver):
    msg = delivery(receiver, "unpadded")
    original = FcmPushClient(Mock(), firebase_settings(), receiver)
    with pytest.raises(binascii.Error, match="Incorrect padding"):
        original._handle_data_message(msg)
    callback, discard = Mock(), Mock()
    client = ChevroletPushClient(callback, firebase_settings(), receiver, on_discard=discard)
    client._handle_data_message(msg)
    callback.assert_called_once_with({"notificationType": "completed"}, "unpadded", None)
    discard.assert_not_called()


async def test_socket_loop_keeps_processing_and_acknowledges_discarded_messages(receiver):
    callback, discard = Mock(), Mock()
    client = ChevroletPushClient(callback, firebase_settings(), receiver, on_discard=discard)
    # Use the actual listen, dispatch and acknowledgement paths, replacing only I/O.
    client._connect_with_retry = AsyncMock(return_value=True)
    client._login = AsyncMock()
    client._send_msg = AsyncMock()
    first = delivery(receiver, "first", padded=True)
    bad = delivery(receiver, "broken")
    bad.app_data[0].value = "dh=!"
    unreadable = delivery(receiver, "damaged")
    unreadable.raw_data = b"unreadable"
    invalid_json = delivery(receiver, "invalid", b"not JSON")
    last = delivery(receiver, "last")
    last.app_data[0].value += "; keyid=test"
    messages = iter([LoginResponse(), first, bad, unreadable, invalid_json, last])

    async def receive():
        message = next(messages, None)
        if message is None:
            assert client.is_started()
            client.do_listen = False
        return message

    client._receive_msg = receive
    client.do_listen = True
    await client._listen()
    assert [call.args[1] for call in callback.call_args_list] == ["first", "last"]
    assert [call.args[0] for call in discard.call_args_list] == ["metadata", "decryption", "payload"]
    expected = ["first", "broken", "damaged", "invalid", "last"]
    assert client.persistent_ids == expected
    assert [
        SelectiveAck.FromString(call.args[0].extension.data).id[0]
        for call in client._send_msg.await_args_list
    ] == expected
    client._connect_with_retry.assert_awaited_once()
    client._login.assert_awaited_once()


@pytest.mark.parametrize("header", ["", "dh=A", "dh=!!!", "dh=ab===", "dh=aa;dh=bb", "other=aa"])
async def test_bad_headers_do_not_reach_application(receiver, header):
    callback, discard = Mock(), Mock()
    client = ChevroletPushClient(callback, firebase_settings(), receiver, on_discard=discard)
    msg = delivery(receiver, "bad-header")
    msg.app_data[0].value = header
    client._handle_data_message(msg)
    callback.assert_not_called()
    discard.assert_called_once_with("metadata")


async def test_control_message_and_application_errors_are_isolated(receiver, caplog):
    callback = Mock(side_effect=[ValueError("private-text"), None])
    discard = Mock(side_effect=RuntimeError("private-text"))
    client = ChevroletPushClient(callback, firebase_settings(), receiver, on_discard=discard)
    control = DataMessageStanza()
    control.app_data.add(key="message_type", value="deleted_messages")
    client._handle_data_message(control)
    discard.assert_not_called()
    client._handle_data_message(delivery(receiver, "private-id"))
    client._handle_data_message(delivery(receiver, "next"))
    assert callback.call_count == 2
    discard.assert_called_once_with("delivery")
    assert "private-text" not in caplog.text and "private-id" not in caplog.text
