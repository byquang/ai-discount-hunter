import argparse
import logging
import os
import re
from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import Path

import requests
from google.genai.errors import APIError

from .candidate import Candidate, url_key
from .filtering import (
    DEFAULT_GROQ_MODEL,
    DEFAULT_MODEL,
    MAX_BATCH,
    GroqAPIError,
    Offer,
    classify,
    classify_groq,
    keyword_score,
)
from .sources import discover, scheduled_web_scope
from .state import Seen, reserve_search_hour
from .telegram import TelegramError, format_alert, format_empty_scan, format_failed_scan, send_message

LOG = logging.getLogger(__name__)


class ScanFailure(RuntimeError):
    pass


def log_provider_error(
    provider: str, code: int, status: object, message: object, reasons: list[object], api_key: str
) -> None:
    def redact(value: object) -> str | None:
        if not isinstance(value, str):
            return None
        value = re.sub(r"""\?[^\s<>"']+""", "?[redacted]", value)
        return value.replace(api_key, "[redacted]") if api_key else value

    LOG.error(
        "%s returned HTTP %s; status=%r; message=%r; reasons=%r",
        provider, code, redact(status), redact(message),
        [text for reason in reasons if (text := redact(reason)) is not None],
    )


def log_gemini_error(exc: APIError, api_key: str) -> list[object]:
    payload = exc.details
    error = payload.get("error", payload) if isinstance(payload, dict) else None
    details = error.get("details") if isinstance(error, dict) else None
    reasons = [
        detail.get("reason") for detail in details if isinstance(detail, dict)
    ] if isinstance(details, list) else []
    log_provider_error("Gemini", exc.code, exc.status, exc.message, reasons, api_key)
    return reasons


def classify_batch(
    session: requests.Session, env: dict[str, str], batch: list[Candidate], now: datetime
) -> list[Offer | None]:
    failures = []
    if gemini_key := env["GEMINI_API_KEY"]:
        try:
            return classify(gemini_key, env["GEMINI_MODEL"] or DEFAULT_MODEL, batch, now)
        except APIError as exc:
            reasons = log_gemini_error(exc, gemini_key)
            hint = " rejected its API key," if any(
                reason in ("API_KEY_INVALID", "API_KEY_EXPIRED") for reason in reasons
            ) else ""
            failures.append(f"Gemini{hint} HTTP {exc.code}")
        except Exception as exc:
            LOG.error("Gemini classification failed (%s)", type(exc).__name__)
            failures.append(f"Gemini: {type(exc).__name__}")
    if groq_key := env["GROQ_API_KEY"]:
        try:
            return classify_groq(session, groq_key, env["GROQ_MODEL"] or DEFAULT_GROQ_MODEL, batch, now)
        except GroqAPIError as exc:
            log_provider_error(
                "Groq", exc.code, exc.error.get("type"), exc.error.get("message"), [exc.error.get("code")], groq_key
            )
            hint = " rejected its API key," if exc.error.get("code") == "invalid_api_key" else ""
            failures.append(f"Groq{hint} HTTP {exc.code}")
        except Exception as exc:
            LOG.error("Groq classification failed (%s)", type(exc).__name__)
            failures.append(f"Groq: {type(exc).__name__}")
    raise ScanFailure(f"Classification failed ({'; '.join(failures)})")


