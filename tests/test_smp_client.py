"""Tests for `SMPClient`."""

import inspect
import re
import warnings
from collections.abc import AsyncIterator, Callable
from hashlib import sha256
from mmap import mmap
from pathlib import Path
from typing import Final, TypeAlias
from unittest.mock import AsyncMock, PropertyMock, call, patch

import pytest
from smp import header as smphdr
from smp import packet as smppacket
from smp.error import MGMT_ERR
from smp.error import Err as SMPErr
from smp.file_management import (
    FS_MGMT_ERR,
    FileDownloadResponse,
    FileSystemManagementErrorV1,
    FileSystemManagementErrorV2,
    FileUploadResponse,
)
from smp.image_management import (
    IMG_MGMT_ERR,
    ImageManagementErrorV1,
    ImageManagementErrorV2,
    ImageUploadWriteRequest,
    ImageUploadWriteResponse,
)
from smp.os_management import (
    OS_MGMT_RET_RC,
    OSManagementErrorV1,
    OSManagementErrorV2,
    ResetWriteResponse,
)

import smpclient
from smpclient import _UPLOAD_SLOT_DEPRECATION, SMPClient
from smpclient.exceptions import SMPBadSequence, SMPUploadError, SMPValidationException
from smpclient.generics import error, error_v1, error_v2, success
from smpclient.requests.file_management import FileDownload, FileUpload
from smpclient.requests.image_management import ImageUploadWrite
from smpclient.requests.os_management import ResetWrite
from smpclient.transport.serial import (
    BufferParams,
    BufferSize,
    SMPSerialRawTransport,
    SMPSerialTransport,
)

FRAME_OVERHEAD = smppacket.FRAME_LENGTH_STRUCT.size + smppacket.CRC16_STRUCT.size
"""The SMP serial frame's 2-byte length + 2-byte CRC16 that share the decoded buffer."""


class SMPMockTransport:
    """Satisfies the `SMPTransport` `Protocol`."""

    def __init__(self) -> None:
        self.connect = AsyncMock()
        self.disconnect = AsyncMock()
        self.send = AsyncMock()
        self.receive = AsyncMock()
        self._smp_server_transport_buffer_size: int | None = None
        self.initialize = AsyncMock()
        self._mtu = 0
        self._max_unencoded_size = 0

    @property
    def mtu(self) -> int:
        return self._mtu

    @property
    def max_unencoded_size(self) -> int:
        return self._max_unencoded_size

    async def send_and_receive(self, data: bytes) -> bytes:
        await self.send(data)
        return await self.receive()


def test_constructor() -> None:
    m = SMPMockTransport()
    s = SMPClient(m, "address")
    assert s._transport is m
    assert s._address == "address"


@pytest.mark.asyncio
async def test_connect() -> None:
    m = SMPMockTransport()
    s = SMPClient(m, "address", 5.0)
    s._initialize = AsyncMock()  # type: ignore
    await s.connect()

    m.connect.assert_awaited_once_with("address", 5.0)
    s._initialize.assert_awaited_once_with(5.0)


@pytest.mark.asyncio
async def test_request() -> None:
    m = SMPMockTransport()
    s = SMPClient(m, "address")

    req = ResetWrite()
    m.receive.return_value = ResetWriteResponse(sequence=req.header.sequence).BYTES
    rep = await s.request(req)
    m.send.assert_has_awaits([call(req.BYTES)])
    m.receive.assert_awaited()
    assert type(rep) is req._Response
    assert success(rep) is True
    assert error(rep) is False
    assert error_v1(rep) is False
    assert error_v2(rep) is False

    # test that a bad sequence raises `SMPBadSequence`
    req = ResetWrite()
    m.receive.return_value = ResetWriteResponse(sequence=req.header.sequence + 1).BYTES
    with pytest.raises(SMPBadSequence):
        await s.request(req)

    # test that a genric MGMT_ERR error response is parsed
    req = ResetWrite()
    m.receive.return_value = OSManagementErrorV1(
        header=smphdr.Header(
            op=smphdr.OP.WRITE_RSP,
            version=smphdr.Version.V1,
            flags=smphdr.Flag(0),
            length=5,
            group_id=req.header.group_id,
            sequence=req.header.sequence,
            command_id=req.header.command_id,
        ),
        rc=MGMT_ERR.ENOTSUP,
    ).BYTES

    rep = await s.request(req)
    m.send.assert_has_awaits([call(req.BYTES)])
    m.receive.assert_awaited()
    assert success(rep) is False
    assert error_v2(rep) is False
    assert error(rep) is True
    assert error_v1(rep) is True
    if error_v1(rep):
        assert rep.rc == MGMT_ERR.ENOTSUP
    else:
        raise AssertionError(f"Unexpected response type: {type(rep)}")

    # test that an OS_MGMT_RET_RC error response is parsed
    req = ResetWrite()
    # _header = ResetWriteResponse(sequence=req.header.sequence).header
    header = smphdr.Header(
        op=smphdr.OP.WRITE_RSP,
        version=smphdr.Version.V2,
        flags=smphdr.Flag(0),
        length=17,
        group_id=smphdr.GroupId.OS_MANAGEMENT,
        sequence=req.sequence,
        command_id=smphdr.CommandId.OSManagement.RESET,
    )
    m.receive.return_value = OSManagementErrorV2(
        header=header,
        err=SMPErr[OS_MGMT_RET_RC](rc=OS_MGMT_RET_RC.UNKNOWN, group=smphdr.GroupId.OS_MANAGEMENT),
    ).BYTES

    rep = await s.request(req)
    m.send.assert_has_awaits([call(req.BYTES)])
    m.receive.assert_awaited()
    assert success(rep) is False
    assert error(rep) is True
    assert error_v1(rep) is False
    assert error_v2(rep) is True
    if error_v2(rep):
        assert rep.err.rc == OS_MGMT_RET_RC.UNKNOWN
    else:
        raise AssertionError(f"Unexpected response type: {type(rep)}")


