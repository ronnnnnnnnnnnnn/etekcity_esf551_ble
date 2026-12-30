"""Unit tests for scale classes."""

import asyncio
from unittest.mock import AsyncMock, Mock, patch

import pytest
from bleak.backends.device import BLEDevice

from src.etekcity_esf551_ble import (
    EFSC651Scale,
    EFSA591SScale,
    ESF24Scale,
    ESF551JPScale,
    ESF551Scale,
    EtekcitySmartFitnessScale,
    FIT8SScale,
    SCALE_CLASSES,
    ScaleModel,
    WeightUnit,
)
from src.etekcity_esf551_ble.efsa591s import protocol as a5

# weight 70.5 kg + impedance 500 ohms, MAC "A9:89:5D:ED:A0:63" (LE), stable, unit=LB.
_FIT8S_ADDRESS = "A9:89:5D:ED:A0:63"
_FIT8S_STABLE_LB = bytes(
    b"\x01\x63\xa0\xed\x5d\x89\xa9\x00\x00\x00\x64\x13\x01\xf4\x01\x01\x01\x00\x00\x00"
)
# Same frame with the stability flag (byte 15) cleared: a settling reading.
_FIT8S_UNSTABLE_LB = _FIT8S_STABLE_LB[:15] + b"\x00" + _FIT8S_STABLE_LB[16:]


def _fit8s_advertisement(payload: bytes):
    """Build a (ble_device, advertisement_data) pair carrying the payload."""
    ble_device = Mock(spec=BLEDevice)
    ble_device.address = _FIT8S_ADDRESS
    ble_device.name = "Fit 8S"
    advertisement_data = Mock()
    advertisement_data.manufacturer_data = {0x1234: payload}
    return ble_device, advertisement_data


@pytest.mark.asyncio
async def test_esf551_scale_initialization():
    """Test ESF-551 scale initialization."""
    callback = Mock()
    scale = ESF551Scale("00:11:22:33:44:55", callback, bleak_scanner_backend=Mock())

    assert scale.address == "00:11:22:33:44:55"
    assert scale._notification_callback == callback
    assert scale._display_unit is None
    assert scale._unit_update_flag is False


@pytest.mark.asyncio
async def test_esf24_scale_initialization():
    """Test ESF-24 scale initialization."""
    callback = Mock()
    scale = ESF24Scale("00:11:22:33:44:55", callback, bleak_scanner_backend=Mock())

    assert scale.address == "00:11:22:33:44:55"
    assert scale._notification_callback == callback
    assert scale.display_unit == WeightUnit.KG
    assert scale._state_mask == 0


@pytest.mark.asyncio
async def test_esf551_scale_notification_handler():
    """Test ESF-551 notification handler uses parser output."""
    callback = Mock()
    scale = ESF551Scale("00:11:22:33:44:55", callback, bleak_scanner_backend=Mock())

    test_payload = b"ignored"
    with patch("src.etekcity_esf551_ble.esf551.scale.parse") as mock_parse:
        mock_parse.return_value = {"weight": 70.5, "display_unit": 0}
        scale._notification_handler("char", test_payload, "test_name", "test_address")

    callback.assert_called_once()
    call_args = callback.call_args[0][0]
    assert call_args.measurements["weight"] == 70.5
    assert call_args.display_unit == WeightUnit.KG


@pytest.mark.asyncio
async def test_esf551_scale_set_display_unit():
    """Test ESF-551 display unit setting."""
    scale = ESF551Scale("00:11:22:33:44:55", Mock(), bleak_scanner_backend=Mock())

    # Test setting different units
    scale.display_unit = WeightUnit.KG
    assert scale._display_unit == WeightUnit.KG
    assert scale._unit_update_flag is True

    scale.display_unit = WeightUnit.LB
    assert scale._display_unit == WeightUnit.LB
    assert scale._unit_update_flag is True

    scale.display_unit = WeightUnit.ST
    assert scale._display_unit == WeightUnit.ST
    assert scale._unit_update_flag is True


@pytest.mark.asyncio
async def test_esf24_notification_handler_delivers_weight_and_impedance():
    """A final ESF-24 frame reaches the callback with both impedance bands."""
    callback = Mock()
    scale = ESF24Scale("00:11:22:33:44:55", callback, bleak_scanner_backend=Mock())

    # Capture-verified final frame: 110.80 kg, 363 Ω at 50 kHz, 308 Ω at 500 kHz.
    scale._notification_handler(
        "char", bytearray.fromhex("100b152b4801016b013445"), "QN-Scale1", "test_address"
    )

    callback.assert_called_once()
    scale_data = callback.call_args[0][0]
    assert scale_data.measurements["weight"] == 110.80
    assert scale_data.measurements["impedance"] == 363
    assert scale_data.measurements["impedance_500khz"] == 308
    assert scale_data.display_unit == WeightUnit.KG
    assert scale_data.address == "test_address"


@pytest.mark.asyncio
async def test_esf24_settling_frames_are_logged_once_per_session():
    """A weigh-in streams dozens of settling frames; only the first is announced."""
    callback = Mock()
    logger = Mock()
    scale = ESF24Scale(
        "00:11:22:33:44:55", callback, bleak_scanner_backend=Mock(), logger=logger
    )
    settling = bytearray.fromhex("100b152b4800016b013445")

    for _ in range(5):
        scale._notification_handler("char", settling, "QN-Scale1", "test_address")

    callback.assert_not_called()
    # Announced once, and never as unrecognized: these frames are understood.
    messages = [c.args[0] for c in logger.debug.call_args_list]
    assert sum("settling" in m for m in messages) == 1
    assert not any("unrecognized" in m for m in messages)


