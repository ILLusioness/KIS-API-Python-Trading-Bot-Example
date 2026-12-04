# ==========================================================
# FILE: meritz_order_engine.py
# Meritz overseas order/balance engine with KIS-shaped returns
# so existing schedulers/telegram code keep working unchanged.
# ==========================================================

import datetime
import logging
import math
import time
from zoneinfo import ZoneInfo

from market_data_provider import MarketDataProvider
from meritz_api_client import (
    MERITZ_TO_KIS_ORD_DVSN,
    ORDER_TYPE_TO_MERITZ,
    MeritzApiClient,
)


def _bind_yf_market_methods(cls):
    """Reuse Yahoo-backed MarketDataProvider helpers without KIS inheritance."""
    keep = {
        "get_daily_vwap_info",
        "get_current_5min_candle",
        "get_previous_close",
        "get_5day_ma",
        "get_1min_candles_df",
        "get_recent_stock_split",
        "get_dynamic_sniper_target",
        "get_day_high_low",
        "get_atr_data",
        "get_amp_5d_data",
        "get_auto_anchor_date",
        "get_anchored_vwap",
    }
    for name, fn in MarketDataProvider.__dict__.items():
        if name in keep and callable(fn):
            setattr(cls, name, fn)


class MeritzOrderEngine(MeritzApiClient):
    def get_current_price(self, ticker, is_market_closed=False):
        # Yahoo first (same primary path as KIS broker), then Meritz REST.
        import yfinance as yf
        from global_throttle import GlobalThrottle

        for attempt in range(3):
            try:
                GlobalThrottle.wait_api_sync()
                hist = yf.Ticker(ticker).history(period="1d", interval="1m", prepost=True, timeout=5)
                if not hist.empty:
                    return self._safe_float(hist["Close"].iloc[-1])
            except Exception:
                if attempt == 2:
                    break
                time.sleep(1.0 * (2 ** attempt))

        mrkt = self._get_exchange_code(ticker, target_api="PRICE")
        for path, field in (
            ("/market/v1/overseas/prices", "prpr"),
            ("/market/v1/overseas/prices/daytime", "dytm_prpr"),
            ("/market/v1/overseas/prices/after", "mkt_aft_prpr"),
        ):
            resp = self._call_api(
                "GET",
                path,
                params={
                    "mrkt_div_code": "OV",
                    "mrkt_cls_code": mrkt,
                    "iscd": str(ticker).upper(),
                    "dely_rltm_cls_code": "0",
                },
            )
            data = resp.get("data") or {}
            if isinstance(data, list):
                data = data[0] if data else {}
            if isinstance(data, dict):
                val = self._safe_float(data.get(field, 0))
                if val > 0:
                    return val
        return 0.0

    def get_ask_price(self, ticker):
        mrkt = self._get_exchange_code(ticker, target_api="PRICE")
        resp = self._call_api(
            "GET",
            "/market/v1/overseas/orderbook",
            params={
                "mrkt_div_code": "OV",
                "mrkt_cls_code": mrkt,
                "iscd": str(ticker).upper(),
                "dely_rltm_cls_code": "0",
            },
        )
        data = resp.get("data") or {}
        if isinstance(data, list):
            data = data[0] if data else {}
        if isinstance(data, dict):
            return self._safe_float(data.get("askp1", 0))
        return 0.0

    def get_bid_price(self, ticker):
        mrkt = self._get_exchange_code(ticker, target_api="PRICE")
        resp = self._call_api(
            "GET",
            "/market/v1/overseas/orderbook",
            params={
                "mrkt_div_code": "OV",
                "mrkt_cls_code": mrkt,
                "iscd": str(ticker).upper(),
                "dely_rltm_cls_code": "0",
            },
        )
        data = resp.get("data") or {}
        if isinstance(data, list):
            data = data[0] if data else {}
        if isinstance(data, dict):
            return self._safe_float(data.get("bidp1", 0))
        return 0.0

    def _normalize_success(self, resp, odno=""):
        ok = self._is_ok(resp)
        msg = str(resp.get("rsp_msg") or resp.get("rsp_sub_msg") or ("OK" if ok else "오류"))
        return {
            "rt_cd": "0" if ok else str(resp.get("rsp_cd") or "999"),
            "msg1": msg,
            "odno": str(odno or ""),
            "rsp_cd": resp.get("rsp_cd"),
            "raw": resp,
        }

    def _rows(self, resp):
        data = resp.get("data") if isinstance(resp, dict) else None
        if data is None:
            return []
        if isinstance(data, dict):
            return [data]
        if isinstance(data, list):
            return [x for x in data if isinstance(x, dict)]
        return []

    def get_account_balance(self):
        cash = 0.0
        holdings = {}
        api_success = False

        # USD buying power / FX cash
        cur = self._call_api("GET", "/accounts/v1/me/overseas/currencies")
        if self._is_ok(cur):
            api_success = True
            for row in self._rows(cur):
                if str(row.get("crcd") or "").upper() != "USD":
                    continue
                cash = max(
                    cash,
                    self._safe_float(row.get("estm_frcr_amt", 0)),
                    self._safe_float(row.get("frcr_amt", 0)),
                )

        est = self._call_api("GET", "/trading/v1/overseas/orders/estimate")
        if self._is_ok(est):
            api_success = True
            for row in self._rows(est):
                if str(row.get("crcd") or "USD").upper() not in ("USD", ""):
                    continue
                cash = max(
                    cash,
                    self._safe_float(row.get("oder_crnc_oder_able_camt", 0)),
                    self._safe_float(row.get("pcur_oder_able_camt", 0)),
                    self._safe_float(row.get("frcr_amt", 0)),
                )

        # Soft haircut similar to KIS path (fees / FX buffer)
        cash = max(0.0, math.floor((cash * 0.9945) * 100) / 100.0)

        # Holdings with pagination
        tr_cont = None
        tr_cont_key = None
        for _ in range(20):
            params = {}
            if tr_cont == "1" and tr_cont_key:
                params = {"tr_cont": "1", "tr_cont_key": tr_cont_key}
            hold = self._call_api("GET", "/accounts/v1/me/overseas/holdings", params=params or None)
            if not self._is_ok(hold) and not self._rows(hold):
                break
            api_success = True
            for item in self._rows(hold):
                ticker = str(item.get("ovrs_stck_symb_iscd") or item.get("iscd") or "").upper()
                if not ticker:
                    continue
                qty = int(self._safe_float(item.get("rmnd_dqty", 0)))
                ord_psbl_qty = int(self._safe_float(item.get("seln_able_dqty", 0)))
                avg = self._safe_float(item.get("avrg_unpr", 0))
                if qty > 0 and ord_psbl_qty == 0:
                    ord_psbl_qty = qty
                if qty > 0 and ticker not in holdings:
                    holdings[ticker] = {"qty": qty, "ord_psbl_qty": ord_psbl_qty, "avg": avg}

            if str(hold.get("tr_cont") or "") in ("1", "M", "F") and hold.get("tr_cont_key"):
                tr_cont = "1"
                tr_cont_key = hold.get("tr_cont_key")
                continue
            break

        if api_success:
            return cash, holdings
        return cash, None

    def _to_kis_unfilled_row(self, row):
        ticker = str(row.get("ovrs_stck_symb_iscd") or row.get("iscd") or "").upper()
        cls = str(row.get("aspr_type_code") or "01")
        side = str(row.get("seln_byov_clcd") or "").zfill(2)
        price = self._safe_float(row.get("ovrs_stck_oder_prc") or row.get("oder_unpr") or 0)
        ncnt = int(self._safe_float(row.get("ncnt_qty") or row.get("ncnt_odqt") or 0))
        odno = str(row.get("oder_no") or "")
        self._remember_order(
            odno,
            date=str(row.get("oder_date") or ""),
            qty=max(ncnt, int(self._safe_float(row.get("odqt") or 0))),
            cls_code=cls,
            ticker=ticker,
        )
        return {
            "pdno": ticker,
            "odno": odno,
            "sll_buy_dvsn_cd": side,  # 01 sell / 02 buy
            "ord_dvsn": MERITZ_TO_KIS_ORD_DVSN.get(cls, "00"),
            "ord_dvsn_cd": MERITZ_TO_KIS_ORD_DVSN.get(cls, "00"),
            "ft_ord_unpr3": str(price),
            "ord_unpr": str(price),
            "ovrs_ord_unpr": str(price),
            "nccs_qty": str(ncnt),
            "oder_date": str(row.get("oder_date") or ""),
            "aspr_type_code": cls,
        }

    def get_unfilled_orders_detail(self, ticker):
        ticker = str(ticker or "").upper()
        resp = self._call_api(
            "GET",
            "/trading/v1/overseas/orders/today",
            params={"cntg_cls_code": "2"},
        )
        if not self._is_ok(resp) and not self._rows(resp):
            # Fallback: history unfilled for today (KST)
            today = datetime.datetime.now(ZoneInfo("Asia/Seoul")).strftime("%Y%m%d")
            resp = self._call_api(
                "GET",
                "/trading/v1/overseas/orders/history",
                params={
                    "oder_sta_date": today,
                    "oder_fin_date": today,
                    "cntg_cls_code": "2",
                },
            )
            if not self._is_ok(resp) and not self._rows(resp):
                return False

        out = []
        for row in self._rows(resp):
            item = self._to_kis_unfilled_row(row)
            if item["pdno"] == ticker and int(self._safe_float(item.get("nccs_qty", 0))) >= 0:
                # Keep rows even if ncnt is 0 only when today endpoint marks unfilled;
                # prefer rows with remaining qty when available.
                if int(self._safe_float(item.get("nccs_qty", 0))) > 0 or True:
                    out.append(item)
        # Filter zero remaining when field present
        filtered = [o for o in out if int(self._safe_float(o.get("nccs_qty", 0))) > 0]
        return filtered if filtered else out

    def get_reservation_orders(self, ticker, start_date, end_date):
        ticker = str(ticker or "").upper()
        resp = self._call_api(
            "GET",
            "/trading/v1/overseas/reserved-orders",
            params={
                "iqry_sta_date": start_date,
                "iqry_fin_date": end_date,
                "seln_byov_clcd": "0",
            },
        )
        out = []
        for row in self._rows(resp):
            sym = str(row.get("ovrs_stck_symb_iscd") or row.get("iscd") or "").upper()
            if sym != ticker:
                continue
            # Skip already cancelled
            if str(row.get("rsev_cncl_yn") or "N").upper() == "Y":
                continue
            side = str(row.get("seln_byov_clcd") or "").zfill(2)
            rsev_tp = str(row.get("rsev_aspr_tpcd") or "1")
            # Map reservation ask type to KIS ord_dvsn
            if rsev_tp == "5":
                kis_dvsn = "34"  # LOC
            elif rsev_tp == "4":
                kis_dvsn = "32"  # LOO
            else:
                kis_dvsn = "00"
            price = self._safe_float(row.get("ovrs_stck_oder_prc", 0))
            out.append(
                {
                    "pdno": sym,
                    "odno": str(row.get("rsev_acpt_srno") or ""),
                    "ovrs_rsvn_odno": str(row.get("rsev_acpt_srno") or ""),
                    "rsvn_ord_rcit_dt": str(row.get("rsev_acpt_date") or ""),
                    "sll_buy_dvsn_cd": side,
                    "ord_dvsn": kis_dvsn,
                    "ord_dvsn_cd": kis_dvsn,
                    "ft_ord_unpr3": str(price),
                    "ord_unpr": str(price),
                    "ft_ord_qty": str(int(self._safe_float(row.get("odqt") or row.get("rsev_qty") or 0))),
                }
            )
        return out

    def cancel_all_orders_safe(self, ticker, side=None):
        for _ in range(3):
            orders = self.get_unfilled_orders_detail(ticker)
            if orders is False:
                return False
            if not orders:
                return True
            target_orders = orders
            if side == "BUY":
                target_orders = [o for o in orders if o.get("sll_buy_dvsn_cd") == "02"]
            elif side == "SELL":
                target_orders = [o for o in orders if o.get("sll_buy_dvsn_cd") == "01"]
            if not target_orders:
                return True
            for o in target_orders:
                self.cancel_order(ticker, o.get("odno"))
            time.sleep(1.0)

        final_orders = self.get_unfilled_orders_detail(ticker)
        if final_orders is False:
            return False
        failed = [
            o
            for o in final_orders
            if side is None
            or (side == "BUY" and o.get("sll_buy_dvsn_cd") == "02")
            or (side == "SELL" and o.get("sll_buy_dvsn_cd") == "01")
        ]
        return len(failed) == 0

    def cancel_targeted_orders(self, ticker, side, target_ord_dvsn):
        sll_buy_cd = "02" if side == "BUY" else "01"
        orders = self.get_unfilled_orders_detail(ticker)
        if not orders:
            return 0
        target = [
            o
            for o in orders
            if o.get("sll_buy_dvsn_cd") == sll_buy_cd
            and str(o.get("ord_dvsn_cd") or o.get("ord_dvsn") or "") == str(target_ord_dvsn)
        ]
        for o in target:
            self.cancel_order(ticker, o.get("odno"))
            time.sleep(0.3)
        return len(target)

    def cancel_orders_by_price(self, ticker, side, target_prices):
        sll_buy_cd = "02" if side == "BUY" else "01"
        orders = self.get_unfilled_orders_detail(ticker)
        if not orders:
            return 0
        safe_targets = [self._safe_float(tp) for tp in (target_prices or [])]
        target_orders = []
        for o in orders:
            if o.get("sll_buy_dvsn_cd") != sll_buy_cd:
                continue
            o_price = 0.0
            for rp in [o.get("ft_ord_unpr3", 0), o.get("ord_unpr", 0), o.get("ovrs_ord_unpr", 0)]:
                val = self._safe_float(rp)
                if val > 0:
                    o_price = val
                    break
            for tp in safe_targets:
                if o_price > 0 and abs(o_price - tp) < 0.005:
                    target_orders.append(o)
                    break
        for o in target_orders:
            self.cancel_order(ticker, o.get("odno"))
            time.sleep(0.3)
        return len(target_orders)

    def _order_condition(self, meritz_cls):
        # 01/05 -> 0, LOO/MOO -> 2, LOC/MOC -> 7
        if meritz_cls in ("31", "33"):
            return "2"
        if meritz_cls in ("32", "34"):
            return "7"
        return "0"

    def send_order(self, ticker, side, qty, price, order_type="LIMIT", start_time=None, end_time=None):
        try:
            order_qty = int(self._safe_float(qty))
        except (TypeError, ValueError):
            return {"rt_cd": "999", "msg1": f"유효하지 않은 주문 수량: {qty!r}", "odno": ""}
        if order_qty <= 0:
            return {"rt_cd": "999", "msg1": f"수량 오류: {qty}", "odno": ""}

        ticker = str(ticker).upper()
        meritz_cls = ORDER_TYPE_TO_MERITZ.get(str(order_type or "LIMIT").upper(), "01")
        final_price = 0.0 if order_type in ("MOC", "MOO") else self._ceil_2(price)
        if order_type not in ("MOC", "MOO") and final_price <= 0.0:
            return {"rt_cd": "999", "msg1": f"가격 오류: {price}", "odno": ""}

        vendor = self._get_exchange_code(ticker, target_api="ORDER")
        path = "/trading/v1/overseas/orders/buy" if side == "BUY" else "/trading/v1/overseas/orders/sell"
        body = {
            "ovrs_stck_symb_iscd": ticker,
            "ovrs_exch_vndr_idno": vendor,
            "oder_cls_code": meritz_cls,
            "oder_cond_cls_code": self._order_condition(meritz_cls),
            "odqt": order_qty,
            "ovrs_stck_oder_prc": self._price_4(final_price),
        }

        for attempt in range(3):
            resp = self._call_api("POST", path, body=body, allow_warn_resend=True)
            data = resp.get("data") if isinstance(resp.get("data"), dict) else {}
            odno = str((data or {}).get("oder_no") or "")
            if self._is_ok(resp) and odno:
                today = datetime.datetime.now(ZoneInfo("Asia/Seoul")).strftime("%Y%m%d")
                self._remember_order(
                    odno, date=today, qty=order_qty, cls_code=meritz_cls, ticker=ticker
                )
                return self._normalize_success(resp, odno=odno)

            msg = str(resp.get("rsp_msg") or resp.get("rsp_sub_msg") or "오류")
            # Exchange mismatch retry
            if attempt < 2 and any(x in msg for x in ("거래소", "종목", "exchange", "03053", "없음")):
                if ticker in self._excg_cd_cache:
                    del self._excg_cd_cache[ticker]
                # Rotate vendor guess
                for v in ("0537", "0321", "0066"):
                    if v != vendor:
                        vendor = v
                        break
                body["ovrs_exch_vndr_idno"] = vendor
                time.sleep(1.0 * (2 ** attempt))
                continue

            if order_type == "MOC":
                logging.warning(f"🚨 [Meritz] MOC 리젝 ({msg}). 매수 1호가 LIMIT 폴백.")
                bid_p = self.get_bid_price(ticker)
                if bid_p > 0:
                    return self.send_order(ticker, side, qty, bid_p, order_type="LIMIT")
                curr_p = self.get_current_price(ticker)
                if curr_p > 0:
                    return self.send_order(
                        ticker, side, qty, self._ceil_2(curr_p * 0.95), order_type="LIMIT"
                    )

            return self._normalize_success(resp, odno=odno)

        return {"rt_cd": "999", "msg1": "거래소 캐시 재시도 초과", "odno": ""}

    def cancel_order(self, ticker, order_id):
        meta = self._lookup_order_meta(order_id, ticker=ticker)
        qty = int(meta.get("qty") or 0)
        if qty <= 0:
            # Cancel API requires qty; use 1 as last resort (broker validates against open qty)
            qty = 1
        body = {
            "oder_date": meta.get("date"),
            "orgl_oder_no": str(order_id),
            "oder_cls_code": meta.get("cls_code") or "01",
            "odqt": qty,
        }
        resp = self._call_api(
            "POST", "/trading/v1/overseas/orders/cancel", body=body, allow_warn_resend=True
        )
        return self._normalize_success(resp, odno=str(order_id))

    def send_daytime_order(self, ticker, side, qty, price):
        # Meritz uses the same overseas buy/sell endpoints for daytime sessions.
        return self.send_order(ticker, side, qty, price, order_type="LIMIT")

    def cancel_daytime_order(self, ticker, order_id, qty="100", price="0"):
        try:
            q = int(self._safe_float(qty))
        except Exception:
            q = 0
        if q > 0:
            meta = self._order_meta.get(str(order_id)) or {}
            meta = dict(meta)
            meta["qty"] = q
            self._order_meta[str(order_id)] = meta
        return self.cancel_order(ticker, order_id)

    def send_reservation_order(self, ticker, side, qty, price, order_type="LIMIT"):
        try:
            order_qty = int(self._safe_float(qty))
        except Exception:
            return {"rt_cd": "999", "msg1": "수량 오류", "odno": ""}
        if order_qty <= 0:
            return {"rt_cd": "999", "msg1": "수량 오류", "odno": ""}

        ticker = str(ticker).upper()
        vendor = self._get_exchange_code(ticker, target_api="ORDER")
        # Reservation ask type: 1 limit, 5 LOC
        rsev_tp = "5" if str(order_type).upper() == "LOC" else "1"
        kst = ZoneInfo("Asia/Seoul")
        today = datetime.datetime.now(kst).strftime("%Y%m%d")
        # Default: one-day reservation starting today
        path = (
            "/trading/v1/overseas/reserved-orders/buy"
            if side == "BUY"
            else "/trading/v1/overseas/reserved-orders/sell"
        )
        body = {
            "ovrs_stck_symb_iscd": ticker,
            "ovrs_exch_vndr_idno": vendor,
            "rsev_aspr_tpcd": rsev_tp,
            "odqt": order_qty,
            "ovrs_stck_oder_prc": self._price_4(self._ceil_2(price)),
            "oder_rsev_cls_code": "1",
            "oder_rsev_hour_clcd": "0",  # at open
            "oder_sta_date": today,
            "oder_fin_date": today,
        }
        resp = self._call_api("POST", path, body=body, allow_warn_resend=True)
        data = resp.get("data") if isinstance(resp.get("data"), dict) else {}
        odno = str((data or {}).get("oder_rsev_mst_no") or "")
        return self._normalize_success(resp, odno=odno)

    def cancel_reservation_order(self, order_date, order_id):
        body = {
            "oder_rsev_mst_date": str(order_date),
            "oder_rsev_mst_no": str(order_id),
        }
        resp = self._call_api(
            "POST", "/trading/v1/overseas/reserved-orders/cancel", body=body, allow_warn_resend=True
        )
        return self._normalize_success(resp, odno=str(order_id))

    def get_execution_history(self, ticker, start_date, end_date):
        ticker = str(ticker or "").upper()
        odno_map = {}
        tr_cont = None
        tr_cont_key = None

        for _ in range(15):
            params = {
                "oder_sta_date": start_date,
                "oder_fin_date": end_date,
                "cntg_cls_code": "1",  # filled only
            }
            if tr_cont == "1" and tr_cont_key:
                params["tr_cont"] = "1"
                params["tr_cont_key"] = tr_cont_key

            resp = self._call_api("GET", "/trading/v1/overseas/orders/history", params=params)
            rows = self._rows(resp)
            if not rows and not self._is_ok(resp):
                break

            for item in rows:
                sym = str(item.get("iscd") or item.get("ovrs_stck_symb_iscd") or "").upper()
                if ticker and sym and sym != ticker:
                    continue
                iq = self._safe_float(item.get("cntg_dqty") or item.get("cntg_qty") or 0)
                ip = self._safe_float(item.get("cntg_crnc_prc") or 0)
                odno = str(item.get("oder_no") or f"__nk_{id(item)}")
                if iq <= 0:
                    continue
                side = str(item.get("seln_byov_clcd") or "").zfill(2)
                ord_tmd = str(item.get("oder_pros_time") or item.get("oder_exec_ymdh") or "000000")[-6:]
                if odno not in odno_map:
                    odno_map[odno] = {
                        "item": {
                            "odno": odno,
                            "sll_buy_dvsn_cd": side,
                            "ord_tmd": ord_tmd,
                            "pdno": sym or ticker,
                        },
                        "total_qty": iq,
                        "total_amt": iq * ip,
                    }
                else:
                    odno_map[odno]["total_qty"] += iq
                    odno_map[odno]["total_amt"] += iq * ip

            if str(resp.get("tr_cont") or "") in ("1", "M", "F") and resp.get("tr_cont_key"):
                tr_cont = "1"
                tr_cont_key = resp.get("tr_cont_key")
                time.sleep(0.3)
                continue
            break

        out = []
        for d in odno_map.values():
            qty = d["total_qty"]
            avg = (d["total_amt"] / qty) if qty > 0 else 0.0
            out.append(
                {
                    **d["item"],
                    "ft_ccld_qty": str(qty),
                    "ft_ccld_unpr3": str(avg),
                }
            )
        return out

    def get_genesis_ledger(self, ticker, limit_date_str=None):
        _, h = self.get_account_balance()
        if not h:
            return None, 0, 0.0
        t_info = h.get(ticker, {"qty": 0, "avg": 0.0})
        curr_qty = int(self._safe_float(t_info.get("qty", 0)))
        if curr_qty == 0:
            return [], 0, 0.0

        ledger_records = []
        target_date = datetime.datetime.now(ZoneInfo("America/New_York"))
        loop = 0
        while curr_qty > 0 and loop < 365:
            if target_date.weekday() < 5:
                loop += 1
            date_str = target_date.strftime("%Y%m%d")
            if limit_date_str and date_str < limit_date_str:
                break
            execs = self.get_execution_history(ticker, date_str, date_str)
            if execs:
                execs.sort(key=lambda x: str(x.get("ord_tmd") or "000000"), reverse=True)
                for ex in execs:
                    side = str(ex.get("sll_buy_dvsn_cd") or "")
                    eq = int(self._safe_float(ex.get("ft_ccld_qty", 0)))
                    ep = self._safe_float(ex.get("ft_ccld_unpr3", 0))
                    rq = eq
                    if side == "02":
                        if curr_qty <= eq:
                            rq, curr_qty = curr_qty, 0
                        else:
                            curr_qty -= eq
                    else:
                        curr_qty += eq
                    ledger_records.append(
                        {
                            "date": f"{date_str[:4]}-{date_str[4:6]}-{date_str[6:]}",
                            "side": "BUY" if side == "02" else "SELL",
                            "qty": rq,
                            "price": ep,
                        }
                    )
                    if curr_qty == 0:
                        break
            target_date -= datetime.timedelta(days=1)
            time.sleep(0.1)

        if curr_qty > 0:
            ledger_records.append(
                {
                    "date": "INCOMPLETE",
                    "side": "UNKNOWN",
                    "qty": curr_qty,
                    "price": self._safe_float(t_info.get("avg", 0.0)),
                    "is_incomplete": True,
                }
            )
        ledger_records.reverse()
        return (
            ledger_records,
            int(self._safe_float(t_info.get("qty", 0))),
            self._safe_float(t_info.get("avg", 0.0)),
        )


_bind_yf_market_methods(MeritzOrderEngine)
