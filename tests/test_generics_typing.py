"""Static request/response narrowing assertions for `SMPClient.request`.

The typecheck task verifies these assertions with mypy and pyright.
"""

# mypy: warn-unused-ignores
# pyright: reportUnnecessaryTypeIgnoreComment=true
from typing import Generic

from smp import error as smperror
from smp import header as smphdr
from smp import image_management as smpimg
from smp import message as smpmsg
from smp import os_management as smpos
from smp.user import intercreate as smpic
from typing_extensions import assert_never, assert_type

from smpclient import SMPClient
from smpclient.generics import (
    SMPRequest,
    TEr1,
    TEr2,
    TRep,
    error,
    error_v1,
    error_v2,
    success,
)
from smpclient.requests.image_management import ImageStatesRead
from smpclient.requests.os_management import EchoWrite
from smpclient.requests.user.intercreate import ImageUploadWrite as ICUpload


class _DownstreamConsumer(Generic[TRep, TEr1, TEr2]):
    def consume(self, response: TRep, v1: TEr1, v2: TEr2) -> None: ...


class _DownstreamClient(SMPClient):
    async def request(
        self, request: SMPRequest[TRep, TEr1, TEr2], timeout_s: float | None = None
    ) -> TRep | TEr1 | TEr2:
        return await super().request(request, timeout_s)


async def _check_full_tree(client: SMPClient) -> None:
    r = await client.request(EchoWrite(d="x"))
    assert_type(r, smpos.EchoWriteResponse | smpos.OSManagementErrorV1 | smpos.OSManagementErrorV2)
    if success(r):
        assert_type(r, smpos.EchoWriteResponse)
    elif error(r):
        assert_type(r, smpos.OSManagementErrorV1 | smpos.OSManagementErrorV2)
        if error_v1(r):
            assert_type(r, smpos.OSManagementErrorV1)
        elif error_v2(r):
            assert_type(r, smpos.OSManagementErrorV2)
        else:
            assert_never(r)
    else:
        assert_never(r)


async def _check_negative_branches(client: SMPClient) -> None:
    r = await client.request(ImageStatesRead())
    if not success(r):
        assert_type(r, smpimg.ImageManagementErrorV1 | smpimg.ImageManagementErrorV2)
    if not error(r):
        assert_type(r, smpimg.ImageStatesReadResponse)
    if not error_v2(r):
        assert_type(r, smpimg.ImageStatesReadResponse | smpimg.ImageManagementErrorV1)
    if not error_v1(r):
        assert_type(r, smpimg.ImageStatesReadResponse | smpimg.ImageManagementErrorV2)


async def _check_user_group(client: SMPClient) -> None:
    r = await client.request(ICUpload(off=0, data=b""))
    assert_type(r, smpic.ImageUploadWriteResponse | smpic.ErrorV1 | smpic.ErrorV2)


def _check_covariance() -> None:
    _: SMPRequest[
        smpmsg.ReadResponse | smpmsg.WriteResponse, smperror.ErrorV1, smperror.ErrorV2
    ] = EchoWrite(d="x")


def _check_rejects_mismatched_binding() -> None:
    _: SMPRequest[
        smpimg.ImageStatesReadResponse, smpos.OSManagementErrorV1, smpos.OSManagementErrorV2
    ] = EchoWrite(d="x")  # type: ignore[assignment]


def _check_read_only(
    request: SMPRequest[smpos.EchoWriteResponse, smperror.ErrorV1, smperror.ErrorV2],
) -> None:
    request._Response = smpos.EchoWriteResponse  # type: ignore[misc]
    request._ErrorV1 = smpos.OSManagementErrorV1  # type: ignore[misc]
    request._ErrorV2 = smpos.OSManagementErrorV2  # type: ignore[misc]


class _ExplicitEcho(
    SMPRequest[smpos.EchoWriteResponse, smpos.OSManagementErrorV1, smpos.OSManagementErrorV2]
):
    @property
    def _Response(self) -> type[smpos.EchoWriteResponse]:
        return smpos.EchoWriteResponse

    @property
    def _ErrorV1(self) -> type[smpos.OSManagementErrorV1]:
        return smpos.OSManagementErrorV1

    @property
    def _ErrorV2(self) -> type[smpos.OSManagementErrorV2]:
        return smpos.OSManagementErrorV2

    @property
    def BYTES(self) -> bytes:
        return b""

    @property
    def header(self) -> smphdr.Header:
        return EchoWrite(d="x").header


class _ExplicitEchoMissingErrorV2(
    SMPRequest[smpos.EchoWriteResponse, smpos.OSManagementErrorV1, smpos.OSManagementErrorV2]
):
    @property
    def _Response(self) -> type[smpos.EchoWriteResponse]:
        return smpos.EchoWriteResponse

    @property
    def _ErrorV1(self) -> type[smpos.OSManagementErrorV1]:
        return smpos.OSManagementErrorV1

    @property
    def BYTES(self) -> bytes:
        return b""

    @property
    def header(self) -> smphdr.Header:
        return EchoWrite(d="x").header


class _ExplicitEchoMismatchedResponse(
    SMPRequest[smpos.EchoWriteResponse, smpos.OSManagementErrorV1, smpos.OSManagementErrorV2]
):
    @property
    def _Response(self) -> type[smpimg.ImageStatesReadResponse]:  # type: ignore[override]
        return smpimg.ImageStatesReadResponse

    @property
    def _ErrorV1(self) -> type[smpos.OSManagementErrorV1]:
        return smpos.OSManagementErrorV1

    @property
    def _ErrorV2(self) -> type[smpos.OSManagementErrorV2]:
        return smpos.OSManagementErrorV2

    @property
    def BYTES(self) -> bytes:
        return b""

    @property
    def header(self) -> smphdr.Header:
        return EchoWrite(d="x").header


async def _check_explicit_subclass(client: SMPClient) -> None:
    r = await client.request(_ExplicitEcho())
    assert_type(r, smpos.EchoWriteResponse | smpos.OSManagementErrorV1 | smpos.OSManagementErrorV2)


def _check_explicit_subclass_rejects_missing_binding() -> None:
    _ExplicitEchoMissingErrorV2()  # type: ignore[abstract]