@pytest.mark.asyncio
async def test_esf24_repeated_final_frame_is_delivered_once():
    """The scale repeats its final frame (twice a second for 30 s in the
    integration issue #44 log) until end-measurement lands; one weigh-in
    must reach the callback once and schedule end-measurement once."""
    callback = Mock()
    scale = ESF24Scale("00:11:22:33:44:55", callback, bleak_scanner_backend=Mock())
    scale._spawn_task = Mock(side_effect=lambda coro, name=None: coro.close())
    # 12-byte variant final frame from that log: 89.75 kg, 549 Ω, 504 Ω.
    final = bytearray.fromhex("100b15230f01022501f80083")

    for _ in range(3):
        scale._notification_handler("char", final, "QN-Scale", "test_address")

    callback.assert_called_once()
    assert callback.call_args[0][0].measurements == {
        "weight": 89.75,
        "impedance": 549,
        "impedance_500khz": 504,
    }
    end_calls = [
        c for c in scale._spawn_task.call_args_list
        if c.kwargs.get("name") == "esf24-end-measurement"
    ]
    assert len(end_calls) == 1


# --- ESF-24 vendor byte (library issue #17) ---------------------------------
#
# The scale's unit request carries a per-scale byte at offset 2 that every
# reply must echo: 0x15 on the earlier ESF-24 units, 0xff on the issue #17
# unit. Unanswered, the scale repeats its unit request every ~200 ms and
# never starts a measurement — the issue #17 log.

_ESF24_UNIT_REQUEST_15 = "120f159ea50b44ac043905320000e8"
_ESF24_UNIT_REQUEST_FF = "1210ff7720760003ff040505000a054d"


@pytest.mark.asyncio
async def test_esf24_answers_vendor_ff_unit_request_once_with_echoed_byte():
    logger = Mock()
    scale = ESF24Scale(
        "FF:03:00:76:20:77", Mock(), bleak_scanner_backend=Mock(), logger=logger
    )
    scale._safe_write = AsyncMock()

    for _ in range(4):
        scale._notification_handler(
            "char", bytearray.fromhex(_ESF24_UNIT_REQUEST_FF), "QN-Scale", "addr"
        )
        await asyncio.sleep(0)

    sent = [c.args[0].hex() for c in scale._safe_write.call_args_list]
    assert sent == ["1309ff01102837008b"]
    messages = [c.args[0] for c in logger.debug.call_args_list]
    assert not any("unrecognized" in m for m in messages)


@pytest.mark.asyncio
async def test_esf24_vendor_15_unit_request_reply_is_unchanged():
    scale = ESF24Scale("00:11:22:33:44:55", Mock(), bleak_scanner_backend=Mock())
    scale._safe_write = AsyncMock()

    scale._notification_handler(
        "char", bytearray.fromhex(_ESF24_UNIT_REQUEST_15), "QN-Scale1", "addr"
    )
    await asyncio.sleep(0)

    sent = [c.args[0].hex() for c in scale._safe_write.call_args_list]
    assert sent == ["1309150110283700a1"]


@pytest.mark.asyncio
async def test_esf24_vendor_ff_session_echoes_byte_through_the_weigh_in():
    """Unit request → measurement-init request → final frame, all at 0xff:
    every reply echoes it and the final reaches the callback."""
    callback = Mock()
    scale = ESF24Scale(
        "FF:03:00:76:20:77",
        callback,
        bleak_scanner_backend=Mock(),
        clear_stored_measurements=True,
    )
    scale._safe_write = AsyncMock()

    for hx in (
        _ESF24_UNIT_REQUEST_FF,
        "140bff000001000000001f",  # measurement-init request
        "100bff14f000000000001e",  # settling
        "100bff14f00101fb01f30f",  # final: 53.60 kg, 507 Ω, 499 Ω
    ):
        scale._notification_handler("char", bytearray.fromhex(hx), "QN-Scale", "a")
        await asyncio.sleep(0)

    sent = [c.args[0] for c in scale._safe_write.call_args_list]
    assert [cmd[0:3].hex() for cmd in sent] == ["1309ff", "2008ff", "1f05ff"]
    assert sent[-1].hex() == "1f05ff1033"
    callback.assert_called_once()
    assert callback.call_args[0][0].measurements == {
        "weight": 53.60,
        "impedance": 507,
        "impedance_500khz": 499,
    }


@pytest.mark.asyncio
async def test_esf24_padded_measurement_init_request_gets_set_time():
    """The set-time reply is on the path to a measurement, so a 0x14 frame
    padded past 11 bytes must still be answered."""
    scale = ESF24Scale("00:11:22:33:44:55", Mock(), bleak_scanner_backend=Mock())
    scale._safe_write = AsyncMock()

    scale._notification_handler(
        "char", bytearray.fromhex("140b15000001000000000035"), "QN-Scale", "a"
    )
    await asyncio.sleep(0)

    sent = [c.args[0].hex() for c in scale._safe_write.call_args_list]
    assert [cmd[0:6] for cmd in sent] == ["200815"]


