import logging
import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from functools import partial as bind
from html.parser import HTMLParser
from typing import Literal
from urllib.parse import urljoin, urlsplit
from xml.etree import ElementTree

import requests

from .candidate import CLAUDE_RELEASE_NOTES, Candidate, reddit_post_id, web_url, x_post_time

SUBREDDITS = ("ClaudeAI", "OpenAI", "cursor", "LocalLLaMA", "vibecoding", "ArtificialInteligence")
HN_URL = "https://hn.algolia.com/api/v1/search_by_date"
HN_QUERIES = ("free credits", "free month", "100% off", "promo code", "giveaway")
PROMO_TERMS = '("free credits" OR "free month" OR "100% off")'
WEB_TERMS = PROMO_TERMS + ' ("AI" OR "Devin" OR "Claude" OR "Cursor")'
WEB_DOMAINS = ["x.com", "threads.net", "threads.com"]
OPEN_WEB_TERMS = (
    '("free credits" OR "free month" OR "100% off" OR "free until" OR "free for" OR giveaway) '
    '("AI" OR "developer tool" OR "coding agent" OR "AI assistant")'
)
OFFICIAL_FEEDS = {
    "OpenAI": "https://openai.com/news/rss.xml",
    "Cursor": "https://cursor.com/changelog/rss.xml",
    "GitHub Copilot": "https://blog.github.com/changelog/feed/",
    "Google AI": "https://blog.google/innovation-and-ai/technology/ai/rss/",
    "Replit": "https://replit.com/blog/feed.xml",
    "Claude": "https://claude.com/resources/articles/rss.xml",
    "Vercel": "https://vercel.com/atom",
    "Hugging Face": "https://huggingface.co/blog/feed.xml",
    "Cloudflare": "https://blog.cloudflare.com/rss/",
    "Microsoft Foundry": "https://devblogs.microsoft.com/foundry/feed/",
    "AWS Machine Learning": "https://aws.amazon.com/blogs/machine-learning/feed/",
    "Devin / Windsurf": "https://devin.ai/rss.xml",
}
COMMUNITY_FEEDS = {
    "Product Hunt": "https://www.producthunt.com/feed",
    "DEV Community (AI)": "https://dev.to/feed/tag/ai",
    "Lobsters (AI)": "https://lobste.rs/t/ai.rss",
}
DEAL_FEEDS = {
    "OzBargain (AI)": "https://www.ozbargain.com.au/tag/artificial-intelligence/feed",
}
ANTHROPIC_NEWS = "https://www.anthropic.com/news"
ANTHROPIC_ROOT_ARTICLE = re.compile(r"/[a-z0-9]+(?:-[a-z0-9]+)*/?")
CLAUDE_RELEASE_HEADINGS = re.compile(r"^### ([A-Z][a-z]+ [0-9]{1,2}, [0-9]{4})[ \t]*$", re.MULTILINE)
MARKDOWN_LINK = re.compile(r"\[([^\]\n]+)\]\((https?://[^\s)]+)\)")
COMMUNITY_WINDOW = timedelta(days=2)
PROMOTION_WINDOW = timedelta(days=14)
MAX_FEED_BYTES = 2 * 1024 * 1024
ATOM = "{http://www.w3.org/2005/Atom}"
XHTML = "{http://www.w3.org/1999/xhtml}"
OZB = "{https://www.ozbargain.com.au}"
SearchScope = Literal["web", "social", "reddit"]
FeedMode = Literal["all", "rotating", "none"]
TIMEOUT = (5, 15)
FEED_TIMEOUT = (4, 8)
LOG = logging.getLogger(__name__)


@dataclass(frozen=True)
class DiscoveryResult:
    candidates: list[Candidate]
    partial: bool = False


