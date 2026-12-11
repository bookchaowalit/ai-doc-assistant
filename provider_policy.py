"""Versioned synthetic inputs for the live-provider evaluation (DOCPACK A-02 and RULE-001)."""

import hashlib
import os
from dataclasses import dataclass


def live_provider_enabled() -> bool:
    return os.environ.get("DOC_ASSISTANT_ALLOW_LIVE_PROVIDER") == "1"


@dataclass(frozen=True)
class LiveFixture:
    size: int
    sha256: str

    def matches(self, content: bytes) -> bool:
        return len(content) == self.size and hashlib.sha256(content).hexdigest() == self.sha256


LIVE_FIXTURES = {
    "company-policy.txt": LiveFixture(2583, "745161f4d28f8479f2c6972431ca5e009690f8f8ab8b3865ce00c0ef650063fb"),
    "thai-legal-contract.txt": LiveFixture(3218, "9ae514ba507b3084c0474a912d936de75837c65a1e326a8c6d88d89cbb3df7de"),
}

LIVE_QUESTIONS = frozenset(
    {
        "What is the refund policy?",
        "วันลาพักร้อนกี่วัน",
        "เงื่อนไขการยกเลิกสัญญาคืออะไร?",
        "ค่าชดเชยได้เท่าไหร่?",
    }
)