@pytest.mark.asyncio
async def test_esf24_vendor_ff_set_time_ack_sends_stored_query():
    """The 0xff units ack set-time with 21 04 ff 01 25; the vendor app
    answers it with the stored-measurement query, and so do we."""
    logger = Mock()
    scale = ESF24Scale(
        "FF:03:00:76:20:77",
        Mock(),
        bleak_scanner_backend=Mock(),
        clear_stored_measurements=True,
        logger=logger,
    )
    scale._safe_write = AsyncMock()

    for hx in (_ESF24_UNIT_REQUEST_FF, "2104ff0125"):
        scale._notification_handler("char", bytearray.fromhex(hx), "QN-Scale", "a")
        await asyncio.sleep(0)

    sent = [c.args[0].hex() for c in scale._safe_write.call_args_list]
    assert sent[-1] == "2204ff25"
    messages = [c.args[0] for c in logger.debug.call_args_list]
    assert not any("unrecognized" in m for m in messages)


@pytest.mark.asyncio
async def test_esf24_delivers_every_weigh_in_of_one_connection():
    """Issue #17 capture: three weigh-ins in one connection, each final
    preceded by settling frames. Every one must be delivered and ended,
    while a final's back-to-back repeats still are not."""
    callback = Mock()
    scale = ESF24Scale(
        "FF:03:00:76:20:77",
        callback,
        display_unit=WeightUnit.LB,
        bleak_scanner_backend=Mock(),
        clear_stored_measurements=True,
    )
    scale._safe_write = AsyncMock()

    frames = (
        _ESF24_UNIT_REQUEST_FF.replace("0a054d", "000543"),
        "140bff000001000000001f",
        "2104ff0125",
        "2313ff000092a24f32000000000000000000ea",  # store empty
        "100bff035200000000006f",  # settling
        "100bff37a00000000000f1",
        "100bff36740101f501eda9",  # final 1: 139.40 kg (app: 307.4 lb)
        "100bff36740101f501eda9",  # repeat, before end-measurement lands
        "100bff015e000000000079",  # next step-on
        "100bff389a0101f801f4db",  # final 2: 144.90 kg (app: 319.4 lb)
        "100bff06f4000000000014",  # next step-on
        "100bff37a00101fa01fae8",  # final 3: 142.40 kg (app: 314.0 lb)
    )
    for hx in frames:
        scale._notification_handler("char", bytearray.fromhex(hx), "QN-Scale", "a")
        await asyncio.sleep(0)

    assert [c.args[0].measurements for c in callback.call_args_list] == [
        {"weight": 139.40, "impedance": 501, "impedance_500khz": 493},
        {"weight": 144.90, "impedance": 504, "impedance_500khz": 500},
        {"weight": 142.40, "impedance": 506, "impedance_500khz": 506},
    ]
    sent = [c.args[0].hex() for c in scale._safe_write.call_args_list]
    assert [cmd[0:6] for cmd in sent] == [
        "1309ff",
        "2008ff",
        "2204ff",
        "1f05ff",
        "1f05ff",
        "1f05ff",
    ]


@pytest.mark.asyncio
async def test_esf24_session_start_resets_vendor_byte():
    scale = ESF24Scale("FF:03:00:76:20:77", Mock(), bleak_scanner_backend=Mock())
    scale._safe_write = AsyncMock()
    scale._notification_handler(
        "char", bytearray.fromhex(_ESF24_UNIT_REQUEST_FF), "QN-Scale", "addr"
    )
    scale._client = AsyncMock()
    scale._client.services.get_characteristic = Mock(return_value=Mock())
    ble_device = Mock(spec=BLEDevice)
    ble_device.address = "FF:03:00:76:20:77"
    ble_device.name = "QN-Scale"

    await scale._start_scale_session(ble_device)

    # A 0x15 final in the new session is recognized again.
    callback = scale._notification_callback
    scale._notification_handler(
        "char", bytearray.fromhex("100b152b4801016b013445"), "QN-Scale", "addr"
    )
    callback.assert_called_once()


# --- ESF-24 stored offline measurements -------------------------------------
#
# All frames are real captured bytes: the scale acks our set-time command
# with 21 05 15 01 3c, we answer with the 22 04 15 3b query (when enabled),
# and it drains its store as 0x23 records on the same notify characteristic
# as live frames.

_ESF24_SET_TIME_ACK = "210515013c"
_ESF24_STORED_SINGLE = "23141501016e6e73302b48016b013400000000e1"
_ESF24_STORED_BATCH_1 = "2314150601013d5b302bb60000000000000000fd"
_ESF24_STORED_EMPTY = "231415000000000000000000000000000000004c"


@pytest.mark.asyncio
async def test_esf24_set_time_ack_sends_stored_query_when_enabled():
    """The stored query follows the set-time ack, once per session."""
    scale = ESF24Scale(
        "00:11:22:33:44:55",
        Mock(),
        bleak_scanner_backend=Mock(),
        clear_stored_measurements=True,
    )
    scale._safe_write = AsyncMock()

    for _ in range(3):
        scale._notification_handler(
            "char", bytearray.fromhex(_ESF24_SET_TIME_ACK), "QN-Scale1", "test_address"
        )
        await asyncio.sleep(0)

    sent = [c.args[0].hex() for c in scale._safe_write.call_args_list]
    assert sent == ["2204153b"]


