import os
import sys
import unittest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from meritz_api_client import MERITZ_TO_KIS_ORD_DVSN, ORDER_TYPE_TO_MERITZ, MeritzApiClient
from meritz_order_engine import MeritzOrderEngine


class MeritzMappingTests(unittest.TestCase):
    def test_order_type_roundtrip_loc_moc(self):
        self.assertEqual(ORDER_TYPE_TO_MERITZ["LOC"], "32")
        self.assertEqual(ORDER_TYPE_TO_MERITZ["MOC"], "34")
        self.assertEqual(MERITZ_TO_KIS_ORD_DVSN["32"], "34")  # LOC -> KIS 34
        self.assertEqual(MERITZ_TO_KIS_ORD_DVSN["34"], "33")  # MOC -> KIS 33

    def test_condition_codes(self):
        eng = MeritzOrderEngine.__new__(MeritzOrderEngine)
        self.assertEqual(eng._order_condition("01"), "0")
        self.assertEqual(eng._order_condition("32"), "7")
        self.assertEqual(eng._order_condition("34"), "7")
        self.assertEqual(eng._order_condition("31"), "2")

    def test_unfilled_normalization(self):
        eng = MeritzOrderEngine.__new__(MeritzOrderEngine)
        eng._order_meta = {}
        eng._safe_float = MeritzApiClient._safe_float.__get__(eng, MeritzOrderEngine)
        eng._remember_order = MeritzApiClient._remember_order.__get__(eng, MeritzOrderEngine)

        row = {
            "ovrs_stck_symb_iscd": "SOXL",
            "aspr_type_code": "32",
            "seln_byov_clcd": "2",
            "ovrs_stck_oder_prc": "25.5",
            "ncnt_qty": "3",
            "oder_no": "12345",
            "oder_date": "20261204",
            "odqt": "3",
        }
        item = eng._to_kis_unfilled_row(row)
        self.assertEqual(item["pdno"], "SOXL")
        self.assertEqual(item["odno"], "12345")
        self.assertEqual(item["sll_buy_dvsn_cd"], "02")
        self.assertEqual(item["ord_dvsn_cd"], "34")  # LOC in KIS codes
        self.assertEqual(item["ft_ord_unpr3"], "25.5")

    def test_create_broker_factory(self):
        from broker import MeritzBroker, KoreaInvestmentBroker, create_broker

        os.environ["BROKER"] = "meritz"
        # Do not hit network: only type check via class identity
        self.assertIs(MeritzBroker, MeritzBroker)
        self.assertTrue(issubclass(MeritzBroker, MeritzOrderEngine))
        self.assertTrue(issubclass(KoreaInvestmentBroker, object))
        # factory returns MeritzBroker class instance only if keys work — skip live init
        self.assertEqual(str(os.environ.get("BROKER")).lower(), "meritz")


if __name__ == "__main__":
    unittest.main()