class PostHTML(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.text: list[str] = []
        self.links: list[str] = []

    def handle_data(self, data: str) -> None:
        self.text.append(data)

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "a" and (link := web_url(dict(attrs).get("href"))):
            self.links.append(link)


def post_content(raw: str) -> tuple[str, tuple[str, ...]]:
    post = PostHTML()
    post.feed(raw[:16000])
    post.close()
    return " ".join(" ".join(post.text).split())[:1800], tuple(dict.fromkeys(post.links))[:8]


def timestamp(value: object) -> datetime | None:
    if isinstance(value, str):
        try:
            dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
            return dt.astimezone(timezone.utc) if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
        except (ValueError, OverflowError):
            pass
    return None


def hn_posts(data: dict) -> list[Candidate]:
    posts = []
    for hit in data["hits"]:
        if not hit.get("objectID") or not hit.get("title"):
            continue
        post_id = str(hit["objectID"])
        discussion = f"https://news.ycombinator.com/item?id={post_id}"
        url = web_url(hit.get("url")) or discussion
        body, links = post_content(hit.get("story_text") or "")
        posts.append(Candidate(
            f"hn:{post_id}", hit["title"], body, url, timestamp(hit.get("created_at")), links
        ))
    return posts


class FeedBuilder(ElementTree.TreeBuilder):
    def doctype(self, name: str, pubid: str | None, system: str | None) -> None:
        raise ValueError("Unexpected document type in feed")


def atom_content(item: ElementTree.Element) -> tuple[str, tuple[str, ...]]:
    content = item.find(ATOM + "content")
    if content is None or content.get("src"):
        content = item.find(ATOM + "summary")
    if content is None:
        return "", ()
    if content.get("type") != "xhtml":
        return post_content(content.text or "")
    body = " ".join(" ".join(content.itertext()).split())[:1800]
    links = (link for anchor in content.iter(XHTML + "a") if (link := web_url(anchor.get("href"))))
    return body, tuple(dict.fromkeys(links))[:8]


def atom_posts(root: ElementTree.Element, since: datetime, now: datetime, prefix: str) -> list[Candidate]:
    posts = []
    for item in root.iterfind(ATOM + "entry"):
        title = item.findtext(ATOM + "title")
        url = next(
            (url for link in item.iterfind(ATOM + "link")
             if link.get("rel", "alternate") == "alternate" and (url := web_url(link.get("href")))),
            None,
        )
        published = timestamp(item.findtext(ATOM + "published"))
        updated = timestamp(item.findtext(ATOM + "updated"))
        # An edit can make an item relevant now, but cannot restart a relative claim window.
        freshness = published or updated
        if title and url and freshness and since <= freshness <= now:
            body, links = atom_content(item)
            posts.append(Candidate(f"{prefix}:{url}", title, body, url, published, links, updated=updated))
    return posts


def feed_posts(
    raw: bytes, since: datetime, now: datetime, prefix: str, *, rss_category: str | None = None
) -> list[Candidate]:
    try:
        parser = ElementTree.XMLParser(target=FeedBuilder())
        root = ElementTree.fromstring(raw, parser=parser)
    except ElementTree.ParseError as exc:
        raise ValueError("Invalid feed XML") from exc
    if root.tag == ATOM + "feed":
        return atom_posts(root, since, now, prefix)
    channel = root.find("channel") if root.tag == "rss" else None
    if channel is None:
        raise ValueError("Missing RSS channel")
    posts = []
    for item in channel.iterfind("item"):
        if rss_category is not None and not any(tag.text == rss_category for tag in item.iterfind("category")):
            continue
        url, title = web_url(item.findtext("link")), item.findtext("title")
        if not url or not title:
            continue
        try:
            published = parsedate_to_datetime(item.findtext("pubDate", ""))
        except (TypeError, ValueError, OverflowError):
            continue
        published = published.replace(tzinfo=published.tzinfo or timezone.utc)
        if not since <= published <= now:
            continue
        body, links = post_content(
            item.findtext("{http://purl.org/rss/1.0/modules/content/}encoded")
            or item.findtext("description", "")
        )
        expires = None
        if (meta := item.find(OZB + "meta")) is not None:
            starts = timestamp(meta.get("starting"))
            expires = timestamp(meta.get("expiry"))
            if (starts and starts > now) or (expires and expires <= now):
                continue
            if merchant := web_url(meta.get("url")):
                links = tuple(dict.fromkeys((merchant, *links)))[:8]
        posts.append(Candidate(
            f"{prefix}:{url}", title, body, url, published.astimezone(timezone.utc), links, expires_at=expires
        ))
    return posts


def fetch_source(session: requests.Session, url: str) -> bytes:
    with session.get(url, stream=True, timeout=FEED_TIMEOUT, allow_redirects=False) as response:
        response.raise_for_status()
        if response.status_code != 200:
            raise requests.HTTPError(response=response)
        payload = bytearray()
        for chunk in response.iter_content(65536):
            payload.extend(chunk)
            if len(payload) > MAX_FEED_BYTES:
                raise ValueError("Feed too large")
        return bytes(payload)


def fetch_feed(
    session: requests.Session, url: str, since: datetime, now: datetime, prefix: str, *, rss_category: str | None = None
) -> list[Candidate]:
    return feed_posts(fetch_source(session, url), since, now, prefix, rss_category=rss_category)


class AnthropicNews(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.rows: list[tuple[str, str, str, str]] = []
        self.depth = 0
        self.anchor = ""
        self.url = ""
        self.field = ""
        self.fields: dict[str, list[str]] = {}

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "li":
            if self.depth:
                self.depth += 1
            elif "data-listing-row" in dict(attrs):
                self.depth = 1
                self.anchor = self.url = self.field = ""
                self.fields = {}
        if not self.depth:
            return
        if tag == "a":
            self.anchor = dict(attrs).get("href") or ""
        if tag == "h3" and not self.url:
            if self.anchor.startswith(("/news/", "/research/", "/engineering/")) or ANTHROPIC_ROOT_ARTICLE.fullmatch(
                self.anchor
            ):
                self.url = urljoin(ANTHROPIC_NEWS, self.anchor)
        if tag in {"time", "p"} or (tag == "h3" and self.url):
            if tag not in self.fields:
                self.field = tag
                self.fields[tag] = []

    def handle_endtag(self, tag: str) -> None:
        if tag == self.field:
            self.field = ""
        if tag == "a":
            self.anchor = ""
        if tag == "li" and self.depth:
            self.depth -= 1
            if self.depth == 0 and self.url:
                title, body, date = (
                    " ".join("".join(self.fields.get(field, [])).split()) for field in ("h3", "p", "time")
                )
                if title and date:
                    self.rows.append((self.url, title, body, date))

    def handle_data(self, data: str) -> None:
        if self.field:
            self.fields[self.field].append(data)


def anthropic_news_posts(raw: bytes, since: datetime, now: datetime) -> list[Candidate]:
    parser = AnthropicNews()
    parser.feed(raw.decode("utf-8", errors="replace"))
    parser.close()
    posts = {}
    parsed = False
    for url, title, text, date in parser.rows:
        try:
            day = datetime.strptime(date, "%b %d, %Y").replace(tzinfo=timezone.utc)
        except ValueError:
            continue
        if not web_url(url):
            continue
        parsed = True
        if since <= day <= now:
            posts[url] = Candidate(f"official:{url}", title[:350], text[:1800], url, updated=day)
    if not parsed:
        raise ValueError("Missing dated Anthropic news posts")
    return list(posts.values())


def claude_release_posts(raw: bytes, since: datetime, now: datetime) -> list[Candidate]:
    markdown = raw.decode("utf-8", errors="replace")
    headings = list(CLAUDE_RELEASE_HEADINGS.finditer(markdown))
    if not headings:
        raise ValueError("Missing Claude Platform release headings")
    posts = []
    for index, heading in enumerate(headings):
        label = heading[1]
        try:
            day = datetime.strptime(label, "%B %d, %Y").replace(tzinfo=timezone.utc)
        except ValueError:
            continue
        if not since <= day <= now:
            continue
        end = headings[index + 1].start() if index + 1 < len(headings) else len(markdown)
        section = markdown[heading.end():end].split("\n## ", 1)[0]
        body = " ".join(MARKDOWN_LINK.sub(r"\1", section).split())[:1800]
        links = (url for match in MARKDOWN_LINK.finditer(section) if (url := web_url(match[2])))
        url = CLAUDE_RELEASE_NOTES + "#" + label.lower().replace(",", "").replace(" ", "-")
        if body:
            posts.append(Candidate(
                f"official:{url}", f"Claude Platform release notes: {label}", body, url,
                links=tuple(dict.fromkeys(links))[:8], updated=day,
            ))
    return posts


OFFICIAL_LISTINGS = (
    ("Anthropic News", ANTHROPIC_NEWS, anthropic_news_posts),
    ("Claude Platform release notes", CLAUDE_RELEASE_NOTES + ".md", claude_release_posts),
)


def fetch_listing(
    session: requests.Session, url: str, since: datetime, now: datetime,
    parser: Callable[[bytes, datetime, datetime], list[Candidate]],
) -> list[Candidate]:
    return parser(fetch_source(session, url), since, now)


def web_posts(results: list[dict], scope: SearchScope = "social") -> list[Candidate]:
    posts = []
    allowed_subreddits = {name.lower() for name in SUBREDDITS}
    for result in results:
        url = web_url(result.get("url"))
        title = result.get("title")
        if not url or not title:
            continue
        published = timestamp(result.get("published_date") or result.get("page_age"))
        parts = urlsplit(url)
        host = parts.hostname or ""
        source_id = f"{'open-web' if scope == 'web' else 'web'}:{url}"
        social_host = any(host == domain or host.endswith("." + domain) for domain in WEB_DOMAINS)
        reddit_host = host == "reddit.com" or host.endswith(".reddit.com")
        if scope == "reddit":
            path = parts.path.lower().strip("/").split("/")
            if (
                len(path) < 2
                or path[0] != "r"
                or path[1] not in allowed_subreddits
                or not (post_id := reddit_post_id(url))
            ):
                continue
            source_id = f"reddit:{post_id}"
        elif (scope == "social" and not social_host) or (scope == "web" and (social_host or reddit_host)):
            continue
        elif host == "x.com" or host.endswith(".x.com"):
            published = x_post_time(url)
            if published is None:
                continue
        body, links = post_content(result.get("content") or result.get("description") or "")
        posts.append(Candidate(source_id, title, body, url, published, links))
    return posts


def fetch_web(
    session: requests.Session, tavily_key: str, brave_key: str, since: datetime, scope: SearchScope
) -> list[Candidate]:
    domains = ["reddit.com"] if scope == "reddit" else WEB_DOMAINS
    sites = [f"reddit.com/r/{name}/comments" for name in SUBREDDITS] if scope == "reddit" else domains
    site_query = " OR ".join(f"site:{site}" for site in sites)
    terms = PROMO_TERMS if scope == "reddit" else WEB_TERMS
    query = OPEN_WEB_TERMS if scope == "web" else f"({site_query}) {terms}"
    if tavily_key:
        response = session.post(
            "https://api.tavily.com/search",
            headers={"Authorization": f"Bearer {tavily_key}"},
            json={
                "query": query,
                **({"exclude_domains": [*WEB_DOMAINS, "reddit.com"]} if scope == "web"
                   else {"include_domains": domains}),
                "search_depth": "basic",
                "auto_parameters": False,
                "max_results": 10,
                "start_date": since.date().isoformat(),
            },
            timeout=TIMEOUT,
            allow_redirects=False,
        )
        response.raise_for_status()
        return web_posts(response.json()["results"], scope)
    response = session.get(
        "https://api.search.brave.com/res/v1/web/search",
        headers={"X-Subscription-Token": brave_key},
        params={
            "q": query if scope != "web" else f"{query} " + " ".join(
                f"-site:{domain}" for domain in [*WEB_DOMAINS, "reddit.com"]
            ),
            "freshness": f"{since.date().isoformat()}to{datetime.now(timezone.utc).date().isoformat()}",
            "count": 10,
        },
        timeout=TIMEOUT,
        allow_redirects=False,
    )
    response.raise_for_status()
    return web_posts(response.json().get("web", {}).get("results", []), scope)


def scheduled_web_scope(now: datetime) -> SearchScope:
    return ("social", "web", "social", "reddit")[now.astimezone(timezone.utc).hour % 4]


def discover(
    session: requests.Session,
    now: datetime,
    tavily_key: str = "",
    brave_key: str = "",
    web_targets: tuple[SearchScope, ...] = ("web", "social", "reddit"),
    feeds: FeedMode = "all",
) -> DiscoveryResult:
    community_since = now - COMMUNITY_WINDOW
    promo_since = now - PROMOTION_WINDOW

    def fetch_hn(query: str) -> list[Candidate]:
        response = session.get(
            HN_URL,
            params={
                "query": query,
                "tags": "story",
                "numericFilters": f"created_at_i>{int(community_since.timestamp())}",
                "hitsPerPage": 30,
            },
            timeout=TIMEOUT,
        )
        response.raise_for_status()
        return hn_posts(response.json())

    candidates = []
    succeeded = 0
    partial = False

    def ingest(label, cutoff, fetch, *args) -> bool:
        nonlocal succeeded, partial
        try:
            fresh = [
                post for post in fetch(*args)
                if (freshness := post.freshness) is None or cutoff <= freshness <= now
            ]
            candidates.extend(fresh)
            succeeded += 1
            LOG.debug("%s returned %s in-window results", label, len(fresh))
        except requests.HTTPError as exc:
            partial = True
            status = exc.response.status_code
            LOG.warning("%s returned HTTP %s", label, status)
            return status != 429
        except (requests.RequestException, ValueError, KeyError, TypeError, AttributeError) as exc:
            partial = True
            LOG.warning("%s unavailable (%s)", label, type(exc).__name__)
        return True

    if feeds != "none":
        feeds_to_check = [
            (
                f"{label} feed", cutoff,
                bind(fetch_feed, rss_category="Copilot") if label == "GitHub Copilot" else fetch_feed,
                (session, url, cutoff, now, prefix),
            )
            for prefix, group, cutoff in (
                ("official", OFFICIAL_FEEDS, promo_since),
                ("community", COMMUNITY_FEEDS, community_since),
                ("community", DEAL_FEEDS, promo_since),
            )
            for label, url in group.items()
        ]
        feeds_to_check.extend(
            (label, promo_since, fetch_listing, (session, url, promo_since, now, parser))
            for label, url, parser in OFFICIAL_LISTINGS
        )
        if feeds == "rotating":
            feeds_to_check = feeds_to_check[now.astimezone(timezone.utc).hour % 2::2]
        for label, cutoff, fetch, args in feeds_to_check:
            ingest(label, cutoff, fetch, *args)
    for query in HN_QUERIES:
        if not ingest("Hacker News", community_since, fetch_hn, query):
            break
    if tavily_key or brave_key:
        provider = "Tavily" if tavily_key else "Brave Search"
        for scope in web_targets:
            cutoff = promo_since if scope == "web" else community_since
            LOG.info("Searching %s (%s)", provider, scope)
            if not ingest(f"{provider} ({scope})", cutoff, fetch_web, session, tavily_key, brave_key, cutoff, scope):
                break
    if not succeeded:
        raise RuntimeError("All promotion sources failed")
    return DiscoveryResult(candidates, partial=partial)