@pytest.mark.asyncio
async def test_request_unparseable_frame() -> None:
    """A frame matching none of the Response/ErrorV1/ErrorV2 types raises with diagnostics."""
    m = SMPMockTransport()
    s = SMPClient(m, "address")

    req = ResetWrite()
    # A frame from a different group/command can be parsed as none of `ResetWrite`'s types.
    m.receive.return_value = ImageUploadWriteResponse(sequence=req.header.sequence, off=0).BYTES

    with pytest.raises(SMPValidationException) as exc_info:
        await s.request(req)

    assert req._Response.__name__ in exc_info.value.msg
    assert "Header:" in exc_info.value.details
    assert "Frame:" in exc_info.value.details
    assert req._ErrorV1.__name__ in exc_info.value.details
    assert req._ErrorV2.__name__ in exc_info.value.details


@pytest.mark.asyncio
async def test_upload() -> None:
    m = SMPMockTransport()
    s = SMPClient(m, "address", 2.5)

    s.request = AsyncMock()  # type: ignore

    m._mtu = 498
    m._max_unencoded_size = 498

    chunk_size = 415  # max chunk given MTU

    image = bytes([i % 255 for i in range(4097)])
    req = ImageUploadWrite(
        off=0,
        data=image[:chunk_size],
        image=0,
        len=len(image),
        sha=sha256(image).digest(),
        upgrade=False,
    )

    u = s.upload(image)
    h = req.header

    s.request.return_value = ImageUploadWrite._Response.get_default()(off=415)  # type: ignore
    offset = await anext(u)
    assert offset == 415
    s.request.assert_awaited_once_with(
        ImageUploadWrite(
            header=smphdr.Header(
                op=h.op,
                version=h.version,
                flags=h.flags,
                length=h.length,
                group_id=h.group_id,
                sequence=(h.sequence + 2) % 0xFF,
                command_id=h.command_id,
            ),
            off=0,
            data=image[:chunk_size],
            image=0,
            len=len(image),
            sha=sha256(image).digest(),
            upgrade=False,
        ),
        timeout_s=40.000,
    )

    s.request.return_value = ImageUploadWrite._Response.get_default()(off=415 + 474)  # type: ignore
    offset = await anext(u)
    assert offset == 415 + 474
    s.request.assert_awaited_with(
        ImageUploadWrite(
            header=smphdr.Header(
                op=h.op,
                version=h.version,
                flags=h.flags,
                length=h.length,
                group_id=h.group_id,
                sequence=(h.sequence + 4) % 0xFF,
                command_id=h.command_id,
            ),
            off=415,
            data=image[415 : 415 + 474],
        ),
        timeout_s=2.5,
    )

    # assert that upload() raises SMPUploadError
    s.request.return_value = ImageManagementErrorV1(
        header=smphdr.Header(
            op=req.header.op,
            version=req.header.version,
            flags=req.header.flags,
            length=5,
            group_id=req.header.group_id,
            sequence=(req.header.sequence + 6) % 0xFF,
            command_id=req.header.command_id,
        ),
        rc=MGMT_ERR.ECORRUPT,
    )
    with pytest.raises(SMPUploadError) as e:
        _ = await anext(u)
    assert e.value.args[0].rc == MGMT_ERR.ECORRUPT
    u = s.upload(image)
    h = req.header
    s.request.return_value = ImageManagementErrorV2(
        header=smphdr.Header(
            op=req.header.op,
            version=req.header.version,
            flags=req.header.flags,
            length=17,
            group_id=req.header.group_id,
            sequence=(req.header.sequence + 7) % 0xFF,
            command_id=req.header.command_id,
        ),
        err=SMPErr(  # type: ignore
            rc=IMG_MGMT_ERR.FLASH_WRITE_FAILED, group=smphdr.GroupId.IMAGE_MANAGEMENT
        ).model_dump(),
    )
    with pytest.raises(SMPUploadError) as e:
        _ = await anext(u)
    assert e.value.args[0].err.rc == IMG_MGMT_ERR.FLASH_WRITE_FAILED


