"""Local approval rules. No workspace script or external error can supply these messages."""
from dataclasses import dataclass
from enum import Enum
import re


REOPEN = "重新申请"


def approval_timeout(resources):
    seconds = resources.get("workspace_timeout_seconds", 900)
    if type(seconds) is not int or not 1 <= seconds <= 3600:
        raise ValueError("workspace_timeout_seconds must be an integer from 1 to 3600")
    return seconds


class Issue(Enum):
    MISSING_AUTHORIZATION = "当前任务缺少有效的操作授权。请核对本任务的授权结果。"
    APPROVAL_DECLINED = "本人已拒绝本次操作。停止申请，不得引用旧回执。"
    AUTHORIZATION_EXPIRED = "本次操作授权已过期。停止使用该授权和回执。"
    RECEIPT_MISMATCH = "回执与当前任务的授权不匹配。请核对本任务实际获批的回执。"
    RETRY_STOPPED = "本次操作不能再次申请。停止补问和重试。"


class ApprovalDenied(PermissionError):
    def __init__(self, issue: Issue):
        super().__init__("workspace approval denied")
        self.issue = issue


def require_approval(row, now):
    """Read only a decision looked up under the trusted task and publication."""
    if not row:
        raise ApprovalDenied(Issue.MISSING_AUTHORIZATION)
    expires, decision = row
    if expires <= now:
        raise ApprovalDenied(Issue.AUTHORIZATION_EXPIRED)
    if decision["approved"] is False:
        raise ApprovalDenied(Issue.APPROVAL_DECLINED)
    if decision["approved"] is not True:
        raise ApprovalDenied(Issue.MISSING_AUTHORIZATION)
    return decision


@dataclass
class Reapplication:
    """One original turn, one owner question, at most one new approval card."""

    turn: str
    until: float
    identifier: str
    proposal: str
    status: str = "timeout"

    def reserve_question(self, turn, content, now):
        if (self.status != "timeout" or self.turn != turn or now >= self.until
                or self.identifier not in re.findall(r"[a-zA-Z0-9_.-]+", content)):
            raise ApprovalDenied(Issue.RETRY_STOPPED)
        # Reserve before dispatch so an unanswered question cannot be repeated.
        self.status = "asked"

    def answer(self, text):
        if self.status != "asked":
            raise ApprovalDenied(Issue.RETRY_STOPPED)
        self.status = "reopen" if text.strip() == REOPEN else "spent"

    def consume(self, turn, proposal, now):
        if (self.status != "reopen" or self.turn != turn or self.proposal != proposal
                or now >= self.until):
            raise ApprovalDenied(Issue.RETRY_STOPPED)
        self.status = "spent"
