# ==========================================================
# FILE: broker.py
# Facade entry: Korea Investment (default) or Meritz Securities
# Select with BROKER=kis|meritz (default: kis)
# ==========================================================

import os

from kis_order_engine import KisOrderEngine
from meritz_order_engine import MeritzOrderEngine


class KoreaInvestmentBroker(KisOrderEngine):
    """KIS Open API facade — unchanged public surface for the rest of the bot."""

    def __init__(self, app_key, app_secret, cano, acnt_prdt_cd="01"):
        super().__init__(app_key, app_secret, cano, acnt_prdt_cd)


class MeritzBroker(MeritzOrderEngine):
    """Meritz Open API facade with KIS-compatible method/return shapes."""

    def __init__(self, app_key, app_secret, cano=None, acnt_prdt_cd="01"):
        super().__init__(app_key, app_secret, cano, acnt_prdt_cd)


def create_broker(app_key, app_secret, cano=None, acnt_prdt_cd="01"):
    broker_id = str(os.getenv("BROKER", "kis") or "kis").strip().lower()
    if broker_id in ("meritz", "imeritz", "메리츠"):
        return MeritzBroker(app_key, app_secret, cano, acnt_prdt_cd)
    return KoreaInvestmentBroker(app_key, app_secret, cano, acnt_prdt_cd)
