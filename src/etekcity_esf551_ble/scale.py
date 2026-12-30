from __future__ import annotations

import abc
import asyncio
import logging
import time
import platform
from collections.abc import Callable
from typing import Any

from bleak import BleakClient
from bleak.assigned_numbers import AdvertisementDataType
from bleak.backends.characteristic import BleakGATTCharacteristic
from bleak.backends.device import BLEDevice
from bleak.backends.scanner import (
    AdvertisementData,
    BaseBleakScanner,
    get_platform_scanner_backend_type,
)
from bleak_retry_connector import establish_connection

from .data import BluetoothScanningMode, ScaleData, WeightUnit


SYSTEM = platform.system()
IS_LINUX = SYSTEM == "Linux"
IS_MACOS = SYSTEM == "Darwin"


class ScaleSessionError(Exception):
    """Post-connection session setup failed in a way worth retrying.

    Raised by :meth:`GattScale._start_scale_session` when the connection's
    GATT database cannot support a session (e.g. service discovery
    transiently exposed no notify characteristic). The base class responds
    by disconnecting and retrying on the next advertisement, bounded by
    ``GattScale._MAX_CONSECUTIVE_SETUP_FAILURES``.
    """


if IS_LINUX:
    from bleak.args.bluez import BlueZScannerArgs, OrPattern

    PASSIVE_OR_PATTERNS = [
        OrPattern(0, AdvertisementDataType.FLAGS, b"\x02"),
        OrPattern(0, AdvertisementDataType.FLAGS, b"\x06"),
        OrPattern(0, AdvertisementDataType.FLAGS, b"\x1a"),
    ]
    PASSIVE_SCANNER_ARGS = BlueZScannerArgs(or_patterns=PASSIVE_OR_PATTERNS)