@pytest.mark.asyncio
async def test_esf24_stored_query_not_sent_by_default():
    """Flag off (the default): the ack is recognized but no query goes out."""
    logger = Mock()
    scale = ESF24Scale(
        "00:11:22:33:44:55", Mock(), bleak_scanner_backend=Mock(), logger=logger
    )
    scale._safe_write = AsyncMock()

    scale._notification_handler(
        "char", bytearray.fromhex(_ESF24_SET_TIME_ACK), "QN-Scale1", "test_address"
    )
    await asyncio.sleep(0)

    scale._safe_write.assert_not_called()
    # Recognized, not lumped in with unknown payloads.
    messages = [c.args[0] for c in logger.debug.call_args_list]
    assert not any("unrecognized" in m for m in messages)


@pytest.mark.asyncio
async def test_esf24_stored_measurement_frames_never_fire_callback():
    """Drained records are logged and discarded; a live final frame after
    them still goes through untouched."""
    callback = Mock()
    scale = ESF24Scale(
        "00:11:22:33:44:55",
        callback,
        bleak_scanner_backend=Mock(),
        clear_stored_measurements=True,
    )
    scale._safe_write = AsyncMock()

    for hx in (_ESF24_STORED_BATCH_1, _ESF24_STORED_SINGLE, _ESF24_STORED_EMPTY):
        scale._notification_handler(
            "char", bytearray.fromhex(hx), "QN-Scale1", "test_address"
        )
    callback.assert_not_called()

    scale._notification_handler(
        "char", bytearray.fromhex("100b152b4801016b013445"), "QN-Scale1", "test_address"
    )
    assert callback.call_count == 1


@pytest.mark.asyncio
async def test_esf24_stored_frame_with_bad_checksum_is_discarded_with_warning():
    callback = Mock()
    logger = Mock()
    scale = ESF24Scale(
        "00:11:22:33:44:55",
        callback,
        bleak_scanner_backend=Mock(),
        clear_stored_measurements=True,
        logger=logger,
    )

    bad = bytearray.fromhex(_ESF24_STORED_SINGLE)
    bad[-1] ^= 0xFF
    scale._notification_handler("char", bad, "QN-Scale1", "test_address")

    callback.assert_not_called()
    logger.warning.assert_called_once()
    # Distinct from the wrong-length warning, so a log says which check failed.
    assert "checksum" in logger.warning.call_args.args[0]


@pytest.mark.asyncio
async def test_esf24_malformed_stored_frame_warns_rather_than_going_unrecognized():
    """A 0x23 frame the parser can't accept is a protocol anomaly worth
    surfacing — a firmware change to the record layout should not read as
    one more unknown payload. Dispatch is by opcode so the handler sees it."""
    callback = Mock()
    logger = Mock()
    scale = ESF24Scale(
        "00:11:22:33:44:55",
        callback,
        bleak_scanner_backend=Mock(),
        clear_stored_measurements=True,
        logger=logger,
    )

    frames = (
        "2314150401",  # truncated record
        "2313ff04015dcdb6311cd901fc01f00000002e",  # renpho's 19-byte shape
    )
    for hx in frames:
        scale._notification_handler(
            "char", bytearray.fromhex(hx), "QN-Scale1", "test_address"
        )

    callback.assert_not_called()
    warnings = [c.args[0] for c in logger.warning.call_args_list]
    assert len(warnings) == len(frames)
    assert all("length" in w for w in warnings), warnings
    messages = [c.args[0] for c in logger.debug.call_args_list]
    assert not any("unrecognized" in m for m in messages)


@pytest.mark.asyncio
async def test_esf24_empty_store_frame_is_not_unrecognized():
    logger = Mock()
    scale = ESF24Scale(
        "00:11:22:33:44:55", Mock(), bleak_scanner_backend=Mock(), logger=logger
    )

    scale._notification_handler(
        "char", bytearray.fromhex(_ESF24_STORED_EMPTY), "QN-Scale1", "test_address"
    )

    messages = [c.args[0] for c in logger.debug.call_args_list]
    assert not any("unrecognized" in m for m in messages)
    assert any("empty" in m for m in messages)


@pytest.mark.asyncio
async def test_esf24_unrecognized_payload_is_logged_as_unrecognized():
    """A payload that is not a known frame is still reported as unrecognized."""
    callback = Mock()
    logger = Mock()
    scale = ESF24Scale(
        "00:11:22:33:44:55", callback, bleak_scanner_backend=Mock(), logger=logger
    )

    scale._notification_handler(
        "char", bytearray.fromhex("aabbccdd"), "QN-Scale1", "test_address"
    )

    callback.assert_not_called()
    messages = [c.args[0] for c in logger.debug.call_args_list]
    assert sum("unrecognized" in m for m in messages) == 1


@pytest.mark.asyncio
async def test_esf24_logs_every_received_payload():
    """Every frame is dumped at debug so a weigh-in can be reconstructed."""
    callback = Mock()
    logger = Mock()
    scale = ESF24Scale(
        "00:11:22:33:44:55", callback, bleak_scanner_backend=Mock(), logger=logger
    )

    frames = [
        bytearray.fromhex("100b152b4800016b013445"),  # settling
        bytearray.fromhex("100b152b4801016b013445"),  # final
        bytearray.fromhex("ff0102"),  # not an ESF-24 frame at all
    ]
    for frame in frames:
        scale._notification_handler("char", frame, "QN-Scale1", "test_address")

    rx = [c for c in logger.debug.call_args_list if "RX payload" in c.args[0]]
    assert [c.args[1] for c in rx] == [frame.hex() for frame in frames]


