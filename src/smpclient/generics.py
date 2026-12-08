"""Generics and Type Narrowing for SMP Requests and Responses."""

from typing import TYPE_CHECKING, Protocol, TypeVar, Union

from smp import error as smperror
from smp import header as smphdr
from smp import message as smpmessage
from typing_extensions import TypeIs

TEr1 = TypeVar("TEr1", bound=smperror.ErrorV1)
"""Type of SMP Error V1."""

TEr2 = TypeVar("TEr2", bound=smperror.ErrorV2)
"""Type of SMP Error V2."""

SuccessResponse = Union[smpmessage.ReadResponse, smpmessage.WriteResponse]

TRep = TypeVar("TRep", bound=SuccessResponse)
"""Type of successful SMP Response (ReadResponse or WriteResponse)."""

_TRep_co = TypeVar("_TRep_co", bound=SuccessResponse, covariant=True)
_TEr1_co = TypeVar("_TEr1_co", bound=smperror.ErrorV1, covariant=True)
_TEr2_co = TypeVar("_TEr2_co", bound=smperror.ErrorV2, covariant=True)


class SMPRequest(Protocol[_TRep_co, _TEr1_co, _TEr2_co]):
    """A `Protocol` that groups the expected response and errors with a request.

    To use, inherit from an SMP Read or Write `Request` and define its expected
    `Response`, `ErrorV1`, and `ErrorV2`. An explicit `SMPRequest` subclass
    can also declare its bindings in `__init__`, for example
    `self._Response: type[EchoWriteResponse] = EchoWriteResponse`.

    Example:
    ```python
    class ImageStatesRead(smpimg.ImageStatesReadRequest):
        _Response = smpimg.ImageStatesReadResponse
        _ErrorV1 = smpimg.ImageManagementErrorV1
        _ErrorV2 = smpimg.ImageManagementErrorV2
    ```
    """

    # Describe the read-only interface without installing descriptors on explicit subclasses.
    if TYPE_CHECKING:

        @property
        def _Response(self) -> type[_TRep_co]: ...

        @property
        def _ErrorV1(self) -> type[_TEr1_co]: ...

        @property
        def _ErrorV2(self) -> type[_TEr2_co]: ...
    else:
        _Response: type[_TRep_co]
        _ErrorV1: type[_TEr1_co]
        _ErrorV2: type[_TEr2_co]

    @property
    def BYTES(self) -> bytes:  # pragma: no cover
        ...

    @property
    def header(self) -> smphdr.Header:  # pragma: no cover
        ...


def error_v1(
    response: smperror.ErrorV1 | smperror.ErrorV2 | SuccessResponse,
) -> TypeIs[smperror.ErrorV1]:
    """`TypeIs` that returns `True` if the `response` is an `ErrorV1`.

    Args:
        response: The response to check.

    Returns:
        `True` if the `response` is an `ErrorV1`.
    """
    return response.RESPONSE_TYPE == smpmessage.ResponseType.ERROR_V1


def error_v2(response: smperror.ErrorV1 | TEr2 | SuccessResponse) -> TypeIs[TEr2]:
    """`TypeIs` that returns `True` if the `response` is an `ErrorV2`.

    Args:
        response: The response to check.

    Returns:
        `True` if the `response` is an `ErrorV2`.
    """
    return response.RESPONSE_TYPE == smpmessage.ResponseType.ERROR_V2


def error(response: smperror.ErrorV1 | TEr2 | SuccessResponse) -> TypeIs[smperror.ErrorV1 | TEr2]:
    """`TypeIs` that returns `True` if the `response` is an `ErrorV1` or `ErrorV2`.

    Args:
        response: The response to check.

    Returns:
        `True` if the `response` is an `ErrorV1` or `ErrorV2`.
    """
    return error_v1(response) or error_v2(response)


def success(response: smperror.ErrorV1 | smperror.ErrorV2 | TRep) -> TypeIs[TRep]:
    """`TypeIs` that returns `True` if the `response` is a successful `Response`.

    Args:
        response: The response to check.

    Returns:
        `True` if the `response` is a successful `Response`.
    """
    return response.RESPONSE_TYPE == smpmessage.ResponseType.SUCCESS