UploadCall: TypeAlias = Callable[[SMPClient, bytes], AsyncIterator[int]]


def _single_chunk_upload_client() -> SMPClient:
    m = SMPMockTransport()
    m._mtu = 498
    m._max_unencoded_size = 498
    s = SMPClient(m, "address")
    s.request = AsyncMock(  # type: ignore
        return_value=ImageUploadWrite._Response.get_default()(off=64)  # type: ignore
    )
    return s


_FIRMWARE: Final = bytes(range(64))


def _mmap_of(firmware: bytes) -> mmap:
    mapping: Final = mmap(-1, len(firmware))
    mapping[:] = firmware
    return mapping


_UPLOAD_CALLS: Final[tuple[tuple[UploadCall, int], ...]] = (
    (lambda s, firmware: s.upload(firmware), 0),
    (lambda s, firmware: s.upload(firmware, image=2), 2),
    (lambda s, firmware: s.upload(firmware, image=1, upgrade=True, use_sha=False), 1),
    (
        lambda s, firmware: s.upload(bytearray(firmware), image=2),  # type: ignore[call-overload]
        2,
    ),
    (
        lambda s, firmware: s.upload(_mmap_of(firmware), image=2),  # type: ignore[call-overload]
        2,
    ),
)

_DEPRECATED_UPLOAD_CALLS: Final[tuple[tuple[UploadCall, int], ...]] = (
    (lambda s, firmware: s.upload(firmware, 2), 2),  # type: ignore[deprecated]
    (lambda s, firmware: s.upload(firmware, slot=2), 2),  # type: ignore[deprecated]
    (lambda s, firmware: s.upload(firmware, 1, True, 40.0, None, False), 1),  # type: ignore[deprecated]
    (lambda s, firmware: s.upload(image=firmware), 0),  # type: ignore[deprecated]
    (lambda s, firmware: s.upload(image=firmware, slot=2), 2),  # type: ignore[deprecated]
    (
        lambda s, firmware: s.upload(image=bytearray(firmware)),  # type: ignore[call-overload]
        0,
    ),
    (
        lambda s, firmware: s.upload(_mmap_of(firmware), 2),  # type: ignore[call-overload]
        2,
    ),
    (
        lambda s, firmware: s.upload(image=_mmap_of(firmware)),  # type: ignore[call-overload]
        0,
    ),
)

_INVALID_UPLOAD_CALLS: Final[tuple[tuple[UploadCall, str], ...]] = (
    (
        lambda s, firmware: s.upload(firmware, image=2, slot=2),  # type: ignore[call-overload]
        "both `image` and the deprecated `slot`",
    ),
    (
        lambda s, firmware: s.upload(firmware, image=firmware),  # type: ignore[call-overload]
        "both positionally and as `image`",
    ),
    (
        lambda s, firmware: s.upload(),  # type: ignore[call-overload]
        "requires the firmware",
    ),
    (
        lambda s, firmware: s.upload(slot=2),  # type: ignore[call-overload]
        "requires the firmware",
    ),
    (
        lambda s, firmware: s.upload(firmware, image="2"),  # type: ignore[call-overload]
        "unsupported argument types: firmware: bytes, image: str, slot: NoneType",
    ),
    (
        lambda s, firmware: s.upload(firmware, slot=2.0),  # type: ignore[call-overload]
        "unsupported argument types: firmware: bytes, image: NoneType, slot: float",
    ),
    (
        lambda s, firmware: s.upload(memoryview(firmware)),  # type: ignore[call-overload]
        "unsupported argument types: firmware: memoryview, image: NoneType, slot: NoneType",
    ),
)


@pytest.mark.asyncio
@pytest.mark.parametrize("upload, image", _UPLOAD_CALLS)
async def test_upload_image_does_not_warn(upload: UploadCall, image: int) -> None:
    s = _single_chunk_upload_client()

    with warnings.catch_warnings():
        warnings.simplefilter("error")
        assert [offset async for offset in upload(s, _FIRMWARE)] == [64]

    assert s.request.await_args.args[0].image == image  # type: ignore


@pytest.mark.asyncio
@pytest.mark.parametrize("upload, image", _DEPRECATED_UPLOAD_CALLS)
async def test_upload_slot_is_deprecated(upload: UploadCall, image: int) -> None:
    s = _single_chunk_upload_client()

    with pytest.warns(DeprecationWarning, match=re.escape(_UPLOAD_SLOT_DEPRECATION)) as record:
        uploads = upload(s, _FIRMWARE)

    assert [(warning.filename, warning.lineno) for warning in record] == [
        (upload.__code__.co_filename, upload.__code__.co_firstlineno)
    ]
    assert [offset async for offset in uploads] == [64]
    assert s.request.await_args.args[0].image == image  # type: ignore
    assert s.request.await_args.args[0].data == _FIRMWARE  # type: ignore


