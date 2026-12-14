"""
Build the common Response message: ok() for success, fail() for failure.
"""

from runconfschema.common_pb2 import Error, OutcomeFlag, Response


def ok(message: str) -> Response:
    return Response(outcome=OutcomeFlag.SUCCESS, message=message)


def fail(message: str, exc: Exception | None = None) -> Response:
    r = Response(outcome=OutcomeFlag.FAIL, message=message)
    if exc is not None:
        r.error.CopyFrom(Error(message=str(exc)))
    return r
