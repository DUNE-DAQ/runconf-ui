'''
HW: Maybe not the best name...

Packages errors/okay messages into rpcs 
'''
from runconfschema.common_pb2 import Error, OutcomeFlag, Response


def ok(message: str) -> Response:
    '''Returns a Response with an OK outcome and the provided message.'''
    return Response(outcome=OutcomeFlag.SUCCESS, message=message)


def fail(message: str, exc: Exception | None = None) -> Response:
    '''Returns a Response with a FAIL outcome, the provided message, and optional exception details.'''
    r = Response(outcome=OutcomeFlag.FAIL, message=message)
    if exc is not None:
        r.error.CopyFrom(Error(message=str(exc)))
    return r

