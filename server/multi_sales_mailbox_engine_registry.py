"""Account-scoped engine registry for the future unified 4193 service.

No credentials, network access, or legacy process-global config imports.
A production factory must separately enforce CRM ownership and transport gates.
"""
from __future__ import annotations
from dataclasses import dataclass
from pathlib import Path
from threading import RLock
from typing import Callable, Generic, TypeVar

T = TypeVar('T')


class MailboxEngineError(ValueError):
    pass


@dataclass(frozen=True)
class MailboxContext:
    account_id: str
    owner_user_id: str
    sender: str
    queue_path: Path
    credential_ref: str

    def __post_init__(self):
        import multi_sales_mail_hub_m658 as HUB
        if not HUB.IDS.fullmatch(self.account_id) or not HUB.USERS.fullmatch(self.owner_user_id):
            raise MailboxEngineError('Invalid account or owner identity')
        if self.sender != self.sender.strip().lower() or self.sender.count('@') != 1:
            raise MailboxEngineError('Invalid sender identity')
        if not self.credential_ref or not self.queue_path.is_absolute():
            raise MailboxEngineError('Missing isolated credential or queue identity')


class EngineRegistry(Generic[T]):
    """Fail closed on account rebinding; one instance per immutable account."""
    def __init__(self, factory: Callable[[MailboxContext], T]):
        self._factory = factory
        self._lock = RLock()
        self._items: dict[str, tuple[MailboxContext,T]] = {}
        self._queue_owners: dict[Path,str] = {}
        self._credential_owners: dict[str,str] = {}

    def get(self, context: MailboxContext) -> T:
        with self._lock:
            existing = self._items.get(context.account_id)
            if existing:
                if existing[0] != context:
                    raise MailboxEngineError('Account context changed; explicit re-provision required')
                return existing[1]
            if (context.queue_path in self._queue_owners or
                    context.credential_ref in self._credential_owners):
                raise MailboxEngineError('Cross-account queue or credential reuse')
            engine = self._factory(context)
            self._items[context.account_id] = (context,engine)
            self._queue_owners[context.queue_path] = context.account_id
            self._credential_owners[context.credential_ref] = context.account_id
            return engine

    def for_owner(self, account_id: str, owner_user_id: str) -> T:
        with self._lock:
            item = self._items.get(account_id)
            if item is None or item[0].owner_user_id != owner_user_id:
                raise MailboxEngineError('Mailbox owner mismatch')
            return item[1]