class EtekcitySmartFitnessScale(abc.ABC):
    """
    Abstract base class for Etekcity Smart Fitness Scale implementations.

    Handles the parts common to every model regardless of how measurements are
    obtained: BLE scanner setup and lifecycle, address filtering, the
    notification callback, and the cooldown gate that ignores advertisements
    while a cooldown window is open. The base only *checks* the window;
    each subclass decides when to arm it (:class:`GattScale` on disconnect,
    :class:`AdvertisementScale` on delivering a reading). The window is
    disabled by default (``cooldown_seconds=0``) at the transport level —
    a sensible length is hardware knowledge, so the concrete model classes
    set their own defaults. Transport-specific behaviour lives in the
    subclasses' :meth:`_handle_advertisement`.

    Attributes:
        address: The BLE MAC address of the scale
        hw_version: Hardware version string of the connected scale
        sw_version: Software version string of the connected scale
        display_unit: The current display unit of the scale (KG, LB, or ST)
    """

    def __init__(
        self,
        address: str,
        notification_callback: Callable[[ScaleData], None],
        display_unit: WeightUnit = None,
        scanning_mode: BluetoothScanningMode = BluetoothScanningMode.ACTIVE,
        adapter: str | None = None,
        bleak_scanner_backend: BaseBleakScanner = None,
        logger: logging.Logger | None = None,
        *,
        cooldown_seconds: int = 0,
    ) -> None:
        """
        Initialize the scale interface.

        Args:
            address: Bluetooth address of the scale
            notification_callback: Function to call when weight data is received
            display_unit: Preferred weight unit (KG, LB, or ST). Where the model
                          supports it, the scale is instructed to change its
                          display unit to this value.
            scanning_mode: Mode for BLE scanning (ACTIVE or PASSIVE)
            adapter: Bluetooth adapter to use (Linux only)
            bleak_scanner_backend: Optional custom BLE scanner backend
            logger: Optional logger instance. If not provided, uses the library's
                    internal logger.
            cooldown_seconds: Length of the cooldown window during which
                              advertisements are ignored. 0 disables the window.
        """
        # Default to the concrete model's own module logger so callers can keep
        # filtering per model (etekcity_esf551_ble.esf24.scale and friends); an
        # injected logger replaces it everywhere, base class and model alike.
        self._logger = logger or logging.getLogger(type(self).__module__)
        self._logger.info(
            f"Initializing EtekcitySmartFitnessScale for address: {address}"
        )

        self.address = address
        self._hw_version: str | None = None
        self._sw_version: str | None = None
        self._display_unit: WeightUnit | None = None
        self._notification_callback = notification_callback
        self._cooldown_seconds = cooldown_seconds
        self._cooldown_end_time: float = 0

        if bleak_scanner_backend is None:
            scanner_kwargs: dict[str, Any] = {
                "detection_callback": self._advertisement_callback,
                "service_uuids": None,
                "scanning_mode": BluetoothScanningMode.ACTIVE,
                "bluez": {},
                "cb": {},
            }

            if IS_LINUX:
                # Only Linux supports multiple adapters
                if adapter:
                    scanner_kwargs["adapter"] = adapter
                if scanning_mode == BluetoothScanningMode.PASSIVE:
                    scanner_kwargs["bluez"] = PASSIVE_SCANNER_ARGS
                    scanner_kwargs["scanning_mode"] = BluetoothScanningMode.PASSIVE
            elif IS_MACOS:
                # We want mac address on macOS
                scanner_kwargs["cb"] = {"use_bdaddr": True}

            PlatformBleakScanner, _ = get_platform_scanner_backend_type()
            self._scanner = PlatformBleakScanner(**scanner_kwargs)
        else:
            self._scanner = bleak_scanner_backend
            self._scanner.register_detection_callback(self._advertisement_callback)
        self._lock = asyncio.Lock()
        if display_unit is not None:
            self.display_unit = display_unit

    @property
    def hw_version(self) -> str:
        return self._hw_version

    @property
    def sw_version(self) -> str:
        return self._sw_version

    @property
    def display_unit(self):
        return self._display_unit

    @display_unit.setter
    def display_unit(self, value):
        if value is not None:
            self._display_unit = value

    async def _advertisement_callback(
        self, ble_device: BLEDevice, advertisement_data: AdvertisementData
    ) -> None:
        """
        Filter advertisements from the scanner and dispatch the target scale's
        to :meth:`_handle_advertisement`.

        Drops advertisements from other devices, and all advertisements while
        the cooldown window is open.

        Args:
            ble_device: The detected Bluetooth device
            advertisement_data: Advertisement data for the detected device
        """
        if ble_device.address != self.address:
            return

        if self._cooldown_seconds > 0 and time.time() < self._cooldown_end_time:
            self._logger.debug(
                "Ignoring advertisement during cooldown period (cooldown ends at %s)",
                self._cooldown_end_time,
            )
            return

        await self._handle_advertisement(ble_device, advertisement_data)

    @abc.abstractmethod
    async def _handle_advertisement(
        self, ble_device: BLEDevice, advertisement_data: AdvertisementData
    ) -> None:
        """
        Handle an advertisement from the target scale (already filtered by
        address and cooldown).

        Implementations decide what to do with it: connect over GATT
        (:class:`GattScale`) or parse the advertisement payload directly
        (:class:`AdvertisementScale`).

        Args:
            ble_device: The detected Bluetooth device
            advertisement_data: Advertisement data for the detected device
        """

    async def async_start(self) -> None:
        """Start the callbacks."""
        self._logger.debug(
            "Starting EtekcitySmartFitnessScale for address: %s", self.address
        )
        try:
            async with self._lock:
                await self._scanner.start()
        except Exception as ex:
            self._logger.error("Failed to start scanner: %s", ex)
            raise

    async def async_stop(self) -> None:
        """Stop the callbacks."""
        self._logger.debug(
            "Stopping EtekcitySmartFitnessScale for address: %s", self.address
        )
        try:
            async with self._lock:
                await self._scanner.stop()
        except Exception as ex:
            self._logger.error("Failed to stop scanner: %s", ex)
            raise


