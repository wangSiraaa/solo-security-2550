class LabError(Exception):
    """所有可预期实验台错误的基类。"""


class NotFoundError(LabError):
    pass


class AuthorizationDenied(LabError):
    """示证、开席或接手未通过。对外只给概括原因，不泄露校验细节。"""


class InvalidStateError(LabError):
    pass


class BindingMismatch(LabError):
    """持卡器或登记处发现卡片不属于同一主体。"""


class MotionInterlock(LabError):
    """新台行程联锁触发：控制侧已真正止动或拒绝开放轨段。

    reason_code 是可核查的联锁原因码；blockers 给出逐项核对证据。
    这不是“只写台账的告警”——抛出本异常时臂不会越过联锁边界。
    """

    def __init__(self, reason_code: str, message: str, *, blockers: list[dict] | None = None):
        super().__init__(message)
        self.reason_code = reason_code
        self.blockers = blockers or []