@pytest.mark.parametrize("upload, message", _INVALID_UPLOAD_CALLS)
def test_upload_invalid_arguments_raise_type_error_at_the_call(
    upload: UploadCall, message: str
) -> None:
    s = _single_chunk_upload_client()

    with pytest.raises(TypeError, match=re.escape(message)):
        upload(s, _FIRMWARE)

    s.request.assert_not_awaited()  # type: ignore


def test_upload_deprecated_overloads_repeat_the_warning_literally() -> None:
    """PEP 702 type checkers read a `@deprecated` message only from a string literal."""
    assert inspect.getsource(smpclient).count(f'@deprecated("{_UPLOAD_SLOT_DEPRECATION}")') == 2


@pytest.mark.asyncio
async def test_upload_image_is_sent_on_the_first_chunk_only() -> None:
    m = SMPMockTransport()
    m._mtu = 498
    m._max_unencoded_size = 498
    s = SMPClient(m, "address")
    s.request = AsyncMock()  # type: ignore

    firmware = bytes([i % 255 for i in range(4097)])
    u = s.upload(firmware, image=2)

    s.request.return_value = ImageUploadWrite._Response.get_default()(off=415)  # type: ignore
    assert await anext(u) == 415
    assert s.request.await_args.args[0].image == 2  # type: ignore

    s.request.return_value = ImageUploadWrite._Response.get_default()(off=415 + 474)  # type: ignore
    assert await anext(u) == 415 + 474
    assert s.request.await_args.args[0].image is None  # type: ignore
    assert s.request.await_args.args[0].off == 415  # type: ignore


@patch("tests.test_smp_client.SMPMockTransport.mtu", new_callable=PropertyMock)
@patch("tests.test_smp_client.SMPMockTransport.max_unencoded_size", new_callable=PropertyMock)
@pytest.mark.asyncio
@pytest.mark.parametrize("mtu", [124, 127, 251, 498, 512, 1024, 2048, 4096, 8192])
async def test_upload_hello_world_bin(
    mock_mtu: PropertyMock, mock_max_unencoded_size: PropertyMock, mtu: int
) -> None:
    mock_mtu.return_value = mtu
    mock_max_unencoded_size.return_value = mtu

    with open(
        str(Path("tests", "fixtures", "zephyr-v3.5.0-2795-g28ff83515d", "hello_world.signed.bin")),
        "rb",
    ) as f:
        image = f.read()

    m = SMPMockTransport()
    s = SMPClient(m, "address")

    accumulated_image = bytearray([])

    async def mock_request(
        request: ImageUploadWrite, timeout_s: float = 120.000
    ) -> ImageUploadWriteResponse:
        accumulated_image.extend(request.data)
        return ImageUploadWrite._Response.get_default()(off=request.off + len(request.data))  # type: ignore # noqa

    s.request = mock_request  # type: ignore

    async for _ in s.upload(image):
        pass

    assert accumulated_image == image


@pytest.mark.asyncio
@pytest.mark.parametrize("max_smp_encoded_frame_size", [128, 256, 512, 1024, 2048, 4096, 8192])
@pytest.mark.parametrize("line_buffers", [1, 2, 3, 4, 8])
async def test_upload_hello_world_bin_encoded(
    max_smp_encoded_frame_size: int, line_buffers: int
) -> None:
    with open(
        str(Path("tests", "fixtures", "zephyr-v3.5.0-2795-g28ff83515d", "hello_world.signed.bin")),
        'rb',
    ) as f:
        image = f.read()

    line_length = max_smp_encoded_frame_size // line_buffers
    if line_length < 82:  # TODO: get better coverage
        pytest.skip("The line buffer size is too small")

    m = SMPSerialTransport(
        fragmentation_strategy=BufferParams(
            line_length=line_length,
            line_buffers=line_buffers,
        )
    )
    s = SMPClient(m, "address")
    # MTU is line_length * line_buffers, which may be <= max_smp_encoded_frame_size
    # due to integer division
    assert s._transport.mtu == line_length * line_buffers
    assert s._transport.mtu <= max_smp_encoded_frame_size

    packets: list[bytes] = []

    def mock_write(data: bytes) -> int:
        """Accumulate the raw packets in the global `packets`."""
        packets.append(data)
        return len(data)

    s._transport._conn.write = mock_write  # type: ignore
    type(s._transport._conn).out_waiting = 0  # type: ignore

    async def mock_request(
        request: ImageUploadWrite, timeout_s: float = 120.000
    ) -> ImageUploadWriteResponse:
        # call the real send method (with write mocked) but don't bother with receive
        # this does provide coverage for the MTU-limited encoding done in the send method
        await s._transport.send(request.BYTES)
        return ImageUploadWrite._Response.get_default()(off=request.off + len(request.data))  # type: ignore # noqa

    s.request = mock_request  # type: ignore

    assert s._transport.max_unencoded_size < s._transport.mtu, (
        "The serial transport has encoding overhead"
    )

    async for _ in s.upload(image):
        pass

    reconstructed_image = bytearray([])

    decoder = smppacket.decode()
    next(decoder)

    for packet in packets:
        try:
            decoder.send(packet)
        except StopIteration as e:
            reconstructed_request = ImageUploadWriteRequest.loads(e.value)
            reconstructed_image.extend(reconstructed_request.data)

            decoder = smppacket.decode()
            next(decoder)

    assert reconstructed_image == image