class GattScale(EtekcitySmartFitnessScale, abc.ABC):
    """
    Base class for scales that deliver measurements over a GATT connection.

    On detecting the target scale's advertisement a connection is established and
    model-specific setup runs in :meth:`_start_scale_session`; measurements then
    arrive via :meth:`_notification_handler`. A cooldown period ignores
    advertisements for a while after a disconnection.

    Unlike the advertisement transport, connecting is the *default* response to
    every advertisement here, and a scale keeps advertising for a few seconds
    after a measurement while it spins down — rejecting connections the whole
    time. Each of those stragglers would otherwise start a futile connect cycle
    that ends in a retry storm, so GATT scales default to a short window rather
    than the transport-level 0. It is short enough to leave an intentional
    re-weigh unaffected; callers that want a different trade-off pass their own.

    A connection can succeed while service discovery transiently comes back
    incomplete, making session setup fail on an otherwise-working scale. Any
    failure in :meth:`_start_scale_session` therefore disconnects and leaves
    the cooldown window closed, so the next advertisement reconnects and re-runs
    discovery. Consecutive failures are bounded: after ``_MAX_CONSECUTIVE_SETUP_FAILURES``
    the cooldown is armed, so a scale whose GATT database genuinely lacks the
    required characteristics doesn't reconnect on every advertisement.
    """

    #: Default cooldown for GATT models, in seconds. See the class docstring.
    DEFAULT_COOLDOWN_SECONDS = 5

    # Consecutive session-setup failures tolerated before arming the cooldown
    # instead of retrying on the next advertisement.
    _MAX_CONSECUTIVE_SETUP_FAILURES = 3

    def __init__(
        self,
        address: str,
        notification_callback: Callable[[ScaleData], None],
        display_unit: WeightUnit = None,
        scanning_mode: BluetoothScanningMode = BluetoothScanningMode.ACTIVE,
        adapter: str | None = None,
        bleak_scanner_backend: BaseBleakScanner = None,
        cooldown_seconds: int = DEFAULT_COOLDOWN_SECONDS,
        logger: logging.Logger | None = None,
    ) -> None:
        """
        Initialize the GATT scale interface.

        Args:
            cooldown_seconds: Cooldown period in seconds during which new
                              advertisements are ignored after a disconnection.
                              Defaults to :data:`DEFAULT_COOLDOWN_SECONDS`;
                              0 disables the window.

        See :meth:`EtekcitySmartFitnessScale.__init__` for the remaining args.
        """
        super().__init__(
            address,
            notification_callback,
            display_unit,
            scanning_mode,
            adapter,
            bleak_scanner_backend,
            logger,
            cooldown_seconds=cooldown_seconds,
        )
        self._client: BleakClient | None = None
        self._initializing: bool = False
        self._background_tasks: set[asyncio.Task] = set()
        self._consecutive_setup_failures: int = 0
        # Set when a session fails on missing characteristics, so that the next
        # connection discovers services again instead of reusing bleak's cache.
        self._skip_services_cache: bool = False
        self._expected_disconnect_client: BleakClient | None = None

    def _spawn_task(self, coro: Any, *, name: str | None = None) -> asyncio.Task:
        """
        Schedule a fire-and-forget coroutine safely.

        Keeps a strong reference to the task until it finishes (CPython only
        weakly references tasks, so an un-stored task can be garbage-collected
        mid-execution) and logs any exception it raises instead of letting it
        vanish silently.
        """
        task = asyncio.create_task(coro, name=name)
        self._background_tasks.add(task)
        task.add_done_callback(self._background_tasks.discard)
        task.add_done_callback(self._log_task_exception)
        return task

    def _log_task_exception(self, task: asyncio.Task) -> None:
        if task.cancelled():
            return
        if (exc := task.exception()) is not None:
            self._logger.error("Background task %s failed: %s", task.get_name(), exc)

    @abc.abstractmethod
    def _notification_handler(
        self, _: BleakGATTCharacteristic, payload: bytearray, name: str, address: str
    ) -> None:
        """
        Handle notifications received from the scale.

        This method processes the raw data received from the scale's notification
        characteristic and calls the notification callback with the parsed data.

        Args:
            _: The GATT characteristic that sent the notification (unused)
            payload: Raw binary data received from the scale
            name: Device name of the scale
            address: Bluetooth address of the scale
        """

    @abc.abstractmethod
    async def _start_scale_session(self, ble_device: BLEDevice) -> None:
        """
        Complete model-specific setup after a connection is established.

        Implementations should perform any characteristic reads and register
        notification callbacks (typically via `self._client.start_notify`).

        Raises :class:`ScaleSessionError` if the connection's GATT database
        cannot support a session. Any exception makes the base class
        disconnect and retry on a later advertisement (bounded).
        """
        raise NotImplementedError

    def _unavailable_callback(self, client: BleakClient) -> None:
        """
        Handle disconnection events from the scale.

        This method is called when the scale disconnects, either intentionally
        or due to connection loss.

        Args:
            client: The BleakClient instance that disconnected
        """
        # A disconnect we initiated in _teardown_client must not arm the
        # cooldown: the retry depends on the very next advertisement getting
        # through. Identity comparison, so a later client's natural
        # disconnect can never be mistaken for our teardown.
        if client is self._expected_disconnect_client:
            self._logger.debug("Scale disconnected (torn down after setup failure)")
            return
        self._logger.debug("Scale disconnected")
        disconnect_time = time.time()
        self._cooldown_end_time = disconnect_time + self._cooldown_seconds
        self._client = None

    async def _teardown_client(self) -> None:
        """Best-effort disconnect and clear of the current client."""
        client, self._client = self._client, None
        if client is None:
            return
        # Set before awaiting: BlueZ fires the disconnect callback during the
        # disconnect() await itself.
        self._expected_disconnect_client = client
        try:
            await client.disconnect()
        except Exception:
            self._logger.debug("Error disconnecting during teardown", exc_info=True)

    def _register_setup_failure(self, reason: str) -> None:
        self._consecutive_setup_failures += 1
        if self._consecutive_setup_failures >= self._MAX_CONSECUTIVE_SETUP_FAILURES:
            self._consecutive_setup_failures = 0
            self._cooldown_end_time = time.time() + self._cooldown_seconds
            self._logger.error(
                "Session setup failed %d consecutive times (%s); giving up "
                "until the cooldown window (%ss) closes",
                self._MAX_CONSECUTIVE_SETUP_FAILURES,
                reason,
                self._cooldown_seconds,
            )
        else:
            self._logger.warning(
                "Session setup failed (%s); disconnected, will retry on the "
                "next advertisement (attempt %d/%d)",
                reason,
                self._consecutive_setup_failures,
                self._MAX_CONSECUTIVE_SETUP_FAILURES,
            )

    async def _handle_advertisement(
        self, ble_device: BLEDevice, _: AdvertisementData
    ) -> None:
        """
        Handle an advertisement from the target scale.

        Establishes a connection to the scale and sets up the necessary
        characteristics and notifications.

        Args:
            ble_device: The detected Bluetooth device
            _: Advertisement data (unused)
        """
        async with self._lock:
            if self._client is not None or self._initializing:
                return

            self._initializing = True

        try:
            try:
                self._logger.debug("Connecting to scale: %s", self.address)
                self._client = await establish_connection(
                    BleakClient,
                    ble_device,
                    self.address,
                    self._unavailable_callback,
                    use_services_cache=not self._skip_services_cache,
                )
                self._logger.debug("Connected to scale: %s", self.address)
            except Exception as ex:
                self._logger.exception(
                    "Could not connect to scale: %s(%s)", type(ex), ex.args
                )
                self._client = None
                return

            if not self._client or not self._client.is_connected:
                await self._teardown_client()
                self._register_setup_failure("client not connected")
                return

            try:
                await self._start_scale_session(ble_device)
            except ScaleSessionError as ex:
                self._skip_services_cache = True
                await self._teardown_client()
                self._register_setup_failure(str(ex))
                return
            except Exception as ex:
                self._logger.exception(
                    "Session setup raised: %s(%s)", type(ex), ex.args
                )
                await self._teardown_client()
                self._register_setup_failure(type(ex).__name__)
                return
            self._consecutive_setup_failures = 0
            self._skip_services_cache = False
        finally:
            self._initializing = False


