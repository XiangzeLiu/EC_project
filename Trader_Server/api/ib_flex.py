"""Read-only IBKR Activity Flex XML reports for the realized-profit adapter."""

from __future__ import annotations

import asyncio
import hashlib
import os
import time
from collections import OrderedDict
from datetime import date, timedelta
from xml.etree import ElementTree as ET

import httpx

from ..services.https_client import TLSConfigurationError, get_ssl_context


_BASE = "https://ndcdyn.interactivebrokers.com/AccountManagement/FlexWebService"
_MAX_BYTES = 4 * 1024 * 1024
_IO_TIMEOUT = 3.0
_POLL_SECONDS = 15
_BACKOFF_SECONDS = 60
_REFRESH_SECONDS = 120
_EXPIRE_SECONDS = 300
_MAX_REPORTS = 8
_MAX_CACHED_BYTES = 16 * 1024 * 1024


class _FlexTreeBuilder(ET.TreeBuilder):
    def __init__(self) -> None:
        super().__init__()
        self.count = 0

    def start(self, tag, attrs):
        self.count += 1
        if self.count > 50000:
            raise ValueError("Flex XML element limit exceeded")
        return super().start(tag, attrs)

    def doctype(self, name, pubid, system):
        raise ValueError("Unexpected DTD in Flex XML")


async def _fetch_xml(token: str, query: str, *, retrieve: bool,
                     first: date | None = None, last: date | None = None) -> ET.Element:
    endpoint = "GetStatement" if retrieve else "SendRequest"
    params = {"t": token, "q": query, "v": "3"}
    if not retrieve and first is not None and last is not None:
        if not 0 <= (last - first).days < 365:
            raise ValueError("Flex date window must be at most 365 days")
        params.update(fd=first.strftime('%Y%m%d'), td=last.strftime('%Y%m%d'))
    request = httpx.Request(
        "GET", f"{_BASE}/{endpoint}", params=params,
        headers={"User-Agent": "EC-TraderServer/1", "Accept-Encoding": "identity"},
    )
    # Direct transport avoids AsyncClient logging the token-bearing URL at INFO.
    # Neither the server-supplied download URL nor HTTP redirects are followed.
    async with httpx.AsyncHTTPTransport(verify=get_ssl_context(), trust_env=False) as transport:
        response = await transport.handle_async_request(request)
        try:
            if response.status_code != 200 or response.headers.get("Content-Encoding", "identity") != "identity":
                raise ValueError("Flex HTTP request unsuccessful")
            parser = ET.XMLParser(target=_FlexTreeBuilder())
            size = 0
            limit = _MAX_BYTES if retrieve else 16384
            async for chunk in response.aiter_raw():
                size += len(chunk)
                if size > limit:
                    raise ValueError("Flex response exceeds size limit")
                parser.feed(chunk)
            return parser.close()
        finally:
            await response.aclose()


def _account_report(root: ET.Element, account: str) -> ET.Element | None:
    if root.tag != "FlexQueryResponse":
        return None
    statements = [statement for statement in root.findall("./FlexStatements/FlexStatement")
                  if statement.get("accountId") == account]
    if not statements:
        return None
    for statement in statements:
        # Regenerating an unchanged statement must not restart lot reconciliation.
        statement.attrib.pop("whenGenerated", None)
    selected = ET.Element("FlexQueryResponse")
    ET.SubElement(selected, "FlexStatements", count=str(len(statements))).extend(statements)
    return selected