def select_candidates(
    candidates: list[Candidate], seen: Seen, *, prioritize_search: bool = False
) -> list[Candidate]:
    ranked = sorted(
        ((keyword_score(post.title, post.text), post) for post in candidates),
        key=lambda item: (
            item[0],
            item[1].source_id.startswith("official:"),
            freshness.timestamp() if (freshness := item[1].freshness) else 0,
        ),
        reverse=True,
    )
    batch = []
    selected_keys = set()

    def take(limit: int, priority_keys: set[str] | None = None) -> None:
        for score, post in ranked:
            if not score or len(batch) == limit:
                break
            if priority_keys is not None and priority_keys.isdisjoint(post.keys):
                continue
            if seen.contains(post.keys) or selected_keys.intersection(post.keys):
                continue
            batch.append(post)
            selected_keys.update(post.keys)

    def keys_for(prefixes: tuple[str, ...], minimum_score: int = 1) -> set[str]:
        return {
            key for score, post in ranked
            if score >= minimum_score and post.source_id.startswith(prefixes)
            for key in post.keys
        }

    prefixes = ("open-web:", "web:", "reddit:") if prioritize_search else ("open-web:",)
    take(MAX_BATCH if prioritize_search else MAX_BATCH // 4, keys_for(prefixes))
    take(min(len(batch) + 1, MAX_BATCH), keys_for(("community:",), minimum_score=2))
    take(MAX_BATCH)
    return batch


def process_batch(
    batch: list[Candidate], offers: list[Offer | None], seen: Seen, notify: Callable[[str], None]
) -> int:
    sent = 0
    for post, offer in zip(batch, offers, strict=True):
        if seen.contains(post.keys):
            continue
        if offer is None:
            seen.remember(post.keys)
            continue
        claim_key = url_key(offer.url)
        if not seen.contains((claim_key,), alerted_only=True):
            notify(format_alert(offer))
            sent += 1
        seen.remember((*post.keys, claim_key), alerted=True)
        seen.save()
    return sent


def main() -> int:
    parser = argparse.ArgumentParser(description="Find promotions and send Telegram alerts")
    parser.add_argument("--test-telegram", action="store_true", help="Send one smoke-test message and exit")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(levelname)s: %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("google_genai").setLevel(logging.WARNING)

    env = {name: os.getenv(name, "").strip() for name in (
        "TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID", "GEMINI_API_KEY", "GEMINI_MODEL",
        "GROQ_API_KEY", "GROQ_MODEL", "TAVILY_API_KEY", "BRAVE_API_KEY",
    )}
    required = ["TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID"]
    missing_classifier = not args.test_telegram and not (env["GEMINI_API_KEY"] or env["GROQ_API_KEY"])
    missing = [key for key in required if not env[key]]
    if missing:
        if missing_classifier:
            missing.append("GEMINI_API_KEY")
        LOG.error("Missing required environment variables: %s", ", ".join(missing))
        return 1

    def notify(session: requests.Session, text: str) -> None:
        send_message(session, env["TELEGRAM_BOT_TOKEN"], env["TELEGRAM_CHAT_ID"], text)

    try:
        if missing_classifier:
            LOG.error("Missing required environment variables: GEMINI_API_KEY")
            raise ScanFailure("No classifier API key is configured")
        with requests.Session() as session:
            if args.test_telegram:
                notify(session, "*AI Promo Hunter:* Telegram connection test passed")
                return 0
            seen = Seen(Path("seen.json"))
            now = datetime.now(timezone.utc)
            search_keys = (env["TAVILY_API_KEY"], env["BRAVE_API_KEY"])
            web_targets = ()
            if os.getenv("GITHUB_EVENT_NAME") == "schedule":
                if any(search_keys) and reserve_search_hour(Path("web-search-hour.txt"), now):
                    web_targets = (scheduled_web_scope(now),)
                result = discover(session, now, *search_keys, web_targets, feeds="rotating")
            else:
                result = discover(session, now, *search_keys)
            candidates = result.candidates
            batch = select_candidates(candidates, seen, prioritize_search=bool(web_targets))
            sent = 0
            if batch:
                try:
                    offers = classify_batch(session, env, batch, now)
                    sent = process_batch(batch, offers, seen, lambda text: notify(session, text))
                finally:
                    seen.save()
            if not sent:
                notify(session, format_empty_scan(result.partial))
            LOG.info("Classified %s of %s source results; sent %s alerts", len(batch), len(candidates), sent)
            return 0
    except TelegramError as exc:
        LOG.error("%s", exc)
        return 1
    except ScanFailure as exc:
        reason = str(exc)
    except Exception as exc:
        reason = f"Unexpected error ({type(exc).__name__})"
        LOG.error("Hunt failed (%s)", type(exc).__name__)
    if not args.test_telegram:
        try:
            with requests.Session() as session:
                notify(session, format_failed_scan(reason))
        except Exception as exc:
            LOG.error("Could not send scan failure alert (%s)", type(exc).__name__)
    return 1


def cli() -> int:
    result = main()
    if result and (output := os.getenv("GITHUB_OUTPUT")):
        with open(output, "a", encoding="utf-8") as stream:
            stream.write("failure_handled=true\n")
    return result


if __name__ == "__main__":
    raise SystemExit(cli())
