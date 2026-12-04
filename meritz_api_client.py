# ==========================================================
# FILE: meritz_api_client.py
# Meritz Securities Open API — auth, request, exchange codes
# Response shape is normalized toward the bot's KIS-compatible
# contract (rt_cd / msg1) at the order-engine layer.
# ==========================================================

import datetime
import json
import logging
import math
import os
import tempfile
import time
import uuid
from zoneinfo import ZoneInfo

import requests

from global_throttle import GlobalThrottle

OK_CODES = frozenset({"0000", "0001", "5620", "5762", "5766", "5820", "5822"})
TOKEN_RETRY_CODES = frozenset({"EGW00121", "EGW00123"})
OVERSEAS_WARN_RESEND = frozenset({"1", "3"})

# Meritz vendor exchange ids (US)
EXCHANGE_VENDOR = {
    "NASD": "0537",
    "NASDAQ": "0537",
    "NAS": "0537",
    "NYSE": "0321",
    "NYS": "0321",
    "AMEX": "0066",
    "AMS": "0066",
}

# Market class codes for Meritz price/orderbook APIs
EXCHANGE_MRKT_CLS = {
    "0537": "OQ",
    "0321": "NY",
    "0066": "AX",
}

# Bot order_type -> Meritz oder_cls_code
ORDER_TYPE_TO_MERITZ = {
    "LIMIT": "01",
    "LOC": "32",
    "MOC": "34",
    "LOO": "31",
    "MOO": "33",
    "VWAP": "37",
}

# Meritz oder_cls_code -> KIS-compatible ord_dvsn (what schedulers compare against)
MERITZ_TO_KIS_ORD_DVSN = {
    "01": "00",  # LIMIT
    "05": "00",  # market ~ treat as limit bucket for targeting
    "31": "32",  # LOO
    "32": "34",  # LOC
    "33": "31",  # MOO
    "34": "33",  # MOC
    "35": "36",  # Limit VWAP
    "36": "36",
    "37": "36",  # VWAP
    "38": "36",
}


def mac_address_header():
    n = uuid.getnode()
    return "".join(f"{(n >> s) & 0xFF:02X}" for s in range(40, -1, -8))