@pytest.mark.asyncio
async def test_injected_logger_receives_model_specific_messages():
    """The logger argument covers model messages, not just base-class ones."""
    logger = Mock()
    scale = ESF24Scale(
        "00:11:22:33:44:55", Mock(), bleak_scanner_backend=Mock(), logger=logger
    )

    scale._notification_handler(
        "char", bytearray.fromhex("ff0102"), "QN-Scale1", "test_address"
    )

    messages = [c.args[0] for c in logger.debug.call_args_list]
    assert any("RX payload" in m for m in messages)
    assert any("unrecognized" in m for m in messages)


def test_default_logger_keeps_each_models_own_module_name():
    """Without an injected logger, models stay on their own logger names."""
    esf24 = ESF24Scale("00:11:22:33:44:55", Mock(), bleak_scanner_backend=Mock())
    esf551 = ESF551Scale("00:11:22:33:44:55", Mock(), bleak_scanner_backend=Mock())
    fit8s = FIT8SScale(_FIT8S_ADDRESS, Mock(), bleak_scanner_backend=Mock())
    efsc651 = EFSC651Scale("CF:E9:06:17:9A:46", Mock(), bleak_scanner_backend=Mock())

    assert esf24._logger.name.endswith("esf24.scale")
    assert esf551._logger.name.endswith("esf551.scale")
    assert fit8s._logger.name.endswith("fit8s.scale")
    assert efsc651._logger.name.endswith("efsc651.scale")


def test_efsc651_emits_captured_weight_and_impedance():
    callback = Mock()
    scale = EFSC651Scale("CF:E9:06:17:9A:46", callback, bleak_scanner_backend=Mock())
    scale._key = b"\x01" * 16
    scale._iv = b"\x02" * 16
    plaintext = bytes.fromhex(
        "32323635303933365f5f5f5f5f5f5f5f5f5f5f5f0000"
        "6e2201ad3687002ed8726a0102000002"
    )
    frame = a5.build_frame(1, 0x4422, b"\x00" * 16, a5.CHANNEL_AES)

    with patch(
        "src.etekcity_esf551_ble.efsc651.scale.a5.decrypt_frame_payload",
        return_value=plaintext,
    ):
        scale._handle_frame(frame, "Etekcity Smart Fitness Scale", scale.address)

    callback.assert_called_once()
    scale_data = callback.call_args.args[0]
    assert scale_data.measurements == {"weight": 74.35, "impedance": 488}
    assert scale_data.display_unit == WeightUnit.KG


@pytest.mark.asyncio
async def test_esf24_scale_set_display_unit():
    """Test ESF-24 display unit enforcement."""
    scale = ESF24Scale("00:11:22:33:44:55", Mock(), bleak_scanner_backend=Mock())

    scale.display_unit = WeightUnit.LB
    assert scale.display_unit == WeightUnit.LB

    with pytest.raises(ValueError):
        scale.display_unit = None


@pytest.mark.asyncio
async def test_gatt_models_default_to_a_reconnect_cooldown():
    """GATT scales connect on every advertisement, so they need a window.

    Without one, the stragglers a scale keeps emitting while it spins down
    after a measurement each start a futile connect cycle.
    """
    for cls in (ESF551Scale, ESF24Scale, EFSA591SScale, EFSC651Scale):
        scale = cls("00:11:22:33:44:55", Mock(), bleak_scanner_backend=Mock())
        assert scale._cooldown_seconds == 5, cls.__name__


@pytest.mark.asyncio
async def test_cooldown_default_is_overridable():
    """Callers that know better (e.g. Home Assistant) can widen the window."""
    scale = ESF551Scale(
        "00:11:22:33:44:55", Mock(), bleak_scanner_backend=Mock(), cooldown_seconds=10
    )
    assert scale._cooldown_seconds == 10


@pytest.mark.asyncio
async def test_esf24_write_without_client_is_not_a_warning():
    """Losing the write race with a disconnect is benign, not warning-worthy."""
    logger = Mock()
    scale = ESF24Scale(
        "00:11:22:33:44:55", Mock(), bleak_scanner_backend=Mock(), logger=logger
    )

    await scale._safe_write(bytearray(b"\x00"))

    logger.warning.assert_not_called()
    assert any(
        "no active client" in call.args[0] for call in logger.debug.call_args_list
    )


@pytest.mark.asyncio
async def test_scale_direct_instantiation():
    """Test direct scale instantiation works for both models."""
    callback = Mock()

    # Mock the scanner to avoid event loop issues
    with patch(
        "src.etekcity_esf551_ble.scale.get_platform_scanner_backend_type"
    ) as mock_get_scanner:
        mock_scanner_class = Mock()
        mock_scanner_instance = Mock()
        mock_scanner_class.return_value = mock_scanner_instance
        mock_get_scanner.return_value = (mock_scanner_class, None)

        # Test ESF551 direct instantiation
        esf551_scale = ESF551Scale("00:11:22:33:44:55", callback)
        assert isinstance(esf551_scale, ESF551Scale)

        # Test ESF24 direct instantiation
        esf24_scale = ESF24Scale("00:11:22:33:44:55", callback)
        assert isinstance(esf24_scale, ESF24Scale)