class AdvertisementScale(EtekcitySmartFitnessScale, abc.ABC):
    """
    Base class for scales that broadcast measurements in their BLE
    advertisements, with no GATT connection.

    Each advertisement from the target scale is passed to :meth:`_parse`; a
    non-``None`` result is wrapped in a :class:`ScaleData` and delivered to the
    notification callback.

    A weigh-in makes the scale re-broadcast its final frame for the whole
    advertising burst, so delivering a reading arms the cooldown window: one
    callback per weigh-in, with the repeated stable frames suppressed until the
    window closes. ``cooldown_seconds=0`` delivers every stable frame.
    """

    # Fallback device name used when the advertisement carries none.
    _model_name: str = ""

    @EtekcitySmartFitnessScale.display_unit.setter
    def display_unit(self, value):
        # Advertisement-only scales report the unit observed in their
        # advertisements; it cannot be commanded. Ignore writes (but log so the
        # caller can tell why a requested unit had no effect).
        if value is not None:
            self._logger.debug(
                "Ignoring display_unit=%s; %s reports the unit observed in "
                "advertisements and cannot set it on the scale",
                value,
                type(self).__name__,
            )

    @abc.abstractmethod
    def _parse(self, payload: bytearray) -> dict[str, float | int] | None:
        """
        Parse a single manufacturer-data payload into a measurements dict.

        Returns None if the payload is invalid or the reading is not usable
        (e.g. not yet stable).
        """

    def _display_unit_for(self, parsed: dict[str, float | int]) -> WeightUnit | None:
        """
        Return the unit shown on the scale's display for this reading.

        Receives the dict from :meth:`_parse` and may ``pop`` a display-unit
        entry out of it so it does not leak into ``measurements``. Defaults to
        None ("unknown").
        """
        return None

    async def _handle_advertisement(
        self, ble_device: BLEDevice, advertisement_data: AdvertisementData
    ) -> None:
        for mfr_bytes in advertisement_data.manufacturer_data.values():
            payload = bytearray(mfr_bytes)
            self._logger.debug(
                "Raw manufacturer data from %s: %s",
                ble_device.address,
                payload.hex(),
            )
            if parsed := self._parse(payload):
                self._logger.debug(
                    "Stable measurement from %s (%s): %s",
                    ble_device.name,
                    ble_device.address,
                    parsed,
                )
                display_unit = self._display_unit_for(parsed)
                scale_data = ScaleData()
                scale_data.name = ble_device.name or self._model_name
                scale_data.address = ble_device.address
                scale_data.display_unit = display_unit
                scale_data.measurements = parsed
                if display_unit is not None:
                    self._display_unit = display_unit
                self._notification_callback(scale_data)
                self._cooldown_end_time = time.time() + self._cooldown_seconds
                return