class MeritzApiClient:
    def __init__(self, app_key, app_secret, cano=None, acnt_prdt_cd="01"):
        self.app_key = app_key
        self.app_secret = app_secret
        # App key is bound to an account; cano is only used for local token file naming.
        self.cano = str(cano or "meritz")
        self.acnt_prdt_cd = acnt_prdt_cd or "01"
        self.base_url = os.getenv("MERITZ_BASE_URL", "https://openapi.imeritz.com:9443").rstrip("/")
        self.token_file = f"data/token_meritz_{self.cano}.dat"
        self.token = None
        self._excg_cd_cache = {}
        self._order_meta = {}  # odno -> {date, qty, cls_code, ticker}
        self._get_access_token()

    def _safe_float(self, value):
        try:
            f_val = float(str(value or 0.0).replace(",", ""))
            if math.isnan(f_val) or math.isinf(f_val):
                return 0.0
            return f_val
        except Exception:
            return 0.0

    def _ceil_2(self, value):
        if value is None:
            return 0.0
        return max(0.01, math.ceil(round(self._safe_float(value) * 100, 4)) / 100.0)

    def _price_4(self, value):
        """Meritz overseas prices accept up to 4 decimal places as a string."""
        return f"{self._safe_float(value):.4f}"

    def _get_access_token(self, force=False):
        est = ZoneInfo("America/New_York")

        if not force:
            try:
                with GlobalThrottle.get_file_lock(self.token_file):
                    with open(self.token_file, "r", encoding="utf-8") as f:
                        saved = json.load(f)
                expire_time = datetime.datetime.strptime(saved["expire"], "%Y-%m-%d %H:%M:%S")
                now_est_naive = datetime.datetime.now(est).replace(tzinfo=None)
                if expire_time > now_est_naive + datetime.timedelta(hours=1):
                    self.token = saved["token"]
                    return
            except Exception:
                pass

        if force:
            try:
                os.remove(self.token_file)
            except OSError:
                pass

        url = f"{self.base_url}/oauth2/token"
        body = {
            "grant_type": "client_credentials",
            "client_id": self.app_key,
            "client_secret": self.app_secret,
            "scope": "login",
        }

        for attempt in range(3):
            try:
                GlobalThrottle.wait_api_sync()
                res = requests.post(
                    url,
                    headers={"content-type": "application/x-www-form-urlencoded"},
                    data=body,
                    timeout=15,
                )
                data = res.json() if res.content else {}
                if not isinstance(data, dict):
                    data = {}

                if "access_token" in data:
                    self.token = data["access_token"]
                    safe_expires_in = int(self._safe_float(data.get("expires_in", 86400)))
                    expire_str = (
                        datetime.datetime.now(est).replace(tzinfo=None)
                        + datetime.timedelta(seconds=safe_expires_in)
                    ).strftime("%Y-%m-%d %H:%M:%S")

                    dir_name = os.path.dirname(self.token_file)
                    if dir_name:
                        try:
                            os.makedirs(dir_name, exist_ok=True)
                        except OSError:
                            pass

                    with GlobalThrottle.get_file_lock(self.token_file):
                        fd = None
                        temp_path = None
                        try:
                            fd, temp_path = tempfile.mkstemp(dir=dir_name or ".", text=True)
                            with os.fdopen(fd, "w", encoding="utf-8") as f:
                                fd = None
                                json.dump({"token": self.token, "expire": expire_str}, f)
                                f.flush()
                                os.fsync(f.fileno())
                            os.replace(temp_path, self.token_file)
                            temp_path = None
                        except Exception as inner_e:
                            if fd is not None:
                                try:
                                    os.close(fd)
                                except OSError:
                                    pass
                            if temp_path:
                                try:
                                    os.remove(temp_path)
                                except OSError:
                                    pass
                            raise inner_e
                    break

                if attempt == 2:
                    logging.error(
                        f"❌ [Meritz] 토큰 발급 실패: {data.get('rsp_msg') or data.get('error_description') or data}"
                    )
                time.sleep(1.0 * (2 ** attempt))
            except Exception as e:
                if attempt == 2:
                    logging.error(f"❌ [Meritz] 토큰 통신 에러: {e}")
                time.sleep(1.0 * (2 ** attempt))

    def _headers(self, json_body=False):
        headers = {
            "authorization": f"Bearer {self.token}",
            "mac_address": mac_address_header(),
        }
        if json_body:
            headers["content-type"] = "application/json; charset=utf-8"
        return headers

    def _parse_response(self, res):
        try:
            body = res.json() if res is not None and res.content else {}
        except Exception:
            body = {}
        if not isinstance(body, dict):
            body = {}
        return body

    def _api_request(self, method, path, params=None, body=None, allow_warn_resend=False):
        url = f"{self.base_url}{path}"
        payload = dict(body) if isinstance(body, dict) else body

        for attempt in range(3):
            try:
                GlobalThrottle.wait_api_sync()
                headers = self._headers(json_body=(method.upper() != "GET"))
                if method.upper() == "GET":
                    res = requests.get(url, headers=headers, params=params, timeout=15)
                else:
                    res = requests.post(url, headers=headers, json=payload, timeout=15)

                resp = self._parse_response(res)
                code = str(resp.get("rsp_cd") or "")

                if code in TOKEN_RETRY_CODES and attempt == 0:
                    logging.warning(f"🚨 [Meritz] 토큰 만료/무효 ({code}). 재발급 후 1회 재시도.")
                    self._get_access_token(force=True)
                    time.sleep(0.5)
                    continue

                if allow_warn_resend and method.upper() != "GET":
                    data = resp.get("data")
                    if isinstance(data, dict):
                        warn = str(data.get("warn_cls_code") or "0")
                        if warn in OVERSEAS_WARN_RESEND:
                            logging.warning(
                                f"⚠️ [Meritz] 주문 경고({warn}): {data.get('warn_msg')}. warn_cnfr_yn=Y 재전송."
                            )
                            if not isinstance(payload, dict):
                                payload = {}
                            payload = dict(payload)
                            payload["warn_cnfr_yn"] = "Y"
                            allow_warn_resend = False
                            continue

                return res, resp
            except Exception as e:
                logging.debug(f"⚠️ [Meritz] API 예외 (시도 {attempt+1}/3): {e}")
                if attempt == 2:
                    return None, {}
                time.sleep(1.0 * (2 ** attempt))
        return None, {}

    def _call_api(self, method, path, params=None, body=None, allow_warn_resend=False):
        _res, resp = self._api_request(
            method, path, params=params, body=body, allow_warn_resend=allow_warn_resend
        )
        if not resp:
            return {"rsp_cd": "9999", "rsp_msg": "통신 오류 또는 최대 재시도 횟수 초과", "data": None}
        return resp

    def _is_ok(self, resp):
        if not isinstance(resp, dict):
            return False
        code = str(resp.get("rsp_cd") or "")
        if code in OK_CODES:
            return True
        # Some Meritz APIs return data with empty/odd rsp_cd; treat non-empty data as usable.
        data = resp.get("data")
        if data not in (None, {}, []):
            return True
        return False

    def _get_exchange_code(self, ticker, target_api="ORDER"):
        """Return Meritz vendor id (ORDER) or market class (PRICE)."""
        key = str(ticker or "").strip().upper()
        if key in self._excg_cd_cache:
            codes = self._excg_cd_cache[key]
            return codes["PRICE"] if target_api == "PRICE" else codes["ORDER"]

        # Known defaults for this bot's universe
        if key == "SOXL":
            vendor = "0066"  # AMEX
        elif key in ("TQQQ", "QQQ", "SOXX"):
            vendor = "0537"  # NASDAQ
        else:
            vendor = "0537"

        # Optional live lookup via Meritz current price probes
        for vendor_try, mrkt in (("0537", "OQ"), ("0321", "NY"), ("0066", "AX")):
            if key in ("SOXL", "TQQQ"):
                break
            try:
                resp = self._call_api(
                    "GET",
                    "/market/v1/overseas/prices",
                    params={
                        "mrkt_div_code": "OV",
                        "mrkt_cls_code": mrkt,
                        "iscd": key,
                        "dely_rltm_cls_code": "0",
                    },
                )
                if self._is_ok(resp) and resp.get("data"):
                    vendor = vendor_try
                    break
            except Exception:
                continue

        price_cd = EXCHANGE_MRKT_CLS.get(vendor, "OQ")
        self._excg_cd_cache[key] = {"PRICE": price_cd, "ORDER": vendor}
        return price_cd if target_api == "PRICE" else vendor

    def _remember_order(self, odno, *, date, qty, cls_code, ticker):
        if not odno:
            return
        self._order_meta[str(odno)] = {
            "date": str(date or ""),
            "qty": int(self._safe_float(qty)),
            "cls_code": str(cls_code or "01"),
            "ticker": str(ticker or "").upper(),
        }

    def _lookup_order_meta(self, order_id, ticker=None):
        meta = self._order_meta.get(str(order_id))
        if meta:
            return meta

        # Fall back to today's book
        today = datetime.datetime.now(ZoneInfo("Asia/Seoul")).strftime("%Y%m%d")
        resp = self._call_api(
            "GET",
            "/trading/v1/overseas/orders/today",
            params={"cntg_cls_code": "0"},
        )
        rows = resp.get("data") or []
        if isinstance(rows, dict):
            rows = [rows]
        if not isinstance(rows, list):
            rows = []
        for row in rows:
            if not isinstance(row, dict):
                continue
            if str(row.get("oder_no") or "") != str(order_id):
                continue
            sym = str(row.get("ovrs_stck_symb_iscd") or row.get("iscd") or "").upper()
            if ticker and sym and sym != str(ticker).upper():
                continue
            meta = {
                "date": str(row.get("oder_date") or today),
                "qty": int(self._safe_float(row.get("odqt") or row.get("ncnt_qty") or 0)),
                "cls_code": str(row.get("aspr_type_code") or "01"),
                "ticker": sym,
            }
            self._remember_order(order_id, **meta)
            return meta

        # Last resort: history for today
        resp = self._call_api(
            "GET",
            "/trading/v1/overseas/orders/history",
            params={
                "oder_sta_date": today,
                "oder_fin_date": today,
                "cntg_cls_code": "0",
            },
        )
        rows = resp.get("data") or []
        if isinstance(rows, dict):
            rows = [rows]
        if not isinstance(rows, list):
            rows = []
        for row in rows:
            if not isinstance(row, dict):
                continue
            if str(row.get("oder_no") or "") != str(order_id):
                continue
            meta = {
                "date": str(row.get("oder_date") or today),
                "qty": int(self._safe_float(row.get("oder_dqty") or row.get("ncnt_odqt") or 0)),
                "cls_code": str(row.get("aspr_type_code") or "01"),
                "ticker": str(row.get("iscd") or ticker or "").upper(),
            }
            self._remember_order(order_id, **meta)
            return meta

        return {
            "date": today,
            "qty": 0,
            "cls_code": "01",
            "ticker": str(ticker or "").upper(),
        }
