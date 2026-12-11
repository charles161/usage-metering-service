import base64
import binascii
from dataclasses import dataclass
from datetime import datetime
from typing import Self


@dataclass(frozen=True, slots=True, order=True)
class EventCursor:
    """Position in a tenant's events ordered by (occurred_at DESC, id DESC).

    Opaque to clients but not secret or signed: it only names a position, and every query that
    uses it is still confined to the caller's tenant and requested window.
    """

    occurred_at: datetime
    id: int

    def encode(self) -> str:
        raw = f"{self.occurred_at.isoformat()}|{self.id}".encode()
        return base64.urlsafe_b64encode(raw).decode().rstrip("=")

    @classmethod
    def decode(cls, token: str) -> Self:
        """Raises ValueError if `token` was not produced by `encode`."""
        try:
            raw = base64.urlsafe_b64decode(token + "=" * (-len(token) % 4)).decode()
        except (binascii.Error, UnicodeDecodeError) as error:
            raise ValueError("malformed cursor") from error
        occurred_at, separator, event_id = raw.partition("|")
        if not separator:
            raise ValueError("malformed cursor")
        decoded = cls(occurred_at=datetime.fromisoformat(occurred_at), id=int(event_id))
        if decoded.occurred_at.tzinfo is None:
            raise ValueError("malformed cursor")
        return decoded