@pytest.mark.asyncio
@pytest.mark.parametrize("mtu", [128, 256, 512, 1024, 2048, 4096, 8192])
async def test_upload_hello_world_bin_raw(mtu: int) -> None:
    with open(
        str(Path("tests", "fixtures", "zephyr-v3.5.0-2795-g28ff83515d", "hello_world.signed.bin")),
        'rb',
    ) as f:
        image = f.read()

    m = SMPSerialRawTransport(mtu=mtu)
    s = SMPClient(m, "address")
    assert s._transport.mtu == mtu
    assert s._transport.max_unencoded_size == mtu, "The raw transport has no encoding overhead"

    packets: list[bytes] = []

    def mock_write(data: bytes) -> int:
        """Accumulate the raw packets in the global `packets`."""
        packets.append(data)
        return len(data)

    s._transport._conn.write = mock_write  # type: ignore

    async def mock_request(
        request: ImageUploadWrite, timeout_s: float = 120.000
    ) -> ImageUploadWriteResponse:
        # call the real send method (with write mocked) but don't bother with receive
        # this provides coverage for the MTU-limited chunking done by SMPClient.upload
        await s._transport.send(request.BYTES)
        return ImageUploadWrite._Response.get_default()(off=request.off + len(request.data))  # type: ignore # noqa

    s.request = mock_request  # type: ignore

    # `out_waiting` is a property on the real Serial class - scope the patch so it
    # restores cleanly when the test finishes.
    with patch.object(type(s._transport._conn), 'out_waiting', 0):  # type: ignore
        async for _ in s.upload(image):
            pass

    # Each captured write is one complete SMP message [header][payload], no decoding needed.
    reconstructed_image = bytearray([])
    for packet in packets:
        reconstructed_image.extend(ImageUploadWriteRequest.loads(packet).data)

    assert reconstructed_image == image


@pytest.mark.asyncio
async def test_upload_file() -> None:
    m = SMPMockTransport()
    s = SMPClient(m, "address", 2.5)

    s.request = AsyncMock()  # type: ignore

    m._mtu = 498
    m._max_unencoded_size = 498

    chunk_size = 455  # max chunk given MTU

    data = bytes([i % 255 for i in range(4097)])
    req = FileUpload(off=0, data=data[:chunk_size], len=len(data), name="test.txt")

    u = s.upload_file(data, file_path="test.txt")
    h = req.header

    s.request.return_value = FileUpload._Response.get_default()(off=455)  # type: ignore
    offset = await anext(u)
    assert offset == 455
    s.request.assert_awaited_once_with(
        FileUpload(
            header=smphdr.Header(
                op=h.op,
                version=h.version,
                flags=h.flags,
                length=h.length,
                group_id=h.group_id,
                sequence=(h.sequence + 2) % 0xFF,
                command_id=h.command_id,
            ),
            off=0,
            data=data[:chunk_size],
            len=len(data),
            name="test.txt",
        ),
        timeout_s=2.500,
    )

    s.request.return_value = FileUpload._Response.get_default()(off=455 + 460)  # type: ignore
    offset = await anext(u)
    assert offset == 455 + 460
    s.request.assert_awaited_with(
        FileUpload(
            header=smphdr.Header(
                op=h.op,
                version=h.version,
                flags=h.flags,
                length=h.length,
                group_id=h.group_id,
                sequence=(h.sequence + 4) % 0xFF,
                command_id=h.command_id,
            ),
            off=455,
            data=data[455 : 455 + 460],
            name="test.txt",
        ),
        timeout_s=2.500,
    )

    # assert that upload() raises SMPUploadError
    s.request.return_value = FileSystemManagementErrorV1(
        header=smphdr.Header(
            op=req.header.op,
            version=req.header.version,
            flags=req.header.flags,
            length=5,
            group_id=req.header.group_id,
            sequence=(req.header.sequence + 5) % 0xFF,
            command_id=req.header.command_id,
        ),
        rc=MGMT_ERR.EACCESSDENIED,
    )

    with pytest.raises(SMPUploadError) as e:
        _ = await anext(u)
    assert e.value.args[0].rc == MGMT_ERR.EACCESSDENIED
    u = s.upload_file(data, file_path="test.txt")
    h = req.header
    s.request.return_value = FileSystemManagementErrorV2(
        header=smphdr.Header(
            op=req.header.op,
            version=req.header.version,
            flags=req.header.flags,
            length=17,
            group_id=req.header.group_id,
            sequence=(req.header.sequence + 6) % 0xFF,
            command_id=req.header.command_id,
        ),
        err=SMPErr(  # type: ignore
            rc=FS_MGMT_ERR.FILE_WRITE_FAILED, group=smphdr.GroupId.FILE_MANAGEMENT
        ).model_dump(),
    )
    with pytest.raises(SMPUploadError) as e:
        _ = await anext(u)
    assert e.value.args[0].err.rc == FS_MGMT_ERR.FILE_WRITE_FAILED


