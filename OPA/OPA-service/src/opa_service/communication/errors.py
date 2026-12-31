"""Wire errors and delivery outcomes shared by both protocol implementations."""


class OPAError(Exception):
    pass


class RPCError(OPAError):
    def __init__(self, code, message, data=None):
        super().__init__(message)
        self.code, self.message, self.data = code, message, data

    def as_dict(self):
        return {"code": self.code, "message": self.message,
                **({"data": self.data} if self.data is not None else {})}


def application_error(reason, detail=None, *, retryable=False, retry_after=None):
    data = {"reason": reason, "retryable": retryable}
    if detail is not None:
        data["detail"] = detail
    if retry_after is not None:
        data["retry_after"] = retry_after
    return RPCError(-32010, reason, data)


class Undelivered(OPAError):
    def __init__(self, reason, *, outcome_unknown=False, retryable=False, retry_after=None):
        super().__init__(reason)
        self.reason, self.outcome_unknown = reason, outcome_unknown
        self.retryable, self.retry_after = retryable, retry_after


class NotHere(Undelivered):
    def __init__(self):
        super().__init__("not_here", retryable=True)


class ProtocolError(OPAError):
    pass


class PeerAuthenticationError(OPAError):
    """Authentication failed before application request bytes were sent."""


class TransportError(OPAError):
    pass