class FlexReportSource:
    """Advance one reporting request per refresh; hold only one account/day in memory."""

    def __init__(self, token: str, query: str) -> None:
        self._token = token
        self._query = query
        self._lock = asyncio.Lock()
        self._scope: tuple[str, date] | None = None
        self._reference = ""
        self._reference_until = 0.0
        self._last_request = float("-inf")
        self._next_request = 0.0
        self._report: ET.Element | None = None
        self._reports: OrderedDict = OrderedDict()
        self._due: OrderedDict = OrderedDict()
        self._range: tuple[date, date] | None = None
        self._generation = 0
        self._adjustments: dict[tuple[date, date], set[str]] = {}
        self._failed = False

    def reset(self) -> None:
        """Release cached account data and reject an in-flight old response."""
        self._generation += 1
        self._scope = self._range = None
        self._reference = ''
        self._report = None
        self._reports.clear()
        self._due.clear()
        self._adjustments.clear()
        self._failed = False

    def report_version(self, report: ET.Element) -> tuple | None:
        if report is not self._report:
            return None
        return tuple(sorted((window, value[3]) for window, value in self._reports.items()))

    def missing_status(self, account: str, day: date) -> str:
        if self._failed or (self._scope == (account, day) and self._due.keys() <= self._reports.keys()):
            return "unavailable"
        return "pending"

    async def warm_history(self, account: str, day: date, active) -> None:
        """Start the historical request early, with at most one follow-up retrieval."""
        if not active() or (self._scope == (account, day) and self._reports):
            return
        await self.get_report(account, day)
        reference = self._reference
        if self._scope == (account, day) and reference:
            await asyncio.sleep(max(0.0, self._next_request - time.monotonic()))
            if active() and self._scope == (account, day) and self._reference == reference:
                await self.get_report(account, day)

    def has_reported_adjustment(self, account: str, day: date, con_id: int) -> bool:
        if self._scope != (account, day):
            return False
        return any('*' in affected or str(con_id) in affected for affected in self._adjustments.values())

    def _record_adjustments(self, report: ET.Element, day: date) -> None:
        affected = set()
        covered = False
        for statement in report.iter('FlexStatement'):
            try:
                first = date.fromisoformat(statement.get('fromDate', ''))
                last = date.fromisoformat(statement.get('toDate', ''))
            except ValueError:
                continue
            if first <= day <= last:
                covered |= all(len(statement.findall(name)) == 1 for name in
                               ('CorporateActions', 'Transfers', 'TradeTransfers'))
                for name in ('CorporateActions', 'Transfers', 'TradeTransfers'):
                    for section in statement.findall(name):
                        for row in section:
                            affected.add(row.get('conid') or '*')
                            if row.get('underlyingConid'):
                                affected.add(row.get('underlyingConid'))
        # Known movements survive report expiry; a fresh version of the same
        # window can correct them. Expiry is never evidence that nothing happened.
        if affected or covered:
            self._adjustments[self._range] = affected

    @classmethod
    def from_environment(cls) -> FlexReportSource | None:
        token = os.getenv("TS_IB_GROSS_FLEX_TOKEN", "").strip()
        query = os.getenv("TS_IB_GROSS_FLEX_QUERY_ID", "").strip()
        return cls(token, query) if token and query else None

    def _rebuild(self) -> None:
        root = ET.Element('FlexQueryResponse')
        statements = ET.SubElement(root, 'FlexStatements')
        for report, _, _, _ in self._reports.values():
            statements.extend(report.findall('./FlexStatements/FlexStatement'))
        statements.set('count', str(len(statements)))
        self._report = root if len(statements) else None

    def _request_missing_buys(self, day: date) -> None:
        if self._report is None:
            return
        available = {row.get('transactionID') for row in self._report.iter('Trade')}
        missing = [row for section in self._report.iter('OpenPositions') for row in section
                   if row.get('levelOfDetail') == 'LOT'
                   and row.get('originatingTransactionID')
                   and row.get('originatingTransactionID') not in available]
        if not missing:
            return
        # Activity reports are available for this calendar year and four prior
        # years. Walk contiguous <=365-day windows, preserving adjustment evidence.
        earliest = min(first for first, _ in self._due)
        floor = date(day.year - 4, 1, 1)
        if earliest > floor and len(self._due) < _MAX_REPORTS:
            last = earliest - timedelta(days=1)
            self._due[(max(floor, last - timedelta(days=364)), last)] = 0.0

    async def get_report(self, account: str, day: date) -> ET.Element | None:
        if not account or self._lock.locked():
            return None
        async with self._lock:
            generation = self._generation
            now = time.monotonic()
            if self._scope != (account, day):
                self._scope = (account, day)
                self._report = None
                self._reference = ""
                self._range = None
                self._reports.clear()
                self._adjustments.clear()
                self._failed = False
                self._due = OrderedDict([
                    ((day - timedelta(days=365), day - timedelta(days=1)), 0.0),
                    ((day, day), 0.0),
                ])
                self._next_request = self._last_request + _POLL_SECONDS
            expired = [key for key, (_, expiry, _, _) in self._reports.items() if now >= expiry]
            for key in expired:
                self._reports.pop(key)
            if expired:
                self._rebuild()
            if now < self._next_request:
                return self._report
            if now >= self._reference_until:
                if self._reference:
                    self._due[self._range] = now + _BACKOFF_SECONDS
                self._reference = ""
            if not self._reference:
                ready = [key for key, due in self._due.items() if due <= now]
                if not ready:
                    return self._report
                self._range = min(ready, key=lambda key: self._due[key])
            # Set before the await so cancelled requests also respect broker pacing.
            self._last_request = now
            self._next_request = now + _POLL_SECONDS
            try:
                root = await asyncio.wait_for(
                    _fetch_xml(self._token, self._reference or self._query, retrieve=bool(self._reference),
                               first=self._range[0], last=self._range[1]),
                    timeout=_IO_TIMEOUT,
                )
            except (TimeoutError, httpx.HTTPError, OSError, TLSConfigurationError, ET.ParseError, ValueError):
                if generation != self._generation:
                    return None
                self._failed = True
                self._next_request = now + _BACKOFF_SECONDS
                self._due[self._range] = now + _BACKOFF_SECONDS
                self._reference = ''
                return self._report

            if generation != self._generation:
                return None

            self._failed = False
            if self._reference and root.tag == "FlexQueryResponse":
                self._reference = ""
                report = _account_report(root, account)
                if report is not None:
                    self._record_adjustments(report, day)
                    serialized = ET.tostring(report)
                    self._reports[self._range] = (report, now + _EXPIRE_SECONDS, len(serialized),
                                                  hashlib.sha256(serialized).digest())
                    self._reports.move_to_end(self._range)
                    while (len(self._reports) > _MAX_REPORTS
                           or sum(entry[2] for entry in self._reports.values()) > _MAX_CACHED_BYTES):
                        self._reports.popitem(last=False)
                    self._rebuild()
                else:
                    self._failed = True
                self._due[self._range] = now + _REFRESH_SECONDS
                self._request_missing_buys(day)
            elif root.tag == "FlexStatementResponse":
                status = (root.findtext("Status") or "").strip()
                reference = (root.findtext("ReferenceCode") or "").strip()
                error = (root.findtext("ErrorCode") or "").strip()
                if not self._reference and status == "Success" and reference.isascii() and reference.isdigit():
                    self._reference = reference
                    self._reference_until = now + _EXPIRE_SECONDS
                elif self._reference and error == "1019":
                    pass  # Poll this same report on the next normal refresh.
                else:
                    self._failed = True
                    if error != "1018":
                        self._reference = ""
                        self._due[self._range] = now + _BACKOFF_SECONDS
                    self._next_request = now + _BACKOFF_SECONDS
            else:
                self._failed = True
                self._reference = ""
                self._next_request = now + _BACKOFF_SECONDS
                self._due[self._range] = now + _BACKOFF_SECONDS
            return self._report