@patch("tests.test_smp_client.SMPMockTransport.mtu", new_callable=PropertyMock)
@patch("tests.test_smp_client.SMPMockTransport.max_unencoded_size", new_callable=PropertyMock)
@pytest.mark.asyncio
@pytest.mark.parametrize("mtu", [124, 127, 251, 498, 512, 1024, 2048, 4096, 8192])
async def test_file_upload_test_txt(
    mock_mtu: PropertyMock, mock_max_unencoded_size: PropertyMock, mtu: int
) -> None:
    mock_mtu.return_value = mtu
    mock_max_unencoded_size.return_value = mtu
    with open(
        str(Path("tests", "fixtures", "file_system", "test.txt")),
        "rb",
    ) as f:
        data = f.read()

    m = SMPMockTransport()
    s = SMPClient(m, "address")

    accumulated_data = bytearray([])

    async def mock_request(request: FileUpload, timeout_s: float = 120.000) -> FileUploadResponse:
        accumulated_data.extend(request.data)
        return FileUpload._Response.get_default()(off=request.off + len(request.data))  # type: ignore # noqa

    s.request = mock_request  # type: ignore

    async for _ in s.upload_file(data, file_path="test.txt"):
        pass

    assert accumulated_data == data


@patch("tests.test_smp_client.SMPMockTransport.mtu", new_callable=PropertyMock)
@patch("tests.test_smp_client.SMPMockTransport.max_unencoded_size", new_callable=PropertyMock)
@pytest.mark.asyncio
@pytest.mark.parametrize("mtu", [124, 127, 251, 498, 512, 1024, 2048, 4096, 8192])
async def test_file_upload_test_255_bytes_file(
    mock_mtu: PropertyMock, mock_max_unencoded_size: PropertyMock, mtu: int
) -> None:
    mock_mtu.return_value = mtu
    mock_max_unencoded_size.return_value = mtu
    with open(
        str(Path("tests", "fixtures", "file_system", "255_bytes.txt")),
        "rb",
    ) as f:
        data = f.read()

    m = SMPMockTransport()
    s = SMPClient(m, "address")

    accumulated_data = bytearray([])

    async def mock_request(request: FileUpload, timeout_s: float = 120.000) -> FileUploadResponse:
        accumulated_data.extend(request.data)
        return FileUpload._Response.get_default()(off=request.off + len(request.data))  # type: ignore # noqa

    s.request = mock_request  # type: ignore

    async for _ in s.upload_file(data, file_path="255_bytes.txt"):
        pass

    assert accumulated_data == data


@pytest.mark.asyncio
@pytest.mark.parametrize("max_smp_encoded_frame_size", [128, 256, 512, 1024, 2048, 4096, 8192])
@pytest.mark.parametrize("line_buffers", [1, 2, 3, 4, 8])
async def test_file_upload_test_encoded(max_smp_encoded_frame_size: int, line_buffers: int) -> None:
    with open(
        str(Path("tests", "fixtures", "file_system", "test.txt")),
        "rb",
    ) as f:
        file_data = f.read()

    line_length = max_smp_encoded_frame_size // line_buffers
    if line_length < 83:  # TODO: get better coverage
        pytest.skip("The line buffer size is too small")

    m = SMPSerialTransport(
        fragmentation_strategy=BufferParams(
            line_length=line_length,
            line_buffers=line_buffers,
        )
    )
    s = SMPClient(m, "address")
    # MTU is line_length * line_buffers, which may be <= max_smp_encoded_frame_size
    # due to integer division
    assert s._transport.mtu == line_length * line_buffers
    assert s._transport.mtu <= max_smp_encoded_frame_size

    packets: list[bytes] = []

    def mock_write(data: bytes) -> int:
        """Accumulate the raw packets in the global `packets`."""
        packets.append(data)
        return len(data)

    s._transport._conn.write = mock_write  # type: ignore
    type(s._transport._conn).out_waiting = 0  # type: ignore

    async def mock_request(
        request: ImageUploadWrite, timeout_s: float = 120.000
    ) -> ImageUploadWriteResponse:
        # call the real send method (with write mocked) but don't bother with receive
        # this does provide coverage for the MTU-limited encoding done in the send method
        await s._transport.send(request.BYTES)
        return ImageUploadWrite._Response.get_default()(off=request.off + len(request.data))  # type: ignore # noqa

    s.request = mock_request  # type: ignore

    assert s._transport.max_unencoded_size < s._transport.mtu, (
        "The serial transport has encoding overhead"
    )

    async for _ in s.upload(file_data):
        pass

    reconstructed_file = bytearray([])

    decoder = smppacket.decode()
    next(decoder)

    for packet in packets:
        try:
            decoder.send(packet)
        except StopIteration as e:
            reconstructed_request = ImageUploadWriteRequest.loads(e.value)
            reconstructed_file.extend(reconstructed_request.data)

            decoder = smppacket.decode()
            next(decoder)

    assert reconstructed_file == file_data


