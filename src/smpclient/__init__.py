"""Simple Management Protocol (SMP) Client.

This package implements transport layers for the Simple Management Protocol (SMP).
The SMP Protocol defines common management operations for MCUs like firmware
updates, file management, configuration, and statistics retrieval.

Additionally, SMP is extensible, allowing for custom commands to be defined to
meet the specific needs of the product.

### Transports

Transports are optional extras.  Install only the transports you need, or all:

```
smpclient[serial]
smpclient[ble]
smpclient[all]
```

The UDP transport has no additional dependencies and is always available.

### Operating Systems

|   | Windows 11 (x86) | Ubuntu (Arm/x86) | macOS (Arm/x86) |
|---|------------|-------|-------|
| Serial (UART, USB, CAN, ...) | ✅ | ✅ | ✅ |
| Bluetooth Low Energy (BLE)  | ✅ | ✅ | ✅ |
| UDP (Ethernet, Wi-Fi) | ✅ | ✅ | ✅ |

### Examples

Many usage examples are available on
[GitHub](https://github.com/intercreate/smpclient/tree/main/examples)
or in your local clone at `examples/`.

"""

import asyncio
import logging
import traceback
import warnings
from collections.abc import AsyncIterator
from hashlib import sha256
from mmap import mmap
from types import TracebackType
from typing import Final, TypeVar

from pydantic import ValidationError
from pydantic_core import ErrorDetails
from smp import header as smpheader
from smp import message as smpmsg
from typing_extensions import assert_never, deprecated, overload

from smpclient.exceptions import SMPBadSequence, SMPUploadError, SMPValidationException
from smpclient.generics import SMPRequest, TEr1, TEr2, TRep, error, success
from smpclient.requests.file_management import FileDownload, FileUpload
from smpclient.requests.image_management import ImageUploadWrite
from smpclient.requests.os_management import MCUMgrParametersRead
from smpclient.transport import SMPTransport

try:
    from asyncio import timeout  # type: ignore
except ImportError:  # backport for Python3.10 and below
    from async_timeout import timeout  # type: ignore

logger = logging.getLogger(__name__)

TUploadRequest = TypeVar("TUploadRequest", ImageUploadWrite, FileUpload)
"""A single-shot upload request whose `data` field is filled to maximize throughput."""

_UPLOAD_SLOT_DEPRECATION: Final = (
    "`slot` and `image=<bytes>` are deprecated: call `upload(firmware, image=...)`"
)


def _hexdump(frame: bytes) -> str:
    """Format `frame` as an offset/hex/printable-ASCII dump for readable debug logging."""

    def row(offset: int) -> str:
        chunk: Final = frame[offset : offset + 16]
        columns: Final = " ".join(f"{byte:02x}" for byte in chunk)
        printable: Final = "".join(chr(byte) if 0x20 <= byte <= 0x7E else "." for byte in chunk)
        return f"\t{offset:04x}  {columns:<47}  {printable}"

    return "\n".join(row(offset) for offset in range(0, len(frame), 16))


def _format_validation_error(error: ValidationError) -> str:
    def row(detail: ErrorDetails) -> str:
        location: Final = ".".join(str(part) for part in detail["loc"])
        return f"\t\t[{detail['type']}] {detail['msg']}: {location}; input: {detail['input']}"

    return "\n".join(row(detail) for detail in error.errors())


def _validation_failure(
    header: smpheader.Header,
    frame: bytes,
    errors: tuple[tuple[type[smpmsg.Response], ValidationError], ...],
) -> tuple[str, str]:
    """Return the `(summary, details)` describing why `frame` matched none of `errors`' types."""
    summary: Final = (
        "\nFrame could not be parsed as any of:\n"
        f"\t{[response.__name__ for response, _ in errors]}\n"
    )
    details: Final = "\n".join(
        (
            f"Header:\n\t{header}",
            f"Frame:\n{_hexdump(frame)}",
            "Errors:",
            *(
                f"\tCould not be parsed as {response.__name__} because "
                f"{len(error.errors())} error(s):\n{_format_validation_error(error)}"
                for response, error in errors
            ),
        )
    )
    return summary, details


