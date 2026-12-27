"""Accounts, invites and per-session membership.

Threat model in one paragraph: the archive contains every message the bot has seen,
including private chats. A logged-in account must therefore not be enough to read
*everything* — membership is the authorization unit, and absence of a row is denial.
The owner is the only role that bypasses membership, which is why creating an owner
is a one-time operation guarded by an existing admin credential.

Passwords use ``hashlib.scrypt`` because it is in the standard library: adding
argon2 would be a new dependency for a property (memory-hard hashing) that scrypt
already provides. Invite codes are stored only as SHA-256 hashes, so a database copy
does not hand out working invitations.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import re
import secrets
import time
from dataclasses import dataclass
from typing import Any

from sqlalchemy import and_, func, select
from sqlalchemy.exc import IntegrityError

from soapbot.memory.db import (
    AccountInviteRow,
    AccountRow,
    ChatMembershipRow,
    Database,
)

_SCRYPT_N = 2**14
_SCRYPT_R = 8
_SCRYPT_P = 1
_DKLEN = 32
_USERNAME_RE = re.compile(r"^[A-Za-z0-9_.-]{3,32}$")
MIN_PASSWORD_LENGTH = 8

#: Fixed salt/hash for the timing-equalising branch in :func:`_burn_password_time`.
#: The *value* is irrelevant — the branch never matches — but both fields must be
#: non-empty, or ``verify_password`` returns before doing the scrypt that is the whole
#: point. Deliberately not a real digest: computing one at import would make every
#: process pay ~50 ms of scrypt whether or not anyone logs in.
_DUMMY_SALT = "00" * 16
_DUMMY_HASH = "00" * 32


class AccountError(Exception):
    """A rejected account operation, with a message safe to show the caller."""

    @property
    def message(self) -> str:
        """The authored text, never a stringified exception.

        The API layer returns this verbatim. Going through ``str(exc)`` reads the same
        today but invites the next edit to raise ``AccountError(repr(some_exc))``, which
        is how stack details end up in a response body.
        """
        return self.args[0] if self.args else "account operation rejected"


@dataclass(slots=True)
class Account:
    id: int
    username: str
    role: str
    status: str
    qq_user_id: str = ""
    """Bound QQ platform user id (unified chat). Empty means unbound."""

    @property
    def is_owner(self) -> bool:
        return self.role == "owner"


# --------------------------------------------------------------------- passwords
def hash_password(password: str, *, salt: str | None = None) -> tuple[str, str]:
    """Return ``(salt_hex, hash_hex)``. A fresh salt unless one is supplied."""
    if len(password) < MIN_PASSWORD_LENGTH:
        raise AccountError(f"密码至少 {MIN_PASSWORD_LENGTH} 个字符")
    salt_bytes = bytes.fromhex(salt) if salt else secrets.token_bytes(16)
    digest = hashlib.scrypt(
        password.encode("utf-8"),
        salt=salt_bytes,
        n=_SCRYPT_N,
        r=_SCRYPT_R,
        p=_SCRYPT_P,
        dklen=_DKLEN,
    )
    return salt_bytes.hex(), digest.hex()


def verify_password(password: str, salt_hex: str, expected_hex: str) -> bool:
    if not salt_hex or not expected_hex:
        return False
    try:
        salt = bytes.fromhex(salt_hex)
    except ValueError:
        return False
    digest = hashlib.scrypt(
        password.encode("utf-8"),
        salt=salt,
        n=_SCRYPT_N,
        r=_SCRYPT_R,
        p=_SCRYPT_P,
        dklen=_DKLEN,
    )
    return hmac.compare_digest(digest.hex(), expected_hex)


def _check_username(username: str) -> str:
    name = username.strip()
    if not _USERNAME_RE.match(name):
        raise AccountError("用户名需为 3–32 位字母、数字、下划线、点或短横线")
    return name


def _to_account(row: AccountRow) -> Account:
    return Account(
        id=row.id,
        username=row.username,
        role=row.role,
        status=row.status,
        qq_user_id=row.qq_user_id or "",
    )


# --------------------------------------------------------------------- accounts
async def count_accounts(db: Database) -> int:
    async with db.session_factory()() as session:
        return int((await session.execute(select(func.count(AccountRow.id)))).scalar() or 0)


async def create_owner(db: Database, *, username: str, password: str) -> Account:
    """Create the first owner. Refuses once any account exists.

    The guard is in the service, not only in the route: an account table with two
    owners would mean two people who bypass membership, which is the one thing this
    design must not allow by accident.
    """
    name = _check_username(username)
    # Reject an existing repository before paying for scrypt: the documented refusal is
    # "once any account exists", and an invalid short password must not mask it. The
    # count is checked again inside the write transaction below for the race.
    if await count_accounts(db) > 0:
        raise AccountError("仓库已有账号，不能再创建所有者")
    # scrypt is CPU-bound (~tens of ms, 16 MiB): off the event loop, so one owner
    # bootstrap does not stall every other request.
    salt, digest = await asyncio.to_thread(hash_password, password)
    async with db.write() as session:
        # Counted inside the write transaction, not before it: the check and the insert
        # must be one critical section, or two bootstraps racing each other both read
        # zero and both succeed. ``Database.write`` serialises writers, so the second
        # request now sees the first row and is refused.
        existing = (await session.execute(select(func.count(AccountRow.id)))).scalar() or 0
        if existing > 0:
            raise AccountError("仓库已有账号，不能再创建所有者")
        row = AccountRow(
            username=name,
            password_hash=digest,
            salt=salt,
            role="owner",
            status="active",
            created_at=time.time(),
            created_by=0,
        )
        session.add(row)
        await session.flush()
        return _to_account(row)


def _burn_password_time(password: str) -> None:
    """Spend the same scrypt cost as a real verification, then throw the answer away.

    The unknown-user and disabled-user paths used to return before touching scrypt,
    so they answered in microseconds while a wrong password took ~50 ms. The response
    body was already identical ("invalid username or password"), which hid the oracle
    in the text and left it in the clock (S-AUTH-08).

    A fixed salt is fine here: nothing is compared, and the point is the *cost*, not a
    plausible-looking hash. ``verify_password`` is reused rather than duplicating the
    scrypt parameters, so a future change to them cannot make this branch cheaper than
    the real one.
    """
    verify_password(password, _DUMMY_SALT, _DUMMY_HASH)


async def authenticate(db: Database, *, username: str, password: str) -> Account | None:
    async with db.session_factory()() as session:
        row = (
            await session.execute(select(AccountRow).where(AccountRow.username == username.strip()))
        ).scalar_one_or_none()
        # Copy what the hash check needs and let the pooled connection go before the
        # off-loop scrypt await; holding it across tens of ms pinned connections under
        # login pressure.
        active = row is not None and row.status == "active"
        account = _to_account(row) if active and row is not None else None
        salt = row.salt if row is not None else ""
        password_hash = row.password_hash if row is not None else ""
    if account is None:
        # Same wall-clock cost as a real attempt (S-AUTH-08). "Disabled" is folded
        # in on purpose: telling a caller that an account exists but is off is the
        # same enumeration signal with an extra step. Off the loop: the burn is a
        # full scrypt, and login is unauthenticated.
        await asyncio.to_thread(_burn_password_time, password)
        return None
    if not await asyncio.to_thread(verify_password, password, salt, password_hash):
        return None
    async with db.write() as session:
        await session.execute(
            AccountRow.__table__.update()
            .where(AccountRow.id == account.id)
            .values(last_login_at=time.time())
        )
    return account


async def list_accounts(db: Database) -> list[Account]:
    async with db.session_factory()() as session:
        rows = (
            (
                await session.execute(
                    select(AccountRow).order_by(AccountRow.created_at.asc())
                )
            )
            .scalars()
            .all()
        )
        return [_to_account(row) for row in rows]


# --------------------------------------------------------------------- invites
def _invite_hash(code: str) -> str:
    return hashlib.sha256(code.encode("utf-8")).hexdigest()


async def create_invite(
    db: Database,
    *,
    created_by: int,
    role: str = "member",
    hours: int = 72,
    max_uses: int = 1,
    session_keys: tuple[str, ...] = (),
) -> str:
    """Return the plaintext code exactly once; only its hash is stored."""
    if role not in ("member", "owner"):
        raise AccountError("邀请角色只能是 member 或 owner")
    if max_uses < 1:
        raise AccountError("邀请至少要有 1 次可用次数")
    code = secrets.token_urlsafe(24)
    # Deduplicated (order kept): repeating a key in the invite would insert two
    # membership rows on redemption and fail the unique index with a 500, leaving the
    # invite unspent and every retry failing the same way.
    keys = list(dict.fromkeys(k.strip() for k in session_keys if k.strip()))
    async with db.write() as session:
        session.add(
            AccountInviteRow(
                code_hash=_invite_hash(code),
                role=role,
                expires_at=time.time() + max(1, hours) * 3600,
                max_uses=max_uses,
                used=0,
                created_by=created_by,
                created_at=time.time(),
                session_keys=",".join(keys),
            )
        )
    return code


async def _require_redeemable_invite(db: Database, code: str) -> None:
    """Read-only refusal for an unknown, expired or spent invite, before scrypt runs."""
    async with db.session_factory()() as session:
        invite = (
            await session.execute(
                select(AccountInviteRow).where(AccountInviteRow.code_hash == _invite_hash(code))
            )
        ).scalar_one_or_none()
    if invite is None:
        raise AccountError("邀请码无效")
    if invite.expires_at and invite.expires_at < time.time():
        raise AccountError("邀请码已过期")
    if invite.used >= invite.max_uses:
        raise AccountError("邀请码已用完")


async def redeem_invite(
    db: Database, *, code: str, username: str, password: str
) -> Account:
    name = _check_username(username)
    # Validate before hashing (S-AUTH-03: an unauthenticated endpoint must not run a
    # full scrypt for junk codes), then hash OUTSIDE the write transaction: the
    # process-wide Database write lock serialises every archive/memory/budget write,
    # and holding it across tens of ms of scrypt stalled all sessions. The write
    # transaction below re-validates and consumes the invite, so a race between the
    # two checks is still refused inside the lock.
    await _require_redeemable_invite(db, code)
    salt, digest = await asyncio.to_thread(hash_password, password)
    async with db.write() as session:
        now = time.time()
        invite = (
            await session.execute(
                select(AccountInviteRow).where(AccountInviteRow.code_hash == _invite_hash(code))
            )
        ).scalar_one_or_none()
        if invite is None:
            raise AccountError("邀请码无效")
        if invite.expires_at and invite.expires_at < now:
            raise AccountError("邀请码已过期")
        if invite.used >= invite.max_uses:
            raise AccountError("邀请码已用完")
        existing = (
            await session.execute(select(AccountRow).where(AccountRow.username == name))
        ).scalar_one_or_none()
        if existing is not None:
            raise AccountError("用户名已被占用")

        row = AccountRow(
            username=name,
            password_hash=digest,
            salt=salt,
            role="owner" if invite.role == "owner" else "member",
            status="active",
            created_at=now,
            created_by=invite.created_by,
        )
        session.add(row)
        await session.flush()
        invite.used += 1
        # A comma-joined list can repeat a key (older invites, hand-written rows);
        # inserting the same (account_id, session_key) twice fails the unique index.
        seen_keys: set[str] = set()
        for key in (invite.session_keys or "").split(","):
            key = key.strip()
            if key and key not in seen_keys:
                seen_keys.add(key)
                session.add(
                    ChatMembershipRow(
                        account_id=row.id,
                        session_key=key,
                        created_by=invite.created_by,
                        created_at=now,
                    )
                )
        return _to_account(row)


# --------------------------------------------------------------------- status
async def set_account_status(db: Database, *, account_id: int, status: str) -> Account:
    """Enable or disable an account.

    Disabling only works if both halves move together. ``authenticate`` stops issuing
    cookies for a disabled account, but a cookie issued before the flip stays valid
    until it expires — so ``active_account_from_claims`` has to reject it too, or
    "disabled" would mean "no new logins" while the incumbent session keeps reading
    the archive.

    The last active owner cannot be disabled. Otherwise nobody could re-enable
    anything, and the only way out would be editing the database by hand.
    """
    if status not in ("active", "disabled"):
        raise AccountError("status must be active or disabled")
    async with db.write() as session:
        row = (
            await session.execute(select(AccountRow).where(AccountRow.id == account_id))
        ).scalar_one_or_none()
        if row is None:
            raise AccountError("account does not exist")
        if status == "disabled" and row.status == "active" and row.role == "owner":
            owners = (
                await session.execute(
                    select(func.count(AccountRow.id)).where(
                        AccountRow.role == "owner",
                        AccountRow.status == "active",
                    )
                )
            ).scalar() or 0
            if owners <= 1:
                raise AccountError("the last active owner cannot be disabled")
        row.status = status
        await session.flush()
        return _to_account(row)


# --------------------------------------------------------------------- memberships
async def list_memberships(db: Database, account_id: int) -> list[str]:
    async with db.session_factory()() as session:
        rows = (
            (
                await session.execute(
                    select(ChatMembershipRow.session_key)
                    .where(ChatMembershipRow.account_id == account_id)
                    .order_by(ChatMembershipRow.session_key)
                )
            )
            .scalars()
            .all()
        )
        return [str(key) for key in rows]


async def has_access(db: Database, account: Account, session_key: str) -> bool:
    if account.is_owner:
        return True
    async with db.session_factory()() as session:
        row = (
            await session.execute(
                select(ChatMembershipRow.id).where(
                    ChatMembershipRow.account_id == account.id,
                    ChatMembershipRow.session_key == session_key,
                )
            )
        ).scalar_one_or_none()
        return row is not None


async def grant_membership(
    db: Database, *, account_id: int, session_key: str, created_by: int
) -> None:
    key = session_key.strip()
    if not key:
        raise AccountError("session_key 不能为空")
    async with db.write() as session:
        existing = (
            await session.execute(
                select(ChatMembershipRow.id).where(
                    ChatMembershipRow.account_id == account_id,
                    ChatMembershipRow.session_key == key,
                )
            )
        ).scalar_one_or_none()
        if existing is not None:
            return
        try:
            session.add(
                ChatMembershipRow(
                    account_id=account_id,
                    session_key=key,
                    created_by=created_by,
                    created_at=time.time(),
                )
            )
            await session.flush()
        except IntegrityError:
            # The read above and this insert are not atomic; the unique index is the
            # real guard. Granting twice stays a no-op instead of a 500.
            await session.rollback()


async def account_by_id(db: Database, account_id: int) -> Account | None:
    async with db.session_factory()() as session:
        row = (
            await session.execute(select(AccountRow).where(AccountRow.id == account_id))
        ).scalar_one_or_none()
        return _to_account(row) if row is not None else None


async def account_from_claims(db: Database, auth: dict[str, Any]) -> Account | None:
    """Resolve the token subject to an account.

    Subjects are numeric ids for password logins. The bootstrap token uses
    ``operator`` and has no account row; it is treated as the owner so the operator
    can create the first account, then it stops being useful for chat reads.
    """
    subject = str(auth.get("subject") or "")
    if subject == "operator" and str(auth.get("role")) in ("owner", "admin"):
        return Account(id=0, username="operator", role="owner", status="active")
    try:
        account_id = int(subject)
    except (TypeError, ValueError):
        return None
    return await account_by_id(db, account_id)


async def active_account_from_claims(db: Database, auth: dict[str, Any]) -> Account | None:
    """Like :func:`account_from_claims`, but a disabled account is not a principal.

    ``authenticate`` already refuses to *issue* a cookie for a disabled account. That is
    only half the job: a cookie issued before the account was disabled stays valid until
    it expires, so the session it started would keep reading archived conversations —
    "disable" would mean "no new logins" while the incumbent keeps reading. Every route
    that turns a claim into an identity goes through here for that reason.
    """
    account = await account_from_claims(db, auth)
    if account is None or account.status != "active":
        return None
    return account


# --------------------------------------------------------------------- qq binding
_QQ_USER_RE = re.compile(r"^[0-9]{5,20}$")


def _check_qq_user_id(qq_user_id: str) -> str:
    """QQ numbers are digits; anything else is an authoring error, not a binding."""
    value = str(qq_user_id).strip()
    if not _QQ_USER_RE.match(value):
        raise AccountError("QQ 号需为 5–20 位数字")
    return value


async def bind_qq_user(db: Database, *, account_id: int, qq_user_id: str) -> Account:
    """Owner-set trust link: this QQ platform user *is* this account.

    One QQ user may be bound to at most one account and one account to at most one
    QQ user (unique index), so the mapping is a function in both directions. A
    platform id can never impersonate two identities, and rebinding moves the link
    instead of duplicating it.
    """
    value = _check_qq_user_id(qq_user_id)
    async with db.write() as session:
        row = (
            await session.execute(
                select(AccountRow).where(AccountRow.id == account_id)
            )
        ).scalar_one_or_none()
        if row is None:
            raise AccountError("账号不存在")
        clash = (
            await session.execute(
                select(AccountRow.id).where(
                    and_(
                        AccountRow.qq_user_id == value,
                        AccountRow.id != account_id,
                    )
                )
            )
        ).scalar_one_or_none()
        if clash is not None:
            raise AccountError("该 QQ 号已绑定到另一个账号")
        row.qq_user_id = value
        await session.flush()
        return _to_account(row)


async def unbind_qq_user(db: Database, *, account_id: int) -> Account:
    """Remove the binding. Unified mapping stops for this account on the next event —
    the mapper reads the account row when its short cache misses."""
    async with db.write() as session:
        row = (
            await session.execute(
                select(AccountRow).where(AccountRow.id == account_id)
            )
        ).scalar_one_or_none()
        if row is None:
            raise AccountError("账号不存在")
        row.qq_user_id = None
        await session.flush()
        return _to_account(row)


async def account_by_qq_user(db: Database, qq_user_id: str) -> Account | None:
    """Resolve a platform user id to its bound account, or ``None`` when unbound.

    A disabled account resolves to ``None``: the binding is a trust link, and a
    disabled identity must not keep receiving unified sessions.
    """
    value = _check_qq_user_id(qq_user_id)
    async with db.session_factory()() as session:
        row = (
            await session.execute(
                select(AccountRow).where(AccountRow.qq_user_id == value)
            )
        ).scalar_one_or_none()
        if row is None or row.status != "active":
            return None
        return _to_account(row)