@pytest.mark.asyncio
async def test_fit8s_scale_initialization():
    """FIT8S is an advertisement-based scale sharing the common base class."""
    callback = Mock()
    scale = FIT8SScale(_FIT8S_ADDRESS, callback, bleak_scanner_backend=Mock())

    assert scale.address == _FIT8S_ADDRESS
    assert scale._notification_callback == callback
    assert isinstance(scale, EtekcitySmartFitnessScale)
    # Model-level dedupe default: the cooldown window outlasts the
    # advertising burst so one weigh-in delivers one callback.
    assert scale._cooldown_seconds == 10
    # No GATT machinery on advertisement-based scales.
    assert not hasattr(scale, "_client")


@pytest.mark.asyncio
async def test_fit8s_advertisement_callback_emits_scale_data():
    """A stable FIT8S advertisement is parsed and delivered to the callback."""
    callback = Mock()
    scale = FIT8SScale(_FIT8S_ADDRESS, callback, bleak_scanner_backend=Mock())

    ble_device = Mock(spec=BLEDevice)
    ble_device.address = _FIT8S_ADDRESS
    ble_device.name = "Fit 8S"

    advertisement_data = Mock()
    advertisement_data.manufacturer_data = {0x1234: _FIT8S_STABLE_LB}

    await scale._advertisement_callback(ble_device, advertisement_data)

    callback.assert_called_once()
    scale_data = callback.call_args[0][0]
    assert scale_data.measurements["weight"] == 70.5
    assert scale_data.measurements["impedance"] == 500
    # display_unit comes from the advertisement and is not left in measurements.
    assert scale_data.display_unit == WeightUnit.LB
    assert "display_unit" not in scale_data.measurements
    assert scale.display_unit == WeightUnit.LB
    assert scale_data.name == "Fit 8S"
    assert scale_data.address == _FIT8S_ADDRESS


@pytest.mark.asyncio
async def test_fit8s_advertisement_callback_ignores_other_devices():
    """Advertisements from a different address are ignored."""
    callback = Mock()
    scale = FIT8SScale(_FIT8S_ADDRESS, callback, bleak_scanner_backend=Mock())

    ble_device = Mock(spec=BLEDevice)
    ble_device.address = "00:11:22:33:44:55"
    ble_device.name = "Other"

    advertisement_data = Mock()
    advertisement_data.manufacturer_data = {0x1234: _FIT8S_STABLE_LB}

    await scale._advertisement_callback(ble_device, advertisement_data)
    callback.assert_not_called()


@pytest.mark.asyncio
async def test_fit8s_display_unit_is_observed_not_settable():
    """display_unit can't be commanded on FIT8S; it reflects the advertisement."""
    logger = Mock()
    callback = Mock()
    # A requested unit at construction is ignored (and logged), not stored.
    scale = FIT8SScale(
        _FIT8S_ADDRESS,
        callback,
        WeightUnit.KG,
        bleak_scanner_backend=Mock(),
        logger=logger,
    )
    assert scale.display_unit is None
    assert logger.debug.called

    # After a reading, the getter reflects the unit observed in the advert (LB).
    ble_device = Mock(spec=BLEDevice)
    ble_device.address = _FIT8S_ADDRESS
    ble_device.name = "Fit 8S"
    advertisement_data = Mock()
    advertisement_data.manufacturer_data = {0x1234: _FIT8S_STABLE_LB}
    await scale._advertisement_callback(ble_device, advertisement_data)
    assert scale.display_unit == WeightUnit.LB

    # A later set is still ignored; the observed unit stands.
    logger.debug.reset_mock()
    scale.display_unit = WeightUnit.ST
    assert scale.display_unit == WeightUnit.LB
    assert logger.debug.called


@pytest.mark.asyncio
async def test_fit8s_repeated_stable_frames_within_cooldown_deliver_once():
    # A weigh-in re-broadcasts the final frame for the whole advertising
    # burst; delivering a reading arms the cooldown so only one lands.
    callback = Mock()
    scale = FIT8SScale(_FIT8S_ADDRESS, callback, bleak_scanner_backend=Mock())
    ble_device, advertisement_data = _fit8s_advertisement(_FIT8S_STABLE_LB)

    await scale._advertisement_callback(ble_device, advertisement_data)
    await scale._advertisement_callback(ble_device, advertisement_data)

    assert callback.call_count == 1


@pytest.mark.asyncio
async def test_fit8s_stable_frame_after_cooldown_expiry_delivers_again():
    callback = Mock()
    scale = FIT8SScale(_FIT8S_ADDRESS, callback, bleak_scanner_backend=Mock())
    ble_device, advertisement_data = _fit8s_advertisement(_FIT8S_STABLE_LB)

    await scale._advertisement_callback(ble_device, advertisement_data)
    scale._cooldown_end_time = 0  # simulate the window elapsing
    await scale._advertisement_callback(ble_device, advertisement_data)

    assert callback.call_count == 2