class SMPClient:
    """Create a client to the SMP server `address`, using `transport`.

    This class provides a high-level interface to an SMP server.  Other than
    the `request` method, all methods are abstractions of common SMP routines,
    such as uploading a FW image or downloading a file.

    The `request` method is used to send an SMP request to the server and return
    the response or error.

    Args:
        transport: the `SMPTransport` to use
        address: the address of the SMP server, see `smpclient.transport` for details
        timeout_s: the default timeout in seconds for SMP requests

    Example:
    ```python
    import asyncio
    from smpclient import SMPClient
    from smpclient.requests.os_management import EchoWrite
    from smpclient.transport.ble import SMPBLETransport

    async def main():
        async with SMPClient(SMPBLETransport(), "00:11:22:33:44:55") as client:
            response = await client.request(EchoWrite(d="Hello, World!"))

            if success(response):
                print(f"Response: {response=}")
            elif error(response):
                print(f"Error: {response=}")

    if __name__ == "__main__":
        asyncio.run(main())
    ```
    """

    def __init__(self, transport: SMPTransport, address: str, timeout_s: float = 2.5):  # noqa: DOC301
        self._transport: Final = transport
        self._address: Final = address
        self._timeout_s = timeout_s

    async def connect(self, connect_timeout_s: float | None = None) -> None:
        """Connect to the SMP server.

        Args:
            connect_timeout_s: the timeout for the connection attempt in seconds
        """
        connect_timeout_s = connect_timeout_s if connect_timeout_s is not None else self._timeout_s

        await self._transport.connect(self._address, connect_timeout_s)
        await self._initialize(self._timeout_s)

    async def disconnect(self) -> None:
        """Disconnect from the SMP server."""
        await self._transport.disconnect()

    async def request(
        self, request: SMPRequest[TRep, TEr1, TEr2], timeout_s: float | None = None
    ) -> TRep | TEr1 | TEr2:
        """Make an `SMPRequest` to the SMP server and return the Response or Error.

        Args:
            request: the `SMPRequest` to send
            timeout_s: the timeout for the request in seconds

        Returns:
            The typed and validated Response or Error

        Raises:
            TimeoutError: if the request times out
            SMPBadSequence: if the response sequence does not match the request sequence
            SMPValidationException: if the response cannot be parsed as a Response or Error

        Examples:
        Usage:

        ```python
        response = await client.request(EchoWrite(d="Hello, World!"))
        if success(response):
            print(f"Response: {response=}")
        elif error(response):
            print(f"Error: {response=}")
        else:
            assert_never(response)
        ```

        Type Safety and Exhaustiveness with Generic Typing:

        ```python
        response = await client.request(EchoWrite(d="Hello, World!"))
        reveal_type(response)
        # Revealed type is 'Union[EchoWriteResponse, EchoWriteErrorV1, EchoWriteErrorV2]'
        if success(response):
            reveal_type(response)
            # Revealed type is 'EchoWriteResponse'
        elif error(response):
            reveal_type(response)
            # Revealed type is 'Union[EchoWriteErrorV1, EchoWriteErrorV2]'
            if error_v1(response):
                reveal_type(response)
                # Revealed type is 'EchoWriteErrorV1'
            elif error_v2(response):
                reveal_type(response)
                # Revealed type is 'EchoWriteErrorV2'
            else:
                assert_never(response)
        else:
            assert_never(response)
        ```

        """
        timeout_s = timeout_s if timeout_s is not None else self._timeout_s

        try:
            async with timeout(timeout_s):
                frame = await self._transport.send_and_receive(request.BYTES)
        except asyncio.TimeoutError:
            timeout_message: Final = f"Timeout ({timeout_s}s) waiting for request {request}"
            logger.error(timeout_message)
            raise TimeoutError(timeout_message)

        header = smpheader.Header.loads(frame[: smpheader.Header.SIZE])

        if header.sequence != request.header.sequence:
            raise SMPBadSequence(
                f"Bad sequence {header.sequence}, expected {request.header.sequence}"
            )

        errors: list[tuple[type[smpmsg.Response], ValidationError]] = []
        try:
            return request._Response.loads(frame)  # type: ignore[return-value]
        except ValidationError as error:
            errors.append((request._Response, error))
        try:
            return request._ErrorV1.loads(frame)
        except ValidationError as error:
            errors.append((request._ErrorV1, error))
        try:
            return request._ErrorV2.loads(frame)
        except ValidationError as error:
            errors.append((request._ErrorV2, error))

        summary, details = _validation_failure(header, frame, tuple(errors))
        logger.error(summary + details)
        raise SMPValidationException(summary, details) from None

    @overload
    def upload(
        self,
        firmware: bytes,
        /,
        *,
        image: int = ...,
        upgrade: bool = ...,
        first_timeout_s: float = ...,
        subsequent_timeout_s: float | None = ...,
        use_sha: bool = ...,
    ) -> AsyncIterator[int]: ...

    @overload
    @deprecated("`slot` and `image=<bytes>` are deprecated: call `upload(firmware, image=...)`")
    def upload(
        self,
        firmware: bytes,
        /,
        slot: int = ...,
        upgrade: bool = ...,
        first_timeout_s: float = ...,
        subsequent_timeout_s: float | None = ...,
        use_sha: bool = ...,
    ) -> AsyncIterator[int]: ...

    @overload
    @deprecated("`slot` and `image=<bytes>` are deprecated: call `upload(firmware, image=...)`")
    def upload(
        self,
        /,
        *,
        image: bytes,
        slot: int = ...,
        upgrade: bool = ...,
        first_timeout_s: float = ...,
        subsequent_timeout_s: float | None = ...,
        use_sha: bool = ...,
    ) -> AsyncIterator[int]: ...

    def upload(
        self,
        firmware: bytes | bytearray | mmap | None = None,
        /,
        slot: int | None = None,
        upgrade: bool = False,
        first_timeout_s: float = 40.0,
        subsequent_timeout_s: float | None = None,
        use_sha: bool = True,
        *,
        image: int | bytes | bytearray | mmap | None = None,
    ) -> AsyncIterator[int]:
        """Iteratively upload `firmware` as SMP image number `image`, yielding the offset.

        Args:
            firmware: the `bytes` to upload
            slot: Deprecated; pass `image`.
            upgrade: `True` to mark the image as confirmed.  This is unsafe and
                can cause a boot-loop that could brick the device.  This setting
                should be left at the default `False` and the image should be
                confirmed from within the upgraded application.  Zephyr provides
                [boot_write_img_confirmed()](https://docs.zephyrproject.org/apidoc/latest/group__mcuboot__api.html#ga95ccc9e1c7460fec16b9ce9ac8ad7a72)
                for this purpose.
            first_timeout_s: the timeout for the first `ImageUploadWrite` request
                which might take longer than subsequent requests (e.g. if a big
                chunk of flash memory has to be erased upfront).
            subsequent_timeout_s: the timeout for subsequent `ImageUploadWrite` requests
            use_sha: `True` to include the SHA256 hash of the image in the first
                packet.

                Zephyr's SMP server will fail with `MGMT_ERR.EINVAL` if the
                MTU is too small to include both the SHA256 and the first 32-bytes
                of the image.  Increase the MTU or set `use_sha=False` in this case.
            image: the SMP image number, interpreted by the SMP server (0 for default).
                Deprecated: the `bytes` to upload; pass them as `firmware`.

        Returns:
            An iterator of the image upload offsets, which raises `SMPUploadError`
            if the upload routine fails.
        """
        return self._upload_image(
            *self._resolve_upload_arguments(firmware, image, slot),
            upgrade,
            first_timeout_s,
            subsequent_timeout_s,
            use_sha,
        )

    async def _upload_image(
        self,
        payload: bytes,
        image_number: int,
        upgrade: bool,
        first_timeout_s: float,
        subsequent_timeout_s: float | None,
        use_sha: bool,
    ) -> AsyncIterator[int]:
        subsequent_timeout_s = (
            subsequent_timeout_s if subsequent_timeout_s is not None else self._timeout_s
        )

        response = await self.request(
            self._maximize_upload_packet(
                ImageUploadWrite(
                    off=0,
                    data=b"",
                    image=image_number,
                    len=len(payload),
                    sha=sha256(payload).digest() if use_sha else None,
                    upgrade=upgrade,
                ),
                payload,
            ),
            timeout_s=first_timeout_s,
        )

        if error(response):
            raise SMPUploadError(response)
        elif success(response):
            if response.off is None:
                raise SMPUploadError(f"No offset received: {response=}")
            yield response.off
        else:
            assert_never(response)  # pragma: no cover

        # send chunks until the SMP server reports that the offset is at the end of the image
        while response.off != len(payload):
            response = await self.request(
                self._maximize_upload_packet(
                    ImageUploadWrite(
                        off=response.off,
                        data=b"",
                        len=len(payload) if response.off == 0 else None,
                        image=image_number if response.off == 0 else None,
                        upgrade=upgrade if response.off == 0 else None,
                    ),
                    payload,
                ),
                timeout_s=subsequent_timeout_s,
            )
            if error(response):
                raise SMPUploadError(response)
            elif success(response):
                if response.off is None:
                    raise SMPUploadError(f"No offset received: {response=}")
                yield response.off
            else:
                assert_never(response)  # pragma: no cover

        logger.info("Upload complete")

        if response.match is not None:
            logger.info(f"Server reports {response.match=}")
            if response.match is not True:
                message: Final = f"Upload failed, server reported mismatched SHA256: {response}"
                logger.error(message)
                raise SMPUploadError(message)

    async def upload_file(
        self,
        file_data: bytes,
        file_path: str,
        timeout_s: float | None = None,
    ) -> AsyncIterator[int]:
        """Iteratively upload a `file_data` to `file_path`, yielding the offset.

        Args:
            file_data: the `bytes` to upload
            file_path: the path to upload to
            timeout_s: the timeout for each `FileUpload` request

        Yields:
            int: the offset of the file upload

        Raises:
            SMPUploadError: if the upload routine fails
        """
        timeout_s = timeout_s if timeout_s is not None else self._timeout_s

        response = await self.request(
            self._maximize_upload_packet(
                FileUpload(name=file_path, off=0, data=b"", len=len(file_data)),
                file_data,
            ),
            timeout_s=timeout_s,
        )

        if error(response):
            raise SMPUploadError(response)
        elif success(response):
            if response.off is None:
                raise SMPUploadError(f"No offset received: {response=}")
            yield response.off
        else:
            assert_never(response)  # pragma: no cover

        # send chunks until the SMP server reports that the offset is at the end of the image
        while response.off != len(file_data):
            response = await self.request(
                self._maximize_upload_packet(
                    FileUpload(name=file_path, off=response.off, data=b""), file_data
                ),
                timeout_s=timeout_s,
            )
            if error(response):
                raise SMPUploadError(response)
            elif success(response):
                yield response.off
            else:
                assert_never(response)  # pragma: no cover

        logger.info("Upload complete")

    async def download_file(
        self,
        file_path: str,
        timeout_s: float | None = None,
    ) -> bytes:
        """Download a file from the SMP server.

        Args:
            file_path: the path to download
            timeout_s: the timeout for each `FileDownload` request

        Returns:
            The downloaded file as `bytes`

        Raises:
            SMPUploadError: if the download routine fails
        """
        timeout_s = timeout_s if timeout_s is not None else self._timeout_s

        response = await self.request(FileDownload(off=0, name=file_path), timeout_s=timeout_s)
        file_length = 0

        if error(response):
            raise SMPUploadError(response)
        elif success(response):
            if response.len is None:
                raise SMPUploadError(f"No length received: {response=}")
            file_length = response.len
        else:
            assert_never(response)  # pragma: no cover

        file_data = response.data

        # send chunks until the SMP server reports that the offset is at the end of the image
        while response.off + len(response.data) != file_length:
            response = await self.request(
                FileDownload(off=response.off + len(response.data), name=file_path),
                timeout_s=timeout_s,
            )
            if error(response):
                raise SMPUploadError(response)
            elif success(response):
                file_data += response.data
            else:
                assert_never(response)  # pragma: no cover

        logger.info("Download complete")
        return file_data

    @property
    def address(self) -> str:
        """The SMP server address."""
        return self._address

    async def __aenter__(self) -> "SMPClient":
        await self.connect()
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        if exc_value is not None:
            logger.error(f"Exception in SMPClient:\n{traceback.format_exc()}")
        await self.disconnect()

    @staticmethod
    def _cbor_integer_size(integer: int) -> int:
        """CBOR integers are packed as small as possible."""
        # If the integer is less than 24, then the size is encoded in the same
        # byte as the value.
        # https://datatracker.ietf.org/doc/html/rfc8949#name-core-deterministic-encoding
        return 0 if integer < 24 else 1 if integer <= 0xFF else 2 if integer <= 0xFFFF else 4

    def get_max_cbor_and_data_size(self, request: smpmsg.WriteRequest) -> tuple[int, int]:
        """Given a `WriteRequest`, return the maximum CBOR size and data size.

        Args:
            request: request with all known fields filled out (only an unknown data
                     field may be left at an empty value)

        Returns:
            Tuple of (max_cbor_bytes, max_data_bytes), where:
                max_cbor_bytes: maximum CBOR-encoded bytes this packet will occupy if
                    `max_data_bytes` are all used.
                max_data_bytes: maximum amount of raw payload that can be stuffed into the
                    currently-empty data field.
        """
        # given empty data in the request, how many bytes are available for the data?
        unencoded_bytes_available: Final = self._transport.max_unencoded_size - len(bytes(request))

        # how many bytes are required to encode the data size?
        bytes_required_to_encode_data_size: Final = self._cbor_integer_size(
            unencoded_bytes_available
        )

        # the final data size is the unencoded bytes available minus the bytes
        # required to encode the data size
        data_size: Final = max(0, unencoded_bytes_available - bytes_required_to_encode_data_size)
        # the final CBOR size is the original header length plus the data size
        # plus the bytes required to encode the data size
        cbor_size: Final = request.header.length + data_size + self._cbor_integer_size(data_size)

        return cbor_size, data_size

    @staticmethod
    def _resolve_upload_arguments(
        firmware: bytes | bytearray | mmap | None,
        image: int | bytes | bytearray | mmap | None,
        slot: int | None,
    ) -> tuple[bytes, int]:
        match firmware, image, slot:
            case bytes() | bytearray() | mmap(), None, None:
                return bytes(firmware), 0
            case bytes() | bytearray() | mmap(), int(), None:
                return bytes(firmware), image
            case bytes() | bytearray() | mmap(), None, int():
                warnings.warn(_UPLOAD_SLOT_DEPRECATION, DeprecationWarning, stacklevel=3)
                return bytes(firmware), slot
            case None, bytes() | bytearray() | mmap(), None:
                warnings.warn(_UPLOAD_SLOT_DEPRECATION, DeprecationWarning, stacklevel=3)
                return bytes(image), 0
            case None, bytes() | bytearray() | mmap(), int():
                warnings.warn(_UPLOAD_SLOT_DEPRECATION, DeprecationWarning, stacklevel=3)
                return bytes(image), slot
            case bytes() | bytearray() | mmap(), int(), int():
                raise TypeError("upload() got both `image` and the deprecated `slot`")
            case bytes() | bytearray() | mmap(), bytes() | bytearray() | mmap(), _:
                raise TypeError("upload() got the firmware both positionally and as `image`")
            case None, None | int(), _:
                raise TypeError("upload() requires the firmware as `bytes`")
            case _:
                raise TypeError(
                    "upload() got unsupported argument types: "
                    f"firmware: {type(firmware).__name__}, "
                    f"image: {type(image).__name__}, slot: {type(slot).__name__}"
                )

    def _maximize_upload_packet(self, request: TUploadRequest, data: bytes) -> TUploadRequest:
        """Given an upload request with empty `data`, return the largest packet possible.

        Fills the transport's `max_unencoded_size` so the encoded frame put on the wire
        is as large as the server's reassembly buffer allows (best throughput).  Works
        for any single-shot upload request (`ImageUploadWrite`, `FileUpload`): only
        `header` (with the buffer-filling `length`) and `data` change; every other field
        is carried over from `request`.
        """
        h: Final = request.header
        cbor_size, data_size = self.get_max_cbor_and_data_size(request)

        if data_size > len(data) - request.off:  # final packet
            data_size = len(data) - request.off
            cbor_size = h.length + data_size + self._cbor_integer_size(data_size)

        carried_over: Final = {
            field: getattr(request, field)
            for field in type(request).model_fields
            if field not in ("header", "version", "sequence", "smp_data", "data")
        }
        return type(request)(
            header=smpheader.Header(
                op=h.op,
                version=h.version,
                flags=h.flags,
                length=cbor_size,
                group_id=h.group_id,
                sequence=h.sequence,
                command_id=h.command_id,
            ),
            data=data[request.off : request.off + data_size],
            **carried_over,
        )

    async def _initialize(self, timeout_s: float | None = None) -> None:
        """Gather initialization information from the SMP server."""
        timeout_s = timeout_s if timeout_s is not None else self._timeout_s

        try:
            mcumgr_parameters = await self.request(MCUMgrParametersRead(), timeout_s=timeout_s)
            if success(mcumgr_parameters):
                logger.debug(f"MCUMgr parameters: {mcumgr_parameters}")
                self._transport.initialize(mcumgr_parameters.buf_size)
            elif error(mcumgr_parameters):
                logger.warning(f"Error reading MCUMgr parameters: {mcumgr_parameters}")
            else:
                assert_never(mcumgr_parameters)
        except TimeoutError:
            logger.warning("Timeout waiting for MCUMgr parameters")