@pytest.mark.asyncio
async def test_download_file() -> None:
    m = SMPMockTransport()
    s = SMPClient(m, "address", 2.5)

    s.request = AsyncMock()  # type: ignore

    m._mtu = 498
    m._max_unencoded_size = 498

    data = bytes([i % 255 for i in range(4097)])
    s.request.side_effect = [
        FileDownloadResponse(off=0, data=data[0:456], len=4097),
        FileDownloadResponse(off=456, data=data[456:912]),
        FileDownloadResponse(off=912, data=data[912:1368]),
        FileDownloadResponse(off=1368, data=data[1368:1824]),
        FileDownloadResponse(off=1824, data=data[1824:2280]),
        FileDownloadResponse(off=2280, data=data[2280:2736]),
        FileDownloadResponse(off=2736, data=data[2736:3192]),
        FileDownloadResponse(off=3192, data=data[3192:3648]),
        FileDownloadResponse(off=3648, data=data[3648:4097]),
    ]

    req = FileDownload(off=3648, name="test.txt")
    h = req.header

    file_data = await s.download_file(file_path="test.txt")
    calls = [
        call(
            FileDownload(
                header=smphdr.Header(
                    op=h.op,
                    version=h.version,
                    flags=h.flags,
                    length=h.length - 2,  # Decrease size ass offset of 0 uses 2 less bytes
                    group_id=h.group_id,
                    sequence=(h.sequence + 1) % 0xFF,
                    command_id=h.command_id,
                ),
                off=0,
                name="test.txt",
            ),
            timeout_s=2.500,
        ),
        call(
            FileDownload(
                header=smphdr.Header(
                    op=h.op,
                    version=h.version,
                    flags=h.flags,
                    length=h.length,
                    group_id=h.group_id,
                    sequence=(h.sequence + 2) % 0xFF,
                    command_id=h.command_id,
                ),
                off=456,
                name="test.txt",
            ),
            timeout_s=2.500,
        ),
        call(
            FileDownload(
                header=smphdr.Header(
                    op=h.op,
                    version=h.version,
                    flags=h.flags,
                    length=h.length,
                    group_id=h.group_id,
                    sequence=(h.sequence + 3) % 0xFF,
                    command_id=h.command_id,
                ),
                off=912,
                name="test.txt",
            ),
            timeout_s=2.500,
        ),
        call(
            FileDownload(
                header=smphdr.Header(
                    op=h.op,
                    version=h.version,
                    flags=h.flags,
                    length=h.length,
                    group_id=h.group_id,
                    sequence=(h.sequence + 4) % 0xFF,
                    command_id=h.command_id,
                ),
                off=1368,
                name="test.txt",
            ),
            timeout_s=2.500,
        ),
        call(
            FileDownload(
                header=smphdr.Header(
                    op=h.op,
                    version=h.version,
                    flags=h.flags,
                    length=h.length,
                    group_id=h.group_id,
                    sequence=(h.sequence + 5) % 0xFF,
                    command_id=h.command_id,
                ),
                off=1824,
                name="test.txt",
            ),
            timeout_s=2.500,
        ),
        call(
            FileDownload(
                header=smphdr.Header(
                    op=h.op,
                    version=h.version,
                    flags=h.flags,
                    length=h.length,
                    group_id=h.group_id,
                    sequence=(h.sequence + 6) % 0xFF,
                    command_id=h.command_id,
                ),
                off=2280,
                name="test.txt",
            ),
            timeout_s=2.500,
        ),
        call(
            FileDownload(
                header=smphdr.Header(
                    op=h.op,
                    version=h.version,
                    flags=h.flags,
                    length=h.length,
                    group_id=h.group_id,
                    sequence=(h.sequence + 7) % 0xFF,
                    command_id=h.command_id,
                ),
                off=2736,
                name="test.txt",
            ),
            timeout_s=2.500,
        ),
        call(
            FileDownload(
                header=smphdr.Header(
                    op=h.op,
                    version=h.version,
                    flags=h.flags,
                    length=h.length,
                    group_id=h.group_id,
                    sequence=(h.sequence + 8) % 0xFF,
                    command_id=h.command_id,
                ),
                off=3192,
                name="test.txt",
            ),
            timeout_s=2.500,
        ),
        call(
            FileDownload(
                header=smphdr.Header(
                    op=h.op,
                    version=h.version,
                    flags=h.flags,
                    length=h.length,
                    group_id=h.group_id,
                    sequence=(h.sequence + 9) % 0xFF,
                    command_id=h.command_id,
                ),
                off=3648,
                name="test.txt",
            ),
            timeout_s=2.500,
        ),
    ]
    s.request.assert_has_awaits(
        calls,
        any_order=False,
    )

    assert file_data == data


