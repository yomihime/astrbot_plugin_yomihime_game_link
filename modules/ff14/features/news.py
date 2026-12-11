"""Official CN news: bounded complete snapshots and durable three-event drains.

The endpoint is a public website JSON source, not a promised developer API.
External HTML is reduced to literal excerpts; OutLink is never followed.
An optional display marker asks Core to capture the fixed official desktop page.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
import uuid
from collections.abc import Mapping
from datetime import UTC, datetime
from difflib import SequenceMatcher
from html.parser import HTMLParser
from time import monotonic
from unicodedata import category
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit
from zoneinfo import ZoneInfo

from ....yomihime_game_link_sdk.contexts import InvocationOrigin
from ....yomihime_game_link_sdk.display import (
    DisplayDocument,
    Link,
    LinksBlock,
    TextBlock,
    UnknownBlock,
)
from ....yomihime_game_link_sdk.errors import (
    OperationTimeout,
    ServiceUnavailable,
    SourceHttpError,
)
from ....yomihime_game_link_sdk.results import (
    CapabilityResult,
    ErrorCode,
    ErrorDetail,
    ResultStatus,
)
from ....yomihime_game_link_sdk.services import HttpRequest
from ....yomihime_game_link_sdk.storage import OwnerScope
from ....yomihime_game_link_sdk.subscriptions import (
    ComposedPublicEvent,
    EvaluationDecision,
    EvaluationEvent,
    NormalizedInput,
    Observation,
    ObservationCompleteness,
    PublicEventContribution,
    SubscriptionRequest,
)

SOURCE = "ff14_news_official"
COLLECTOR = "ff14.news.collect"
TYPE = "ff14.news.official"
COMPOSER = "ff14.news.card"
ADMINS = "ff14_news_admins"
TARGETS = "ff14_news_targets"
CATEGORIES = "8324,8325,8326,8327,5309,5310,5311,5312,5313"
PAGE_BUDGET = 4
RECENT_DETAILS = 50
MAX_RESPONSE_BYTES = 2_000_000
MAX_BODY_CHARS = (
    500_000  # Full official major-version patch notes include large HTML tables.
)
DETAIL_BUDGET = 12
DETAIL_CACHE_LIMIT = DETAIL_BUDGET
HEAD_REFRESH = 4
BODY_SNAPSHOT_CHARS = 1024
CATEGORY_NAMES = {"8325": "公告"}
_HASH = re.compile(r"[0-9a-f]{64}\Z")
_ID = re.compile(r"[1-9][0-9]{0,11}\Z")
_COMPONENT = re.compile(r"[^\s:/\\\x00-\x1f\x7f]{1,128}\Z")


def validate_admins(value):
    if not isinstance(value, (list, tuple)) or len(value) > 20:
        raise ValueError(ADMINS)
    if any(type(entry) is not str for entry in value) or len(set(value)) != len(value):
        raise ValueError(ADMINS)
    for entry in value:
        if (
            not isinstance(entry, str)
            or len(entry.split(":")) != 2
            or not all(_COMPONENT.fullmatch(part) for part in entry.split(":"))
        ):
            raise ValueError(ADMINS)


def validate_targets(value):
    if not isinstance(value, (list, tuple)) or len(value) > 20:
        raise ValueError(TARGETS)
    if any(type(entry) is not str for entry in value) or len(set(value)) != len(value):
        raise ValueError(TARGETS)
    for entry in value:
        if not isinstance(entry, str):
            raise ValueError(TARGETS)
        parts = entry.split(":")
        if (
            len(parts) != 3
            or parts[1] not in ("FriendMessage", "GroupMessage")
            or not all(_COMPONENT.fullmatch(part) for part in parts)
        ):
            raise ValueError(TARGETS)


class _Plain(HTMLParser):
    def __init__(self, paragraph_separator=" "):
        super().__init__(convert_charrefs=True)
        self.paragraph_separator = paragraph_separator
        self.parts = []
        self.hidden = 0

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style", "iframe", "object"):
            self.hidden += 1
        elif tag in ("p", "br", "div", "li") and not self.hidden:
            self.parts.append(self.paragraph_separator)

    def handle_endtag(self, tag):
        if tag in ("script", "style", "iframe", "object"):
            self.hidden = max(0, self.hidden - 1)
        elif not self.hidden:
            self.parts.append(
                self.paragraph_separator if tag in ("p", "div", "li") else " "
            )

    def handle_data(self, data):
        if not self.hidden:
            self.parts.append(data)


def plain(value, limit):
    if type(value) is not str or len(value) > 100_000:
        raise ValueError("news_text_invalid")
    parser = _Plain()
    parser.feed(value)
    text = " ".join("".join(parser.parts).split())
    # Match Core's card text boundary, including HTML-decoded format controls.
    # One malformed source string must not stall the shared news outbox.
    text = "".join(c for c in text if not category(c).startswith("C"))
    return text[:limit]


def body_excerpt(content, title, limit=200):
    """Take bounded literal body sentences, never invent a model-written summary.

    The list's Summary commonly repeats the title, so it is not a fallback.
    Keep facts in source order, omit standalone salutations/title/footer, and
    signal truncation rather than silently presenting a partial sentence as full.
    """
    if type(content) is not str or len(content) > MAX_BODY_CHARS:
        raise ValueError("news_text_invalid")
    parser = _Plain(paragraph_separator="\n")
    parser.feed(content)
    text = "".join(parser.parts)
    text = "".join(c for c in text if c.isspace() or not category(c).startswith("C"))
    title_key = "".join(c for c in title if c.isalnum())
    selected = []
    for piece in re.split(r"(?<=[。！？!?])\s*|(?<=\.)\s+|\n+", text):
        piece = " ".join(piece.split())
        key = "".join(c for c in piece if c.isalnum())
        if not key or key == title_key or (len(key) >= 8 and key in title_key):
            continue
        if re.fullmatch(
            r"(?:亲爱的|尊敬的)?(?:各位)?冒险者(?:们)?[：:，,！!。 ]*", piece
        ):
            continue
        if re.fullmatch(
            r"(?:《最终幻想14》|最终幻想14)?(?:中国|国服)?(?:运营|项目)团队[。 ]*",
            piece,
        ):
            continue
        if re.fullmatch(r"\d{4}[年/.-]\d{1,2}[月/.-]\d{1,2}日?", piece):
            continue
        remaining = limit - len(" ".join(selected)) - bool(selected)
        if len(piece) > remaining:
            if not selected:
                selected.append(piece[: limit - 1].rstrip() + "…")
            break
        selected.append(piece)
        if len(selected) == 3:
            break
    return " ".join(selected) or "暂时无法生成简述，请查看原文。"


class _Content(_Plain):
    """Semantic article body only; not page chrome, scripts or style changes."""

    def __init__(self):
        super().__init__(paragraph_separator="\n")
        self.resources = []

    def handle_starttag(self, tag, attrs):
        super().handle_starttag(tag, attrs)
        if self.hidden:
            return
        field = "href" if tag == "a" else "src"
        if tag not in ("a", "img", "video", "audio", "source"):
            return
        value = dict(attrs).get(field)
        if not value:
            return
        parts = urlsplit(value)
        if parts.scheme not in ("", "https", "http"):
            return
        query = [
            (k, v)
            for k, v in parse_qsl(parts.query, keep_blank_values=True)
            if k.lower() not in ("_", "t", "timestamp", "cache", "spm")
            and not k.lower().startswith("utm_")
        ]
        value = urlunsplit(
            (
                parts.scheme.lower(),
                parts.netloc.lower(),
                parts.path,
                urlencode(sorted(query)),
                parts.fragment,
            )
        )
        self.resources.append((tag, value))

    def handle_endtag(self, tag):
        if tag in ("script", "style", "iframe", "object"):
            self.hidden = max(0, self.hidden - 1)
        elif not self.hidden and tag in ("p", "div", "li"):
            self.parts.append("\n")


def _digest(value):
    return hashlib.sha256(
        json.dumps(
            value, ensure_ascii=False, sort_keys=True, separators=(",", ":")
        ).encode("utf-8")
    ).hexdigest()


def content_facts(content):
    """Return bounded snapshot plus hashes of the *complete* semantic body.

    Consumers checking a live screenshot must use article(detail)["version"].
    Dates/views/list order/HTML styling never enter that version. Resource URLs
    are compared as data only and never fetched here.
    """
    if type(content) is not str or len(content) > MAX_BODY_CHARS:
        raise ValueError("news_text_invalid")
    parser = _Content()
    parser.feed(content)
    text = "".join(parser.parts)
    text = "".join(c for c in text if c.isspace() or not category(c).startswith("C"))
    text = "\n".join(
        " ".join(line.split()) for line in text.splitlines() if line.strip()
    )
    return {
        "body_hash": _digest([" ".join(text.split()), parser.resources]),
        "resources_hash": _digest(parser.resources),
        "body_snapshot": text[:BODY_SNAPSHOT_CHARS],
        "body_truncated": len(text) > BODY_SNAPSHOT_CHARS,
    }


def change_excerpt(old, new):
    """Describe only observed literal differences, with explicit bounded fallback."""
    changes = []
    if old["title"] != new["title"]:
        changes.append("标题更新：" + new["title"][:80])
    if old["category"] != new["category"]:
        changes.append(
            "分类调整为："
            + CATEGORY_NAMES.get(new["category"], "官网分类 " + new["category"])
        )
    if old.get("body_hash") != new.get("body_hash"):
        body_change_start = len(changes)

        def split(text):
            return [
                p.strip() for p in re.split(r"(?<=[。！？!?])|\n+", text) if p.strip()
            ]

        before, after = (
            split(old.get("body_snapshot", "")),
            split(new.get("body_snapshot", "")),
        )
        for operation, a, b, c, d in SequenceMatcher(
            None, before, after, autojunk=False
        ).get_opcodes():
            if operation == "equal":
                continue
            if operation in ("insert", "replace"):
                changes.append("新增/修改：" + " ".join(after[c:d])[:100])
            if operation in ("delete", "replace"):
                changes.append("删除：" + " ".join(before[a:b])[:80])
            if len(changes) >= 3:
                break
        if old.get("resources_hash") != new.get("resources_hash"):
            changes.append("正文图片或链接发生变化，请查看原文。")
        if len(changes) == body_change_start:
            changes.append("正文保留片段之外有修改，请查看原文。")
    text = "；".join(changes) or "正文已更新，请查看原文。"
    return text if len(text) <= 260 else text[:259] + "…"


def article(row):
    if not isinstance(row, Mapping) or type(row.get("Id")) not in (int, str):
        raise ValueError("news_id_invalid")
    news_id = str(row["Id"])
    if not _ID.fullmatch(news_id):
        raise ValueError("news_id_invalid")
    title = plain(row.get("Title") or "", 160)
    if not title:
        title = f"官网新闻 {news_id}（官网未提供标题）"
    category = str(row.get("CategoryCode", ""))
    if not re.fullmatch(r"[0-9]{1,12}", category):
        category = "未知"
    # Official fields provide wall time without an offset. Label it explicitly;
    # never use it as a completeness cursor or substitute the collection time.
    published = row.get("PublishDate")
    try:
        published = (
            datetime.strptime(published, "%Y/%m/%d %H:%M:%S")
            .replace(tzinfo=ZoneInfo("Asia/Shanghai"))
            .isoformat()
        )
    except (ValueError, TypeError):
        published = "官网未提供可识别时间"
    summary = body_excerpt(row.get("Content") or "", title)
    facts = content_facts(row.get("Content") or "")
    complete = "Content" in row and type(row.get("Content")) is str
    version = _digest([title, category, facts["body_hash"]]) if complete else None
    return {
        "id": news_id,
        "title": title,
        "category": category,
        "published": published,
        "summary": summary,
        "version": version,
        "detail_complete": complete,
        **facts,
    }


def news_document(item):
    news_id = item["id"]
    if type(news_id) is not str or not _ID.fullmatch(news_id):
        raise ValueError("news_id_invalid")
    url = "https://ff.web.sdo.com/web8/index.html#/newstab/newscont/" + news_id
    category_label = CATEGORY_NAMES.get(
        item["category"], "官网分类 " + item["category"]
    )
    try:
        time_label = (
            datetime.fromisoformat(item["published"])
            .astimezone(ZoneInfo("Asia/Shanghai"))
            .strftime("%Y-%m-%d %H:%M")
            + "（北京时间）"
        )
    except (ValueError, TypeError):
        time_label = item["published"]
    blocks = [
        TextBlock(
            "修改摘要：" + item["change_summary"]
            if item.get("change_summary")
            else item["summary"]
        ),
        LinksBlock((Link("官方原文", url),)),
    ]
    version = item.get("version")
    if type(version) is str and _HASH.fullmatch(version):
        blocks.append(
            UnknownBlock(
                kind="official_desktop_screenshot_v1:" + version,
                required=False,
                fallback_text="网页截图暂不可用，请查看原文。",
            )
        )
    return DisplayDocument(
        title=item["title"],
        subject="分类：" + category_label + " · 时间：" + time_label,
        ordered_blocks=tuple(blocks),
    )


def _news_control_error(error):
    """Expose the strongest control failure from a drained pagination group."""
    pending = [error]
    fallback = None
    while pending:
        current = pending.pop()
        if isinstance(current, ExceptionGroup):
            pending.extend(reversed(current.exceptions))
        elif isinstance(current, PermissionError) or (
            isinstance(current, SourceHttpError) and current.code == "cancelled"
        ):
            return current
        elif isinstance(current, OperationTimeout) or (
            fallback is None and isinstance(current, ServiceUnavailable)
        ):
            fallback = current
    return fallback


def _news_failure(error):
    if isinstance(error, ExceptionGroup):
        error = error.exceptions[0]
        return _news_failure(error)
    if isinstance(error, SourceHttpError):
        code = {
            "timeout": "timeout",
            "transport_failed": "transport_error",
            "rate_limited": "rate_limited",
            "upstream_error": "http_error",
            "invalid_response": "payload_parse",
            "response_too_large": "payload_parse",
        }.get(error.code, "request_rejected")
        status = error.status_code
        if status == 429:
            code = "rate_limited"
        return code, status if type(status) is int and 100 <= status <= 599 else None
    if isinstance(error, TimeoutError):
        return "timeout", None
    if isinstance(error, OSError):
        return "transport_error", None
    return "payload_parse", None


def _baseline_ids(payload, ids):
    # A first archive scan usually marks almost the entire catalogue as
    # historical. Both encodings describe the same set for lagging cursors.
    if "non_baseline_ids" in payload:
        return ids.difference(payload["non_baseline_ids"])
    return set(payload.get("baseline_ids", ()))


class NewsCollector:
    @staticmethod
    def validate_screenshot_detail(content: bytes, news_id: str, version: str) -> bool:
        """Check the official detail response against the collected revision."""
        try:
            value = json.loads(content)
            if not isinstance(value, dict) or str(value.get("Code")) != "0":
                return False
            data = value.get("Data")
            return (
                isinstance(data, dict)
                and str(data.get("Id")) == news_id
                and article(data)["version"] == version
            )
        except (TypeError, ValueError, UnicodeDecodeError):
            return False

    def __init__(self, services, *, clock=lambda: datetime.now(UTC)):
        self.services = services
        self.clock = clock
        # Runtime-only progress across failed detail rounds. Keep normalized
        # public facts, never full HTML, cookies or bytes. This is not a cursor:
        # only a complete observation can advance durable known/seen state.
        self._detail_cache = {}

    def normalize(self, parameters):
        if not isinstance(parameters, Mapping) or parameters:
            raise ValueError("news_parameters_invalid")
        return NormalizedInput({})

    async def collect(self, context, parameters, previous):
        self.normalize(parameters.values)
        if (
            context.invocation is None
            or context.key.collector_id != COLLECTOR
            or context.key.source_id != SOURCE
            or context.key.key_version != 1
            or context.key.scope != OwnerScope.public()
            or context.key.module_id != "ff14/ff14"
            or context.key.parameters != parameters
        ):
            raise ValueError("news_collection_invalid")
        now = self.clock()
        prior = dict(previous.payload) if previous is not None else {}
        known_ids = prior.get("known_ids")
        if (
            known_ids is None
            and previous is not None
            and (
                previous.completeness is ObservationCompleteness.COMPLETE
                or "coverage" in prior
            )
        ):
            known_ids = [row["id"] for row in prior.get("articles", ())]
        started = monotonic()
        bound = None
        progress = {"stage": "binding", "http_status": None}
        try:
            async with asyncio.timeout(80):
                bound = await self.services.scopes.bind(context.invocation)
                http = bound.http

                class ObservedHttp:
                    async def fetch(self, request):
                        progress["stage"] = (
                            "detail"
                            if request.path == "/api/news/newsDetail"
                            else "listing"
                        )
                        progress["http_status"] = None
                        response = await http.fetch(request)
                        status = response.status_code
                        progress["http_status"] = (
                            status
                            if type(status) is int and 100 <= status <= 599
                            else None
                        )
                        return response

                payload = await self._read(
                    ObservedHttp(), known_ids=known_ids, prior=prior
                )
            completeness = (
                ObservationCompleteness.PARTIAL
                if "coverage" in payload
                else ObservationCompleteness.COMPLETE
            )
        except (
            ValueError,
            TimeoutError,
            OSError,
            SourceHttpError,
            ExceptionGroup,
        ) as exc:
            control = _news_control_error(exc)
            if control is exc:
                raise
            if control is not None:
                raise control from None
            code, status = _news_failure(exc)
            port = getattr(bound, "diagnostics", None)
            if port is not None:
                try:
                    await port.emit(
                        "FF14NewsFailure",
                        {
                            "source": SOURCE,
                            "stage": progress["stage"],
                            "category": code,
                            "http_status": status
                            if status is not None
                            else (
                                progress["http_status"]
                                if isinstance(exc, ValueError)
                                else None
                            ),
                            "elapsed_ms": min(
                                86400000, max(0, int((monotonic() - started) * 1000))
                            ),
                        },
                    )
                except (PermissionError, OperationTimeout, ServiceUnavailable):
                    raise
                except Exception:
                    # Optional diagnostics never replace the business outcome.
                    pass
            # Core retries from the last committed checkpoint. A failed sample
            # reports the attempt and carries no article or subscription state.
            payload = {"category": code, "stage": progress["stage"]}
            completeness = ObservationCompleteness.FAILED
        return Observation(
            uuid.uuid4().hex,
            context.key,
            1,
            None,
            now,
            completeness,
            tuple(payload["coverage"].pop("ids"))
            if "coverage" in payload
            else tuple(row["id"] for row in payload.get("articles", ())),
            payload,
        )

    async def _json(self, http, path, query):
        response = await http.fetch(HttpRequest(SOURCE, path, query=tuple(query)))
        if response.status_code != 200 or len(response.body) > MAX_RESPONSE_BYTES:
            raise ValueError("news_source_failed")
        try:
            value = json.loads(response.body)
        except (ValueError, UnicodeError):
            raise ValueError("news_source_invalid") from None
        if not isinstance(value, dict) or str(value.get("Code")) != "0":
            raise ValueError("news_source_failed")
        return value

    async def _page(self, http, index):
        page = await self._json(
            http,
            "/api/news/newsList",
            (
                ("gameCode", "ff"),
                ("CategoryCode", CATEGORIES),
                ("pageIndex", str(index)),
                ("pageSize", "50"),
            ),
        )
        rows = page.get("Data")
        total, pages, count = (
            page.get(name) for name in ("TotalCount", "PageCount", "RecordCount")
        )
        if (
            type(rows) is not list
            or len(rows) > 50
            or any(type(v) is not int for v in (total, pages, count))
            or total < 0
            or pages < 0
            or (total and not pages <= total <= pages * 50)
            or count != len(rows)
            or (total and (pages < 1 or not rows))
            or (not total and (rows or pages not in (0, 1)))
        ):
            raise ValueError("news_pagination_invalid")
        return page

    async def _window(self, http, prior):
        first = await self._page(http, 0)
        rows = list(first["Data"])
        sampled_pages = {}
        pages = first["PageCount"]
        partial = pages > PAGE_BUDGET
        start_page = prior.get("coverage", {}).get("next_page", 1) if partial else 1
        if not 1 <= start_page < pages:
            start_page = 1
        stop_page = min(pages, start_page + PAGE_BUDGET - 1)
        moved = False
        # Match Core's per-source concurrency bound. TaskGroup drains/cancels
        # siblings on failure or timeout before the collection can complete.
        for start in range(start_page, stop_page, 2):
            tasks = []
            async with asyncio.TaskGroup() as group:
                for index in range(start, min(start + 2, stop_page)):
                    tasks.append(group.create_task(self._page(http, index)))
            for index, task in enumerate(tasks, start):
                page = task.result()
                if (page["TotalCount"], page["PageCount"]) != (
                    first["TotalCount"],
                    first["PageCount"],
                ):
                    moved = True
                rows.extend(page["Data"])
                if (
                    partial
                    and len(first["Data"]) < RECENT_DETAILS
                    and index < RECENT_DETAILS
                ):
                    sampled_pages[str(index)] = page["Data"]
        ids = [str(row.get("Id")) for row in rows if isinstance(row, dict)]
        moved |= len(set(ids)) != len(rows)
        if not partial and (moved or len(rows) != first["TotalCount"]):
            raise ValueError("news_pagination_incomplete")
        head = await self._page(http, 0)
        moved |= head != first
        if moved:
            if not partial or not head["Data"]:
                raise ValueError("news_pagination_changed")
            # Offset pages are not a consistent cut. Keep the verified newest
            # head and retry this archive window, even if the catalog grew.
            rows = head["Data"]
            sampled_pages.clear()
            stop_page = start_page
        if any(
            not isinstance(row, dict) or not _ID.fullmatch(str(row.get("Id")))
            for row in rows
        ):
            raise ValueError("news_id_invalid")
        by_id = {str(row["Id"]): row for row in rows}
        if len(by_id) != len(rows):
            raise ValueError("news_id_invalid")
        head_ids = [str(row["Id"]) for row in head["Data"]]
        recent_ids = list(by_id)[:RECENT_DETAILS]
        coverage = None
        if partial:
            coverage = {
                "ids": list(by_id),
                "first_page": start_page,
                "stop_page": stop_page,
                "next_page": 1 if stop_page >= pages else stop_page,
                "catalog_signature": _digest([head["TotalCount"], pages, head_ids]),
                "page_count": pages,
                "total_count": head["TotalCount"],
            }
            if len(head_ids) < RECENT_DETAILS:
                # If the source serves short pages, keep the verified prefix
                # in true page order. A moving head invalidates old offsets.
                old = prior.get("coverage", {})
                pages_by_index = (
                    dict(old.get("recent_pages", {}))
                    if old.get("catalog_signature") == coverage["catalog_signature"]
                    else {}
                )
                pages_by_index.update(
                    {
                        k: [str(row["Id"]) for row in records]
                        for k, records in sampled_pages.items()
                    }
                )
                pages_by_index["0"] = head_ids
                recent_ids = []
                coverage["recent_pages"] = {}
                for index in range(min(pages, RECENT_DETAILS)):
                    ids = pages_by_index.get(str(index), ())[
                        : RECENT_DETAILS - len(recent_ids)
                    ]
                    if not ids:
                        break
                    coverage["recent_pages"][str(index)] = ids
                    recent_ids.extend(ids)
        return by_id, head_ids, recent_ids, coverage

    async def _read(self, http, *, known_ids=None, prior=None):
        prior = prior or {}
        if known_ids is None:
            self._detail_cache.clear()
        by_id, head_ids, recent_ids, coverage = await self._window(http, prior)
        prior_coverage = prior.get("coverage", {})
        known = set(known_ids or ())
        baseline_ids = _baseline_ids(prior, known)
        current_ids = dict.fromkeys(by_id)
        if coverage:
            initial_sweep = prior_coverage.get("initial_sweep", known_ids is None)
            if initial_sweep:
                historic = (
                    set(by_id) if known_ids is None else set(by_id).difference(head_ids)
                )
                baseline_ids.update(historic - known)
            sweep_ids = set(prior_coverage.get("sweep_ids", ())) | set(by_id)
            wrapped = (
                coverage["stop_page"] > coverage["first_page"]
                and coverage["next_page"] == 1
            )
            # A moving head or a changed page count can shift an ID past an
            # offset boundary. Only a stable, complete rotation can forget it.
            stable = coverage["first_page"] == 1 or (
                prior_coverage.get("catalog_signature") == coverage["catalog_signature"]
                and prior_coverage.get("stable", False)
            )
            coverage["stable"] = stable and (
                coverage["stop_page"] > coverage["first_page"]
            )
            complete_sweep = (
                wrapped
                and coverage["stable"]
                and len(sweep_ids) == coverage["total_count"]
            )
            current_ids.update(
                dict.fromkeys(
                    key
                    for key in (known_ids or ())
                    if not complete_sweep or key in sweep_ids
                )
            )
            coverage["sweep_ids"] = [] if wrapped else sorted(sweep_ids)
            coverage["initial_sweep"] = initial_sweep and not complete_sweep
        elif prior_coverage.get("initial_sweep"):
            # A shrinking archive now fits one round. Its unseen old pages
            # finish initialization silently, just as the partial windows did.
            baseline_ids.update(set(by_id).difference(head_ids, known))
        # Older checkpoints duplicated confirmed articles in a details map.
        # Old failed checkpoints could contain only that map.
        previous_rows = {item["id"]: item for item in prior.get("articles", ())}
        previous_rows.update(prior.get("details", {}))
        # Old snapshots kept counters for missing entries in a second map.
        revisions = dict(prior.get("archived_revisions", prior.get("revisions", {})))
        for key, item in previous_rows.items():
            if item.get("version"):
                revisions.setdefault(key, item)
        recent = set(recent_ids)
        details = {
            key: item
            for key, item in previous_rows.items()
            if key in recent and item.get("detail_complete")
        }
        notices = {}
        round_number = int(prior.get("poll_round", 0))
        cursors = dict(prior_coverage.get("detail_cursors", {}))
        window = str(coverage["first_page"]) if coverage else ""
        cursor = (
            str(cursors.get(window, ""))
            if coverage
            else str(prior.get("refresh_cursor", ""))
        )
        pending_new_ids = [
            key for key in prior.get("pending_new_ids", ()) if key in current_ids
        ]
        if known_ids is not None:
            pending_new_ids = list(
                dict.fromkeys(
                    pending_new_ids
                    + [
                        news_id
                        for news_id in by_id
                        if news_id not in known and news_id not in baseline_ids
                    ]
                )
            )
            fresh = [key for key in pending_new_ids if key in by_id]
            changed = [
                news_id
                for news_id in by_id
                if news_id in details
                and details[news_id].get("list_signature")
                != self._list_signature(by_id[news_id])
            ]
            # Poll the current headlines every round, rotate the archive as well.
            # Each archive window resumes its own detail rotation after restart.
            # Reserve one slot for it if fresh work persists between polls.
            priority_limit = DETAIL_BUDGET - bool(
                coverage and prior.get("pending_new_ids")
            )
            priority = list(
                dict.fromkeys(fresh + changed + list(by_id)[:HEAD_REFRESH])
            )[:priority_limit]
            missing_recent = [
                key
                for key in recent_ids
                if key in by_id and key not in details and key not in priority
            ]
            # Fill missing headline details over successive polls, still
            # reserving archive rotation slots when the source has older pages.
            backfill_slots = (
                DETAIL_BUDGET
                - len(priority)
                - (HEAD_REFRESH if len(current_ids) > RECENT_DETAILS else 0)
            )
            priority += missing_recent[: max(0, backfill_slots)]
            remaining = sorted((key for key in by_id if key not in priority), key=int)
            rotating = [
                key for key in remaining if not cursor or int(key) > int(cursor)
            ]
            rotating += [key for key in remaining if cursor and int(key) <= int(cursor)]
            selected_rotation = rotating[: max(0, DETAIL_BUDGET - len(priority))]
            selected = priority + selected_rotation
            for news_id in selected:
                row = by_id[news_id]
                cache_key = (news_id, _digest([round_number, row]))
                cached = self._detail_cache.get(cache_key)
                if cached is None:
                    detail = await self._json(
                        http,
                        "/api/news/newsDetail",
                        (("gameCode", "ff"), ("id", news_id)),
                    )
                    if (
                        not isinstance(detail.get("Data"), dict)
                        or str(detail["Data"].get("Id")) != news_id
                        or type(detail["Data"].get("Content")) is not str
                    ):
                        raise ValueError("news_detail_invalid")
                    cached = article(detail["Data"])
                    cached["list_signature"] = self._list_signature(row)
                    self._detail_cache[cache_key] = dict(cached)
                    while len(self._detail_cache) > DETAIL_CACHE_LIMIT:
                        del self._detail_cache[next(iter(self._detail_cache))]
                old_revision = revisions.get(news_id)
                revision = (old_revision.get("revision", 1) if old_revision else 0) + (
                    old_revision is None or old_revision["version"] != cached["version"]
                )
                revisions[news_id] = {
                    "version": cached["version"],
                    "revision": revision,
                }
                updated = {**cached, "revision": revision}
                if news_id in recent:
                    old = details.get(news_id)
                    if (
                        old
                        and old.get("detail_digest")
                        and all(
                            old.get(field) == value
                            for field, value in updated.items()
                            if field not in ("published", "list_signature")
                        )
                    ):
                        updated["detail_digest"] = old["detail_digest"]
                    details[news_id] = updated
                elif news_id in fresh or (
                    old_revision and old_revision["version"] != updated["version"]
                ):
                    # Preserve only this poll's card fields for an archive
                    # event. Once evaluated, the outbox owns the pending card.
                    notices[news_id] = {
                        field: updated[field]
                        for field in ("title", "category", "published", "summary")
                    }
            pending_new_ids = [key for key in pending_new_ids if key not in selected]
            if selected_rotation:
                cursor = selected_rotation[-1]
        # A list record (even if it happens to contain Content) is not proof of
        # a complete detail response. Only confirmed details establish versions.
        result = []
        for key in current_ids:
            if key in details:
                item = details[key]
                if not item.get("detail_digest"):
                    item = {**item, "revision": revisions[key].get("revision", 1)}
                    material = {
                        field: value
                        for field, value in item.items()
                        if field not in ("published", "list_signature")
                    }
                    item["detail_digest"] = _digest(material)
                result.append(item)
            elif key in revisions:
                entry = revisions[key]
                result.append(
                    {
                        "id": key,
                        "version": entry["version"],
                        "revision": entry.get("revision", 1),
                        **notices.get(key, {}),
                    }
                )
            else:
                result.append(
                    {"id": key, "detail_complete": False, "version": None}
                    if key in recent
                    else {"id": key}
                )
        self._detail_cache.clear()
        if coverage:
            cursors[window] = cursor
            coverage["detail_cursors"] = {
                page: value
                for page, value in cursors.items()
                if int(page) < coverage["page_count"]
            }
        baseline_ids.intersection_update(current_ids)
        baseline_data = {}
        if len(baseline_ids) > len(current_ids) // 2:
            baseline_data["non_baseline_ids"] = sorted(
                current_ids.keys() - baseline_ids
            )
        elif baseline_ids:
            baseline_data["baseline_ids"] = sorted(baseline_ids)
        return {
            "articles": result,
            **({"coverage": coverage} if coverage else {}),
            **baseline_data,
            "refresh_cursor": cursor,
            "poll_round": round_number + 1,
            "pending_new_ids": pending_new_ids,
        }

    @staticmethod
    def _list_signature(row):
        return _digest(
            [plain(row.get("Title") or "", 160), str(row.get("CategoryCode", ""))]
        )


class NewsEvaluator:
    def evaluate(self, subscription, observation, previous_state):
        return self._evaluate(observation, previous_state, None, use_checkpoint=False)

    def evaluate_checkpoint(
        self, subscription, observation, previous_state, previous_observation
    ):
        return self._evaluate(
            observation, previous_state, previous_observation, use_checkpoint=True
        )

    def _evaluate(
        self, observation, previous_state, previous_observation, *, use_checkpoint
    ):
        state = previous_state.value if previous_state is not None else None
        if observation.completeness is ObservationCompleteness.FAILED:
            return EvaluationDecision(state, False)
        latest = dict(state.get("latest", {})) if state else {}
        last_revisions = dict(state.get("last_revisions", {})) if state else {}
        seen = set(state.get("seen", ())) if state else set()
        if (
            state
            and state.get("schema") in (4, 5)
            and previous_observation is not None
            and previous_observation.key == observation.key
            and (
                previous_observation.completeness is ObservationCompleteness.COMPLETE
                or (
                    previous_observation.completeness is ObservationCompleteness.PARTIAL
                    and "coverage" in previous_observation.payload
                )
            )
        ):
            from_cursor = state["schema"] == 5
            awaiting = set(state.get("awaiting", ()))
            for row in previous_observation.payload["articles"]:
                key = row["id"]
                if from_cursor:
                    if key not in awaiting:
                        seen.add(key)
                    if row.get("version"):
                        last_revisions[key] = row.get("revision", 1)
                if row.get("version") and row.get("revision", 1) == last_revisions.get(
                    key
                ):
                    latest.setdefault(key, row)
        if (
            observation.completeness is not ObservationCompleteness.COMPLETE
            and "coverage" not in observation.payload
        ):
            # A partial cursor cannot supply the last complete article on the
            # next call. Preserve only the facts needed for that comparison.
            if state and use_checkpoint and state.get("schema") in (4, 5):
                state = {
                    **state,
                    "schema": 4,
                    "seen": sorted(seen),
                    "last_revisions": last_revisions,
                    "latest": {
                        key: self._comparison(row) for key, row in latest.items()
                    },
                }
            return EvaluationDecision(state, False)
        rows = observation.payload["articles"]
        if state is None or (state.get("schema") == 5 and previous_observation is None):
            seen.update(row["id"] for row in rows)
            state = state or {"pending": [], "schema": 5}
        current_ids = {row["id"] for row in rows}
        seen.update(_baseline_ids(observation.payload, current_ids))
        latest = {key: value for key, value in latest.items() if key in current_ids}
        pending = [dict(item) for item in state["pending"]]
        if state.get("schema") not in (3, 4, 5):
            # Pending deliveries retain their original committed event identity.
            for item in pending:
                if state.get("schema") != 2:
                    item["legacy_event"] = True
                else:
                    item["legacy_hash_event"] = True
        queued = {
            (item["id"], item["revision"], item["version"])
            for item in pending
            if not item.get("legacy_event") and not item.get("legacy_hash_event")
        }
        for item in rows:
            news_id, version = item["id"], item.get("version")
            if type(version) is not str or not _HASH.fullmatch(version):
                continue
            old = latest.get(news_id)
            revision = item.get("revision", 1)
            if type(revision) is not int or revision < 1:
                raise ValueError("news_revision_invalid")
            previous_revision = last_revisions.get(news_id)
            is_new = news_id not in seen
            version_changed = (
                (state.get("schema") == 2 or use_checkpoint)
                and old is not None
                and old.get("version") is not None
                and old.get("version") != version
            )
            identity = (news_id, revision, version)
            if identity not in queued and (
                is_new
                or version_changed
                or (previous_revision is not None and revision > previous_revision)
            ):
                event_item = {
                    key: item[key]
                    for key in (
                        "id",
                        "version",
                        "title",
                        "category",
                        "published",
                        "summary",
                    )
                    if key in item
                }
                event_item["revision"] = revision
                if "title" not in event_item:
                    # A paused subscription can outlive the one-poll notice
                    # for an archive revision. Its verified ID still links to
                    # the original; unavailable display fields stay explicit.
                    event_item.update(
                        title=f"官网新闻 {news_id}",
                        category="未知",
                        published="发布时间未保留",
                        summary="请查看官方原文。",
                    )
                if not is_new:
                    event_item["change_summary"] = (
                        change_excerpt(old, item)
                        if old is not None
                        and "body_hash" in old
                        and item.get("detail_complete")
                        else "文章内容已有修改，旧正文不在当前保留范围内，请查看原文。"
                    )
                pending.append(event_item)
                queued.add(identity)
            # A known legacy/baseline ID with no body is learned silently.
            seen.add(news_id)
            # Migrated IDs adopt the shared collector revision; only an actual
            # hash change emits. Stale observations cannot roll back the baseline.
            if not use_checkpoint and (
                previous_revision is None or revision >= previous_revision
            ):
                last_revisions[news_id] = revision
                if item.get("detail_complete"):
                    latest[news_id] = item
        selected, pending = pending[:3], pending[3:]
        events = []
        for item in selected:
            key = "ff14:cn:news:" + item["id"]
            if not item.get("legacy_event"):
                if not item.get("legacy_hash_event"):
                    key += ":r" + str(item["revision"])
                key += ":" + item["version"]
            digest = _digest(item)[:16]
            events.append(
                EvaluationEvent(
                    key,
                    1,
                    news_document(item),
                    PublicEventContribution(COMPOSER, item["id"] + ":" + digest, item),
                )
            )
        if use_checkpoint:
            # The scheduler commits the exact observation and this queue
            # together. Only newly discovered IDs still waiting for their
            # first detail differ from the seen set derivable from that cursor.
            next_state = {"schema": 5, "pending": pending}
            awaiting = current_ids - seen
            if awaiting:
                next_state["awaiting"] = sorted(awaiting)
        else:
            next_state = {
                "schema": 4,
                "seen": sorted(seen & current_ids),
                "latest": {key: self._comparison(row) for key, row in latest.items()},
                "last_revisions": {
                    key: revision
                    for key, revision in last_revisions.items()
                    if key in current_ids
                },
                "pending": pending,
            }
        return EvaluationDecision(next_state, False, events=tuple(events))

    @staticmethod
    def _comparison(row):
        return {
            key: row[key]
            for key in (
                "title",
                "category",
                "body_hash",
                "resources_hash",
                "body_snapshot",
                "version",
            )
            if key in row
        }


class NewsComposer:
    def compose(self, contributions):
        if not contributions or any(c.composer_id != COMPOSER for c in contributions):
            raise ValueError("news_contribution_invalid")
        if (
            len(
                {
                    (
                        c.payload["id"],
                        c.payload.get("revision"),
                        c.payload.get("version"),
                    )
                    for c in contributions
                }
            )
            != 1
        ):
            raise ValueError("news_contribution_conflict")
        # Contributions may differ in a recipient's previous diff baseline, but
        # only the same article/content version may share one public event.
        selected = min(contributions, key=lambda c: c.contribution_key)
        return ComposedPublicEvent(news_document(selected.payload))


class NewsAddHere:
    def __init__(self, services):
        self.services = services

    async def invoke(self, context, parameters):
        values = (await self.services.config.current()).values
        admins = values.get(ADMINS, ())
        validate_admins(admins)
        if (
            context.origin is not InvocationOrigin.COMMAND
            or context.parent_id is not None
            or not context.adapter_id
            or not context.actor_id
            or not context.conversation_id
            or not context.actor_id.startswith(context.adapter_id + ":")
            or context.actor_id not in admins
        ):
            return CapabilityResult(
                "ff14-news-denied",
                ResultStatus.ERROR,
                error=ErrorDetail(
                    ErrorCode.AUTH_REQUIRED, "仅新闻管理员可为当前会话添加订阅。"
                ),
            )
        if parameters:
            return CapabilityResult(
                "ff14-news-invalid",
                ResultStatus.ERROR,
                error=ErrorDetail(
                    ErrorCode.PARAMETER_ERROR, "addhere 不接受目标或其它参数。"
                ),
            )
        # Core validates the exact issued invocation and resolves its full route.
        await self.services.subscriptions.create_request(
            context,
            SubscriptionRequest(
                TYPE,
                {},
                {"kind": "official_news"},
                "instant",
                creation_key="ff14-news-addhere-v1",
            ),
        )
        return CapabilityResult(
            "ff14-news-subscribed",
            ResultStatus.SUCCESS,
            document=DisplayDocument(
                "FF14 国服新闻",
                "订阅设置",
                (
                    TextBlock(
                        "当前会话已订阅国服新闻。首次完整采集建立基线；重复添加不会新增订阅。"
                    ),
                ),
            ),
        )