@pytest.mark.asyncio
async def test_fit8s_zero_cooldown_delivers_every_stable_frame():
    callback = Mock()
    scale = FIT8SScale(
        _FIT8S_ADDRESS, callback, bleak_scanner_backend=Mock(), cooldown_seconds=0
    )
    ble_device, advertisement_data = _fit8s_advertisement(_FIT8S_STABLE_LB)

    await scale._advertisement_callback(ble_device, advertisement_data)
    await scale._advertisement_callback(ble_device, advertisement_data)

    assert callback.call_count == 2


@pytest.mark.asyncio
async def test_fit8s_unstable_frame_does_not_arm_cooldown():
    callback = Mock()
    scale = FIT8SScale(_FIT8S_ADDRESS, callback, bleak_scanner_backend=Mock())
    ble_device, settling = _fit8s_advertisement(_FIT8S_UNSTABLE_LB)
    _, final = _fit8s_advertisement(_FIT8S_STABLE_LB)

    await scale._advertisement_callback(ble_device, settling)
    await scale._advertisement_callback(ble_device, final)

    assert callback.call_count == 1


@pytest.mark.asyncio
async def test_advertisement_callback_cooldown():
    with (
        patch(
            "src.etekcity_esf551_ble.scale.get_platform_scanner_backend_type"
        ) as mock_get_scanner_backend,
        patch(
            "src.etekcity_esf551_ble.scale.establish_connection"
        ) as mock_establish_connection,
        patch("src.etekcity_esf551_ble.scale.time.time") as mock_time,
    ):
        mock_scanner = AsyncMock()
        mock_get_scanner_backend.return_value = (
            Mock(return_value=mock_scanner),
            "mock_backend",
        )
        mock_client = AsyncMock()
        mock_client.is_connected = True
        mock_establish_connection.return_value = mock_client

        scale = ESF551Scale(
            "00:11:22:33:44:55",
            Mock(),
            cooldown_seconds=10,
        )
        scale._start_scale_session = AsyncMock()

        ble_device = Mock(spec=BLEDevice)
        ble_device.address = "00:11:22:33:44:55"

        mock_time.return_value = 100
        await scale._advertisement_callback(ble_device, Mock())
        mock_establish_connection.assert_called_once()

        scale._unavailable_callback(mock_client)
        assert scale._cooldown_end_time == 110

        mock_establish_connection.reset_mock()

        mock_time.return_value = 105
        await scale._advertisement_callback(ble_device, Mock())
        mock_establish_connection.assert_not_called()

        mock_time.return_value = 111
        await scale._advertisement_callback(ble_device, Mock())
        mock_establish_connection.assert_called_once()


_ESF551_FINAL_KG = bytearray.fromhex("a502cd1000490161a1000c1b0100003f2d3267010100")


def _esf551jp(callback, display_unit=None):
    return ESF551JPScale(
        "D0:4D:00:AA:BB:CC", callback, display_unit, bleak_scanner_backend=Mock()
    )


@pytest.mark.asyncio
async def test_esf551jp_is_registered_for_its_model():
    assert SCALE_CLASSES[ScaleModel.ESF551JP] is ESF551JPScale
    assert issubclass(ESF551JPScale, ESF551Scale)


@pytest.mark.asyncio
async def test_esf551jp_ignores_requested_display_unit():
    """The Japan-market ESF-551 is kg-only; a requested unit must never arm
    the unit-change write."""
    scale = _esf551jp(Mock(), WeightUnit.LB)
    assert scale._display_unit is None
    assert scale._unit_update_flag is False

    scale.display_unit = WeightUnit.ST
    assert scale._display_unit is None
    assert scale._unit_update_flag is False


@pytest.mark.asyncio
async def test_esf551jp_session_never_writes_unit_command():
    """Issue #15: the unit-change write drops the GATT link on this variant,
    so a session must subscribe without ever writing to the scale."""
    scale = _esf551jp(Mock(), WeightUnit.LB)
    scale._client = AsyncMock()
    scale._client.services.get_characteristic = Mock(return_value=Mock())
    scale._client.read_gatt_char = AsyncMock(return_value=b"R0010V1001")
    # Belt and braces: even a directly armed flag must not reach the wire.
    scale._unit_update_flag = True
    scale._display_unit = WeightUnit.LB

    ble_device = Mock(spec=BLEDevice)
    ble_device.address = "D0:4D:00:AA:BB:CC"
    ble_device.name = "Etekcity Smart Fitness Scale"
    await scale._start_scale_session(ble_device)

    scale._client.write_gatt_char.assert_not_awaited()
    scale._client.start_notify.assert_awaited_once()


@pytest.mark.asyncio
async def test_esf551jp_adopts_observed_unit_from_frame():
    callback = Mock()
    scale = _esf551jp(callback, WeightUnit.LB)

    scale._notification_handler("char", _ESF551_FINAL_KG, "ESF-551", "test_address")

    callback.assert_called_once()
    data = callback.call_args[0][0]
    assert data.display_unit == WeightUnit.KG
    assert data.measurements == {"weight": 72.46}
    assert scale.display_unit == WeightUnit.KG
    assert scale._unit_update_flag is False


_ESF551_LIVE_KG = bytearray.fromhex("a502cc10004d0161a1000c1b0100003d2d3267000100")


def _esf551(callback):
    return ESF551Scale("00:11:22:33:44:55", callback, bleak_scanner_backend=Mock())