@pytest.mark.asyncio
async def test_download_file_error_first() -> None:
    m = SMPMockTransport()
    s = SMPClient(m, "address")

    s.request = AsyncMock()  # type: ignore

    req = FileDownload(
        off=3648,
        name="test.txt",
        sequence=0,
    )

    s.request.return_value = FileSystemManagementErrorV2(
        header=smphdr.Header(
            op=req.header.op,
            version=req.header.version,
            flags=req.header.flags,
            length=17,
            group_id=req.header.group_id,
            sequence=req.header.sequence + 6,
            command_id=req.header.command_id,
        ),
        err=SMPErr(  # type: ignore
            rc=FS_MGMT_ERR.FILE_WRITE_FAILED, group=smphdr.GroupId.FILE_MANAGEMENT
        ).model_dump(),
    )

    with pytest.raises(SMPUploadError) as e:
        await s.download_file("test.txt")
    assert e.value.args[0].err.rc == FS_MGMT_ERR.FILE_WRITE_FAILED


@pytest.mark.asyncio
async def test_download_file_no_len_first() -> None:
    m = SMPMockTransport()
    s = SMPClient(m, "address")

    s.request = AsyncMock()  # type: ignore

    req = FileDownload(
        off=3648,
        name="test.txt",
        sequence=0,
    )
    data = bytes([i % 255 for i in range(4097)])

    s.request.return_value = FileDownloadResponse(
        header=smphdr.Header(
            op=req.header.op,
            version=req.header.version,
            flags=req.header.flags,
            length=472,
            group_id=req.header.group_id,
            sequence=req.header.sequence + 1,
            command_id=req.header.command_id,
        ),
        off=456,
        data=data[:456],
    )

    with pytest.raises(SMPUploadError) as e:
        await s.download_file("test.txt")
    assert e.value.args[0].startswith("No length received: ")


@pytest.mark.asyncio
async def test_download_file_error_not_first() -> None:
    m = SMPMockTransport()
    s = SMPClient(m, "address")

    s.request = AsyncMock()  # type: ignore

    req = FileDownload(
        off=3648,
        name="test.txt",
        sequence=0,
    )
    data = bytes([i % 255 for i in range(4097)])

    s.request.side_effect = [
        FileDownloadResponse(
            header=smphdr.Header(
                op=req.header.op,
                version=req.header.version,
                flags=req.header.flags,
                length=479,
                group_id=req.header.group_id,
                sequence=req.header.sequence + 1,
                command_id=req.header.command_id,
            ),
            off=456,
            data=data[:456],
            len=len(data),
        ),
        FileSystemManagementErrorV2(
            header=smphdr.Header(
                op=req.header.op,
                version=req.header.version,
                flags=req.header.flags,
                length=17,
                group_id=req.header.group_id,
                sequence=req.header.sequence + 2,
                command_id=req.header.command_id,
            ),
            err=SMPErr(  # type: ignore
                rc=FS_MGMT_ERR.FILE_WRITE_FAILED, group=smphdr.GroupId.FILE_MANAGEMENT
            ).model_dump(),
        ),
    ]
    with pytest.raises(SMPUploadError) as e:
        await s.download_file("test.txt")
    assert e.value.args[0].err.rc == FS_MGMT_ERR.FILE_WRITE_FAILED


@pytest.mark.parametrize(
    "buf_size, encoded_frame_size", [(384, 527), (512, 702), (1024, 1404), (2048, 2801)]
)
def test_maximize_upload_packet_fills_decoded_buffer(
    buf_size: int, encoded_frame_size: int
) -> None:
    """`_maximize_upload_packet` fills `max_unencoded_size` for image AND file uploads.

    Filling the decoded reassembly buffer (`buf_size - 4`) is the whole point of the
    maximizer: the resulting SMP message base64-encodes to a frame ~1.37x `buf_size` on
    the wire -- larger than the buffer, which the server decodes incrementally as the
    lines arrive. The unified generic handles both `ImageUploadWrite` and `FileUpload`.
    """
    client = SMPClient(
        SMPSerialTransport(fragmentation_strategy=BufferSize(buf_size=buf_size)),
        "address",
    )
    max_unencoded_size = client._transport.max_unencoded_size
    assert max_unencoded_size == buf_size - FRAME_OVERHEAD

    image = b"\xa5" * (4 * buf_size)  # plenty of source so the packet is never a short final
    image_packet = client._maximize_upload_packet(
        ImageUploadWrite(off=0, data=b"", image=0, len=len(image), sha=sha256(image).digest()),
        image,
    )
    file_packet = client._maximize_upload_packet(
        FileUpload(name="/lfs1/firmware.bin", off=0, data=b"", len=len(image)), image
    )
    for maximized in (image_packet, file_packet):
        # the maximizer fills the decoded reassembly buffer exactly
        assert len(maximized.BYTES) == max_unencoded_size

        # ... so the encoded frame on the wire is ~1.37x buf_size -- bigger than the buffer
        on_wire = b"".join(smppacket.encode(maximized.BYTES, line_length=128))
        assert len(on_wire) == encoded_frame_size
        assert len(on_wire) > buf_size
