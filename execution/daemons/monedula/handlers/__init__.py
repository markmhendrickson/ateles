# handlers package for monedula payment daemon
#
# Handlers are instantiated dynamically from PaymentProfile env-var config.
# Use load_handlers() to get the active handler list for the current environment.

from .btc_transfer import BtcTransferHandler
from .payment_profile import (
    PaymentProfile,
    load_profiles,
    load_profiles_with_neotoma_fallback,
)
from .wise_transfer import WiseTransferHandler

try:
    from ..handler_base import PaymentHandler
except ImportError:
    from handler_base import PaymentHandler  # type: ignore[no-redef]

try:
    from ..handler_base import invalid_unbound_keyword_position
except ImportError:
    from handler_base import invalid_unbound_keyword_position  # type: ignore[no-redef]


def load_handlers(strandings: list | None = None) -> list[PaymentHandler]:
    """
    Load all active payment handlers.

    Phase 5+: loads Neotoma payment_profile entities when a Neotoma base URL is
    configured, and never falls back to the process settings in that case.
    Profiles defined in the process settings (MONEDULA_PROFILES=THERAPY,YOGA)
    are the source only for an install with no Neotoma base URL.

    ``strandings`` collects active profiles that could not be loaded, so the
    caller can escalate them rather than let them vanish into the log
    (ateles#553).
    """
    profiles = load_profiles_with_neotoma_fallback(strandings)
    handlers: list[PaymentHandler] = []
    for profile in profiles:
        if not profile.calendar_recurring_event_id:
            position = invalid_unbound_keyword_position(profile.calendar_keywords)
            if position is not None:
                if strandings is not None:
                    from strandings import REASON_BAD_PLAIN_KEYWORD, Stranding

                    strandings.append(Stranding(
                        entity_id=profile.entity_id or profile.prefix,
                        label="(invalid calendar keyword)",
                        reason=REASON_BAD_PLAIN_KEYWORD,
                        detail=f"Keyword position {position} must be a single word.",
                    ))
                continue
        if profile.payment_type == "wise":
            handlers.append(WiseTransferHandler(profile))
        elif profile.payment_type == "btc":
            handlers.append(BtcTransferHandler(profile))
    return handlers


__all__ = [
    "PaymentProfile",
    "PaymentHandler",
    "WiseTransferHandler",
    "BtcTransferHandler",
    "load_profiles",
    "load_profiles_with_neotoma_fallback",
    "load_handlers",
]