def _resent(frame: bytearray) -> bytearray:
    """The same reading re-sent by the scale: next sequence byte, checksum
    recomputed (one's complement of the sum of the other bytes)."""
    copy = bytearray(frame)
    copy[2] = (copy[2] + 1) & 0xFF
    copy[5] = 0
    copy[5] = (~sum(copy)) & 0xFF
    return copy


@pytest.mark.asyncio
async def test_esf551_repeated_final_is_delivered_once():
    """The scale re-sends its final frame tens of ms later. The
    repeat carries a new sequence byte and checksum, so the match must be
    on the reading, not the bytes."""
    callback = Mock()
    scale = _esf551(callback)

    scale._notification_handler("char", _ESF551_FINAL_KG, "ESF-551", "addr")
    scale._notification_handler("char", _resent(_ESF551_FINAL_KG), "ESF-551", "addr")
    scale._notification_handler("char", _ESF551_FINAL_KG, "ESF-551", "addr")

    callback.assert_called_once()
    assert callback.call_args[0][0].measurements == {"weight": 72.46}


@pytest.mark.asyncio
async def test_esf551_live_frame_resets_repeat_guard():
    """A settling frame means a new weigh-in is under way, so an identical
    final after it is a real second reading."""
    callback = Mock()
    scale = _esf551(callback)

    scale._notification_handler("char", _ESF551_FINAL_KG, "ESF-551", "addr")
    scale._notification_handler("char", _ESF551_LIVE_KG, "ESF-551", "addr")
    scale._notification_handler("char", _ESF551_FINAL_KG, "ESF-551", "addr")

    assert callback.call_count == 2


@pytest.mark.asyncio
async def test_esf551_differing_final_is_delivered():
    callback = Mock()
    scale = _esf551(callback)
    other = bytearray(_ESF551_FINAL_KG)
    other[10] = 0x16  # weight 0x011b16 = 72470 → 72.47 kg

    scale._notification_handler("char", _ESF551_FINAL_KG, "ESF-551", "addr")
    scale._notification_handler("char", other, "ESF-551", "addr")

    assert callback.call_count == 2
    assert callback.call_args_list[1][0][0].measurements == {"weight": 72.47}


@pytest.mark.asyncio
async def test_esf551_session_start_resets_repeat_guard():
    callback = Mock()
    scale = _esf551(callback)
    scale._client = AsyncMock()
    scale._client.services.get_characteristic = Mock(return_value=Mock())
    scale._client.read_gatt_char = AsyncMock(return_value=b"R0010V1001")
    ble_device = Mock(spec=BLEDevice)
    ble_device.address = "00:11:22:33:44:55"
    ble_device.name = "ESF-551"

    scale._notification_handler("char", _ESF551_FINAL_KG, "ESF-551", "addr")
    await scale._start_scale_session(ble_device)
    scale._notification_handler("char", _ESF551_FINAL_KG, "ESF-551", "addr")

    assert callback.call_count == 2


@pytest.mark.asyncio
async def test_esf551_logs_every_raw_payload(caplog):
    """Debug logs must carry the raw frame so a weigh-in (and any repeat)
    can be reconstructed from a Home Assistant log alone."""
    import logging

    logger = logging.getLogger("test.esf551.raw")
    scale = ESF551Scale(
        "00:11:22:33:44:55", Mock(), bleak_scanner_backend=Mock(), logger=logger
    )
    with caplog.at_level(logging.DEBUG, logger="test.esf551.raw"):
        scale._notification_handler("char", _ESF551_LIVE_KG, "ESF-551", "addr")
        scale._notification_handler("char", _ESF551_FINAL_KG, "ESF-551", "addr")

    assert _ESF551_LIVE_KG.hex() in caplog.text
    assert _ESF551_FINAL_KG.hex() in caplog.text


@pytest.mark.asyncio
async def test_missing_characteristic_rediscovers_services_on_retry():
    """Issue #18: bleak can keep an incomplete service collection in its cache,
    so the retry must not connect with the cached services again."""
    with patch(
        "src.etekcity_esf551_ble.scale.establish_connection"
    ) as mock_establish_connection:
        incomplete = AsyncMock(is_connected=True)
        incomplete.services.get_characteristic = Mock(return_value=None)
        complete = AsyncMock(is_connected=True)
        complete.services.get_characteristic = Mock(return_value=Mock())
        complete.read_gatt_char = AsyncMock(return_value=b"R0010V1001")
        mock_establish_connection.side_effect = [incomplete, complete, complete]

        scale = ESF551Scale(
            "00:11:22:33:44:55",
            Mock(),
            bleak_scanner_backend=Mock(),
            cooldown_seconds=0,
        )
        ble_device = Mock(spec=BLEDevice)
        ble_device.address = "00:11:22:33:44:55"
        ble_device.name = "Etekcity Smart Fitness Scale"

        def used_cache() -> bool:
            return mock_establish_connection.call_args.kwargs["use_services_cache"]

        await scale._advertisement_callback(ble_device, Mock())
        assert used_cache() is True
        incomplete.disconnect.assert_awaited_once()

        await scale._advertisement_callback(ble_device, Mock())
        assert used_cache() is False
        complete.start_notify.assert_awaited_once()

        # Once a session has started, the cache is used again.
        scale._unavailable_callback(complete)
        await scale._advertisement_callback(ble_device, Mock())
        assert used_cache() is True
