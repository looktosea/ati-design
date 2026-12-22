"""Optional historical SH/SZ equities via the public BaoStock SDK."""
from contextlib import contextmanager, redirect_stdout
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from fcntl import LOCK_EX, LOCK_NB, flock
from pathlib import Path
import os
from time import monotonic, sleep
import sys

FIELDS = ("date", "time", "code", "open", "high", "low", "close", "volume", "amount", "adjustflag")
SOURCE = "baostock:query_history_k_data_plus"


class MinuteProviderError(RuntimeError):
    """Provider status safe to return without credentials."""

    def __init__(self, code):
        super().__init__(code)
        self.code = code


@contextmanager
def baostock_session_lock():
    """Serialize the public SDK session across ATI databases and commands on this host."""
    path = Path(os.environ.get("ATI_BAOSTOCK_LOCK", "/run/lock/ati-baostock-history.lock"))
    try:
        lock = path.open("rb")
    except FileNotFoundError:
        try:
            lock = path.open("xb")
        except FileExistsError:
            lock = path.open("rb")
    with lock:
        try:
            flock(lock, LOCK_EX | LOCK_NB)
        except BlockingIOError:
            yield False
        else:
            yield True


def _record(row):
    if row["adjustflag"] != "3" or len(row["time"]) != 17 or not row["time"].isdigit():
        raise ValueError("expected raw prices and millisecond close time")
    end = datetime.strptime(row["time"], "%Y%m%d%H%M%S%f")
    if end.microsecond or end.date().isoformat() != row["date"]:
        raise ValueError("invalid close time or trade date")
    exchange, ticker = row["code"].split(".", 1)
    if exchange not in {"sh", "sz"}:
        raise ValueError("unsupported BaoStock exchange")
    try:
        volume = Decimal(row["volume"])
        if not volume.is_finite() or volume != volume.to_integral_value():
            raise ValueError("invalid shares quantity")
    except InvalidOperation as exc:
        raise ValueError("invalid shares quantity") from exc
    return {"ts_code": f"{ticker}.{exchange.upper()}", "time": end.isoformat(sep=" ", timespec="seconds"),
            **{key: float(row[key]) for key in ("open", "high", "low", "close", "amount")},
            "vol": int(volume)}


class BaoStockHistoryClient:
    historical_source = SOURCE

    def __init__(self, sdk, gap=0):
        self._sdk = sdk
        self._gap = gap
        self._next_call = 0
        self._connected = False
        self._socket_context = getattr(getattr(sdk, "common", None), "context", None)

    def _throttle(self):
        delay = self._next_call - monotonic()
        if delay > 0:
            sleep(delay)
        self._next_call = monotonic() + self._gap

    def historical_bars(self, symbol, minutes, start, end, timeout):
        if symbol[-2:] not in {"SH", "SZ"}:
            raise MinuteProviderError("BAOSTOCK_EXCHANGE_UNVERIFIED")
        ticker, exchange = symbol.split(".")
        with redirect_stdout(sys.stderr):
            if not self._connected:
                self._throttle()
                response = self._sdk.login()
                if response.error_code != "0":
                    raise MinuteProviderError(f"BAOSTOCK_LOGIN_{response.error_code}")
                self._connected = True
            self._throttle()
            response = self._sdk.query_history_k_data_plus(
                f"{exchange.lower()}.{ticker}", ",".join(FIELDS), start_date=start.isoformat(),
                end_date=end.isoformat(), frequency=str(minutes), adjustflag="3")
            rows = []
            while response.error_code == "0" and response.next():
                try:
                    rows.append(_record(dict(zip(response.fields, response.get_row_data(), strict=True))))
                except (ValueError, KeyError, TypeError, OverflowError):
                    continue
                if len(rows) > 3000:
                    raise MinuteProviderError("BAOSTOCK_RESPONSE_LIMIT")
            if response.error_code != "0":
                raise MinuteProviderError(f"BAOSTOCK_QUERY_{response.error_code}")
        return rows, datetime.now(timezone.utc)

    def close(self):
        try:
            if self._connected:
                with redirect_stdout(sys.stderr):
                    self._throttle()
                    self._sdk.logout()
        finally:
            # A timed-out or rejected SDK logout must not leave a connection
            # open after the host-level session lock is released.
            sock = getattr(self._socket_context, "default_socket", None)
            if sock is not None:
                sock.close()
            self._connected = False
